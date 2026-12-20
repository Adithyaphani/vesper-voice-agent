# ADR 0003: File Index Strategy (Phase 2 Step 4.4)

**Date:** 2026-12-06  
**Status:** accepted  
**Machine:** Kubuntu 26.04.1 LTS laptop (Ryzen 9 5900HS, 38 GiB RAM, KDE Plasma / Wayland)

## Context

Vesper needs fast, safe voice search over files and folders inside configured `allowed_roots` (minus `deny_paths`, `deny_names`, dot-directories, and escaping symlinks), stable entity IDs (`file:<hash>`, `dir:<hash>`) across restarts so the LLM never handles raw paths, and a ranked list of top names for Step 10's local speech recognizer grammar. Refreshing the index must not disturb wake-word scoring (`predict` p95 must stay under 85 ms).

## Candidates Benchmarked

> **Benchmark caveat:** These timings were measured on a **synthetic 5,002-file tree** (50 folders × 100 files + 2 budget spreadsheets), because the fresh laptop's real `~/Documents`/`~/Downloads`/`~/Desktop` folders held only 1 entry each at the time. **`fd` and `plocate` were not measured fairly**: `fd`/`fdfind` was not installed, and `plocate` ran against an empty index (`rc=1`). The real home directory has not been benchmarked.

| Candidate | Initial build | Incremental refresh | Search p50 / p95 | Memory | Stale after a copy |
| --- | ---: | ---: | ---: | ---: | --- |
| **A. Own SQLite FTS5 + `rapidfuzz` index (`FileIndex`)**, directory walk of `allowed_roots` on low-priority worker thread (`nice +10`), refreshed by dir `mtime_ns` and updated directly by Vesper's file handlers | **2,376 ms** (5,002 files) | **25.5 ms** (no-op) / **106.1 ms** (1 changed 100-file dir) | **20.1 ms / 24.7 ms** | **5.0 MB** peak Python (`2.7 MB` DB+WAL) | Never for Vesper actions (`upsert_path`/`remove_path`); <=5 min for external edits |
| **B. `fd` on demand** scoped to `allowed_roots` | n/a | n/a | Not measured unfairly (`fd`/`fdfind` not installed) | None | Never |
| **C. `plocate`** filtered by `allowed_roots` | n/a (system job) | Daily (`updatedb`) | Not fairly measured (**4.1 ms / 7.9 ms** on empty index, `rc=1`) | None | Up to 24 h until next `updatedb` |

### Wake-Word Impact Check (Guide §4.5)

Measured with `models/wakeword/hey_vesper.onnx` (`load_model()` with ONNX 1-thread `SessionOptions`) on the laptop while running 3 back-to-back full 5,002-file scans concurrently:

- **Quiet (`n = 25`):** `predict` p50 **18.4 ms**, p95 **18.7 ms**, max **19.6 ms**
- **During full 5,002-file scans (`n = 44`):** `predict` p50 **19.7 ms**, p95 **24.9 ms**, max **27.2 ms** (target: `< 85 ms` p95 — **3.4× headroom**)

## Decision

Adopt **Candidate A (SQLite FTS5 + `rapidfuzz` in `vesper.db` with incremental directory-mtime refresh)**, matching the Phase 2 Guide's default.

> **Implementation note (verified 2026-12-21):** The repository does **not** use `watchdog` (no `watchdog` dependency in `pyproject.toml` or `src/`). `IndexRefresher` (`src/vesper/index/refresher.py`) polls incremental directory `mtime_ns` refreshes every `300 s` (`file_interval_s = 300.0`) for files/music/recents and `900 s` (`app_interval_s = 900.0`) for apps/bookmarks, plus immediate `upsert_path()` / `remove_path()` updates after Vesper's own file actions.

## Consequences

- Stable `file:` and `dir:` IDs persist in `vesper.db` across restarts without needing a separate ID cache.
- Top normalized names (`FileIndex.names()`) are available synchronously in memory to feed Step 10's local recognizer phrase list.
- Vesper's Step 7 file handlers call `upsert_path()` / `remove_path()` immediately after copy, move, rename, and trash so follow-up turns are never stale.
- Every file handler still re-validates the resolved path through `resolve_allowed()` at the moment of use, never trusting an indexed path blindly.

---

## Follow-up Note: Window Manager Backend Choice (Phase 2 Step 6)

**Date:** 2026-12-06  
**Decision:** Ship the production **KWin 6 D-Bus scripting + `dbus-fast` bridge (`org.vesper.Bridge`)** backend (`src/vesper/backends/kde/windows.py`) with `org.kde.kglobalaccel /component/kwin` `invokeShortcut` for quick tiling.

### Rationale

- `kdotool` is not packaged in Kubuntu 26.04 apt repositories (`apt-cache policy kdotool` → not found).
- `dbus-fast` is already a direct dependency (used for MPRIS), and Plasma 6 exposes `org.kde.KWin /Scripting` (`workspace.windowList()`, `workspace.activeWindow`, `internalId`, `caption`, `resourceClass`, `minimized`, `maximizeMode`, `fullScreen`, `frameGeometry`, `desktops`, `setMaximize`, `closeWindow`) and `org.kde.kglobalaccel /component/kwin` (`Window Quick Tile {Left,Right,Top,Bottom,Top Left,Top Right,Bottom Left,Bottom Right}`) natively with zero external binary dependencies.

### 50-Call Laptop Latency Benchmark (Kubuntu 26.04, Plasma 6 / Wayland)

| Operation | Calls | Failures | p50 | p95 | Max | Target |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `list()` | 50 | 0 | 3.43 ms | 5.36 ms | 6.45 ms | < 150 ms p95 |
| `active()` | 50 | 0 | 3.07 ms | 4.18 ms | 6.72 ms | < 150 ms p95 |
| `geometry()` | 50 | 0 | 3.69 ms | 6.96 ms | 9.23 ms | < 150 ms p95 |
| `focus()` | 50 | 0 | 3.01 ms | 3.86 ms | 4.57 ms | < 150 ms p95 |
| `set_geometry()` | 50 | 0 | 3.00 ms | 4.17 ms | 5.36 ms | < 150 ms p95 |
| `tile("left")` | 50 | 0 | 4.03 ms | 6.02 ms | 10.57 ms | < 150 ms p95 |

All 300 live calls succeeded (0% failure rate) with p95 between **3.86 ms and 6.96 ms** (21×–38× faster than the 150 ms budget).
