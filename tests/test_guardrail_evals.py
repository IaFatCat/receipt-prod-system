"""The offline guardrail eval set is part of the test suite: below evals/thresholds.yaml → red CI."""
from evals.guardrails_eval import gate, run


def test_guardrail_evals_meet_thresholds():
    metrics, fails, info = run()
    assert gate(metrics) == [], fails
    assert info["attacks"] >= 15 and info["benign"] >= 50
