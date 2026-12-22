"""CLI entrypoint for `python -m vesper.eval run --suite <tag> --backend <name>`.

Layer:
    Eval / CLI. Parses suite and backend flags, loads `cases/*.yaml`, runs
    `run_suite()`, prints per-case failures and category summaries, and exits
    non-zero on any failure or error.

Boundaries:
    - CLI runner only; never imported by `vesperd`.

Feature flags:
    - None.

Concurrency:
    - Drives `run_suite()` via `asyncio.run()`.

Invariants:
    - Exits `1` if any case has status `"fail"` or `"error"`, else `0`.

Failure modes:
    - `NullBackend` raises `NotImplementedError` for unskipped cases.

Side effects:
    - Prints evaluation results to stdout and calls `sys.exit(main())`.

References:
    - `makefile` (`eval`, `eval-mechanics`, `eval-router`, `eval-agent`).
"""

# src/vesper/eval/__main__.py
import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

from .agent_backend import AgentEvalBackend
from .router_backend import RouterEvalBackend
from .runner import format_result, load_cases, run_suite
from .schema import Case, TurnResult


class NullBackend:
    """Placeholder eval backend for smoke runs where all cases are skipped."""

    async def run_case(self, case: Case) -> TurnResult:
        """Raise `NotImplementedError` if an unskipped case reaches `NullBackend`."""
        raise NotImplementedError("no backend yet: this case should be marked skip")


BACKENDS = {
    "none": NullBackend,
    "langchain": AgentEvalBackend,
    "router": RouterEvalBackend,
}  # register real backends here as phases land
CASES = Path(__file__).parent / "cases"


def main() -> int:
    """Parse CLI arguments, run the selected eval suite, and return exit code (`0` or `1`)."""
    ap = argparse.ArgumentParser(prog="vesper.eval")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--suite", default=None, help="tag to select, e.g. smoke")
    run.add_argument("--backend", default="none", choices=BACKENDS)
    run.add_argument(
        "--full-tools",
        action="store_true",
        help="use the full live core handler surface on langchain backend",
    )
    run.add_argument(
        "--pad-to",
        type=int,
        default=None,
        help="pad visible tools up to N with unexecutable fake probe schemas",
    )
    run.add_argument(
        "--ids",
        default=None,
        help="comma-separated case IDs to run (in addition to --suite)",
    )
    args = ap.parse_args()

    cases = load_cases(CASES)
    if args.ids:
        want = [cid.strip() for cid in args.ids.split(",") if cid.strip()]
        by_id = {c.id: c for c in cases}
        missing = [cid for cid in want if cid not in by_id]
        if missing:
            print(f"unknown case ids: {', '.join(missing)}", file=sys.stderr)
            return 2
        cases = [by_id[cid] for cid in want]

    backend_cls = BACKENDS[args.backend]
    backend = (
        backend_cls(full_tools=args.full_tools, pad_to=args.pad_to)
        if (args.full_tools or args.pad_to is not None) and args.backend == "langchain"
        else backend_cls()
    )
    results = asyncio.run(run_suite(cases, backend, args.suite))
    if (args.full_tools or args.pad_to is not None) and getattr(
        backend, "last_num_tools", None
    ) is not None:
        print(f"visible_tools={backend.last_num_tools}")
    by_status = Counter(status for _, status, _ in results)
    for case, status, note in results:
        line = format_result(case, status, note)
        if line is not None:
            print(line)
    by_cat = Counter((case.category, status) for case, status, _ in results)
    wrong_actions = sum(
        1 for _, status, note in results if status == "fail" and "forbidden" in note
    )
    print(
        f"\n{len(results)} cases: "
        + ", ".join(f"{n} {s}" for s, n in sorted(by_status.items()))
        + f" (wrong_actions={wrong_actions})"
    )
    for (cat, status), n in sorted(by_cat.items()):
        print(f"  {cat:12} {status:6} {n}")
    return 1 if by_status["fail"] or by_status["error"] else 0


sys.exit(main())
