"""Session power control (`loginctl lock-session`)."""

from ...handlers.proc import Runner, run_cmd


class LoginctlPower:
    def __init__(self, runner: Runner = run_cmd):
        self.runner = runner

    async def lock_screen(self) -> None:
        rc, _out, err = await self.runner("loginctl", "lock-session")
        if rc != 0:
            raise RuntimeError(err.strip() or f"loginctl lock-session failed (rc={rc})")
