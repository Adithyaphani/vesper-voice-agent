"""Phase 1 Step 10.3/10.4 spike: combined PySide6 tray icon + listening popup (Decision D6).

Usage:
    uv run python spikes/popup.py             # Option B: frameless Qt popup + StatusNotifier tray
    uv run python spikes/popup.py --notify    # Option D: desktop notifications via notify-send + tray

For KDE Plasma 6 / Wayland (Option B), add a KWin Window Rule matching Window Title "Vesper Popup":
  - Keep above other windows: Force -> Yes
  - Accept focus: Force -> No
  - Position: Force -> top-center coordinates for your display
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWebSockets import QWebSocket
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMenu,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from vesper.config import load_config

STATE_COLORS = {
    "IDLE": "#4ade80",  # green
    "LISTENING": "#38bdf8",  # cyan
    "THINKING": "#facc15",  # amber
    "AWAITING_REPLY": "#c084fc",  # purple
    "disconnected": "#9ca3af",  # gray
}
NOTIFY_REPLACE_ID = "987654"
ANSWER_LINGER_MS = 4000
RECONNECT_MS = 1500


def make_dot_icon(color_hex: str) -> QIcon:
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(color_hex))
    painter.setPen(QPen(QColor("#0f172a"), 2))
    painter.drawEllipse(4, 4, 24, 24)
    painter.end()
    return QIcon(pix)


class Popup(QWidget):
    """Frameless, non-focusing listening, thinking & follow-up overlay."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("vesper-popup")
        self.setWindowTitle("Vesper Popup")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self.badge = QLabel("Vesper")
        self.label = QLabel("")
        self.label.setWordWrap(True)
        self.label.setMaximumWidth(540)

        self.container = QWidget(self)
        inner = QVBoxLayout(self.container)
        inner.setContentsMargins(18, 12, 18, 14)
        inner.setSpacing(4)
        inner.addWidget(self.badge)
        inner.addWidget(self.label)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.container)
        self._apply_style("#38bdf8")

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def _apply_style(self, accent: str) -> None:
        self.container.setStyleSheet(
            f"background: rgba(15, 23, 42, 235); border-radius: 14px; "
            f"border-left: 5px solid {accent};"
        )
        self.badge.setStyleSheet(
            f"color: {accent}; font-size: 12px; font-weight: 700; "
            "background: transparent; border: none;"
        )
        self.label.setStyleSheet(
            "color: #f8fafc; font-size: 16px; background: transparent; border: none;"
        )

    def show_text(
        self,
        title: str,
        text: str,
        *,
        accent: str = "#38bdf8",
        linger_ms: int | None = None,
    ) -> float:
        t0 = time.perf_counter()
        self._hide_timer.stop()
        self._apply_style(accent)
        self.badge.setText(title)
        self.label.setText(text)
        self.label.setVisible(bool(text))
        self.adjustSize()
        screen = self.screen()
        if screen is not None:
            geom = screen.availableGeometry()
            self.move(geom.center().x() - self.width() // 2, geom.top() + 60)
        self.show()
        if linger_ms is not None:
            self._hide_timer.start(linger_ms)
        return (time.perf_counter() - t0) * 1000

    def hide_now(self) -> None:
        if not self._hide_timer.isActive():
            self.hide()


class VesperOverlayClient:
    """Connects QWebSocket to vesperd and drives both the tray icon and popup."""

    def __init__(self, app: QApplication, *, use_notify: bool = False) -> None:
        self.app = app
        self.cfg = load_config()
        self.use_notify = use_notify
        self.notify_bin = shutil.which("notify-send")
        self.last_seq: int | None = None
        self._connected = False
        self._last_question = ""

        self.popup = Popup()

        self.tray = QSystemTrayIcon(make_dot_icon(STATE_COLORS["disconnected"]), app)
        self.tray.setToolTip("Vesper: disconnected")
        menu = QMenu()
        self._add_action(menu, "Push-to-Talk", self._send_ptt)
        self._add_action(menu, "Open TUI", self._open_tui)
        self._add_action(menu, "Restart Daemon", self._restart_daemon)
        menu.addSeparator()
        self._add_action(menu, "Quit", app.quit)
        self.tray.setContextMenu(menu)
        self.tray.show()

        self.ws = QWebSocket()
        self.ws.connected.connect(self._on_connected)
        self.ws.disconnected.connect(self._on_disconnected)
        self.ws.errorOccurred.connect(lambda _err: self._schedule_reconnect())
        self.ws.textMessageReceived.connect(self._on_message)

        self._reconnect_timer = QTimer(app)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self.connect)
        self.connect()

    def _add_action(self, menu: QMenu, title: str, callback) -> None:
        act = QAction(title, menu)
        act.triggered.connect(callback)
        menu.addAction(act)

    def connect(self) -> None:
        try:
            token = Path(self.cfg.api.token_file).read_text(encoding="utf-8").strip()
        except OSError:
            self._schedule_reconnect()
            return
        url = f"ws://{self.cfg.api.host}:{self.cfg.api.port}/ws?token={token}"
        if self.last_seq is not None:
            url += f"&since={self.last_seq}"
        self.ws.open(QUrl(url))

    def _on_connected(self) -> None:
        self._connected = True
        self._reconnect_timer.stop()

    def _on_disconnected(self) -> None:
        self._connected = False
        self._set_state("disconnected")
        self.popup.hide()
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if not self._reconnect_timer.isActive():
            self._reconnect_timer.start(RECONNECT_MS)

    def _set_state(self, state: str) -> None:
        color = STATE_COLORS.get(state, STATE_COLORS["disconnected"])
        # Build a fresh QIcon so KDE StatusNotifierHost always refreshes the pixmap.
        self.tray.setIcon(make_dot_icon(color))
        self.tray.setToolTip(f"Vesper: {state}")

    def _display(
        self,
        title: str,
        text: str,
        *,
        accent: str = "#38bdf8",
        linger_ms: int | None = None,
        log_latency: bool = False,
    ) -> None:
        if self.use_notify and self.notify_bin:
            body = f"{title}: {text}" if text else title
            subprocess.Popen(
                [
                    self.notify_bin,
                    "-r",
                    NOTIFY_REPLACE_ID,
                    "-t",
                    str(linger_ms or 8000),
                    "Vesper",
                    body,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        ms = self.popup.show_text(title, text, accent=accent, linger_ms=linger_ms)
        if log_latency:
            print(f"[popup] wake-to-visible: {ms:.1f} ms", flush=True)

    def _on_message(self, raw: str) -> None:
        ev = json.loads(raw)
        self.last_seq = ev.get("seq", self.last_seq)
        t, d = ev["type"], ev["data"]
        if t == "state_changed":
            state = d["state"]
            self._set_state(state)
            if state == "IDLE":
                self._last_question = ""
                self.popup.hide_now()
            elif state == "LISTENING":
                self._display(
                    "LISTENING",
                    "Speak now...",
                    accent=STATE_COLORS["LISTENING"],
                    log_latency=True,
                )
            elif state == "THINKING":
                self._display(
                    "THINKING",
                    "Working on it...",
                    accent=STATE_COLORS["THINKING"],
                )
            elif state == "AWAITING_REPLY":
                self._display(
                    "WAITING FOR REPLY (speak or type)",
                    self._last_question or "Listening for your answer...",
                    accent=STATE_COLORS["AWAITING_REPLY"],
                )
        elif t == "transcript_partial":
            self._display("LISTENING", d["text"], accent=STATE_COLORS["LISTENING"])
        elif t == "transcript_final":
            self._display("HEARD", d["text"], accent=STATE_COLORS["THINKING"])
        elif t == "ask_user":
            self._last_question = d["question"]
            self._display(
                "WAITING FOR REPLY (speak or type)",
                d["question"],
                accent=STATE_COLORS["AWAITING_REPLY"],
            )
        elif t == "answer":
            self._display(
                "VESPER",
                d["text"],
                accent=STATE_COLORS["IDLE"],
                linger_ms=ANSWER_LINGER_MS,
            )
        elif t == "error":
            self._display(
                "ERROR",
                d.get("message") or d["code"],
                accent="#f87171",
                linger_ms=ANSWER_LINGER_MS,
            )

    def _send_ptt(self) -> None:
        if self._connected:
            self.ws.sendTextMessage(
                json.dumps({"type": "push_to_talk", "data": {"action": "toggle"}})
            )

    def _open_tui(self) -> None:
        for term in ("konsole", "kitty", "alacritty", "xterm"):
            bin_path = shutil.which(term)
            if bin_path:
                subprocess.Popen(
                    [bin_path, "-e", "uv", "run", "vesper-tui"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return

    def _restart_daemon(self) -> None:
        subprocess.Popen(
            ["systemctl", "--user", "restart", "vesperd.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def main() -> int:
    ap = argparse.ArgumentParser(description="Vesper Qt tray + listening popup spike")
    ap.add_argument(
        "--notify",
        action="store_true",
        help="use notify-send desktop notifications instead of the Qt popup (Option D)",
    )
    args = ap.parse_args()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    _client = VesperOverlayClient(app, use_notify=args.notify)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
