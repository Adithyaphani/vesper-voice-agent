from datetime import datetime, timedelta, timezone

import pytest

from vesper.bus import EventBus
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Registry
from vesper.handlers.system.calc import calc, register_calc_handlers, spoken_to_expr
from vesper.handlers.system.time import register_time_handlers
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.state import StateMachine


def test_calc_safe_expressions():
    assert calc("17*23") == 391
    assert calc("sqrt(16)+2**3") == 12
    assert calc("abs(-5) + round(2.6)") == 8
    assert calc("-3 + 10 / 2") == 2.0


@pytest.mark.parametrize(
    "bad",
    [
        "__import__('os')",
        "9**9**9",
        "1;2",
        "a+1",
        "open('/etc/passwd')",
        "1" + "+1" * 120,
    ],
)
def test_calc_rejects_unsafe_or_huge_expressions(bad: str):
    with pytest.raises((SyntaxError, ValueError)):
        calc(bad)


def test_spoken_to_expr():
    assert spoken_to_expr("17 times 23") == "17*23"
    assert spoken_to_expr("5 squared plus 10 divided by 2") == "5**2+10/2"
    assert spoken_to_expr("2 to the power of 8") == "2**8"
    assert spoken_to_expr("square root of 16 plus 1") == "sqrt(16)+1"
    with pytest.raises(ValueError, match="percent of"):
        spoken_to_expr("20 percent of 50")


async def test_time_date_and_calc_handlers(tmp_path):
    ist = timezone(timedelta(hours=5, minutes=30))
    fixed = datetime(2026, 12, 5, 19, 5, tzinfo=ist)

    db = Db(tmp_path / "vesper.db")
    try:
        await db.open()
        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        reg = Registry()
        register_time_handlers(reg)
        register_calc_handlers(reg)
        disp = Dispatcher(
            reg, prompts, bus, AuditLog(db), UndoLog(db), clock=lambda: fixed
        )

        t_res = await disp.call("time.now", {}, Turn(id="t-1"))
        assert t_res.ok is True
        assert t_res.summary == "It's 7:05 PM."
        assert t_res.data["time"] == "19:05"

        d_res = await disp.call("date.today", {}, Turn(id="t-2"))
        assert d_res.ok is True
        assert d_res.summary == "Today is Saturday, 5 December 2026."
        assert d_res.data["date"] == "2026-12-05"

        c_res = await disp.call(
            "calc.eval", {"expression": "17 times 23"}, Turn(id="t-3")
        )
        assert c_res.ok is True
        assert c_res.summary == "391"
        assert c_res.data == 391
    finally:
        await db.close()
