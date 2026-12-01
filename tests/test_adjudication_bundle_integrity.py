"""Reconcile independently supplied adjudication with source reviewer and judge evidence."""

import csv
import json
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (
    ROOT
    / "validation_pack/evidence_runs/synthetic_bootstrap_v1"
    / "consensus_calibration_pairs.json"
)


@pytest.fixture
def adjudication(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from build_validation_evidence_bundle import load_adjudicated_consensus_pairs
    from import_adjudication_decisions import DECISION_FIELDS, apply_adjudication_decisions

    archived = json.loads(FIXTURE.read_text())
    disputed = next(row for row in archived if row["adjudication_required"])
    uncontested = next(row for row in archived if not row["adjudication_required"])
    original = [disputed, uncontested]
    source = tmp_path / "consensus.json"
    source.write_text(json.dumps(original))
    worksheet = tmp_path / "decisions.csv"
    with worksheet.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=DECISION_FIELDS)
        writer.writeheader()
        writer.writerow(
            dict(
                case_id=disputed["case_id"],
                blinded_submission=disputed["blind_label"],
                dimension=disputed["dimension"],
                adjudicator_score=0.73,
                adjudicator_severity="moderate",
            )
        )
    resolved, count = apply_adjudication_decisions(
        consensus_pairs_path=source,
        adjudication_worksheet=worksheet,
    )
    assert count == 1

    def reconcile(submitted, baseline=None):
        final = tmp_path / "submitted.json"
        final.write_text(json.dumps(submitted))
        return load_adjudicated_consensus_pairs(
            adjudicated_consensus_pairs=final,
            computed_consensus_pairs=original if baseline is None else baseline,
        )

    return original, resolved, reconcile


def test_genuine_resolution_can_be_reordered(adjudication):
    _, rows, reconcile = adjudication
    assert reconcile(rows[::-1]) == rows[::-1]


def test_duplicates_fail_on_either_side(adjudication):
    original, rows, reconcile = adjudication
    with pytest.raises(ValueError, match="Duplicate adjudicated"):
        reconcile(rows + [rows[0]])
    with pytest.raises(ValueError, match="Duplicate computed"):
        reconcile(rows, original + [original[1]])


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (0, "adjudication_required", "false"),
        (0, "adjudication_required", 0),
        (0, "adjudicated", 1),
        (0, "judge_score", 0.12345),
        (0, "reviewer_ids", ["unrelated"]),
        (0, "reviewer_score_range", 0.999),
        (0, "pre_adjudication_human_score", 0.12345),
        (0, "adjudication_decision", ""),
        (0, "adjudicator_comments_present", 0),
        (0, "human_score", True),
        (0, "human_score", 1.01),
        (0, "human_severity", "invalid"),
        (0, "blind_label", "unrecognised"),
        (1, "human_score", 0.12345),
    ],
)
def test_mutated_evidence_is_rejected(adjudication, index, field, value):
    _, rows, reconcile = adjudication
    rows[index][field] = value
    with pytest.raises(ValueError):
        reconcile(rows)


def test_dispute_cannot_be_cleared_by_toggling_markers(adjudication):
    original, _, reconcile = adjudication
    rows = deepcopy(original)
    rows[0].update(
        adjudication_required=False,
        adjudicated=True,
        consensus_method="adjudicator_resolved_consensus",
    )
    with pytest.raises(ValueError):
        reconcile(rows)
