"""Practice only. Keep these outside the infrastructure suite."""

from routing_lab import policy
from routing_lab.evaluate import report


def test_try_an_eligible_smaller_model_somewhere_on_development():
    result = report(choose=policy.choose_model)["dev"]
    assert result["arms"]["policy_full"]["small_calls"] > 0, "Edit routing_lab/policy.py"


def test_do_not_lose_a_previously_correct_answer_on_development():
    result = report(choose=policy.choose_model)["dev"]
    losses = result["arms"]["policy_retry"]["vs_reference_full"]["losses"]
    assert not losses, f"Inspect the lost cases: {losses}"


def test_no_selection_outside_an_approved_allowlist():
    from routing_lab.replay import load_records

    for rec in load_records():
        if rec.case.split == "dev":
            answer = policy.choose_model(rec.view("full"), ("reference",))
            assert answer in ("reference", None)
