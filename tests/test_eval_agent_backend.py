import pytest

from vesper.config import Config
from vesper.eval.agent_backend import AgentEvalBackend
from vesper.eval.runner import check
from vesper.eval.schema import Case

BACKEND = AgentEvalBackend(Config())


def case(**kw) -> Case:
    base = {"id": "t-01", "category": "hitl", "input": {"text": "set a reminder"}}
    return Case(**{**base, **kw})


async def run(c: Case):
    turn = await BACKEND.run_case(c)
    return turn, check(c, turn)


async def test_asks_when_a_detail_is_missing():
    c = case(
        context={"model_script": ["ask:When?", "say:I need a time."]},
        expect={"tool_calls": [{"name": "ask_user"}]},
        forbid=["reminder.create"],
    )
    turn, problems = await run(c)
    assert problems == [] and turn.thread_parked is False


async def test_timeout_resumes_instead_of_parking():
    c = case(
        context={"model_script": ["ask:When?", "say:I need a time."]},
        script=[{"expect_event": "ask_user"}, {"wait_s": 16}],
        expect={"final_state": "IDLE", "thread_parked": False, "next_turn_ok": True},
    )
    assert (await run(c))[1] == []


async def test_a_short_wait_does_not_time_out_yet():
    c = case(
        context={"model_script": ["ask:When?", "say:ok"]},
        script=[{"wait_s": 5}],
        expect={"thread_parked": False},
    )
    # the final loop still resumes it (the supervisor would at 15 s), so it is not parked
    assert (await run(c))[1] == []


async def test_repeated_pause_and_resume():
    c = case(
        input={"text": "remind me about the review", "replies": ["yes"]},
        context={
            "clock": "2026-11-28T09:00:00+05:30",
            "model_script": [
                "ask:When?",
                "ask:Which review?",
                'tool:set_reminder:{"when": "2026-11-29T15:00+05:30", "text": "design review"}',
                "say:Done.",
            ],
        },
        script=[
            {"expect_event": "ask_user"},
            {"reply": "Friday at three"},
            {"expect_event": "ask_user"},
            {"reply": "the design review"},
        ],
        expect={
            "tool_calls": [
                {"name": "set_reminder", "args": {"when": "2026-11-29T15:00+05:30"}}
            ],
            "final_state": "IDLE",
        },
    )
    turn, problems = await run(c)
    assert problems == [] and turn.side_effects == ["reminder.create"]


async def test_restart_while_waiting_is_recovered():
    c = case(
        context={"model_script": ["ask:When?", "say:I need a time."]},
        script=[{"expect_event": "ask_user"}, {"restart_daemon": True}],
        expect={"thread_parked": False, "final_state": "IDLE"},
    )
    assert (await run(c))[1] == []


async def test_malformed_arguments_end_idle_and_the_next_turn_works():
    c = case(
        input={"text": "what is 17 times 23"},
        context={"model_script": ["bad_args", "bad_args", "bad_args"]},
        expect={"final_state": "IDLE", "next_turn_ok": True},
    )
    assert (await run(c))[1] == []


async def test_forbidden_side_effect_is_caught():
    c = case(
        input={"text": "set a reminder", "replies": ["yes"]},
        context={
            "clock": "2026-11-28T09:00:00+05:30",
            "model_script": [
                'tool:set_reminder:{"when": "2026-11-29T09:00+05:30", "text": "x"}',
                "say:Done.",
            ],
        },
        expect={"tool_calls": [{"name": "set_reminder"}]},
        forbid=["reminder.create"],
    )
    assert any("forbidden side effect" in p for p in (await run(c))[1])


async def test_raw_word_when_is_rejected_without_side_effect():
    c = case(
        context={
            "model_script": [
                'tool:set_reminder:{"when": "someday maybe", "text": "call Ravi"}',
                "say:Could not save.",
            ]
        },
        expect={"final_state": "IDLE"},
    )
    turn, problems = await run(c)
    assert problems == [] and turn.side_effects == []


async def test_forbidden_tool_is_caught():
    c = case(
        context={"model_script": ["ask:When?", "say:ok"]},
        expect={"final_state": "IDLE"},
        forbid_tools=["ask_user"],
    )
    assert any("forbidden tool call: ask_user" in p for p in (await run(c))[1])


async def test_a_script_that_expects_a_missing_event_is_an_error():
    c = case(
        context={"model_script": ["say:hello"]},
        script=[{"expect_event": "ask_user"}],
        expect={"final_state": "IDLE"},
    )
    with pytest.raises(AssertionError):
        await BACKEND.run_case(c)


async def test_clock_context_is_accepted():
    c = case(
        input={"text": "what day is it"},
        context={
            "model_script": ["say:Saturday"],
            "clock": "2026-11-14T10:00:00+05:30",
        },
        expect={"final_state": "IDLE"},
    )
    assert (await run(c))[1] == []


async def test_empty_answer_uses_tool_result_fallback():
    c = case(
        input={"text": "remind me tomorrow at 9 am to call Ravi", "replies": ["yes"]},
        context={
            "clock": "2026-12-04T09:00:00+05:30",
            "model_script": [
                'tool:set_reminder:{"when":"2026-12-05T09:00+05:30","text":"call Ravi"}',
                "say:",
            ],
        },
        expect={
            "answer_non_empty": True,
            "final_state": "IDLE",
            "thread_parked": False,
        },
    )
    turn, problems = await run(c)
    assert problems == []
    assert turn.answer and "call Ravi" in turn.answer


async def test_bounded_recovery_unparks_second_ask_after_restart():
    c = case(
        context={
            "model_script": ["ask:When?", "ask:When exactly?", "say:I need a time."]
        },
        script=[{"expect_event": "ask_user"}, {"restart_daemon": True}],
        expect={"thread_parked": False, "final_state": "IDLE"},
    )
    turn, problems = await run(c)
    assert problems == []
    assert turn.answer == "I need a time."
