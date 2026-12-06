from pathlib import Path

import pytest
from pydantic import BaseModel

from vesper.handlers.ctx import HandlerContext
from vesper.handlers.placeholders import register_placeholders
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.handlers.system.calc import register_calc_handlers
from vesper.handlers.system.time import register_time_handlers


async def _noop(ctx: HandlerContext) -> Result:
    return Result(ok=True, summary="ok")


def test_register_duplicate_id_fails():
    reg = Registry()
    reg.register(Handler(id="demo.one", risk="safe", read_only=True, run=_noop))
    with pytest.raises(ValueError, match="duplicate handler id"):
        reg.register(Handler(id="demo.one", risk="safe", read_only=True, run=_noop))


def test_register_model_name_collision_fails():
    reg = Registry()
    reg.register(Handler(id="demo.one", risk="safe", read_only=True, run=_noop))
    with pytest.raises(ValueError, match="collision"):
        reg.register(Handler(id="demo_one", risk="safe", read_only=True, run=_noop))


@pytest.mark.parametrize("bad_name", ["has space", "a" * 65, "dot.name", "bad!name"])
def test_register_invalid_model_name_fails(bad_name: str):
    reg = Registry()
    with pytest.raises(ValueError, match="invalid model tool name"):
        reg.register(
            Handler(
                id="demo.bad",
                risk="safe",
                read_only=True,
                model_name=bad_name,
                run=_noop,
            )
        )


def test_read_only_rules():
    reg = Registry()
    # safe + read_only=False is allowed (e.g., opening an app)
    reg.register(Handler(id="app.open", risk="safe", read_only=False, run=_noop))
    # read_only=True with reversible/destructive/privileged is rejected
    for risk in ("reversible", "destructive", "privileged"):
        with pytest.raises(ValueError, match="read_only=True"):
            reg.register(
                Handler(id=f"bad.{risk}", risk=risk, read_only=True, run=_noop)
            )


def test_agent_visible_rejects_path_command_and_address_args():
    class PathArgs(BaseModel):
        file_path: str

    class PathTypeArgs(BaseModel):
        target: Path

    class CmdArgs(BaseModel):
        command: str

    class UrlArgs(BaseModel):
        url: str

    class IdArgs(BaseModel):
        file_id: str
        folder_id: str

    reg = Registry()
    for i, model in enumerate((PathArgs, PathTypeArgs, CmdArgs, UrlArgs)):
        with pytest.raises(ValueError, match="agent_visible"):
            reg.register(
                Handler(
                    id=f"bad.arg{i}",
                    risk="safe",
                    args_model=model,
                    agent_visible=True,
                    run=_noop,
                )
            )

    # Same args are allowed when agent_visible=False (router-only)
    reg.register(
        Handler(
            id="web.open_url",
            risk="safe",
            args_model=UrlArgs,
            agent_visible=False,
            run=_noop,
        )
    )
    # Entity IDs are allowed when agent_visible=True
    reg.register(
        Handler(
            id="files.copy",
            risk="reversible",
            args_model=IdArgs,
            agent_visible=True,
            run=_noop,
        )
    )


def test_placeholders_preserve_phase1_model_names():
    reg = Registry()
    register_time_handlers(reg)
    register_calc_handlers(reg)
    register_placeholders(reg)
    names = {reg.model_name(h) for h in reg.agent_tools_for_profile("core")}
    assert {
        "get_time",
        "add",
        "search_files",
        "set_reminder",
        "get_date",
        "calc",
    } <= names
