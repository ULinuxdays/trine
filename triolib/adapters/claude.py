import json
from types import MappingProxyType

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
    top_tier = "max"
    env = MappingProxyType({"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"})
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
        if kind == "assistant" or (kind == "system" and event.get("subtype") == "init"):
            state.finished = False
        if kind == "system" and isinstance(event.get("session_id"), str):
            state.scratch["session"] = checked_session_id(event["session_id"])
            if not state.result_count:
                state.session_id = state.scratch["session"]
        if kind == "assistant":
            message = event.get("message")
            if not isinstance(message, dict):
                return
            if not state.scratch.get("result_has_text"):
                content = message.get("content")
                for block in content if isinstance(content, list) else ():
                    if isinstance(block, dict) and block.get("type") == "text" \
                            and isinstance(block.get("text"), str):
                        state.text = block["text"]
            if isinstance(message.get("usage"), dict):
                seen = state.scratch.setdefault("messages", {})
                key = str(message.get("id"))
                seen[key] = _usage(message["usage"]).at_least(seen.get(key, Usage()))
                state.usage = state.scratch.get("banked", Usage()) + sum(seen.values(), Usage())
        elif kind == "result":
            state.finished = True
            state.result_count += 1
            # Each result covers only the messages since the previous result.
            live = sum(state.scratch.pop("messages", {}).values(), Usage())
            reported = _usage(event["usage"]) if isinstance(event.get("usage"), dict) else Usage()
            state.usage = state.scratch.get("banked", Usage()) + live.at_least(reported)
            state.scratch["banked"] = state.usage
            text = event.get("result")
            if not isinstance(text, str) or not text.strip():
                text = ""
            subtype = event.get("subtype")
            if event.get("is_error") or (isinstance(subtype, str) and subtype.startswith("error")):
                state.error = text or str(subtype or "claude reported an error")
                text = ""
            elif text:
                state.error = None
            state.scratch["result_has_text"] = bool(text)
            if not text and "answer" in state.scratch:
                state.text = state.scratch["answer"]
                return   # keep the last answer and its session and structured output
            if text:
                state.scratch["answer"] = text
            state.text = text
            if isinstance(event.get("session_id"), str):
                state.scratch["session"] = checked_session_id(event["session_id"])
            state.session_id = state.scratch.get("session", state.session_id)
            answer = event.get("structured_output")
            state.structured = structured_answer(answer) if isinstance(answer, dict) else None
