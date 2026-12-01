"""Exercise the production HTTP parser with synthetic FHIR responses."""

import httpx
import pytest

from scribeval.clients.fhir import FHIRTerminologyClient, ValidationOutcome

ENDPOINT = "https://example.invalid/fhir"
SYSTEM = "http://snomed.info/sct"


def candidate(code, display, **kwargs):
    return {"system": SYSTEM, "code": str(code), "display": display, **kwargs}


def page(contains=None, **fields):
    expansion = {"timestamp": "2026-12-02T00:00:00Z", **fields}
    if contains is not None:
        expansion["contains"] = contains
    return {"resourceType": "ValueSet", "expansion": expansion}


def lookup(monkeypatch, *responses):
    calls = []

    def handler(request):
        assert request.url.path == "/fhir/ValueSet/$expand"
        calls.append(dict(request.url.params))
        return httpx.Response(200, json=responses[len(calls) - 1])

    client_class = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **options: client_class(
            transport=httpx.MockTransport(handler), trust_env=False, **options
        ),
    )
    result = FHIRTerminologyClient(ENDPOINT).validate_medication("Example")
    return result, calls


@pytest.mark.parametrize(
    "body",
    [
        {"resourceType": "OperationOutcome", "issue": []},
        {},
        {"resourceType": "ValueSet"},
        {"resourceType": "ValueSet", "expansion": {}},
        page(total=True),
        page(total=1),
        page(offset=2),
        page([None]),
        page([{"display": "Example"}]),
        page([candidate(1, "Example", system="https://other.invalid")]),
        page([candidate(1, "Example", abstract=True)]),
        page([candidate(1, "Example", inactive=True)]),
        page([candidate(1, "Example", contains=[candidate(2, "Another")])]),
        page([candidate(1, "Example", designation=[{}])]),
        page(
            extension=[
                {
                    "url": "http://hl7.org/fhir/StructureDefinition/valueset-unclosed",
                    "valueBoolean": True,
                }
            ]
        ),
    ],
)
def test_inconclusive_response_is_unassessed(monkeypatch, body):
    result, calls = lookup(monkeypatch, body)
    assert result.outcome == ValidationOutcome.LOOKUP_FAILED
    assert len(calls) == 1


def test_complete_empty_search_is_distinct_from_failure(monkeypatch):
    result, _ = lookup(monkeypatch, page(total=0))
    assert result.outcome == ValidationOutcome.INVALID


def test_second_page_changes_the_name_match(monkeypatch):
    result, calls = lookup(
        monkeypatch,
        page([candidate(1, "Longer name")], total=2),
        page([candidate(2, "Example")], offset=1, total=2),
    )
    assert result.outcome == ValidationOutcome.VALID_EXACT
    assert result.match_count == 2
    assert calls[1]["offset"] == "1"
    assert calls[0]["includeDesignations"] == "true"
    assert calls[1]["filter"] == calls[0]["filter"]


@pytest.mark.parametrize(
    "second",
    [
        page([candidate(1, "Already returned")], offset=1, total=2),
        page([candidate(2, "Example")], offset=0, total=2),
        page([candidate(2, "Example")], offset=1, total=5),
        page(offset=1, total=2),
    ],
)
def test_inconsistent_pages_cannot_validate_a_name(monkeypatch, second):
    result, _ = lookup(monkeypatch, page([candidate(1, "Example")], total=2), second)
    assert result.outcome == ValidationOutcome.LOOKUP_FAILED


def test_unfinished_page_budget_is_unassessed(monkeypatch):
    pages = [page([candidate(i, "Other")], offset=i, total=100) for i in range(5)]
    result, calls = lookup(monkeypatch, *pages)
    assert result.outcome == ValidationOutcome.LOOKUP_FAILED
    assert len(calls) == 5
    assert "page limit" in result.message


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([candidate(1, "Different")], ValidationOutcome.AMBIGUOUS),
        ([candidate(1, "Examplesuffix")], ValidationOutcome.AMBIGUOUS),
        ([candidate(1, "Example product")], ValidationOutcome.VALID_LESS_SPECIFIC),
        (
            [candidate(1, "Other", designation=[{"value": "EXAMPLE"}])],
            ValidationOutcome.VALID_VARIANT,
        ),
        ([candidate(1, "Example"), candidate(2, "EXAMPLE")], ValidationOutcome.AMBIGUOUS),
        (
            [candidate(i, "Other", designation=[{"value": "Example"}]) for i in (1, 2)],
            ValidationOutcome.AMBIGUOUS,
        ),
    ],
)
def test_classification_uses_the_evidence_returned(monkeypatch, entries, expected):
    result, _ = lookup(monkeypatch, page(entries))
    assert result.outcome == expected
