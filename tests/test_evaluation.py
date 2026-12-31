import json
from collections import Counter
from dataclasses import replace

import pytest

from cache_lab import policy
from cache_lab.dataset import BENCH, Case, Trial, corpus, replay, space_for
from cache_lab.evaluate import Counts, grade, learner, reference, report, select_threshold, sweep
from cache_lab.review import CHECKS, check
from cache_lab.store import Candidate


def example(expected="right", score=0.92):
    return Trial(
        Case("test.1", "dev", "paraphrase", "incoming", expected),
        (Candidate("right", "source question", score), Candidate("second", "distractor", 0.4)),
    )


def test_independent_families_and_labels():
    families, cases, _ = corpus()
    assert len(families) == 24
    assert Counter(t["split"] for t in families.values()) == {"dev": 12, "holdout": 12}
    for split in ("dev", "holdout"):
        group = [q for q in cases if q.split == split]
        assert len(group) == 96
        assert len([q for q in group if q.kind == "exact"]) == 12
        assert sum(q.kind == "paraphrase" for q in group) == 36
        assert sum(q.expected is None for q in group) == 48


def test_ranking_snapshot_has_expected_repeats():
    for model in ("l6", "l3"):
        rows = replay(model)
        assert len(rows) == 192
        for row in rows:
            if row.case.kind == "exact":
                assert row.candidates[0].entry_id == row.case.expected
                assert row.candidates[0].similarity == pytest.approx(1.0, abs=1e-5)


def test_equal_dimensions_distinct_vectors():
    assert space_for("l6").tag != space_for("l3").tag
    assert space_for("l6").dim == space_for("l3").dim == 384


@pytest.mark.parametrize(
    "error", ["corpus", "space", "cross_split", "nonfinite", "duplicate", "unsorted", "missing"]
)
def test_replay_rejects_corrupt_or_mixed_snapshots(tmp_path, error):
    payload = json.loads((BENCH / "rankings-l6.json").read_text())
    hits = payload["ranking"]["audit-days.0"]
    if error in ("corpus", "space"):
        payload[error] = "incorrect"
    elif error == "cross_split":
        hits[0][0] = "delivery"
    elif error == "nonfinite":
        hits[0][1] = float("nan")
    elif error == "duplicate":
        hits[1] = hits[0]
    elif error == "unsorted":
        hits[0][1] = -1
    else:
        del payload["ranking"]["audit-days.1"]
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        replay("l6", path)


def test_accuracy_is_by_answer_id_not_question_label():
    trials = [example(), example(), example(None), example()]
    m = grade(trials, ["right", "second", "right", None])
    assert m == Counts(4, 3, 1, 2)
    assert m.precision == pytest.approx(1 / 3)
    assert m.recall == pytest.approx(1 / 3)
    assert m.hit_fraction == 0.75


def test_abstention_has_undefined_precision():
    assert grade([example()], [None]).precision is None
    assert grade([example(None)], ["right"]).recall is None


def test_invalid_candidate_is_never_counted():
    with pytest.raises(ValueError):
        grade([example()], ["unknown"])


def test_threshold_equality_included_and_wrong_nearest_is_error():
    t = [example(), example(None)]
    assert reference(t, 0.92) == ["right", "right"]
    assert grade(t, reference(t, 0.92)).wrong == 1
    assert reference(t, 0.921) == [None, None]


def test_accepts_at_a_boundary_between_grid_steps():
    good = example(score=0.9322)
    wrong = example(None, 0.9321)
    assert select_threshold(sweep([good, wrong])) == 0.9322


def test_requires_positive_correct_coverage():
    assert select_threshold(sweep([example(score=0.8), example(None, 0.99)])) is None


@pytest.mark.parametrize("patch", [{"split": "holdout"}, {"kind": "exact"}])
def test_calibration_rejects_wrong_split_and_exact(patch):
    t = example()
    with pytest.raises(ValueError):
        sweep([replace(t, case=replace(t.case, **patch))])


@pytest.mark.parametrize("encoder", ["l6", "l3"])
def test_held_out_outcomes_never_change_dev_selection(encoder):
    a = report(encoder)
    b = report(encoder, True)
    assert "holdout" not in a
    assert a["threshold"] == b["threshold"]
    assert a["sweep"] == b["sweep"]
    assert b["holdout"]["cosine_0.92"]["total"] == 84


def test_student_sees_no_family_labels(monkeypatch):
    def decide(question, candidates):
        assert question == "incoming"
        assert all(len(c.entry_id) == 32 for c in candidates)
        return candidates[1].entry_id

    monkeypatch.setattr(policy, "choose", decide)
    assert learner(example()) == "second"


def test_rejects_unrelated_learner_choice(monkeypatch):
    monkeypatch.setattr(policy, "choose", lambda question, candidates: "right")
    with pytest.raises(ValueError):
        learner(example())


def test_review_runner_checks_actual_outcome(monkeypatch):
    monkeypatch.setattr(policy, "admit", lambda **kwargs: True)
    assert all(check(c) is True for c in CHECKS)
    monkeypatch.setattr(policy, "admit", lambda **kwargs: "yes")
    with pytest.raises(TypeError):
        check(CHECKS[0])


def test_record_creates_output_directory_and_preserves_prior_runs(tmp_path):
    from cache_lab.record import write_snapshot

    output = tmp_path / "runs" / "trial-1" / "rankings-l6.json"
    write_snapshot(output, {"trial": 1})
    with pytest.raises(FileExistsError):
        write_snapshot(output, {"trial": 2})
    assert json.loads(output.read_text(encoding="utf-8")) == {"trial": 1}
