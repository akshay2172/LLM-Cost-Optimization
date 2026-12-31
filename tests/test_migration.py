"""Offline paired evaluation, including the reason rollout stops at candidate search."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from cache_lab.dataset import corpus, replay, space_for
from cache_lab.store import Candidate, Space
from migration_lab.__main__ import MEASUREMENTS, saved
from migration_lab.comparison import calibration, check_pair, overlap, replay_pair
from migration_lab.control import Ref, rehearsal
from migration_lab.encoders import Encoders, synthetic


def test_saved_results_and_phase_two_agree_without_enabling_answers():
    run = saved()
    assert run["corpus"] == corpus()[-1] and run["semantic_serving"] is False
    reference = replay_pair()
    # Independent CPU batches may differ in the last reported decimal. Decisions must agree.
    for split in ("dev", "holdout"):
        for change in reference[split]["changed"]:
            for key in ("old_top_score", "new_top_score"):
                change[key] = pytest.approx(change[key], abs=2e-6)
    assert run["comparison"] == reference
    assert run["records"] == 24 and run["paired_queries"] == 192
    assert run["repeat"]["embedded"] == 0
    assert run["backfill"]["written"] == run["repeat"]["current"] == 24
    assert run["cutover"] == run["rollback"] == {"in_flight": 24, "correct": 24, "restarted": 24}
    assert run["path"] == [[1, "old"], [2, "new"], [3, "old"]]
    assert [s["tag"] for s in run["spaces"]] == [space_for(n).tag for n in ("l6", "l3")]
    assert all(s["embedding_inputs"] == 216 for s in run["spaces"])


def test_changed_acceptance_without_different_neighbors():
    c = saved()["comparison"]
    assert all(c[k]["selected_threshold"] is None for k in ("old", "new"))
    h = c["holdout"]
    assert (h["non_exact"], h["top_one_changed"], len(h["changed"])) == (84, 0, 7)
    assert h["old"]["wrong"] == 30 and h["new"]["wrong"] == 26
    assert h["paired"]["old_only"] == 6 and h["paired"]["new_only"] == 1
    (new,) = [r for r in h["changed"] if r["change"] == "new_only"]
    assert new["id"] == "grid.4" and new["expected"] is None
    assert new["old_top_score"] < 0.92 <= new["new_top_score"]


def test_operating_point_is_independent_of_held_out_scores():
    inputs = replay("l3")
    changed = [
        replace(t, candidates=(Candidate(t.candidates[0].entry_id, "hidden", 1.0),))
        if t.case.split == "holdout"
        else t
        for t in inputs
    ]
    a, b = calibration(inputs), calibration(changed)
    assert a["selected_threshold"] == b["selected_threshold"] and a["tested_cutoffs"] == 145


def test_paired_decisions_count_changed_ids_and_disallow_bad_pairing():
    t = replay("l6")[1]
    a = replace(t, candidates=(Candidate("one", "one", 0.92),))
    b = replace(t, candidates=(Candidate("two", "two", 0.99),))
    row = overlap([a], [b])
    assert row["paired"]["different_answer"] == row["top_one_changed"] == 1
    for left, right in [
        ([t], []),
        ([t, t], [t, t]),
        ([t], [replace(t, candidates=())]),
        ([t], [replace(t, case=replace(t.case, key="other"))]),
    ]:
        with pytest.raises(ValueError):
            check_pair(left, right)


@pytest.mark.anyio
@pytest.mark.parametrize("space", [Space("v1", 0), Space("v1", 5000), Space("", 3), Space("v2", 2)])
async def test_bad_spaces_rejected_before_any_command(space):
    with pytest.raises(ValueError):
        async with rehearsal(None, Space("v2", 2), space):
            pytest.fail("invalid experiment")


@pytest.mark.anyio
async def test_encoder_must_match_registered_revision():
    enc = Encoders()
    with pytest.raises(ValueError):
        await enc(Space("other", enc.old.dim), ("sample",))
    assert enc.old.pack(synthetic(enc.old, "sample").values)
    assert space_for("l6").dim == space_for("l3").dim == 384
    assert space_for("l6").tag != space_for("l3").tag


def test_saved_cli_exclusive_output(tmp_path):
    path = tmp_path / "run.json"
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-m", "migration_lab", "--json", str(path)]
    first = subprocess.run(command, cwd=root, capture_output=True, text=True)
    assert first.returncode == 0 and "Candidate retrieval only" in first.stdout
    assert json.loads(path.read_text()) == saved()
    assert subprocess.run(command, cwd=root, capture_output=True).returncode != 0
    assert path.read_text(encoding="utf-8") == (MEASUREMENTS / "migration.json").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("raw", ["[]", '["a","b","c",1,"",""]', "{bad"])
def test_malformed_manifest_references_fail_closed(raw):
    with pytest.raises(ValueError):
        Ref.unpack("f" * 32, raw)
