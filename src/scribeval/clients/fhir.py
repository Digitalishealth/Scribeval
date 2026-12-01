"""Minimal FHIR R4 terminology client for AMT medication validation.

Implements a narrow subset of the FHIR R4 terminology service spec —
specifically, the filtered ValueSet $expand operation
needed to validate medication names against the Australian Medicines
Terminology (AMT). Does not implement the full FHIR client surface.

Privacy notes:
- This client only ever sends extracted medication strings (e.g.,
  "amoxicillin 500mg") to the FHIR server.
- Patient identifiers, transcript content, and other clinical context
  must NEVER be passed to this client.
- Callers are responsible for ensuring inputs are de-identified.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

# AMT (Australian Medicines Terminology) is published as a SNOMED CT-AU
# substrate. The canonical URL identifies AMT within a SNOMED CT-AU edition
# served by Ontoserver. We default to the AMT value set published by NCTS.
AMT_VALUESET_URL = (
    "http://snomed.info/sct/32506021000036107"
    "?fhir_vs=ecl/^929360071000036103|Trade product unit refset|"
)
SNOMED_CT_AU_SYSTEM = "http://snomed.info/sct"

DEFAULT_TIMEOUT_SECONDS = 5.0


PAGE_SIZE = 5
MAX_PAGES = 5
INCOMPLETE_EXPANSION_MARKERS = {
    "http://hl7.org/fhir/StructureDefinition/valueset-toocostly",
    "http://hl7.org/fhir/StructureDefinition/valueset-unclosed",
}


class ExpansionError(ValueError):
    """The server response cannot establish a complete set of candidates."""


class FHIRUnreachableError(Exception):
    """Raised when the FHIR endpoint cannot be reached at all."""


class ValidationOutcome(StrEnum):
    """Outcome of a single medication validation."""

    VALID_EXACT = "valid_exact"
    VALID_VARIANT = "valid_variant"
    VALID_LESS_SPECIFIC = "valid_less_specific"
    AMBIGUOUS = "ambiguous"
    INVALID = "invalid"
    LOOKUP_FAILED = "lookup_failed"


@dataclass
class ValidationResult:
    """Result of validating a single medication string against AMT."""

    medication: str
    outcome: ValidationOutcome
    matched_display: str | None = None
    match_count: int = 0
    message: str | None = None


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_usable_candidate(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    designations = entry.get("designation", [])
    return (
        entry.get("system") == SNOMED_CT_AU_SYSTEM
        and _has_text(entry.get("code"))
        and _has_text(entry.get("display"))
        and entry.get("abstract", False) is False
        and entry.get("inactive", False) is False
        and not entry.get("contains")
        and isinstance(designations, list)
        and all(isinstance(d, dict) and _has_text(d.get("value")) for d in designations)
    )


class FHIRTerminologyClient:
    """Minimal FHIR R4 terminology client targeting AMT.

    Uses filtered ValueSet $expand to find candidate concepts for a name.
    """

    def __init__(
        self,
        endpoint: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        valueset_url: str = AMT_VALUESET_URL,
    ):
        self.endpoint = endpoint.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.valueset_url = valueset_url

    @property
    def endpoint_origin(self) -> str:
        """Identify the configured service without credentials, query or private path."""
        try:
            url = httpx.URL(self.endpoint)
        except httpx.InvalidURL:
            return "unrecognised endpoint"
        if url.scheme not in {"https", "http"} or not url.host:
            return "unrecognised endpoint"
        host = f"[{url.host}]" if ":" in url.host else url.host
        return f"{url.scheme}://{host}" + (f":{url.port}" if url.port else "")

    def validate_medication(self, medication: str) -> ValidationResult:
        """Validate a medication name against AMT.

        Returns a ValidationResult. Never raises for normal lookup
        failures — returns LOOKUP_FAILED outcome instead. Raises
        FHIRUnreachableError only if the endpoint cannot be reached
        at all (e.g., DNS failure, connection refused).
        """
        cleaned = medication.strip()
        if not cleaned:
            return ValidationResult(
                medication=medication,
                outcome=ValidationOutcome.INVALID,
                message="Empty medication string",
            )

        try:
            matches = self._expand_with_filter(cleaned)
            return self._classify_matches(medication, matches)
        except ExpansionError as exc:
            return ValidationResult(medication, ValidationOutcome.LOOKUP_FAILED, message=str(exc))
        except httpx.ConnectError as exc:
            raise FHIRUnreachableError(
                f"Cannot reach FHIR endpoint {self.endpoint_origin}"
            ) from exc
        except httpx.TimeoutException:
            return ValidationResult(
                medication=medication,
                outcome=ValidationOutcome.LOOKUP_FAILED,
                message="FHIR request timed out",
            )
        except httpx.HTTPStatusError as exc:
            return ValidationResult(
                medication=medication,
                outcome=ValidationOutcome.LOOKUP_FAILED,
                message=f"FHIR returned HTTP {exc.response.status_code}",
            )
        except Exception as exc:  # noqa: BLE001
            return ValidationResult(
                medication=medication,
                outcome=ValidationOutcome.LOOKUP_FAILED,
                message=f"FHIR lookup error: {exc.__class__.__name__}",
            )

    def _expand_with_filter(self, filter_text: str) -> list[dict[str, Any]]:
        """Call ValueSet/$expand with a filter and return matching concepts."""
        url = f"{self.endpoint}/ValueSet/$expand"
        params = {
            "url": self.valueset_url,
            "filter": filter_text,
            "count": PAGE_SIZE,
            "includeDesignations": "true",
            "excludeNested": "true",
            "excludeNotForUI": "true",
            "activeOnly": "true",
        }
        matches = []
        codes = set()
        expected_total = None
        with httpx.Client(timeout=self.timeout_seconds) as client:
            for _ in range(MAX_PAGES):
                offset = len(matches)
                if offset:
                    params["offset"] = offset
                response = client.get(url, params=params)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or data.get("resourceType") != "ValueSet":
                    raise ExpansionError("FHIR response was not a ValueSet")
                expansion = data.get("expansion")
                if not isinstance(expansion, dict) or not _has_text(expansion.get("timestamp")):
                    raise ExpansionError("FHIR response lacked a dated expansion")
                if any(
                    marker.get("url") in INCOMPLETE_EXPANSION_MARKERS
                    and marker.get("valueBoolean") is not False
                    for marker in expansion.get("extension", [])
                ):
                    raise ExpansionError("FHIR server marked the expansion incomplete")
                page = expansion.get("contains", [])
                if not isinstance(page, list):
                    raise ExpansionError("FHIR expansion contained malformed candidates")
                start = expansion.get("offset", 0)
                if type(start) is not int or start != offset:
                    raise ExpansionError("FHIR expansion returned an unexpected page")
                total = expansion.get("total", expected_total)
                if total is not None and (
                    type(total) is not int
                    or total < offset + len(page)
                    or (expected_total is not None and total != expected_total)
                ):
                    raise ExpansionError("FHIR expansion returned an inconsistent total")
                expected_total = total
                for entry in page:
                    if not _is_usable_candidate(entry):
                        raise ExpansionError("FHIR expansion contained an unusable AMT candidate")
                    if entry["code"] in codes:
                        raise ExpansionError("FHIR expansion repeated a candidate")
                    codes.add(entry["code"])
                    matches.append(entry)
                if total is not None and len(matches) == total:
                    return matches
                unpaged = "offset" not in expansion and len(page) < PAGE_SIZE
                if total is None and (not page or unpaged):
                    return matches
                if not page:
                    raise ExpansionError("FHIR expansion was incomplete")
        raise ExpansionError("FHIR expansion exceeded the lookup page limit")

    def _classify_matches(self, medication: str, matches: list[dict[str, Any]]) -> ValidationResult:
        """Classify expansion matches into a ValidationOutcome."""
        match_count = len(matches)

        if match_count == 0:
            return ValidationResult(
                medication=medication,
                outcome=ValidationOutcome.INVALID,
                match_count=0,
                message="No AMT concept matches this medication name",
            )

        normalised_input = medication.strip().casefold()
        exact = [m for m in matches if m["display"].strip().casefold() == normalised_input]
        if len(exact) == 1:
            return ValidationResult(
                medication, ValidationOutcome.VALID_EXACT, exact[0]["display"], match_count
            )

        variants = [
            m
            for m in matches
            if any(
                designation["value"].strip().casefold() == normalised_input
                for designation in m.get("designation", [])
            )
        ]
        if not exact and len(variants) == 1:
            return ValidationResult(
                medication, ValidationOutcome.VALID_VARIANT, variants[0]["display"], match_count
            )

        display = matches[0]["display"]
        if match_count == 1 and re.search(
            rf"(?<!\w){re.escape(normalised_input)}(?!\w)", display.casefold()
        ):
            return ValidationResult(
                medication, ValidationOutcome.VALID_LESS_SPECIFIC, display, match_count
            )

        return ValidationResult(
            medication,
            ValidationOutcome.AMBIGUOUS,
            display,
            match_count,
            "The filter results did not identify one confirmed name match",
        )
