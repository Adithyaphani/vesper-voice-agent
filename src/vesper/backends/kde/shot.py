"""KDE Spectacle screenshot adapter."""

from pathlib import Path

from ...handlers.proc import Runner, run_cmd


class SpectacleScreenshot:
    def __init__(self, runner: Runner = run_cmd):
        self.runner = runner

    async def take(self, mode: str, dest: Path) -> Path:
        flag = "-a" if mode == "active" else "-f"
        dest.parent.mkdir(parents=True, exist_ok=True)
        rc, _out, err = await self.runner(
            "spectacle", "-b", "-n", flag, "-o", str(dest)
        )
        if rc != 0:
            raise RuntimeError(err.strip() or f"spectacle failed (rc={rc})")
        return dest
