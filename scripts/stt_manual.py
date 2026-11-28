"""Manual check: mic -> SarvamStt -> printed result. No daemon, no wake word.

    uv run python scripts/stt_manual.py            # three tries
    uv run python scripts/stt_manual.py -n 5
Press Enter, then speak. Try an English command and a Telugu-English one
("ee file ni Documents loki copy cheyyi"), and also stay silent once to see the 8 s timeout.
"""

import argparse
import asyncio
import time

from vesper.audio.mic import MicThread
from vesper.config import load_config
from vesper.stt.sarvam import SarvamStt


async def main(tries: int) -> None:
    cfg = load_config()
    loop = asyncio.get_running_loop()
    frames: asyncio.Queue = asyncio.Queue(maxsize=50)
    mic = MicThread(
        loop,
        frames,
        on_failure=lambda e: print(f"MIC FAILED: {e!r}"),
        device_index=cfg.device_index,
    )
    mic.start()
    stt = SarvamStt(cfg)
    try:
        for i in range(1, tries + 1):
            # input() would block the event loop and starve the mic callbacks, so run it in a thread.
            await loop.run_in_executor(
                None, input, f"\n[{i}/{tries}] Press Enter, then speak... "
            )
            while not frames.empty():  # drop audio captured before the key press
                frames.get_nowait()
            t0 = time.monotonic()
            result = await stt.transcribe(
                frames,
                lambda text, t0=t0: print(
                    f"   partial ({time.monotonic() - t0:4.1f}s): {text}"
                ),
            )
            print(
                f"   -> text={result.text!r}  reason={result.reason}  ({time.monotonic() - t0:.1f}s total)"
            )
    finally:
        mic.stop_event.set()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=3)
    asyncio.run(main(ap.parse_args().n))
