# ADR 0004: Wayland Input Injection on KDE Plasma 6

- **Status:** Accepted (Phase 2 Spike — **GO** for Phase 3 via `wdotool` / `libei`; `[features].input_injection` stays `false` in Phase 2)
- **Date:** 2026-12-06
- **Context:** Phase 2 Guide §12.1; Design v2.0.6 ("Wayland input" & "Dictation safety")
- **Target environment:** Kubuntu 26.04.1 LTS, KDE Plasma 6 Wayland (`xdg-desktop-portal-kde 6.6.7`, `libei1 1.5.0-3`), `wdotool 0.5.3` (`~/.local/bin/wdotool`, SHA-256 verified)

---

## Decision

Use **`wdotool`** (which uses **`libei`** through the **`org.freedesktop.portal.RemoteDesktop`** XDG portal) as the Linux/KDE Wayland input-injection backend when dictation and shortcut injection are built in Phase 3.

- **`ydotool` is NOT required** and was intentionally skipped after `wdotool` succeeded across all three target application classes on Plasma 6 Wayland.
- **No input-injection or dictation handlers are registered in Phase 2**, and `[features].input_injection` remains `false`.

---

## Live Smoke-Test Results (Plasma 6 Wayland)

Measured with `spikes/input_injection.py` running `wdotool -v type hello` (default 12 ms inter-key delay) on the live Plasma 6 Wayland session after initial portal consent:

| Target | App / Window | Result | Latency (`type hello`) | Extra / Trailing Enter | Portal Consent Prompt | Cached Token Reused |
| --- | --- | --- | --- | --- | --- | --- |
| **Text editor** | Kate (`org.kde.kate`) | **PASS** (`"hello"`, saved via `wdotool key ctrl+s`) | `136.4 ms` (`ctrl+s`: `78.4 ms`) | No (only Kate's POSIX EOF newline on save) | Only on 1st run | Yes (`used_cached_token=true`) |
| **Browser text field** | Google Chrome (isolated app window, `<input autofocus>`) | **PASS** (`"hello"`, exact key events `h,e,l,l,o`) | `132.0 ms` | No (`Enter` absent from keydown log) | No | Yes (`used_cached_token=true`) |
| **Terminal** | Konsole (`org.kde.konsole`) | **PASS** (`"hello"`) | `197.4 ms` | No | No | Yes (`used_cached_token=true`) |
| **Portal handshake baseline** | `wdotool type --delay 0 ""` | **PASS** | `99.2 ms` | n/a | No | Yes (`used_cached_token=true`) |

### Notes on Portal Consent & Persistence
- On the **very first invocation** (`wdotool info`), KDE Plasma 6 displayed the native XDG RemoteDesktop consent dialog requesting Keyboard + Pointer access.
- After the user clicked Allow, `wdotool` persisted the portal `restore_token` to `~/.local/state/wdotool/portal.token` with permissions `0600`.
- Every subsequent `wdotool` process invocation presented the cached token (`used_cached_token=true`) and injected keystrokes silently with **no repeated consent dialog** and ~99 ms handshake overhead.
- Revoking permission in Plasma System Settings (or deleting `~/.local/state/wdotool/portal.token`) cleanly re-arms the consent prompt.
- Known `libei` caveat documented by `wdotool`: `libei` is a sender context where the compositor owns the XKB keymap, so characters outside the active keyboard layout are skipped with a warning (acceptable for English/ASCII dictation & shortcuts; Phase 3 can fall back to clipboard-paste for arbitrary Unicode if needed).

---

## Permissions & Security Surface Comparison

| Route | Required Permissions | What It Opens Up for Other Programs | Verdict |
| --- | --- | --- | --- |
| **`wdotool` (`libei` + RemoteDesktop portal)** | Standard unprivileged user session + one-time interactive KDE RemoteDesktop consent; `restore_token` stored `0600` at `~/.local/state/wdotool/portal.token` | **NOT scoped to `wdotool` (verified 2026-12-21):** an unrelated `python3` process running as the same user read `~/.local/state/wdotool/portal.token`, passed it to `org.freedesktop.portal.RemoteDesktop`, received `Start() -> resp=0, devices=3` with **no consent dialog**, and obtained a live EIS file descriptor from `ConnectToEIS()`. It remains visible and revocable in Plasma Settings and inside KWin's Wayland focus boundaries; Vesper's dispatcher rules are the real protection | **Selected (GO)** |
| **`ydotool` (`/dev/uinput`)** | `ydotoold` daemon + read/write on `/dev/uinput` (either `uaccess` seat ACL — observed on Kubuntu 26.04 as `user:saisivakesh:rw-` — or a custom `udev` rule / `input` group) | Any process running as the user (or in `input`/`uinput` group) can synthesize arbitrary kernel-level HID events bypassing Wayland compositor isolation, screen-lock boundaries, and portal visibility; adding `input` group also allows reading raw `/dev/input/event*` (keylogging) | **Skipped / Not needed** |

---

## Required Phase 3 Safeguards (Design v2.0.6 §"Dictation safety")

Before enabling `features.input_injection` or implementing dictation/shortcuts in Phase 3, the handler layer **must** enforce:

1. **Show target window first:** Query `WindowManager.active()` (Step 6 KWin backend) and display the focused window's app name and title in the popup before injecting text.
2. **Block terminals and password fields:** Refuse (or require explicit confirmation for) injection when the active window is a terminal emulator (e.g. `org.kde.konsole`, `kitty`, `alacritty`, `foot`, `wezterm`, `gnome-terminal`) or when a password field/manager (e.g. KeePassXC, Bitwarden, polkit/kwallet prompt) is focused.
3. **Never send `Enter` implicitly:** Dictated text must never append a newline or `Return` key unless the user explicitly asks to submit/press Enter.
4. **Risk gating:** Shortcut/dictation handlers go through `Dispatcher` (never direct `wdotool` calls from the model) and respect the `input_injection` feature flag.
5. **Newlines become spaces:** Any newline characters (`\n`, `\r`) in dictated text must be replaced with spaces before injection so multi-line text cannot trigger accidental submits.
6. **Non-layout characters go by clipboard paste:** Characters outside the active XKB keyboard layout (e.g., Telugu script) cannot be reliably typed via `libei` and must fall back to clipboard paste rather than being silently dropped.

---

## Token-Reuse Verification (2026-12-21, Plasma 6 Wayland)

Tested live on CachyOS / KDE Plasma 6 Wayland with `wdotool 0.5.3` and `~/.local/state/wdotool/portal.token` (`0600`, 152 bytes):

- **Method:** A separate, independent `python3` process (`dbus_fast`) running as the same user read `token` from `~/.local/state/wdotool/portal.token` and called `org.freedesktop.portal.RemoteDesktop` (`CreateSession` → `SelectDevices(types=3, restore_token=token, persist_mode=2)` → `Start` → `ConnectToEIS`), closing the EIS fd and session immediately without injecting any keystrokes.
- **Result:**
  - `CreateSession`: `resp = 0`
  - `SelectDevices`: `resp = 0`
  - `Start`: **`resp = 0`**, `devices = 3` (Keyboard + Pointer), **`token_rotated = True`**, with **no interactive consent dialog**.
  - `ConnectToEIS`: **`METHOD_RETURN` with `1` live EIS file descriptor**.
- **Conclusion:** `~/.local/state/wdotool/portal.token` is **not scoped to `wdotool`**. Any unsandboxed process running under the user's UID can read and reuse the token to inject input silently. Vesper's dispatcher rules (flag gate, focused-window display, terminal/password-field block, no implicit Enter, newline→space, non-layout→clipboard) are the enforcement layer.
