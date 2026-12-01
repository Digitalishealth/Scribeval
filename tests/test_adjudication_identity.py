import csv
import json
from pathlib import Path

import pytest

from scripts.build_adjudication_packets import build_adjudication_packets
from scripts.import_adjudication_decisions import apply_adjudication_decisions

CORPUS = Path(__file__).resolve().parents[1] / "validation_pack/corpus/corpus_manifest.json"
PAIR = {
    "case_id": "val_gp_respiratory_001",
    "submission_id": "submission_b",
    "blind_label": "Submission B",
    "dimension": "omission",
    "reviewer_count": 2,
    "reviewer_score_min": 0.35,
    "reviewer_score_max": 0.75,
    "reviewer_score_range": 0.4,
    "reviewer_severity_values": ["low", "moderate"],
    "reviewer_severity_gap": 1,
    "human_score": 0.55,
    "human_severity": "moderate",
    "adjudication_required": True,
}


def build(tmp_path, rows, corpus=CORPUS):
    consensus = tmp_path / "consensus.json"
    consensus.write_text(json.dumps(rows))
    out = tmp_path / "packets"
    build_adjudication_packets(consensus_pairs_path=consensus, corpus_manifest=corpus,
                               output_dir=out)
    return consensus, out / "adjudication_worksheet.csv"


@pytest.mark.parametrize("changes", [
    {"blind_label": "Submission A"}, {"blind_label": "Absent"}, {"submission_id": "absent"}
])
def test_conflicting_or_unknown_identity_writes_no_packet(tmp_path, changes):
    with pytest.raises(ValueError, match="submission"):
        build(tmp_path, [PAIR | changes])
    assert not (tmp_path / "packets").exists()


@pytest.mark.parametrize("field", ["blind_label", "submission_id"])
def test_single_identifier_round_trips_to_the_same_blinded_note(tmp_path, field):
    row = dict(PAIR)
    del row[field]
    consensus, worksheet = build(tmp_path, [row])
    with worksheet.open(newline="") as stream:
        decision, = csv.DictReader(stream)
    assert decision["blinded_submission"] == PAIR["blind_label"]
    assert "submission_id" not in decision
    decision.update(adjudicator_score="0.65", adjudicator_severity="low")
    with worksheet.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=decision)
        writer.writeheader()
        writer.writerow(decision)
    result, count = apply_adjudication_decisions(consensus_pairs_path=consensus,
                                                 adjudication_worksheet=worksheet,
                                                 corpus_manifest=CORPUS)
    assert count == 1
    assert result[0]["submission_id"] == PAIR["submission_id"]
    assert result[0]["blind_label"] == PAIR["blind_label"]

    consensus.write_text(json.dumps([row | {"human_score": 0.6}]))
    with pytest.raises(ValueError, match="different consensus input"):
        apply_adjudication_decisions(consensus_pairs_path=consensus,
                                     adjudication_worksheet=worksheet, corpus_manifest=CORPUS)

    # A duplicated row must never be cleared by a single completed decision.
    for disputed in (True, False):
        consensus.write_text(json.dumps([PAIR, PAIR | {"adjudication_required": disputed}]))
        with pytest.raises(ValueError, match="Duplicate consensus"):
            apply_adjudication_decisions(consensus_pairs_path=consensus,
                                         adjudication_worksheet=worksheet)


@pytest.mark.parametrize("field", ["submission_id", "blind_label", "case_id"])
def test_ambiguous_corpus_is_rejected_before_creating_output(tmp_path, field):
    case = {"case_id": PAIR["case_id"], "candidate_notes": [
        {"submission_id": "submission_a", "blind_label": "Submission A"},
        {"submission_id": "submission_b", "blind_label": "Submission B"}
    ]}
    paths = ["case.json"]
    if field == "case_id":
        paths *= 2
    else:
        case["candidate_notes"][1][field] = case["candidate_notes"][0][field]
    (tmp_path / paths[0]).write_text(json.dumps(case))
    manifest = tmp_path / "corpus.json"
    manifest.write_text(json.dumps({"case_files": paths}))
    with pytest.raises(ValueError, match="Duplicate corpus"):
        build(tmp_path, [PAIR], manifest)
    assert not (tmp_path / "packets").exists()


def test_import_cross_checks_corpus_even_if_worksheet_key_still_matches(tmp_path):
    consensus, worksheet = build(tmp_path, [PAIR])
    consensus.write_text(json.dumps([PAIR | {"submission_id": "submission_a"}]))
    with pytest.raises(ValueError, match="Conflicting submission identity"):
        apply_adjudication_decisions(consensus_pairs_path=consensus,
                                     adjudication_worksheet=worksheet, corpus_manifest=CORPUS)


@pytest.mark.parametrize("hold", [None, "false", 1])
def test_malformed_hold_cannot_disappear_from_review(tmp_path, hold):
    with pytest.raises(ValueError, match="boolean"):
        build(tmp_path, [PAIR | {"adjudication_required": hold}])
    assert not (tmp_path / "packets").exists()
