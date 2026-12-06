# tests/test_lessons.py
import ast
from pathlib import Path

_ALLOWED_RUN_RECEIVERS = frozenset(
    {
        "asyncio",
        "subprocess",
        "VesperTui",
        "backend",
        "agent",
        "runner",
        "_ort_session",
    }
)


def test_no_sync_invoke_in_agent_package():
    """v1 mixed .ainvoke for first calls with .invoke for resumes. Async only."""
    for p in Path("src/vesper/agent").rglob("*.py"):
        assert ".invoke(" not in p.read_text(encoding="utf-8"), f"sync invoke in {p}"


def test_no_direct_handler_run_calls_outside_dispatcher():
    """Phase 2 rule 1: no code outside handlers/dispatcher.py may call Handler.run directly."""
    dispatcher_path = Path("src/vesper/handlers/dispatcher.py").resolve()
    violations: list[str] = []
    for p in sorted(Path("src/vesper").rglob("*.py")):
        if p.resolve() == dispatcher_path:
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
            ):
                recv = node.func.value
                recv_name = None
                if isinstance(recv, ast.Name):
                    recv_name = recv.id
                elif isinstance(recv, ast.Attribute):
                    recv_name = recv.attr
                elif isinstance(recv, ast.Call) and isinstance(recv.func, ast.Name):
                    recv_name = recv.func.id
                if recv_name not in _ALLOWED_RUN_RECEIVERS:
                    violations.append(f"{p}:{node.lineno} ({ast.unparse(node.func)})")
    assert not violations, f"Direct .run() calls outside dispatcher: {violations}"
