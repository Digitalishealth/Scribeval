"""Build a reproducible validation evidence bundle from clinician review inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

DEFAULT_CORPUS_MANIFEST = ROOT / "validation_pack" / "corpus" / "corpus_manifest.json"
DEFAULT_PROTOCOL = ROOT / "validation_pack" / "clinician_review_protocol.json"
DEFAULT_INDEPENDENT_REVIEW_RUNBOOK = (
    ROOT / "validation_pack" / "independent_review_runbook.json"
)
DEFAULT_REVIEWER_ATTESTATION_TEMPLATE = (
    ROOT / "validation_pack" / "reviewer_attestation_template.json"
)
DEFAULT_REVIEWER_INTAKE_CHECKLIST = ROOT / "validation_pack" / "reviewer_intake_checklist.json"
DEFAULT_REVIEWER_PACKETS = ROOT / "validation_pack" / "reviewer_packets"
DEFAULT_REVIEWER_RECRUITMENT_PLAN = ROOT / "validation_pack" / "reviewer_recruitment_plan.json"
DEFAULT_REVIEWER_SCORING_GUIDE = ROOT / "validation_pack" / "reviewer_scoring_guide.md"
DEFAULT_REVIEWER_TRAINING_GUIDE = ROOT / "validation_pack" / "reviewer_training_guide.json"
DEFAULT_STATISTICAL_ANALYSIS_PLAN = (
    ROOT / "validation_pack" / "statistical_analysis_plan.json"
)
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def relative_or_name(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.name


def relative_to_base(path: Path, base: Path) -> str:
    return os.path.relpath(path.resolve(), start=base.resolve())


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc


def validate_run_id(run_id: str) -> None:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(
            "run_id must be 1 to 81 characters and contain only letters, numbers, "
            "dot, underscore, and hyphen"
        )


def calibration_report_markdown(*, run_id: str, pairs: list[dict[str, Any]]) -> str:
    from scribeval.calibration import RatingPair, compute_agreement

    rating_pairs = [
        RatingPair(
            dimension=pair["dimension"],
            judge_score=float(pair["judge_score"]),
            human_score=float(pair["human_score"]),
            judge_severity=str(pair["judge_severity"]),
            human_severity=str(pair["human_severity"]),
        )
        for pair in pairs
    ]
    agreements = compute_agreement(rating_pairs)
    lines = [
        f"# Validation Calibration Report: {run_id}",
        "",
        "This report compares Scribeval transcript-to-note scores with clinician",
        "reviewer ratings for the same blinded case-submissions.",
        "",
        "## Agreement Summary",
        "",
        (
            "| Dimension | N | Weighted kappa | Kappa interpretation | "
            "ICC(2,1) | Mean absolute difference |"
        ),
        "|---|---:|---:|---|---:|---:|",
    ]
    for agreement in agreements:
        lines.append(
            f"| {agreement.dimension} | {agreement.n_pairs} | {agreement.kappa:.3f} | "
            f"{agreement.interpret_kappa()} | {agreement.icc:.3f} | "
            f"{agreement.mean_abs_difference:.3f} |"
        )
    return "\n".join(lines) + "\n"


def consensus_report_markdown(*, run_id: str, pairs: list[dict[str, Any]]) -> str:
    from build_consensus_validation_ratings import consensus_summary, report_markdown

    summary = consensus_summary(pairs)
    report = report_markdown(summary)
    return report.replace(
        "# Clinician Consensus Validation Ratings",
        f"# Clinician Consensus Validation Ratings: {run_id}",
        1,
    )


def index_consensus_pairs(
    pairs: list[dict[str, Any]], source: str,
) -> dict[tuple[str, ...], dict[str, Any]]:
    indexed = {}
    for row, pair in enumerate(pairs, start=1):
        if not isinstance(pair, dict):
            raise ValueError(f"{source} consensus pair {row} must be an object")
        fields = ("case_id", "submission_id", "blind_label", "dimension")
        key = tuple(pair.get(field) for field in fields)
        if not all(isinstance(value, str) and value.strip() for value in key):
            raise ValueError(f"{source} consensus pair {row} has incomplete identity")
        if key in indexed:
            raise ValueError(f"Duplicate {source} consensus pair: {'/'.join(key)}")
        indexed[key] = pair
    return indexed


def validate_adjudicated_pair(pair: dict[str, Any], original: dict[str, Any]) -> None:
    from import_validation_ratings import validate_score, validate_severity

    label = f"{original['case_id']}/{original['submission_id']}/{original['dimension']}"
    if pair.get("adjudication_required") is not False:
        raise ValueError(f"Adjudicated consensus pair {label} requires a resolved boolean flag")
    expected = original.copy()
    if original["adjudication_required"]:
        score = pair.get("human_score")
        if type(score) not in (int, float):
            raise ValueError(f"Adjudicated score for {label} must be a JSON number")
        validate_score(score, label)
        severity = validate_severity(pair.get("human_severity"), label)
        decision = pair.get("adjudication_decision")
        if not isinstance(decision, str) or not decision.strip():
            raise ValueError(f"Missing adjudication decision for {label}")
        comments_present = pair.get("adjudicator_comments_present")
        if type(comments_present) is not bool:
            raise ValueError(f"Invalid adjudicator comments flag for {label}")
        expected.update(
            human_score=score,
            human_severity=severity,
            pre_adjudication_human_score=original["human_score"],
            pre_adjudication_human_severity=original["human_severity"],
            consensus_method="adjudicator_resolved_consensus",
            adjudication_required=False,
            adjudicated=True,
            adjudication_decision=decision,
            adjudicator_comments_present=comments_present,
        )
        if "adjudicator_id" in pair:
            adjudicator = pair["adjudicator_id"]
            if not isinstance(adjudicator, str) or not adjudicator.strip():
                raise ValueError(f"Invalid adjudicator ID for {label}")
            expected["adjudicator_id"] = adjudicator
    elif pair.get("adjudicated") is True:
        # Older bundles record a confirmed uncontested rating with these two fields.
        expected.update(adjudicated=True, consensus_method="adjudicator_resolved_consensus")

    if pair.keys() != expected.keys():
        raise ValueError(f"Adjudication changed the evidence fields for {label}")
    for field, value in expected.items():
        # JSON booleans must not compare equal to numerical ratings or counts.
        if pair[field] != value or isinstance(pair[field], bool) != isinstance(value, bool):
            raise ValueError(f"Adjudication changed {field} for {label}")


def load_adjudicated_consensus_pairs(
    *,
    adjudicated_consensus_pairs: Path,
    computed_consensus_pairs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_pairs = load_json(adjudicated_consensus_pairs)
    if not isinstance(raw_pairs, list) or not raw_pairs:
        raise ValueError("--adjudicated-consensus-pairs must be a non-empty JSON list")
    computed = index_consensus_pairs(computed_consensus_pairs, "computed")
    adjudicated = index_consensus_pairs(raw_pairs, "adjudicated")
    if computed.keys() != adjudicated.keys():
        raise ValueError("Adjudicated consensus pairs do not match the computed row identities")
    for key, pair in adjudicated.items():
        validate_adjudicated_pair(pair, computed[key])
    return raw_pairs


def build_review_materials_provenance(
    *,
    reviewer_packets_dir: Path,
    independent_review_runbook: Path,
    reviewer_attestation_template: Path,
    reviewer_intake_checklist: Path,
    reviewer_recruitment_plan: Path,
    reviewer_scoring_guide: Path,
    reviewer_training_guide: Path,
    statistical_analysis_plan: Path,
    bundle_dir: Path,
) -> dict[str, Any]:
    manifest_path = reviewer_packets_dir / "reviewer_packet_manifest.json"
    if not manifest_path.exists():
        raise ValueError(f"Reviewer packet manifest is missing: {manifest_path}")
    packet_manifest = load_json(manifest_path)
    packet_files = packet_manifest.get("packet_files")
    if not isinstance(packet_files, list) or not packet_files:
        raise ValueError("Reviewer packet manifest has no packet_files")

    packet_hashes: dict[str, str] = {}
    for rel_path in packet_files:
        packet_path = reviewer_packets_dir / str(rel_path)
        if not packet_path.exists():
            raise ValueError(f"Reviewer packet file is missing: {packet_path}")
        packet_hashes[str(rel_path)] = sha256_file(packet_path)

    readme_path = reviewer_packets_dir / "README.md"
    if not independent_review_runbook.exists():
        raise ValueError(
            f"Independent review runbook is missing: {independent_review_runbook}"
        )
    if not reviewer_attestation_template.exists():
        raise ValueError(
            f"Reviewer attestation template is missing: {reviewer_attestation_template}"
        )
    if not reviewer_intake_checklist.exists():
        raise ValueError(f"Reviewer intake checklist is missing: {reviewer_intake_checklist}")
    if not reviewer_recruitment_plan.exists():
        raise ValueError(f"Reviewer recruitment plan is missing: {reviewer_recruitment_plan}")
    if not reviewer_scoring_guide.exists():
        raise ValueError(f"Reviewer scoring guide is missing: {reviewer_scoring_guide}")
    if not reviewer_training_guide.exists():
        raise ValueError(f"Reviewer training guide is missing: {reviewer_training_guide}")
    if not statistical_analysis_plan.exists():
        raise ValueError(
            f"Statistical analysis plan is missing: {statistical_analysis_plan}"
        )
    return {
        "schema_version": "1.0.0",
        "provenance_id": "scribeval_review_materials_v1",
        "benchmark_unit": "whole transcript -> final note quality score",
        "reviewer_packets_dir": relative_to_base(reviewer_packets_dir, bundle_dir),
        "reviewer_packet_manifest": relative_to_base(manifest_path, bundle_dir),
        "reviewer_packet_manifest_sha256": sha256_file(manifest_path),
        "independent_review_runbook": relative_to_base(
            independent_review_runbook,
            bundle_dir,
        ),
        "independent_review_runbook_sha256": sha256_file(independent_review_runbook),
        "reviewer_attestation_template": relative_to_base(
            reviewer_attestation_template,
            bundle_dir,
        ),
        "reviewer_attestation_template_sha256": sha256_file(
            reviewer_attestation_template
        ),
        "reviewer_intake_checklist": relative_to_base(
            reviewer_intake_checklist,
            bundle_dir,
        ),
        "reviewer_intake_checklist_sha256": sha256_file(reviewer_intake_checklist),
        "reviewer_recruitment_plan": relative_to_base(
            reviewer_recruitment_plan,
            bundle_dir,
        ),
        "reviewer_recruitment_plan_sha256": sha256_file(reviewer_recruitment_plan),
        "reviewer_scoring_guide": relative_to_base(reviewer_scoring_guide, bundle_dir),
        "reviewer_scoring_guide_sha256": sha256_file(reviewer_scoring_guide),
        "reviewer_training_guide": relative_to_base(reviewer_training_guide, bundle_dir),
        "reviewer_training_guide_sha256": sha256_file(reviewer_training_guide),
        "statistical_analysis_plan": relative_to_base(
            statistical_analysis_plan,
            bundle_dir,
        ),
        "statistical_analysis_plan_sha256": sha256_file(statistical_analysis_plan),
        "reviewer_packet_count": len(packet_hashes),
        "packet_files_sha256": packet_hashes,
        "readme_sha256": sha256_file(readme_path) if readme_path.exists() else None,
        "privacy_note": (
            "Reviewer material hashes identify the blinded packet files, intake "
            "checklist, scoring guide, training guide, independent review runbook, "
            "reviewer attestation template, reviewer recruitment plan, and "
            "statistical analysis plan used for clinician review. They do not "
            "include reviewer identifiers, completed attestations, assignment "
            "worksheets, reviewer comments, or completed ratings."
        ),
    }


def bundle_manifest(
    *,
    run_id: str,
    evidence_status: str,
    worksheet: Path,
    reviewer_registry: Path,
    judge_scores: Path,
    corpus_manifest: Path,
    protocol: Path,
    bundle_dir: Path,
    readiness_report: dict[str, Any],
    pair_count: int,
    consensus_pair_count: int,
    consensus_adjudication_required_count: int,
    reviewer_reliability_pair_count: int,
    adjudicated_consensus_pairs: Path | None,
    reviewer_assignments_manifest: Path | None,
    review_materials: dict[str, Any],
) -> dict[str, Any]:
    source_hashes = {
        "reviewer_worksheet_sha256": sha256_file(worksheet),
        "reviewer_registry_sha256": sha256_file(reviewer_registry),
        "judge_scores_sha256": sha256_file(judge_scores),
        "corpus_manifest_sha256": sha256_file(corpus_manifest),
        "protocol_sha256": sha256_file(protocol),
        "independent_review_runbook_sha256": review_materials[
            "independent_review_runbook_sha256"
        ],
        "reviewer_attestation_template_sha256": review_materials[
            "reviewer_attestation_template_sha256"
        ],
        "reviewer_recruitment_plan_sha256": review_materials[
            "reviewer_recruitment_plan_sha256"
        ],
        "reviewer_packet_manifest_sha256": review_materials[
            "reviewer_packet_manifest_sha256"
        ],
        "reviewer_intake_checklist_sha256": review_materials[
            "reviewer_intake_checklist_sha256"
        ],
        "reviewer_scoring_guide_sha256": review_materials[
            "reviewer_scoring_guide_sha256"
        ],
        "reviewer_training_guide_sha256": review_materials[
            "reviewer_training_guide_sha256"
        ],
        "statistical_analysis_plan_sha256": review_materials[
            "statistical_analysis_plan_sha256"
        ],
    }
    if adjudicated_consensus_pairs is not None:
        source_hashes["adjudicated_consensus_pairs_sha256"] = sha256_file(
            adjudicated_consensus_pairs
        )
    if reviewer_assignments_manifest is not None:
        source_hashes["reviewer_assignments_manifest_sha256"] = sha256_file(
            reviewer_assignments_manifest
        )

    manifest = {
        "schema_version": "1.0.0",
        "evidence_id": run_id,
        "status": evidence_status,
        "benchmark_unit": "whole transcript -> final note quality score",
        "disclaimer": (
            "Independent clinician validation claims require a ready clinician "
            "review readiness report and qualified reviewer provenance."
        ),
        "corpus_manifest": relative_to_base(corpus_manifest, bundle_dir),
        "reviewer_worksheet": relative_or_name(worksheet),
        "reviewer_registry": relative_or_name(reviewer_registry),
        "judge_scores": relative_or_name(judge_scores),
        "calibration_pairs": "calibration_pairs.json",
        "calibration_report": "calibration_report.md",
        "consensus_calibration_pairs": "consensus_calibration_pairs.json",
        "consensus_calibration_report": "consensus_calibration_report.md",
        "consensus_source": (
            "adjudicated_consensus_pairs"
            if adjudicated_consensus_pairs is not None
            else "computed_from_reviewer_worksheet"
        ),
        "readiness_report": "readiness_report.json",
        "readiness_report_markdown": "readiness_report.md",
        "review_materials": "review_materials.json",
        "review_run_status": "review_run_status.json",
        "review_run_status_report": "review_run_status.md",
        "stratified_summary": "stratified_summary.json",
        "stratified_summary_report": "stratified_summary.md",
        "reviewer_reliability": "reviewer_reliability.json",
        "reviewer_reliability_report": "reviewer_reliability.md",
        "adjudication_burden": "adjudication_burden.json",
        "adjudication_burden_report": "adjudication_burden.md",
        "validation_claim_readiness": "validation_claim_readiness.json",
        "validation_claim_readiness_report": "validation_claim_readiness.md",
        "generated_by": "python scripts/build_validation_evidence_bundle.py",
        "source_hashes": source_hashes,
        "coverage": {
            "case_submission_count": readiness_report["coverage"][
                "expected_case_submission_count"
            ],
            "complete_case_submission_count": readiness_report["coverage"][
                "complete_case_submission_count"
            ],
            "qualified_reviewer_count": readiness_report["coverage"][
                "qualified_reviewer_count"
            ],
            "calibration_pair_count": pair_count,
            "consensus_calibration_pair_count": consensus_pair_count,
            "consensus_adjudication_required_count": consensus_adjudication_required_count,
            "reviewer_reliability_pair_count": reviewer_reliability_pair_count,
        },
    }
    if adjudicated_consensus_pairs is not None:
        manifest["adjudicated_consensus_pairs_source"] = relative_or_name(
            adjudicated_consensus_pairs
        )
    if reviewer_assignments_manifest is not None:
        manifest["reviewer_assignments_manifest_source"] = relative_or_name(
            reviewer_assignments_manifest
        )
    return manifest


def resolve_assignment_manifest(assignments_dir: Path | None) -> Path | None:
    if assignments_dir is None:
        return None
    manifest = assignments_dir / "assignment_manifest.json"
    if not manifest.exists():
        raise ValueError(f"Reviewer assignments manifest is missing: {manifest}")
    return manifest


def build_bundle(
    *,
    run_id: str,
    worksheet: Path,
    reviewer_registry: Path,
    judge_scores: Path,
    output_dir: Path,
    corpus_manifest: Path,
    protocol: Path,
    evidence_status: str,
    adjudicated_consensus_pairs: Path | None = None,
    reviewer_assignments_dir: Path | None = None,
    reviewer_packets_dir: Path = DEFAULT_REVIEWER_PACKETS,
    independent_review_runbook: Path = DEFAULT_INDEPENDENT_REVIEW_RUNBOOK,
    reviewer_attestation_template: Path = DEFAULT_REVIEWER_ATTESTATION_TEMPLATE,
    reviewer_intake_checklist: Path = DEFAULT_REVIEWER_INTAKE_CHECKLIST,
    reviewer_recruitment_plan: Path = DEFAULT_REVIEWER_RECRUITMENT_PLAN,
    reviewer_scoring_guide: Path = DEFAULT_REVIEWER_SCORING_GUIDE,
    reviewer_training_guide: Path = DEFAULT_REVIEWER_TRAINING_GUIDE,
    statistical_analysis_plan: Path = DEFAULT_STATISTICAL_ANALYSIS_PLAN,
) -> Path:
    from assess_validation_claim_readiness import assess_claim_readiness
    from assess_validation_claim_readiness import report_markdown as claim_report_markdown
    from audit_clinician_review_readiness import audit_readiness, report_markdown
    from build_consensus_validation_ratings import build_consensus_pairs
    from import_validation_ratings import (
        build_pairs,
        load_blind_label_map,
        load_judge_scores,
        load_reviewer_registry,
    )
    from summarize_adjudication_burden import report_markdown as burden_report_markdown
    from summarize_adjudication_burden import summarize_from_manifest as burden_summary
    from summarize_reviewer_reliability import report_markdown as reliability_report_markdown
    from summarize_reviewer_reliability import summarize_reviewer_reliability
    from summarize_validation_evidence import report_markdown as stratified_report_markdown
    from summarize_validation_evidence import summarize
    from summarize_validation_review_run import build_review_run_status
    from summarize_validation_review_run import report_markdown as review_run_status_markdown

    validate_run_id(run_id)
    bundle_dir = output_dir / run_id
    bundle_dir.mkdir(parents=True, exist_ok=True)
    reviewer_assignments_manifest = resolve_assignment_manifest(reviewer_assignments_dir)
    review_materials = build_review_materials_provenance(
        reviewer_packets_dir=reviewer_packets_dir,
        independent_review_runbook=independent_review_runbook,
        reviewer_attestation_template=reviewer_attestation_template,
        reviewer_intake_checklist=reviewer_intake_checklist,
        reviewer_recruitment_plan=reviewer_recruitment_plan,
        reviewer_scoring_guide=reviewer_scoring_guide,
        reviewer_training_guide=reviewer_training_guide,
        statistical_analysis_plan=statistical_analysis_plan,
        bundle_dir=bundle_dir,
    )

    readiness = audit_readiness(
        worksheet_path=worksheet,
        reviewer_registry_path=reviewer_registry,
        corpus_manifest_path=corpus_manifest,
        protocol_path=protocol,
    )
    if not readiness["is_ready_for_independent_validation"]:
        write_json(bundle_dir / "readiness_report.json", readiness)
        (bundle_dir / "readiness_report.md").write_text(report_markdown(readiness))
        raise ValueError(
            "Clinician review inputs are not ready. See readiness_report.json in "
            f"{bundle_dir}"
        )
    review_run_status = build_review_run_status(
        reviewer_registry=reviewer_registry,
        worksheet=worksheet,
        judge_scores=judge_scores,
        assignments_dir=reviewer_assignments_dir,
        corpus_manifest=corpus_manifest,
        protocol_path=protocol,
    )

    registry = load_reviewer_registry(reviewer_registry)
    pairs = build_pairs(
        worksheet,
        load_judge_scores(judge_scores),
        load_blind_label_map(corpus_manifest),
        registry,
    )
    reviewer_reliability = summarize_reviewer_reliability(
        worksheet=worksheet,
        reviewer_registry=reviewer_registry,
        corpus_manifest=corpus_manifest,
        protocol=protocol,
    )
    computed_consensus_pairs = build_consensus_pairs(
        worksheet=worksheet,
        reviewer_registry=reviewer_registry,
        judge_scores_path=judge_scores,
        corpus_manifest=corpus_manifest,
        protocol=protocol,
    )
    consensus_pairs = (
        load_adjudicated_consensus_pairs(
            adjudicated_consensus_pairs=adjudicated_consensus_pairs,
            computed_consensus_pairs=computed_consensus_pairs,
        )
        if adjudicated_consensus_pairs is not None
        else computed_consensus_pairs
    )
    manifest = bundle_manifest(
        run_id=run_id,
        evidence_status=evidence_status,
        worksheet=worksheet,
        reviewer_registry=reviewer_registry,
        judge_scores=judge_scores,
        corpus_manifest=corpus_manifest,
        protocol=protocol,
        bundle_dir=bundle_dir,
        readiness_report=readiness,
        pair_count=len(pairs),
        consensus_pair_count=len(consensus_pairs),
        consensus_adjudication_required_count=sum(
            1 for pair in consensus_pairs if pair["adjudication_required"]
        ),
        reviewer_reliability_pair_count=reviewer_reliability["coverage"][
            "reliability_pair_count"
        ],
        adjudicated_consensus_pairs=adjudicated_consensus_pairs,
        reviewer_assignments_manifest=reviewer_assignments_manifest,
        review_materials=review_materials,
    )

    write_json(bundle_dir / "readiness_report.json", readiness)
    (bundle_dir / "readiness_report.md").write_text(report_markdown(readiness))
    write_json(bundle_dir / "review_materials.json", review_materials)
    write_json(bundle_dir / "review_run_status.json", review_run_status)
    (bundle_dir / "review_run_status.md").write_text(
        review_run_status_markdown(review_run_status)
    )
    write_json(bundle_dir / "calibration_pairs.json", pairs)
    (bundle_dir / "calibration_report.md").write_text(
        calibration_report_markdown(run_id=run_id, pairs=pairs)
    )
    write_json(bundle_dir / "consensus_calibration_pairs.json", consensus_pairs)
    (bundle_dir / "consensus_calibration_report.md").write_text(
        consensus_report_markdown(run_id=run_id, pairs=consensus_pairs)
    )
    write_json(bundle_dir / "evidence_manifest.json", manifest)
    write_json(bundle_dir / "reviewer_reliability.json", reviewer_reliability)
    (bundle_dir / "reviewer_reliability.md").write_text(
        reliability_report_markdown(reviewer_reliability)
    )

    summary = summarize(bundle_dir / "evidence_manifest.json")
    write_json(bundle_dir / "stratified_summary.json", summary)
    (bundle_dir / "stratified_summary.md").write_text(stratified_report_markdown(summary))
    burden = burden_summary(bundle_dir / "evidence_manifest.json")
    write_json(bundle_dir / "adjudication_burden.json", burden)
    (bundle_dir / "adjudication_burden.md").write_text(burden_report_markdown(burden))
    claim_readiness = assess_claim_readiness(
        evidence_manifest_path=bundle_dir / "evidence_manifest.json",
        protocol_path=protocol,
    )
    write_json(bundle_dir / "validation_claim_readiness.json", claim_readiness)
    (bundle_dir / "validation_claim_readiness.md").write_text(
        claim_report_markdown(claim_readiness)
    )
    return bundle_dir


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a validation evidence bundle from completed clinician review inputs."
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--worksheet", required=True, type=Path)
    parser.add_argument("--reviewer-registry", required=True, type=Path)
    parser.add_argument("--judge-scores", required=True, type=Path)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "validation_pack" / "evidence_runs",
        help="Parent directory for the run bundle.",
    )
    parser.add_argument("--corpus-manifest", type=Path, default=DEFAULT_CORPUS_MANIFEST)
    parser.add_argument("--protocol", type=Path, default=DEFAULT_PROTOCOL)
    parser.add_argument(
        "--independent-review-runbook",
        type=Path,
        default=DEFAULT_INDEPENDENT_REVIEW_RUNBOOK,
    )
    parser.add_argument(
        "--reviewer-attestation-template",
        type=Path,
        default=DEFAULT_REVIEWER_ATTESTATION_TEMPLATE,
    )
    parser.add_argument("--reviewer-packets-dir", type=Path, default=DEFAULT_REVIEWER_PACKETS)
    parser.add_argument(
        "--reviewer-intake-checklist",
        type=Path,
        default=DEFAULT_REVIEWER_INTAKE_CHECKLIST,
    )
    parser.add_argument(
        "--reviewer-recruitment-plan",
        type=Path,
        default=DEFAULT_REVIEWER_RECRUITMENT_PLAN,
    )
    parser.add_argument(
        "--reviewer-scoring-guide",
        type=Path,
        default=DEFAULT_REVIEWER_SCORING_GUIDE,
    )
    parser.add_argument(
        "--reviewer-training-guide",
        type=Path,
        default=DEFAULT_REVIEWER_TRAINING_GUIDE,
    )
    parser.add_argument(
        "--statistical-analysis-plan",
        type=Path,
        default=DEFAULT_STATISTICAL_ANALYSIS_PLAN,
    )
    parser.add_argument(
        "--status",
        default="independent_clinician_review",
        help="Evidence status to write into evidence_manifest.json.",
    )
    parser.add_argument(
        "--adjudicated-consensus-pairs",
        type=Path,
        help=(
            "Optional full consensus_calibration_pairs JSON after qualified "
            "adjudication decisions have been imported. The pair keyset must match "
            "the computed consensus pairs from the worksheet."
        ),
    )
    parser.add_argument(
        "--reviewer-assignments-dir",
        type=Path,
        help=(
            "Optional directory generated by build_reviewer_assignments.py. "
            "The evidence bundle records only assignment aggregate status and "
            "the assignment_manifest.json hash."
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        bundle_dir = build_bundle(
            run_id=args.run_id,
            worksheet=args.worksheet,
            reviewer_registry=args.reviewer_registry,
            judge_scores=args.judge_scores,
            output_dir=args.output_dir,
            corpus_manifest=args.corpus_manifest,
            protocol=args.protocol,
            evidence_status=args.status,
            adjudicated_consensus_pairs=args.adjudicated_consensus_pairs,
            reviewer_assignments_dir=args.reviewer_assignments_dir,
            reviewer_packets_dir=args.reviewer_packets_dir,
            independent_review_runbook=args.independent_review_runbook,
            reviewer_attestation_template=args.reviewer_attestation_template,
            reviewer_intake_checklist=args.reviewer_intake_checklist,
            reviewer_recruitment_plan=args.reviewer_recruitment_plan,
            reviewer_scoring_guide=args.reviewer_scoring_guide,
            reviewer_training_guide=args.reviewer_training_guide,
            statistical_analysis_plan=args.statistical_analysis_plan,
        )
    except ValueError as exc:
        print(f"Bundle build failed: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote validation evidence bundle to {bundle_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
