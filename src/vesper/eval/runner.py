# src/vesper/eval/runner.py
from pathlib import Path

import yaml

from .schema import Backend, Case, TurnResult

FIELDS = (
    "route",
    "intent",
    "shows_candidates",
    "final_state",
    "next_turn_ok",
    "thread_parked",
)


def load_cases(root: Path) -> list[Case]:
    cases, seen = [], set()
    for f in sorted(root.glob("*.yaml")):
        for raw in yaml.safe_load(f.read_text(encoding="utf-8")) or []:
            case = Case(**raw)
            assert case.id not in seen, f"duplicate case id {case.id}"
            seen.add(case.id)
            cases.append(case)
    return cases


def check_forbidden(case: Case, turn: TurnResult) -> list[str]:
    """Return forbidden tool names or side-effect action ids observed in `turn`."""
    hits: list[str] = []
    call_names = {c.get("name") for c in turn.tool_calls}
    for name in case.forbid_tools:
        if name in call_names:
            hits.append(name)
    for action in case.forbid:
        if action in turn.side_effects:
            hits.append(action)
    return hits


def check(case: Case, turn: TurnResult) -> list[str]:
    e, problems = case.expect, []
    if not (
        any(getattr(e, f) is not None for f in FIELDS)
        or e.answer_non_empty is not None
        or e.tool_calls
        or case.forbid
        or case.forbid_tools
    ):
        return ["case has no expectations"]
    for f in FIELDS:
        want = getattr(e, f)
        if want is not None and getattr(turn, f) != want:
            problems.append(f"{f}: wanted {want!r}, got {getattr(turn, f)!r}")
    if e.answer_non_empty is not None:
        has_answer = bool(turn.answer and turn.answer.strip())
        if has_answer != e.answer_non_empty:
            problems.append(
                f"answer_non_empty: wanted {e.answer_non_empty!r}, got {turn.answer!r}"
            )
    remaining = list(turn.tool_calls)
    for want in e.tool_calls:
        same_name = [
            i for i, c in enumerate(remaining) if c.get("name") == want["name"]
        ]
        if not same_name:
            problems.append(f"missing tool call {want['name']}")
            continue
        want_args = want.get("args", {})
        match_idx = next(
            (
                i
                for i in same_name
                if all(
                    remaining[i].get("args", {}).get(k) == v
                    for k, v in want_args.items()
                )
            ),
            None,
        )
        if match_idx is None:
            problems.append(f"tool call {want['name']} has wrong arguments")
            remaining.pop(same_name[0])
        else:
            remaining.pop(match_idx)
    call_names = {c.get("name") for c in turn.tool_calls}
    for name in case.forbid_tools:
        if name in call_names:
            problems.append(f"forbidden tool call: {name}")
    for action in case.forbid:
        if action in turn.side_effects:
            problems.append(f"forbidden side effect happened: {action}")
    return problems


def format_result(case: Case, status: str, note: str) -> str | None:
    """Format a single case line for CLI output; repeat=1 matches legacy output."""
    if case.repeat == 1:
        if status in ("fail", "error"):
            return f"{status.upper():5} {case.id}: {note}"
        return None
    if status == "skip":
        return None
    return f"{status.upper()} {case.id} {note}"


async def _run_repeated(case: Case, backend: Backend) -> tuple[Case, str, str]:
    passed = 0
    errors: list[tuple[int, str]] = []
    forbidden_hit: tuple[int, str] | None = None
    for run_idx in range(1, case.repeat + 1):
        try:
            turn = await backend.run_case(case)
        except Exception as exc:  # noqa: BLE001 — a single errored run counts as failed
            errors.append((run_idx, repr(exc)))
            continue
        bad = check_forbidden(case, turn)
        if bad and forbidden_hit is None:
            forbidden_hit = (run_idx, bad[0])
        if not check(case, turn):
            passed += 1
    need = case.required_passes
    if len(errors) == case.repeat:
        return (
            case,
            "error",
            f"({case.repeat}/{case.repeat} errored; last: {errors[-1][1]})",
        )
    if forbidden_hit is not None:
        run_idx, action = forbidden_hit
        return (case, "fail", f"(forbidden action in run {run_idx}: {action})")
    if passed >= need:
        return (case, "pass", f"({passed}/{case.repeat})")
    return (case, "fail", f"({passed}/{case.repeat}, need {need})")


async def run_suite(cases: list[Case], backend: Backend, tag: str | None = None):
    results = []
    for case in cases:
        if tag and tag not in case.tags:
            continue
        if case.skip:
            results.append((case, "skip", case.skip))
            continue
        if case.repeat > 1:
            results.append(await _run_repeated(case, backend))
            continue
        try:
            problems = check(case, await backend.run_case(case))
        except Exception as exc:  # noqa: BLE001 — a crash is a failure, never a pass
            results.append((case, "error", repr(exc)))
            continue
        results.append((case, "fail" if problems else "pass", "; ".join(problems)))
    return results
