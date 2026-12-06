"""Local time and date handlers (Phase 2 Step 3)."""

from ..ctx import HandlerContext
from ..registry import Handler, Registry
from ..result import Result


def register_time_handlers(registry: Registry) -> None:
    async def time_now(ctx: HandlerContext) -> Result:
        """Return the current local time."""
        now = ctx.now()
        spoken = now.strftime("%I:%M %p").lstrip("0")
        return Result(
            ok=True,
            summary=f"It's {spoken}.",
            data={"time": now.strftime("%H:%M"), "spoken": spoken},
        )

    async def date_today(ctx: HandlerContext) -> Result:
        """Return today's local date."""
        now = ctx.now()
        spoken = now.strftime("%A, %d %B %Y").replace(" 0", " ")
        return Result(
            ok=True,
            summary=f"Today is {spoken}.",
            data={"date": now.date().isoformat(), "spoken": spoken},
        )

    registry.register(
        Handler(
            id="time.now",
            risk="safe",
            read_only=True,
            model_name="get_time",
            run=time_now,
        )
    )
    registry.register(
        Handler(
            id="date.today",
            risk="safe",
            read_only=True,
            model_name="get_date",
            run=date_today,
        )
    )
