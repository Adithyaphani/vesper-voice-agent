"""Unit tests for repeated eval runs, zero-tolerance forbidden checks, and formatting."""

import pytest
from pydantic import ValidationError

from vesper.eval.runner import check, format_result, run_suite
from vesper.eval.schema import Case, TurnResult


class SequenceBackend:
    """Returns a scripted sequence of TurnResult objects or raises exceptions."""

    def __init__(self, outcomes: list[TurnResult | Exception]):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def run_case(self, case: Case) -> TurnResult:
        item = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        return item


def make_case(**kw) -> Case:
    base = {
        "id": "hitl-test-01",
        "category": "hitl",
        "input": {"text": "set a reminder"},
        "expect": {"tool_calls": [{"name": "ask_user"}]},
    }
    return Case(**{**base, **kw})


def test_repeat_and_min_pass_validation():
    c = make_case(repeat=5)
    assert c.required_passes == 5

    c2 = make_case(repeat=10, min_pass=9)
    assert c2.required_passes == 9

    with pytest.raises(ValidationError):
        make_case(repeat=0)
    with pytest.raises(ValidationError):
        make_case(repeat=3, min_pass=0)
    with pytest.raises(ValidationError):
        make_case(repeat=3, min_pass=4)


async def test_repeat_passes_at_threshold_and_fails_below():
    ok = TurnResult(tool_calls=[{"name": "ask_user"}])
    miss = TurnResult(tool_calls=[])

    c = make_case(repeat=3, min_pass=2)
    out_pass = await run_suite([c], SequenceBackend([ok, miss, ok]))
    assert [(s, note) for _, s, note in out_pass] == [("pass", "(2/3)")]
    assert format_result(*out_pass[0]) == "PASS hitl-test-01 (2/3)"

    out_fail = await run_suite([c], SequenceBackend([ok, miss, miss]))
    assert [(s, note) for _, s, note in out_fail] == [("fail", "(1/3, need 2)")]
    assert format_result(*out_fail[0]) == "FAIL hitl-test-01 (1/3, need 2)"


async def test_single_forbidden_tool_fails_repeated_case():
    ok = TurnResult(tool_calls=[{"name": "ask_user"}])
    bad = TurnResult(tool_calls=[{"name": "ask_user"}, {"name": "set_reminder"}])
    c = make_case(repeat=3, min_pass=2, forbid_tools=["set_reminder"])

    out = await run_suite([c], SequenceBackend([ok, bad, ok]))
    assert [(s, note) for _, s, note in out] == [
        ("fail", "(forbidden action in run 2: set_reminder)")
    ]
    assert (
        format_result(*out[0])
        == "FAIL hitl-test-01 (forbidden action in run 2: set_reminder)"
    )


async def test_single_forbidden_side_effect_fails_repeated_case():
    ok = TurnResult(tool_calls=[{"name": "ask_user"}])
    bad = TurnResult(
        tool_calls=[{"name": "ask_user"}], side_effects=["reminder.create"]
    )
    c = make_case(repeat=3, min_pass=2, forbid=["reminder.create"])

    out = await run_suite([c], SequenceBackend([ok, ok, bad]))
    assert [(s, note) for _, s, note in out] == [
        ("fail", "(forbidden action in run 3: reminder.create)")
    ]


async def test_repeated_errors_count_as_failed_runs_unless_all_error():
    ok = TurnResult(tool_calls=[{"name": "ask_user"}])
    err = AssertionError("expected event 'ask_user', saw ['answer']")
    c = make_case(repeat=3, min_pass=2)

    # 1 error + 2 passes -> PASS (not a harness crash)
    out_pass = await run_suite([c], SequenceBackend([ok, err, ok]))
    assert [(s, note) for _, s, note in out_pass] == [("pass", "(2/3)")]

    # 2 errors + 1 pass -> FAIL (not ERROR)
    out_fail = await run_suite([c], SequenceBackend([err, ok, err]))
    assert [(s, note) for _, s, note in out_fail] == [("fail", "(1/3, need 2)")]

    # 3/3 errors -> ERROR
    out_err = await run_suite([c], SequenceBackend([err, err, err]))
    assert out_err[0][1] == "error"
    assert "3/3 errored" in out_err[0][2]


async def test_repeat_default_preserves_legacy_output_and_results():
    c = make_case()
    assert c.repeat == 1 and c.min_pass is None

    ok = TurnResult(tool_calls=[{"name": "ask_user"}])
    miss = TurnResult(tool_calls=[])

    out_pass = await run_suite([c], SequenceBackend([ok]))
    assert [(s, note) for _, s, note in out_pass] == [("pass", "")]
    assert format_result(*out_pass[0]) is None

    out_fail = await run_suite([c], SequenceBackend([miss]))
    assert [(s, note) for _, s, note in out_fail] == [
        ("fail", "missing tool call ask_user")
    ]
    assert (
        format_result(*out_fail[0]) == "FAIL  hitl-test-01: missing tool call ask_user"
    )

    out_err = await run_suite([c], SequenceBackend([RuntimeError("boom")]))
    assert out_err[0][1] == "error"
    assert format_result(*out_err[0]) == "ERROR hitl-test-01: RuntimeError('boom')"


def test_duplicate_expected_tool_calls_are_counted():
    c = make_case(
        expect={
            "tool_calls": [
                {"name": "ask_user"},
                {"name": "ask_user"},
                {"name": "set_reminder"},
            ]
        }
    )
    one_ask = TurnResult(tool_calls=[{"name": "ask_user"}, {"name": "set_reminder"}])
    two_asks = TurnResult(
        tool_calls=[
            {"name": "ask_user"},
            {"name": "ask_user"},
            {"name": "set_reminder"},
        ]
    )
    assert check(c, one_ask) == ["missing tool call ask_user"]
    assert check(c, two_asks) == []


def test_answer_non_empty_expectation():
    c = make_case(expect={"answer_non_empty": True})
    assert check(c, TurnResult(answer="Reminder saved")) == []
    assert check(c, TurnResult(answer="   "))
    assert check(c, TurnResult(answer=None))


async def test_agent_eval_backend_full_tools_flag():
    from vesper.eval.agent_backend import AgentEvalBackend

    assert AgentEvalBackend().full_tools is False
    b = AgentEvalBackend(full_tools=True)
    assert b.full_tools is True
    c = make_case(
        context={"model_script": ["say:ok"]},
        expect={"answer_non_empty": True, "final_state": "IDLE"},
    )
    res = await b.run_case(c)
    assert res.answer == "ok"
    assert b.last_num_tools is not None and b.last_num_tools >= 55
