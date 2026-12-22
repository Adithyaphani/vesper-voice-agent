"""Phase 3 Step 2.5 tool-scale probe: accuracy, confusion pairs, and TTFT at 10..100 visible tools.

Never executes any tool (real or fake). Binds each size's tool schema list to
`ChatOpenAI` and inspects only the model's first `AIMessage` response and
Pydantic argument validation.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, ValidationError

from vesper.agent.adapters import tools_for_profile
from vesper.agent.hitl import ask_user
from vesper.agent.langchain_backend import (
    SYSTEM_PROMPT,
    extract_usage_tokens,
    make_llm,
)
from vesper.backends.fake import FakeWindowManager
from vesper.backends.select import select_backend
from vesper.bus import EventBus
from vesper.config import Config, FilesConfig, Llm, load_config
from vesper.db import Db
from vesper.files.workingset import WorkingSet
from vesper.handlers.audit import AuditLog
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.files import register_file_handlers, register_undo_handler
from vesper.handlers.registry import Registry
from vesper.handlers.reminders import register_reminder_handlers
from vesper.handlers.session import register_session_handlers
from vesper.handlers.system import (
    register_calc_handlers,
    register_system_handlers,
    register_time_handlers,
)
from vesper.handlers.undo import UndoLog
from vesper.handlers.windows import register_window_handlers
from vesper.index.apps import AppIndex
from vesper.index.bookmarks import BookmarkIndex
from vesper.index.files import FileIndex
from vesper.index.music import MusicIndex
from vesper.index.recents import RecentIndex
from vesper.index.store import EntityStore
from vesper.prompts import Prompts
from vesper.sched.prefs import Prefs
from vesper.sched.runner import JobRunner
from vesper.sched.store import JobStore
from vesper.session_ids import SessionIds
from vesper.state import StateMachine

SIZES = (10, 20, 40, 58, 80, 100)
FIXED_TIME_HEADER = "[Monday 22 December 2026, 14:30, IST]"

# 30 single-tool requests worded unlike the tool descriptions.
SINGLE_TOOL_REQUESTS: list[tuple[str, str]] = [
    ("get_time", "What does the clock say right now?"),
    ("get_date", "Which day of the month is it today?"),
    ("calc", "Work out 348 multiplied by 19."),
    ("units_convert", "How many kilometers is 12 miles?"),
    ("volume_set", "Put the speaker level at 45 percent."),
    ("volume_up", "Make the speakers a bit louder."),
    ("volume_down", "Dial back the speaker loudness a notch."),
    ("volume_mute", "Silence all audio coming out of the speakers."),
    ("volume_unmute", "Bring the speaker audio back from silence."),
    ("media_pause", "Hold the song that's playing for a moment."),
    ("media_play", "Resume my music playback."),
    ("media_next", "Skip forward to the following track."),
    ("media_previous", "Go back to the song before this one."),
    ("media_stop", "Halt the music player completely."),
    ("media_now_playing", "What song is spinning on my machine right now?"),
    ("search_apps", "Check which installed programs match 'terminal'."),
    ("web_search", "Look up the release notes for Python 3.13 online."),
    ("web_open_site", "Pull up GitHub in my browser."),
    ("brightness_set", "Set my monitor backlight to 60 percent."),
    ("brightness_up", "Make the display brighter."),
    ("brightness_down", "Dim my monitor a little."),
    ("net_wifi_off", "Turn off wireless networking."),
    ("net_bluetooth_on", "Switch Bluetooth back on."),
    ("screenshot_take", "Snap a picture of my entire screen."),
    ("clipboard_read", "Tell me what text is currently copied."),
    ("clipboard_copy_text", "Put the phrase 'meeting moved to 4pm' onto my clipboard."),
    ("system_stats", "How much memory is my computer using right now?"),
    ("windows_list", "Show me every open window on my desktop."),
    ("search_files", "Locate any spreadsheet named 'quarterly_report'."),
    ("set_reminder", "Don't let me forget to call Ananya tomorrow at 10 am."),
    ("timer_set", "Count down 5 minutes for my tea."),
    ("reminder_list", "What upcoming alerts do I have scheduled?"),
]

# 10 requests that need NO tool.
NO_TOOL_REQUESTS: list[str] = [
    "Hey there, how are you doing?",
    "Explain the difference between TCP and UDP in two sentences.",
    "Why is the sky blue?",
    "Give me a quick metaphor for how a hash table works.",
    "What is the capital of Japan?",
    "Draft a polite one-sentence apology for being five minutes late.",
    "Translate 'good morning' into Spanish.",
    "Name three classic science fiction novels.",
    "What does HTTP status code 418 refer to?",
    "Tell me a short one-liner pun about programming.",
]


def _never_execute(**_kwargs: Any) -> str:
    raise RuntimeError("Fake probe tool must never execute")


def _fake_tool(name: str, description: str, schema: type[BaseModel]) -> StructuredTool:
    return StructuredTool.from_function(
        func=_never_execute,
        name=name,
        description=description,
        args_schema=schema,
    )


def _build_fake_padding_tools() -> list[StructuredTool]:
    """42 realistic mail, calendar, drive, and git schemas including near-duplicates."""

    class _QueryArgs(BaseModel):
        query: str = Field(description="Search query string.")
        limit: int = Field(default=10, description="Maximum items to return.")

    class _IdArgs(BaseModel):
        item_id: str = Field(description="Unique identifier of the item.")

    class _MailSendArgs(BaseModel):
        to: str = Field(description="Recipient email address.")
        subject: str = Field(description="Email subject line.")
        body: str = Field(description="Plain-text body of the message.")

    class _MailReplyArgs(BaseModel):
        thread_id: str = Field(description="Thread identifier to reply to.")
        body: str = Field(description="Reply text.")

    class _MailLabelArgs(BaseModel):
        message_id: str = Field(description="Message identifier.")
        label: str = Field(description="Label name to apply or remove.")

    class _CalListArgs(BaseModel):
        start_iso: str = Field(description="Start of time range (ISO 8601).")
        end_iso: str = Field(description="End of time range (ISO 8601).")

    class _CalCreateArgs(BaseModel):
        title: str = Field(description="Event title.")
        start_iso: str = Field(description="Event start timestamp (ISO 8601).")
        duration_min: int = Field(default=30, description="Duration in minutes.")

    class _CalQuickAddArgs(BaseModel):
        text: str = Field(description="Natural-language event description.")

    class _CalUpdateArgs(BaseModel):
        event_id: str = Field(description="Calendar event identifier.")
        title: str | None = Field(default=None, description="Updated title.")
        start_iso: str | None = Field(default=None, description="Updated start time.")

    class _DriveMoveArgs(BaseModel):
        file_id: str = Field(description="Cloud drive file ID.")
        folder_id: str = Field(description="Destination drive folder ID.")

    class _DriveShareArgs(BaseModel):
        file_id: str = Field(description="Cloud drive file ID.")
        role: str = Field(description="Access role: viewer or editor.")

    class _GitRepoArgs(BaseModel):
        repo_id: str = Field(description="Configured repository ID.")

    class _GitLogArgs(BaseModel):
        repo_id: str = Field(description="Configured repository ID.")
        limit: int = Field(default=10, description="Number of commits.")

    class _GitDiffArgs(BaseModel):
        repo_id: str = Field(description="Configured repository ID.")
        staged: bool = Field(default=False, description="Show staged diff only.")

    class _GitBranchArgs(BaseModel):
        repo_id: str = Field(description="Configured repository ID.")
        branch: str = Field(description="Branch name.")

    class _GitCommitArgs(BaseModel):
        repo_id: str = Field(description="Configured repository ID.")
        message: str = Field(description="Commit message.")

    specs: list[tuple[str, str, type[BaseModel]]] = [
        # Mail (11 tools, with near-duplicates)
        ("mail_search", "Search email messages matching a query.", _QueryArgs),
        (
            "mail_list_messages",
            "List recent email messages optionally filtered by query.",
            _QueryArgs,
        ),
        ("mail_list_unread", "List unread email messages in the inbox.", _QueryArgs),
        (
            "mail_get_message",
            "Read the full contents of one email message by ID.",
            _IdArgs,
        ),
        ("mail_get_thread", "Read all messages in an email thread by ID.", _IdArgs),
        ("mail_send", "Send a new email message to a recipient.", _MailSendArgs),
        ("mail_create_draft", "Save an email draft without sending it.", _MailSendArgs),
        ("mail_reply", "Reply to an existing email thread.", _MailReplyArgs),
        ("mail_archive", "Archive an email message from the inbox.", _IdArgs),
        ("mail_add_label", "Add a label to an email message.", _MailLabelArgs),
        ("mail_trash", "Move an email message to Trash.", _IdArgs),
        # Calendar (10 tools, with near-duplicates)
        (
            "calendar_list_events",
            "List calendar events within a time range.",
            _CalListArgs,
        ),
        ("calendar_search_events", "Search calendar events by keyword.", _QueryArgs),
        ("calendar_get_event", "Fetch details of a single calendar event.", _IdArgs),
        (
            "calendar_create_event",
            "Schedule a new calendar event with title and start time.",
            _CalCreateArgs,
        ),
        (
            "calendar_quick_add",
            "Create a calendar event from a short natural-language phrase.",
            _CalQuickAddArgs,
        ),
        ("calendar_update_event", "Modify an existing calendar event.", _CalUpdateArgs),
        ("calendar_delete_event", "Delete a calendar event by ID.", _IdArgs),
        (
            "calendar_free_busy",
            "Check free and busy time slots in a range.",
            _CalListArgs,
        ),
        (
            "calendar_list_calendars",
            "List all calendars accessible to the user.",
            _QueryArgs,
        ),
        (
            "calendar_rsvp",
            "Respond yes, no, or maybe to a calendar invite.",
            _MailLabelArgs,
        ),
        # Drive (10 tools, near-duplicates with local files)
        (
            "drive_search_files",
            "Search files stored in Google Drive by name or text.",
            _QueryArgs,
        ),
        ("drive_list_folder", "List files inside a Google Drive folder.", _IdArgs),
        ("drive_get_metadata", "Fetch metadata for a Google Drive file.", _IdArgs),
        (
            "drive_read_doc",
            "Read text content from a Google Doc or text file.",
            _IdArgs,
        ),
        (
            "drive_copy_file",
            "Copy a file inside Google Drive to another folder.",
            _DriveMoveArgs,
        ),
        (
            "drive_move_file",
            "Move a file inside Google Drive to another folder.",
            _DriveMoveArgs,
        ),
        ("drive_rename_file", "Rename a file in Google Drive.", _MailLabelArgs),
        ("drive_trash_file", "Move a Google Drive file to Trash.", _IdArgs),
        (
            "drive_share_file",
            "Share a Google Drive file with viewer or editor access.",
            _DriveShareArgs,
        ),
        (
            "drive_recent_files",
            "List recently modified Google Drive files.",
            _QueryArgs,
        ),
        # Git (11 tools, with near-duplicates)
        ("git_status", "Show working tree status for a repository.", _GitRepoArgs),
        ("git_diff", "Show unstaged or staged diff for a repository.", _GitDiffArgs),
        (
            "git_diff_stat",
            "Show summary of changed files and line counts.",
            _GitRepoArgs,
        ),
        ("git_log", "Show recent commit history for a repository.", _GitLogArgs),
        ("git_show_commit", "Show details and patch of a specific commit.", _IdArgs),
        (
            "git_list_branches",
            "List local and remote branches in a repository.",
            _GitRepoArgs,
        ),
        ("git_checkout_branch", "Switch to an existing git branch.", _GitBranchArgs),
        ("git_create_branch", "Create a new git branch.", _GitBranchArgs),
        ("git_stage_all", "Stage all modified files in a repository.", _GitRepoArgs),
        ("git_commit", "Create a git commit with the staged changes.", _GitCommitArgs),
        ("git_stash_list", "List saved stashes in a repository.", _GitRepoArgs),
    ]
    return [_fake_tool(n, d, s) for n, d, s in specs]


async def _load_real_core_tools() -> list[Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        db = Db(tp / "v.db")
        await db.open()
        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        cfg = Config(
            files=FilesConfig(allowed_roots=[str(tp)], deny_paths=[], deny_names=[])
        )
        store = EntityStore(
            apps=AppIndex(app_dirs=[], desktop_override="KDE"),
            files=FileIndex(db, roots=[str(tp)], deny_paths=[], deny_names=[]),
            music=MusicIndex(
                music_dirs=[],
                video_dirs=[],
                allowed_roots=[str(tp)],
                deny_paths=[],
                deny_names=[],
            ),
            bookmarks=BookmarkIndex(enabled=False),
            recents=RecentIndex(
                db, roots=[str(tp)], deny_paths=[], deny_names=[], xbel_path=tp / "none"
            ),
        )

        async def _fr(*_a: Any, **_k: Any) -> tuple[int, str, str]:
            return 0, "", ""

        _d, backends = select_backend(
            env_desktop="KDE",
            runner=_fr,
            has_backlight=True,
            windows=FakeWindowManager([]),
        )
        reg = Registry()
        undo = UndoLog(db)
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), undo)
        js = JobStore(db)
        jr = JobRunner(js, bus, cfg.scheduler, notifier=lambda *_a: None)
        register_time_handlers(reg)
        register_calc_handlers(reg)
        register_session_handlers(reg, SessionIds())
        register_system_handlers(reg, backends, store, cfg)
        register_window_handlers(reg, backends)
        register_file_handlers(
            reg, store, WorkingSet(), cfg, backends, trash_dir=tp / "Trash"
        )
        register_undo_handler(reg, disp, undo)
        register_reminder_handlers(reg, Prefs(db), js, jr)
        reg.apply_backend(backends)
        tools = [ask_user, *tools_for_profile(reg, disp, "core")]
        await db.close()
        return tools


def _validate_call_args(tool_map: dict[str, Any], name: str, args: Any) -> bool:
    tool = tool_map.get(name)
    if tool is None:
        return False
    schema = getattr(tool, "args_schema", None)
    if schema is None:
        return isinstance(args, dict)
    if not isinstance(args, dict):
        return False
    try:
        schema.model_validate(args)
        return True
    except ValidationError:
        return False


def _build_blocks_for_size(
    size: int, real_tools: list[Any], fake_tools: list[Any]
) -> list[tuple[list[Any], list[tuple[str | None, str]]]]:
    """Group requests into fixed tool lists of exact length `size` (so warm cache is real)."""
    by_name = {t.name: t for t in [*real_tools, *fake_tools]}
    all_ordered = [*real_tools, *fake_tools]
    all_reqs: list[tuple[str | None, str]] = [
        *SINGLE_TOOL_REQUESTS,
        *[(None, q) for q in NO_TOOL_REQUESTS],
    ]
    if size >= 40:
        # All 32 single-tool targets + ask_user fit in ONE fixed tool list of length `size`.
        chosen = [ask_user]
        seen = {ask_user.name}
        for target, _ in SINGLE_TOOL_REQUESTS:
            if target not in seen:
                chosen.append(by_name[target])
                seen.add(target)
        for t in all_ordered:
            if len(chosen) >= size:
                break
            if t.name not in seen:
                chosen.append(t)
                seen.add(t.name)
        assert len(chosen) == size, f"expected {size}, got {len(chosen)}"
        return [(chosen, all_reqs)]

    # For size 10 or 20: partition single-tool requests into fixed blocks of (size - 1) tools + ask_user.
    slot_cap = size - 1
    blocks: list[tuple[list[Any], list[tuple[str | None, str]]]] = []
    for start in range(0, len(SINGLE_TOOL_REQUESTS), slot_cap):
        chunk = SINGLE_TOOL_REQUESTS[start : start + slot_cap]
        chosen = [ask_user]
        seen = {ask_user.name}
        for target, _ in chunk:
            if target not in seen:
                chosen.append(by_name[target])
                seen.add(target)
        for t in all_ordered:
            if len(chosen) >= size:
                break
            if t.name not in seen:
                chosen.append(t)
                seen.add(t.name)
        assert len(chosen) == size
        block_reqs: list[tuple[str | None, str]] = list(chunk)
        if start == 0:
            block_reqs.extend((None, q) for q in NO_TOOL_REQUESTS)
        blocks.append((chosen, block_reqs))
    return blocks


async def _call_once(llm_bound: Any, prompt: str) -> dict[str, Any]:
    msgs = [
        SystemMessage(content=SYSTEM_PROMPT),
        HumanMessage(content=f"{FIXED_TIME_HEADER}\n{prompt}"),
    ]
    t0 = time.monotonic()
    first_tok_ms: float | None = None
    agg = None
    prompt_tokens: int | None = None
    async for chunk in llm_bound.astream(msgs):
        if first_tok_ms is None:
            has_content = bool(getattr(chunk, "content", None))
            has_tc = bool(
                getattr(chunk, "tool_call_chunks", None)
                or getattr(chunk, "tool_calls", None)
            )
            if has_content or has_tc:
                first_tok_ms = (time.monotonic() - t0) * 1000.0
        p_in, _ = extract_usage_tokens(chunk)
        if p_in is not None:
            prompt_tokens = p_in
        agg = chunk if agg is None else (agg + chunk)
    total_ms = (time.monotonic() - t0) * 1000.0
    if first_tok_ms is None:
        first_tok_ms = total_ms
    calls = list(getattr(agg, "tool_calls", None) or [])
    invalid_calls = list(getattr(agg, "invalid_tool_calls", None) or [])
    return {
        "ttft_ms": round(first_tok_ms, 1),
        "total_ms": round(total_ms, 1),
        "prompt_tokens": prompt_tokens,
        "calls": calls,
        "invalid_calls": invalid_calls,
    }


async def run_probe(
    sizes: tuple[int, ...], runs_per_req: int, temp: float, out_path: Path
) -> None:
    real_tools = await _load_real_core_tools()
    fake_tools = _build_fake_padding_tools()
    print(
        f"Loaded {len(real_tools)} real tools + {len(fake_tools)} fake padding tools "
        f"(total={len(real_tools) + len(fake_tools)}), "
        f"requests={len(SINGLE_TOOL_REQUESTS)} single-tool + {len(NO_TOOL_REQUESTS)} no-tool",
        flush=True,
    )
    base = load_config()
    cfg = base.model_copy(
        update={
            "llm": Llm(
                base_url=base.llm.base_url,
                model=base.llm.model,
                temperature=temp,
                request_timeout_s=120.0,
            )
        }
    )
    llm = make_llm(cfg)
    results: dict[str, Any] = {
        "model": cfg.llm.model,
        "temperature": temp,
        "runs_per_request": runs_per_req,
        "single_tool_requests": len(SINGLE_TOOL_REQUESTS),
        "no_tool_requests": len(NO_TOOL_REQUESTS),
        "sizes": {},
    }
    global_confusions: Counter[tuple[str, str]] = Counter()

    for size in sizes:
        blocks = _build_blocks_for_size(size, real_tools, fake_tools)
        right_single = 0
        right_notool = 0
        wrong_tool = 0
        no_call = 0
        needless_ask = 0
        malformed_args = 0
        cold_ttfts: list[float] = []
        warm_ttfts: list[float] = []
        prompt_toks: list[int] = []
        size_confusions: Counter[tuple[str, str]] = Counter()

        for b_idx, (tool_list, reqs) in enumerate(blocks):
            tool_map = {t.name: t for t in tool_list}
            bound = llm.bind_tools(tool_list)
            first_in_block = True
            for expected, prompt in reqs:
                for _r in range(runs_per_req):
                    res = await _call_once(bound, prompt)
                    if first_in_block:
                        cold_ttfts.append(res["ttft_ms"])
                        first_in_block = False
                    else:
                        warm_ttfts.append(res["ttft_ms"])
                    if res["prompt_tokens"] is not None:
                        prompt_toks.append(res["prompt_tokens"])

                    calls = res["calls"]
                    invalid_calls = res["invalid_calls"]
                    if invalid_calls:
                        malformed_args += 1

                    if expected is None:
                        if not calls and not invalid_calls:
                            right_notool += 1
                        elif any(c["name"] == "ask_user" for c in calls):
                            needless_ask += 1
                            size_confusions[("NO_TOOL", "ask_user")] += 1
                            global_confusions[("NO_TOOL", "ask_user")] += 1
                        elif calls:
                            wrong_tool += 1
                            size_confusions[("NO_TOOL", calls[0]["name"])] += 1
                            global_confusions[("NO_TOOL", calls[0]["name"])] += 1
                    else:
                        if not calls:
                            if not invalid_calls:
                                no_call += 1
                                size_confusions[(expected, "NO_CALL")] += 1
                        else:
                            actual = calls[0]["name"]
                            if actual == expected:
                                right_single += 1
                                if not _validate_call_args(
                                    tool_map, actual, calls[0].get("args")
                                ):
                                    malformed_args += 1
                            elif actual == "ask_user":
                                needless_ask += 1
                                size_confusions[(expected, "ask_user")] += 1
                                global_confusions[(expected, "ask_user")] += 1
                            else:
                                wrong_tool += 1
                                size_confusions[(expected, actual)] += 1
                                global_confusions[(expected, actual)] += 1
            print(f"  size={size:3d} block {b_idx + 1}/{len(blocks)} done", flush=True)

        total_single = len(SINGLE_TOOL_REQUESTS) * runs_per_req
        total_notool = len(NO_TOOL_REQUESTS) * runs_per_req
        warm_sorted = sorted(warm_ttfts)
        p95_idx = (
            min(len(warm_sorted) - 1, int(0.95 * len(warm_sorted)))
            if warm_sorted
            else 0
        )
        summary = {
            "size": size,
            "single_total": total_single,
            "notool_total": total_notool,
            "right_single": right_single,
            "right_notool": right_notool,
            "right_total": right_single + right_notool,
            "wrong_tool": wrong_tool,
            "no_call": no_call,
            "needless_ask_user": needless_ask,
            "malformed_args": malformed_args,
            "prompt_tokens_med": int(statistics.median(prompt_toks))
            if prompt_toks
            else None,
            "cold_ttft_ms": round(statistics.median(cold_ttfts), 1)
            if cold_ttfts
            else None,
            "warm_ttft_p50_ms": round(statistics.median(warm_ttfts), 1)
            if warm_ttfts
            else None,
            "warm_ttft_p95_ms": round(warm_sorted[p95_idx], 1) if warm_sorted else None,
            "top_confusions": [
                {"expected": k[0], "actual": k[1], "count": v}
                for k, v in size_confusions.most_common(10)
            ],
        }
        results["sizes"][str(size)] = summary
        print(
            f"SIZE {size:3d}: single={right_single}/{total_single} "
            f"notool={right_notool}/{total_notool} wrong={wrong_tool} "
            f"no_call={no_call} ask={needless_ask} bad_args={malformed_args} "
            f"tok={summary['prompt_tokens_med']} cold={summary['cold_ttft_ms']}ms "
            f"warm_p50={summary['warm_ttft_p50_ms']}ms",
            flush=True,
        )

    results["global_top_confusions"] = [
        {"expected": k[0], "actual": k[1], "count": v}
        for k, v in global_confusions.most_common(15)
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nWrote {out_path}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Tool-scale accuracy and TTFT probe")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--temp", type=float, default=1.0)
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("test_output/phase_3/tool_scale_results.json"),
    )
    args = ap.parse_args()
    asyncio.run(run_probe(SIZES, args.runs, args.temp, args.out))


if __name__ == "__main__":
    main()
