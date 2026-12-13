import json

from triolib.answer_format import format_note
from triolib.usage import Usage
from .base import (Adapter, JobSpec, ParseState, as_int, dash_safe, checked_session_id,
                   without_lone_surrogates)


class CodexAdapter(Adapter):
    name = "codex"
    top_tier = "max"
    prompt_format = True
    cumulative = True
    reports_at_end = True
    read_only_commands = True

    def command(self, bin: str, spec: JobSpec) -> "list[str]":
        mode = "read-only" if spec.read_only else "workspace-write"
        tail = ["-c", 'approval_policy="never"', "-c", f"model_reasoning_effort={spec.tier}"]
        if spec.session_id:
            cmd = [bin, "exec", "resume", spec.session_id, "--json", "--skip-git-repo-check",
                   "-c", f'sandbox_mode="{mode}"'] + tail
        else:
            cmd = [bin, "exec", "--json", "--skip-git-repo-check", "-s", mode] + tail
        if spec.model:
            cmd += ["-m", spec.model]
        prompt = spec.prompt
        if spec.schema is not None:
            prompt += "\n\n" + format_note(spec.schema)
        return cmd + [dash_safe(prompt)]

    def handle(self, state: ParseState, event: dict) -> None:
        kind = event.get("type")
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            state.session_id = checked_session_id(event["thread_id"])
        elif kind == "item.completed":
            item = event.get("item")
            if (isinstance(item, dict) and item.get("type") == "agent_message"
                    and isinstance(item.get("text"), str)):
                state.text = item["text"]
                try:
                    parsed = json.loads(state.text)
                except (ValueError, RecursionError):
                    parsed = None
                # the answer's own JSON may hold a lone surrogate escape too
                state.structured = without_lone_surrogates(parsed) \
                    if isinstance(parsed, dict) else None
        elif kind == "turn.completed":
            state.finished = True
            if state.text.strip():   # an answer after an error: the error was recovered from
                state.error = None
            u = event.get("usage")
            if isinstance(u, dict):
                state.usage_reported = True
                cached = as_int(u.get("cached_input_tokens"))
                state.usage = Usage(max(0, as_int(u.get("input_tokens")) - cached),
                                    cached, as_int(u.get("output_tokens")))
        elif kind == "turn.failed":
            err = event.get("error")
            state.error = str(err.get("message")) if isinstance(err, dict) and err.get("message") \
                else "codex turn failed"
        elif kind == "error":
            state.error = str(event.get("message") or "codex reported an error")
