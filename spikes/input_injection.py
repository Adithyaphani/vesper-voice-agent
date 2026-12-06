"""Step 12.1 spike: measure wdotool (libei + XDG RemoteDesktop portal) on Plasma 6 Wayland.

Tests `wdotool type hello` across three real targets:
  1. Text editor (PySide6 QPlainTextEdit + Kate)
  2. Browser text field (isolated Chromium/Chrome app window on localhost)
  3. Terminal (isolated Konsole window)

Records pass/fail, latency (ms), portal cached-token reuse, and verifies no trailing Enter.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from vesper.backends.kde.windows import KWinWindowManager

WDOTOOL = str(Path("~/.local/bin/wdotool").expanduser())


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _used_cached_token(stderr: str) -> bool:
    return "used_cached_token=true" in _ANSI_RE.sub("", stderr)


def _run_wdotool(*args: str, timeout: float = 15.0) -> tuple[int, float, str, str]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [WDOTOOL, "-v", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc.returncode, elapsed_ms, proc.stdout, proc.stderr


async def _wait_for_window(
    wm: KWinWindowManager,
    *,
    title_sub: str = "",
    app_sub: str = "",
    timeout_s: float = 10.0,
):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        wins = await wm.list()
        for w in wins:
            t_ok = (not title_sub) or (title_sub.lower() in w.title.lower())
            a_ok = (not app_sub) or (app_sub.lower() in w.app.lower())
            if t_ok and a_ok:
                return w
        await asyncio.sleep(0.1)
    return None


async def test_qt_editor(wm: KWinWindowManager) -> dict:
    """Spawn an isolated PySide6 QPlainTextEdit window and type 'hello' 3 times."""
    result_file = Path(tempfile.gettempdir()) / "vesper_qt_editor_spike.json"
    result_file.unlink(missing_ok=True)
    helper = f"""
import json, sys
from pathlib import Path
from PySide6 import QtCore, QtWidgets

app = QtWidgets.QApplication(sys.argv)
w = QtWidgets.QPlainTextEdit()
w.setWindowTitle("Vesper Input Spike Editor")
w.resize(420, 140)
w.show()
w.raise_()
w.activateWindow()
w.setFocus()

def save():
    Path({str(result_file)!r}).write_text(json.dumps({{"text": w.toPlainText()}}))

w.textChanged.connect(save)
QtCore.QTimer.singleShot(15000, app.quit)
sys.exit(app.exec())
"""
    proc = subprocess.Popen(  # noqa: ASYNC220
        [str(Path(".venv/bin/python").resolve()), "-c", helper],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        win = await _wait_for_window(wm, title_sub="Vesper Input Spike Editor")
        if win is None:
            return {
                "target": "Qt Editor",
                "ok": False,
                "error": "window did not appear",
            }
        await wm.focus(win.id)
        await asyncio.sleep(0.35)

        latencies: list[float] = []
        used_cached: list[bool] = []
        for _ in range(3):
            rc, ms, _out, err = _run_wdotool("type", "hello")
            latencies.append(round(ms, 1))
            used_cached.append(_used_cached_token(err))
            if rc != 0:
                return {
                    "target": "Qt Editor",
                    "ok": False,
                    "rc": rc,
                    "stderr": err[-400:],
                }
            await asyncio.sleep(0.15)

        await asyncio.sleep(0.25)
        text = (
            json.loads(result_file.read_text()).get("text", "")
            if result_file.exists()
            else ""
        )
        return {
            "target": "Qt Editor (PySide6)",
            "ok": text == "hellohellohello",
            "received": text,
            "has_newline": "\n" in text,
            "latencies_ms": latencies,
            "median_ms": sorted(latencies)[len(latencies) // 2],
            "used_cached_token": all(used_cached),
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        result_file.unlink(missing_ok=True)


async def test_kate(wm: KWinWindowManager) -> dict:
    """Launch real KDE Kate on a temp file, type 'hello', save via Ctrl+S, verify file."""
    if not shutil.which("kate"):
        return {"target": "Kate", "ok": False, "error": "kate not installed"}
    tmp_file = Path(tempfile.gettempdir()) / "vesper_kate_spike.txt"
    tmp_file.write_text("", encoding="utf-8")
    proc = subprocess.Popen(  # noqa: ASYNC220
        ["kate", "--new", str(tmp_file)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        win = await _wait_for_window(wm, title_sub="vesper_kate_spike.txt")
        if win is None:
            return {
                "target": "Kate",
                "ok": False,
                "error": "kate window did not appear",
            }
        await wm.focus(win.id)
        await asyncio.sleep(0.6)

        rc, ms, _out, err = _run_wdotool("type", "hello")
        cached = _used_cached_token(err)
        await asyncio.sleep(0.2)
        rc_save, ms_save, _out2, err2 = _run_wdotool("key", "ctrl+s")
        await asyncio.sleep(0.4)
        content = tmp_file.read_text(encoding="utf-8")
        return {
            "target": "Text Editor (Kate)",
            "ok": rc == 0 and rc_save == 0 and content.strip() == "hello",
            "received": content,
            "has_extra_enter": content.count("\n") > 1,
            "type_ms": round(ms, 1),
            "ctrl_s_ms": round(ms_save, 1),
            "used_cached_token": cached and _used_cached_token(err2),
            "active_app": win.app,
            "active_title": win.title,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        tmp_file.unlink(missing_ok=True)


async def test_browser(wm: KWinWindowManager) -> dict:
    """Open an isolated Chrome app window on localhost with an <input autofocus> and type 'hello'."""
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        return {"target": "Browser", "ok": False, "error": "chrome/chromium not found"}

    received: dict = {
        "value": None,
        "keys": [],
        "ready": threading.Event(),
        "done": threading.Event(),
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/ready":
                received["ready"].set()
                self.send_response(200)
                self.end_headers()
                return
            html = """<!doctype html><html><head><title>Vesper Browser Spike</title></head>
<body><input id="box" type="text" autofocus style="font-size:24px;width:300px">
<script>
const box = document.getElementById('box');
const keys = [];
window.addEventListener('load', () => { box.focus(); fetch('/ready'); });
box.addEventListener('keydown', (e) => { keys.push(e.key); });
box.addEventListener('input', () => {
  if (box.value.length >= 5) {
    fetch('/done', {method: 'POST', body: JSON.stringify({value: box.value, keys})});
  }
});
</script></body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode())

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode()
            data = json.loads(body)
            received["value"] = data.get("value")
            received["keys"] = data.get("keys", [])
            received["done"].set()
            self.send_response(200)
            self.end_headers()

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    profile_dir = tempfile.mkdtemp(prefix="vesper-chrome-spike-")
    proc = subprocess.Popen(  # noqa: ASYNC220
        [
            chrome,
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            f"--app=http://127.0.0.1:{port}/",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        win = await _wait_for_window(
            wm, title_sub="Vesper Browser Spike", timeout_s=12.0
        )
        if win is None:
            return {
                "target": "Browser (Chrome)",
                "ok": False,
                "error": "browser window did not appear",
            }
        received["ready"].wait(timeout=5.0)
        await wm.focus(win.id)
        await asyncio.sleep(0.5)

        rc, ms, _out, err = _run_wdotool("type", "hello")
        got = received["done"].wait(timeout=3.0)
        return {
            "target": "Browser text field (Chrome)",
            "ok": rc == 0 and got and received["value"] == "hello",
            "received": received["value"],
            "keys": received["keys"],
            "sent_enter": "Enter" in received["keys"],
            "type_ms": round(ms, 1),
            "used_cached_token": _used_cached_token(err),
            "active_app": win.app,
            "active_title": win.title,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(profile_dir, ignore_errors=True)


async def test_konsole(wm: KWinWindowManager) -> dict:
    """Launch an isolated Konsole reading 5 chars, focus it, type 'hello', verify."""
    if not shutil.which("konsole"):
        return {
            "target": "Terminal (Konsole)",
            "ok": False,
            "error": "konsole not installed",
        }
    out_file = Path(tempfile.gettempdir()) / "vesper_konsole_spike.txt"
    out_file.unlink(missing_ok=True)
    before_ids = {w.id for w in await wm.list()}
    cmd = f'read -r -t 12 -n 5 v && printf "%s" "$v" > {out_file}'
    proc = subprocess.Popen(  # noqa: ASYNC220
        ["konsole", "--nofork", "-e", "bash", "-c", cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        win = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and win is None:
            for w in await wm.list():
                if w.id not in before_ids and "konsole" in w.app.lower():
                    win = w
                    break
            if win is None:
                await asyncio.sleep(0.1)
        if win is None:
            return {
                "target": "Terminal (Konsole)",
                "ok": False,
                "error": "konsole window did not appear",
            }
        await wm.focus(win.id)
        await asyncio.sleep(0.45)

        rc, ms, _out, err = _run_wdotool("type", "hello")
        deadline = time.monotonic() + 3.0
        while not out_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        val = out_file.read_text(encoding="utf-8") if out_file.exists() else None
        return {
            "target": "Terminal (Konsole)",
            "ok": rc == 0 and val == "hello",
            "received": val,
            "has_newline": (val is not None and "\n" in val),
            "type_ms": round(ms, 1),
            "used_cached_token": _used_cached_token(err),
            "active_app": win.app,
            "active_title": win.title,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        out_file.unlink(missing_ok=True)


async def test_zero_delay_overhead() -> dict:
    """Measure wdotool --delay 0 latency (no focus change) on a tiny Qt box to separate portal handshake from keystroke delay."""
    _rc, ms, _out, err = _run_wdotool("type", "--delay", "0", "")
    return {
        "empty_type_delay0_ms": round(ms, 1),
        "used_cached_token": "used_cached_token=true" in err,
    }


async def main() -> None:
    wm = KWinWindowManager()
    orig = await wm.active()
    results = []
    try:
        results.append(await test_qt_editor(wm))
        results.append(await test_kate(wm))
        results.append(await test_browser(wm))
        results.append(await test_konsole(wm))
        overhead = await test_zero_delay_overhead()
    finally:
        if orig is not None:
            with contextlib.suppress(Exception):
                await wm.focus(orig.id)
    token_path = Path("~/.local/state/wdotool/portal.token").expanduser()
    token_mode = (
        oct(os.stat(token_path).st_mode & 0o777) if token_path.exists() else None
    )
    version = await asyncio.to_thread(
        lambda: subprocess.check_output([WDOTOOL, "--version"], text=True).strip()
    )
    print(
        json.dumps(
            {
                "wdotool_version": version,
                "portal_token_exists": token_path.exists(),
                "portal_token_mode": token_mode,
                "portal_handshake_overhead": overhead,
                "targets": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
