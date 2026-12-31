import json
import shutil

import pytest

from routing_lab.corpus import MODELS, ROOT, request_for
from routing_lab.evaluate import report
from routing_lab.inspect_case import explain
from routing_lab.record import write_record
from routing_lab.replay import load_records


def abstain(request, options):
    return None


@pytest.mark.parametrize(
    "change",
    ["model", "config", "weights", "question", "missing", "library", "usage", "duplicate_arm"],
)
def test_mismatched_recordings_cannot_be_mixed(tmp_path, change):
    for model in MODELS:
        shutil.copy(ROOT / f"{model}.json", tmp_path)
    path = tmp_path / "small.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    row = data["responses"]["transit"]
    if change == "model":
        data["model"] = "reference"
    elif change == "config":
        data["config"]["temperature"] = 1
    elif change == "weights":
        data["sha256"] = "incorrect"
    elif change == "question":
        row["full"]["request"] = "changed"
    elif change == "missing":
        del data["responses"]["campus"]
    elif change == "library":
        data["llama_cpp"] = "another runtime"
    elif change == "usage":
        row["compact"]["output_tokens"] = 9999
    else:
        row["extra"] = row["full"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_records(tmp_path)


def test_new_run_does_not_overwrite_prior_run(tmp_path):
    output = tmp_path / "experiment" / "logs" / "output.json"
    write_record(output, {"run": "first"})
    with pytest.raises(FileExistsError):
        write_record(output, {"run": "second"})
    assert json.loads(output.read_text()) == {"run": "first"}


def test_dev_and_holdout_are_separate_and_have_all_controls():
    dev = report(choose=abstain)
    both = report(holdout=True, choose=abstain)
    assert set(dev) == {"dev"} and dev["dev"] == both["dev"]
    seen = set()
    for _, s in both.items():
        assert s["arms"]["reference_full"]["cases"] == 24
        assert s["arms"]["policy_full"]["abstentions"] == 24
        assert s["arms"]["policy_full"]["vs_reference_full"]["changed"] == []
        for details in s["details"]:
            assert details["id"] not in seen
            seen.add(details["id"])
        for model in MODELS:
            assert s["compression"][model]["changed_prompts"] == 16
            assert s["compression"][model]["input_tokens_removed"] > 0
    assert len(seen) == 48


def test_identical_prompts_have_identical_input_counts():
    records = load_records()
    assert len(records) == 48
    for record in records:
        for model in MODELS:
            before = record.outputs[model, "full"]
            after = record.outputs[model, "compact"]
            if request_for(record.case, model, "full") == request_for(
                record.case, model, "compact"
            ):
                assert before.input_tokens == after.input_tokens
            else:
                assert before.input_tokens > after.input_tokens


@pytest.mark.parametrize("name", ["log", "sprints"])
def test_inspect_case_exposes_actual_changes(name, capsys):
    record = next(r for r in load_records() if r.case.key == name)
    explain(record)
    out = capsys.readouterr().out
    assert "Expected answer" in out
    assert ("No changes" in out) == (name == "log")


def test_no_fallback_cost_is_hidden():
    for _, data in report(holdout=True, choose=abstain).items():
        result = data["arms"]["small_then_check"]
        assert result["small_calls"] == 24
        assert result["calls"] == result["small_calls"] + result["reference_calls"]
        assert result["input_tokens"] >= data["arms"]["small_full"]["input_tokens"]
        assert result["output_tokens"] >= data["arms"]["small_full"]["output_tokens"]
