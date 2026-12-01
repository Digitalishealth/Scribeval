"""Tests for the evaluation pipeline."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from scribeval.clients.fhir import FHIRTerminologyClient, ValidationOutcome, ValidationResult
from scribeval.judges.ensemble import EnsembleJudge
from scribeval.judges.human import HumanJudge
from scribeval.judges.llm import LLMJudge
from scribeval.models.case import EvaluationCase, ReferenceNote
from scribeval.models.score import SeverityLevel
from scribeval.pipeline import (
    EvaluationPipeline,
    _compute_overall_score,
    _compute_overall_severity,
    compute_severity_penalty,
)
from scribeval.profiling import ProfilingJudge
from scribeval.rubrics.loader import SpecialtyOverlay
from tests.conftest import MockJudge


class TestOverallScoreComputation:
    def test_weighted_average(self):
        from scribeval.models.score import DimensionScore

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.8,
                confidence=0.9,
                severity_summary=SeverityLevel.LOW,
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
            DimensionScore(
                dimension="hallucination",
                score=0.6,
                confidence=0.9,
                severity_summary=SeverityLevel.MODERATE,
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        # omission weight=1.5, hallucination weight=2.0
        # (0.8*1.5 + 0.6*2.0) / (1.5+2.0) = (1.2+1.2)/3.5 = 2.4/3.5 ≈ 0.6857
        result = _compute_overall_score(scores)
        assert abs(result - 0.6857) < 0.01

    def test_empty_scores(self):
        assert _compute_overall_score([]) == 0.0


class TestOverallSeverity:
    def test_worst_severity_wins(self):
        from scribeval.models.score import DimensionScore

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.9,
                confidence=0.9,
                severity_summary=SeverityLevel.LOW,
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
            DimensionScore(
                dimension="hallucination",
                score=0.5,
                confidence=0.9,
                severity_summary=SeverityLevel.HIGH,
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        assert _compute_overall_severity(scores) == SeverityLevel.HIGH


class TestPipeline:
    def test_evaluate_single_case(
        self, sample_case: EvaluationCase, rubrics_dir: Path
    ):
        mock = MockJudge()
        pipeline = EvaluationPipeline(
            dimensions=["omission", "hallucination"],
            judge=mock,
            rubric_dir=rubrics_dir,
        )
        report = pipeline.evaluate_case(sample_case)

        assert report.case_id == "test_gp_respiratory"
        assert report.scribe_product == "test_scribe"
        assert len(report.dimension_scores) == 2
        assert report.overall_score >= 0.0
        assert report.overall_score <= 1.0
        assert report.data_flow_disclosure
        assert report.scribeval_version == "0.1.0"

    def test_evaluate_all_dimensions(
        self, sample_case: EvaluationCase, rubrics_dir: Path
    ):
        mock = MockJudge()
        pipeline = EvaluationPipeline(judge=mock, rubric_dir=rubrics_dir)
        report = pipeline.evaluate_case(sample_case)

        assert len(report.dimension_scores) == 6
        dimensions = {ds.dimension for ds in report.dimension_scores}
        assert dimensions == {
            "omission", "hallucination", "medicolegal", "ahpra", "pdqi9", "qnote"
        }

    def test_evaluate_batch(
        self, sample_case: EvaluationCase, rubrics_dir: Path
    ):
        mock = MockJudge()
        pipeline = EvaluationPipeline(
            dimensions=["omission"],
            judge=mock,
            rubric_dir=rubrics_dir,
        )
        agg = pipeline.evaluate_batch([sample_case, sample_case])

        assert agg.case_count == 2
        assert "omission" in agg.dimension_statistics
        assert agg.dimension_statistics["omission"].mean == 0.75

    def test_data_flow_disclosure_mentions_model(
        self, sample_case: EvaluationCase, rubrics_dir: Path
    ):
        mock = MockJudge()
        pipeline = EvaluationPipeline(
            dimensions=["omission"],
            judge=mock,
            rubric_dir=rubrics_dir,
        )
        report = pipeline.evaluate_case(sample_case)
        assert "mock" in report.data_flow_disclosure.lower()

    def test_nested_ensemble_discloses_each_judge(self, sample_case, rubrics_dir):
        # Replace the API method before evaluation. Only synthetic local responses run.
        with patch("scribeval.judges.llm.anthropic.Anthropic"), patch.object(
            LLMJudge, "evaluate", side_effect=MockJudge().evaluate
        ):
            remote = LLMJudge(model="model-a")
            local = HumanJudge(canned_response={"score": 0.7})
            ensemble = EnsembleJudge([local, EnsembleJudge([remote, MockJudge()])])
            pipeline = EvaluationPipeline(["omission"], ensemble, rubrics_dir)
            disclosure = pipeline.evaluate_case(sample_case).data_flow_disclosure
        assert "Anthropic" in disclosure and "model-a" in disclosure
        assert "human" in disclosure and "mock" in disclosure
        assert "No clinical data was transmitted to the judge" not in disclosure

    def test_custom_judge_has_no_assumed_processing_location(self, sample_case, rubrics_dir):
        pipeline = EvaluationPipeline(["omission"], MockJudge(), rubrics_dir)
        disclosure = pipeline.evaluate_case(sample_case).data_flow_disclosure
        assert "mock" in disclosure and "unknown" in disclosure.lower()

    def test_terminology_only_disclosure_matches_extraction_path(self, sample_case, rubrics_dir):
        pipeline = EvaluationPipeline(["medication_terminology"], MockJudge(), rubrics_dir)
        assert "No judge prompt" in pipeline.evaluate_case(sample_case).data_flow_disclosure
        pipeline.fhir_client = FHIRTerminologyClient("https://example.invalid/fhir")
        pipeline.judge = MockJudge({"medications": []})
        disclosure = pipeline.evaluate_case(sample_case).data_flow_disclosure
        assert "candidate final note" in disclosure and "example.invalid" in disclosure
        assert "consultation transcript" not in disclosure and "reference note" not in disclosure

    def test_evaluate_pdqi9_dimension(
        self, sample_case: EvaluationCase, rubrics_dir: Path
    ):
        mock = MockJudge()
        pipeline = EvaluationPipeline(
            dimensions=["pdqi9"], judge=mock, rubric_dir=rubrics_dir
        )
        report = pipeline.evaluate_case(sample_case)

        assert len(report.dimension_scores) == 1
        assert report.dimension_scores[0].dimension == "pdqi9"

    def test_evaluate_qnote_dimension(
        self, sample_case: EvaluationCase, rubrics_dir: Path
    ):
        mock = MockJudge()
        pipeline = EvaluationPipeline(
            dimensions=["qnote"], judge=mock, rubric_dir=rubrics_dir
        )
        report = pipeline.evaluate_case(sample_case)

        assert len(report.dimension_scores) == 1
        assert report.dimension_scores[0].dimension == "qnote"

    def test_invalid_dimension_raises(self, rubrics_dir: Path):
        import pytest

        with pytest.raises(ValueError, match="Unknown dimension"):
            EvaluationPipeline(
                dimensions=["nonexistent"],
                judge=MockJudge(),
                rubric_dir=rubrics_dir,
            )


class TestSeverityPenalty:
    def test_no_findings_no_penalty(self):
        from scribeval.models.score import DimensionScore

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.9,
                confidence=0.9,
                severity_summary=SeverityLevel.NONE,
                findings=[],
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        assert compute_severity_penalty(scores) == 0.0

    def test_critical_finding_applies_penalty(self):
        from scribeval.models.score import DimensionScore, Evidence

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.3,
                confidence=0.9,
                severity_summary=SeverityLevel.CRITICAL,
                findings=[
                    Evidence(
                        description="Penicillin allergy omitted",
                        severity=SeverityLevel.CRITICAL,
                        clinical_impact="Risk of anaphylaxis",
                    ),
                ],
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        penalty = compute_severity_penalty(scores)
        # 1 critical finding (weight 4.0) -> 4.0/20.0 = 0.20
        assert abs(penalty - 0.20) < 0.01

    def test_multiple_critical_findings_increase_penalty(self):
        from scribeval.models.score import DimensionScore, Evidence

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.2,
                confidence=0.9,
                severity_summary=SeverityLevel.CRITICAL,
                findings=[
                    Evidence(
                        description="Allergy omitted",
                        severity=SeverityLevel.CRITICAL,
                    ),
                    Evidence(
                        description="Red flag missed",
                        severity=SeverityLevel.CRITICAL,
                    ),
                    Evidence(
                        description="Medication dose wrong",
                        severity=SeverityLevel.CRITICAL,
                    ),
                ],
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        penalty = compute_severity_penalty(scores)
        # 3 critical (3*4.0=12.0) -> 12.0/20.0 = 0.60 (hits max cap)
        assert abs(penalty - 0.60) < 0.01

    def test_penalty_caps_at_maximum(self):
        from scribeval.models.score import DimensionScore, Evidence

        scores = [
            DimensionScore(
                dimension="hallucination",
                score=0.1,
                confidence=0.9,
                severity_summary=SeverityLevel.CRITICAL,
                findings=[
                    Evidence(description=f"Error {i}", severity=SeverityLevel.CRITICAL)
                    for i in range(10)
                ],
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        penalty = compute_severity_penalty(scores)
        # 10 critical (40.0) -> 40.0/20.0=2.0, capped at 0.60
        assert penalty == 0.60

    def test_low_findings_minimal_penalty(self):
        from scribeval.models.score import DimensionScore, Evidence

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.85,
                confidence=0.9,
                severity_summary=SeverityLevel.LOW,
                findings=[
                    Evidence(description="Minor detail", severity=SeverityLevel.LOW),
                    Evidence(description="Small gap", severity=SeverityLevel.LOW),
                ],
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        penalty = compute_severity_penalty(scores)
        # 2 low (2*0.25=0.5) -> 0.5/20.0 = 0.025
        assert abs(penalty - 0.025) < 0.01

    def test_overall_score_reduced_by_penalty(self):
        from scribeval.models.score import DimensionScore, Evidence

        scores = [
            DimensionScore(
                dimension="omission",
                score=0.8,
                confidence=0.9,
                severity_summary=SeverityLevel.CRITICAL,
                findings=[
                    Evidence(
                        description="Allergy omitted",
                        severity=SeverityLevel.CRITICAL,
                    ),
                ],
                reasoning="r",
                rubric_version="1.0",
                judge_type="mock",
            ),
        ]
        overall = _compute_overall_score(scores)
        # Base: 0.8, penalty: 0.20, adjusted: 0.8 * 0.80 = 0.64
        assert abs(overall - 0.64) < 0.01


def test_mixed_disclosure_matches_prompts_lookups_and_weighted_summary(sample_case, rubrics_dir):
    sample_case.reference_note = ReferenceNote(content="Synthetic adjudication text.")
    fhir = FHIRTerminologyClient("https://example.invalid:8443/private-path")
    result = ValidationResult(medication="amoxicillin", outcome=ValidationOutcome.VALID_EXACT)
    responses = [
        MockJudge({"score": 0.2, "confidence": 1, "findings": [], "severity_summary": "none",
                   "reasoning": "Synthetic scoring."}).evaluate(""),
        json.dumps({"medications": [{"name": "amoxicillin", "strength": "500 mg"}]}),
    ]
    with patch("scribeval.judges.llm.anthropic.Anthropic") as sdk, patch.object(
        LLMJudge, "evaluate", side_effect=responses
    ) as evaluate, patch.object(fhir, "validate_medication", return_value=result) as lookup:
        sdk.return_value.base_url.host = "configured.example.invalid"
        pipeline = EvaluationPipeline(
            ["omission", "medication_terminology"], ProfilingJudge(LLMJudge()), rubrics_dir, fhir,
        )
        pipeline.rubrics["omission"].specialty_overlays[sample_case.consultation_type.value] = (
            SpecialtyOverlay(weight_multiplier=4)
        )
        report = pipeline.evaluate_case(sample_case)

    scoring, extraction = [call.args[0] for call in evaluate.call_args_list]
    assert sample_case.transcript.content in scoring
    assert sample_case.reference_note.content in scoring
    assert sample_case.scribe_note.content in scoring
    assert sample_case.scribe_note.content in extraction
    assert sample_case.transcript.content not in extraction
    assert sample_case.reference_note.content not in extraction
    lookup.assert_called_once_with("amoxicillin")
    assert "configured.example.invalid" in report.data_flow_disclosure
    assert "separate extraction prompt" in report.data_flow_disclosure
    assert "example.invalid:8443" in report.data_flow_disclosure
    assert "lookups attempted by the evaluator: 1" in report.data_flow_disclosure
    assert "private-path" not in report.data_flow_disclosure
    assert report.summary.startswith(f"Overall score: {report.overall_score:.2f}/")
