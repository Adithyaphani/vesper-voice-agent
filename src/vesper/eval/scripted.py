"""A scripted chat model for eval cases that set `context.model_script`.

Each model call hands out the next token of the script:
    ask:<question>            call ask_user
    tool:<name>:<json args>   call a tool
    bad_args                  call `add` with arguments of the wrong type
    say:<text>                a plain reply (anything else is treated as `say:`)
When the script runs out it replies "ok", so a case always ends."""

import json

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult


def _call(name: str, args: dict, n: int) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": f"s{n}", "type": "tool_call"}],
    )


def parse(token: str, n: int) -> AIMessage:
    if token == "bad_args":
        return _call("add", {"a": "not a number", "b": None}, n)
    if token.startswith("ask:"):
        return _call("ask_user", {"question": token[4:]}, n)
    if token.startswith("tool:"):
        _, name, args = token.split(":", 2)
        return _call(name, json.loads(args or "{}"), n)
    return AIMessage(content=token.removeprefix("say:"))


from pydantic import Field


class ScriptedModel(BaseChatModel):
    script: list = Field(default_factory=list)
    calls: int = 0
    seen_messages: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kw):
        return self

    def last_input_text(self) -> str:
        if not self.seen_messages:
            return ""
        parts = []
        for m in self.seen_messages[-1]:
            content = getattr(m, "content", "")
            parts.append(content if isinstance(content, str) else str(content))
        return "\n".join(parts)

    def _next(self) -> AIMessage:
        n = self.calls
        self.calls += 1
        return (
            parse(str(self.script[n]), n)
            if n < len(self.script)
            else AIMessage(content="ok")
        )

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        self.seen_messages.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self._next())])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kw):
        return self._generate(messages)

    async def _astream(self, messages, stop=None, run_manager=None, **kw):
        self.seen_messages.append(list(messages))
        msg = self._next()
        if msg.tool_calls:
            chunks = [
                {
                    "name": c["name"],
                    "args": json.dumps(c["args"]),
                    "id": c["id"],
                    "index": i,
                }
                for i, c in enumerate(msg.tool_calls)
            ]
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="", tool_call_chunks=chunks)
            )
        else:
            yield ChatGenerationChunk(message=AIMessageChunk(content=msg.content))
