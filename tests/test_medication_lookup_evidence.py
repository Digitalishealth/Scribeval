"""Check how terminology findings are reported when lookups yield partial evidence."""

from unittest.mock import Mock

from scribeval.clients.fhir import FHIRUnreachableError, ValidationOutcome, ValidationResult
from scribeval.evaluators.medication_terminology import MedicationTerminologyEvaluator
from scribeval.models.score import SeverityLevel
from scribeval.rubrics.loader import load_rubric
from tests.test_medication_terminology import (
    RUBRICS_DIR,
    StubJudge,
    _extraction_response,
    _make_case,
)


def evaluate(*results):
    names = [f"test name {i}" for i in range(len(results))]
    client = Mock()
    client.validate_medication.side_effect = [
        item if isinstance(item, Exception) else ValidationResult(name, item)
        for name, item in zip(names, results, strict=True)
    ]
    evaluator = MedicationTerminologyEvaluator(
        load_rubric(RUBRICS_DIR / "medication_terminology.yaml"),
        StubJudge(_extraction_response([{"name": name} for name in names])),
        client,
    )
    return evaluator.evaluate(_make_case("Synthetic test note"))


def test_connection_failure_preserves_other_results_and_cap():
    result = evaluate(
        ValidationOutcome.INVALID, FHIRUnreachableError("synthetic"), ValidationOutcome.VALID_EXACT
    )
    assert result.score == 0.3333
    assert result.confidence == 0.6667
    assert result.severity_summary == SeverityLevel.CRITICAL
    assert len(result.findings) == 3
    assert "no match in the configured AMT search" in result.findings[0].description
    assert "does not exist" not in result.findings[0].clinical_impact
    assert "2 of 3" in result.reasoning
    assert "rubric caps" in result.reasoning


def test_partial_and_absent_evidence_are_identifiable():
    mixed = evaluate(ValidationOutcome.LOOKUP_FAILED, ValidationOutcome.VALID_EXACT)
    assert (mixed.score, mixed.confidence) == (0.5, 0.5)
    assert "1 of 2" in mixed.reasoning
    assert "remain unassessed" in mixed.reasoning
    all_failed = evaluate(ValidationOutcome.LOOKUP_FAILED, FHIRUnreachableError("synthetic"))
    assert (all_failed.score, all_failed.confidence) == (0.0, 0.0)
    assert all_failed.severity_summary == SeverityLevel.LOW
    assert "Evaluation degraded" in all_failed.reasoning
    assert "rubric caps" not in all_failed.reasoning


def test_unconfirmed_candidate_finding_does_not_claim_multiple_matches():
    result = evaluate(ValidationOutcome.AMBIGUOUS)
    assert "without a confirmed name match" in result.findings[0].description
    assert "multiple" not in result.findings[0].description
    assert "product registration and clinical appropriateness were not assessed" in result.reasoning
