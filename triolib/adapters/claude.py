import json

from triolib.config import MAX_TOKENS
from triolib.usage import Usage
from .base import (Adapter, JobSpec, ParseState, as_int, dash_safe, checked_session_id,
                   structured_answer)


def _usage(u: dict) -> Usage:
    fresh = as_int(u.get("input_tokens")) + as_int(u.get("cache_creation_input_tokens"))
    return Usage(min(fresh, MAX_TOKENS), as_int(u.get("cache_read_input_tokens")),
                 as_int(u.get("output_tokens")))


class ClaudeAdapter(Adapter):
    name = "claude"
    cumulative = False

    def command(self, bin: str, spec: JobSpec) -> "list[str]":
        cmd = [bin, "-p", dash_safe(spec.prompt), "--output-format", "stream-json",
               "--verbose", "--effort", spec.tier, "--permission-mode",
               "plan" if spec.read_only else "auto"]
        if not spec.skills:
            cmd.append("--disable-slash-commands")
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.session_id:
            cmd += ["--resume", spec.session_id]
        if spec.schema is not None:
            cmd += ["--json-schema", json.dumps(spec.schema)]
        return cmd

    def handle(self, state: ParseState, event: dict) -> None:
        kind = event.get("type")
        if isinstance(event.get("session_id"), str) and kind in ("system", "result"):
            state.session_id = checked_session_id(event["session_id"])
        if kind == "assistant":
            message = event.get("message")
            if not isinstance(message, dict):
                return
            content = message.get("content")
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "text" \
                        and isinstance(block.get("text"), str):
                    state.text = block["text"]
            if isinstance(message.get("usage"), dict):
                seen = state.scratch.setdefault("messages", {})
                seen[str(message.get("id"))] = _usage(message["usage"])
                state.usage = sum(seen.values(), Usage())
        elif kind == "result":
            state.finished = True
            if isinstance(event.get("usage"), dict):
                # never below what was metered live: an empty or partial usage is no reason
                state.usage = state.usage.at_least(_usage(event["usage"]))
            if isinstance(event.get("result"), str):
                state.text = event["result"]
            if isinstance(event.get("structured_output"), dict):
                state.structured = structured_answer(event["structured_output"])
            if event.get("is_error"):
                state.error = state.text or str(event.get("subtype") or "claude reported an error")
