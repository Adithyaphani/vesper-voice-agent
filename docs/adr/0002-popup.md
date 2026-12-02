# ADR 0002: Listening Popup Mechanism (D6)

Date: 2026-12-02  
Status: accepted

## Context

On KDE Plasma 6 under Wayland, ordinary application windows cannot position themselves (`QWidget.move()` is ignored by the compositor) or force themselves above other windows without compositor cooperation. Vesper needs a fast, non-focus-stealing Siri-style overlay that shows `LISTENING`, `THINKING`, `WAITING FOR REPLY`, live captions, and `ANSWER` events within 150 ms of `wake_detected`, plus a StatusNotifier tray icon.

## Options Evaluated

| Option | Summary | Result / Findings |
| :--- | :--- | :--- |
| **A. Qt + LayerShellQt** | PySide6 window turned into a `zwlr_layer_surface_v1` overlay surface | No standard Python/PySide6 binding for `LayerShellQt`; requires custom C++/shiboken glue or external wrappers. Deferred unless KWin rules prove insufficient. |
| **B. Frameless PySide6 Qt window + KWin Window Rule (Chosen)** | Single PySide6 process hosting `QSystemTrayIcon` (StatusNotifierItem) and a frameless, translucent, `WindowDoesNotAcceptFocus` popup over `QWebSocket`, paired with a one-time KWin Window Rule | **Passed all criteria:** 11 ms first wake-to-visible, 2 ms subsequent wakes (target `< 150 ms`), no focus stealing, stays above other windows at configured top-center position (verified on portrait Wayland display), survives `vesperd` restarts via automatic reconnect + token re-read, and shares one Qt event loop with the tray icon. |
| **C. Minimal browser window** | Render the future web UI in an app-mode browser window | Same Wayland placement/focus constraints as Option B with much higher memory and startup overhead. Rejected. |
| **D. Desktop notifications (`notify-send`)** | Replaceable native KDE notifications (`spikes/popup.py --notify`) | Tested live; notification chimes/popups felt intrusive and annoying for frequent voice state transitions. Rejected. |

## Decision

Adopt **Option B: Frameless PySide6 Qt window + KWin Window Rule**, sharing a single `QApplication` process with `QSystemTrayIcon` and speaking Vesper's local `/ws` protocol directly via `QWebSocket`.

Required one-time KDE Plasma KWin Window Rule (System Settings → Window Management → Window Rules):
- Match **Window title:** Exact Match `Vesper Popup`
- **Keep above other windows:** `Force` → `Yes`
- **Accept focus:** `Force` → `No`
- **Position:** `Force` → top-center coordinates for the target display

## Consequences

- `PySide6` is added to `pyproject.toml` (`uv.lock` pinned).
- Both the popup and tray icon run in one lightweight Qt client process, completely decoupled from `vesperd` via WebSocket (`/ws` with session token re-read on reconnect).
- Because the popup is a thin protocol client, Option A (LayerShellQt) or a replacement overlay can be swapped in later without touching the daemon.
- `docs/setup.md` (and laptop onboarding notes) should document the 3-line KWin Window Rule.
