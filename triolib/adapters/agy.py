import json

from triolib.usage import Usage
from .base import (Adapter, JobSpec, ParseState, as_int, dash_safe, checked_session_id,
                   structured_answer)


class AgyAdapter(Adapter):
    name = "antigravity"
    top_tier = "high"
    cumulative = False
    read_only_note = ("This job cannot run shell commands or use tools that need approval: "
                      "one attempt ends the job with no answer. Read files instead, and say "
                      "what you could not check.")

    def command(self, bin: str, spec: JobSpec) -> "list[str]":
        cmd = [bin, "-p", dash_safe(spec.prompt), "--output-format", "stream-json",
               "--effort", spec.tier, "--mode", "plan" if spec.read_only else "auto"]
        if not spec.skills:
            cmd.append("--disable-slash-commands")
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.session_id:
            cmd += ["--conversation", spec.session_id]
        if spec.schema is not None:
            cmd += ["--json-schema", json.dumps(spec.schema)]
        return cmd

    def handle(self, state: ParseState, event: dict) -> None:
        kind = event.get("event")
        if kind == "init":
            if isinstance(event.get("conversation_id"), str):
                state.session_id = checked_session_id(event["conversation_id"])
        elif kind == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "agent_response":
                self._agent_step(state, step)
        elif kind == "result":
            result = event.get("result")
            if not isinstance(result, dict):
                return
            state.finished = True
            if isinstance(result.get("response"), str):
                state.text = result["response"].strip()
            if isinstance(result.get("structured_output"), dict):
                state.structured = structured_answer(result["structured_output"])
            if result.get("status") != "SUCCESS":
                state.error = f"antigravity ended with status {result.get('status')}"
            detail = result.get("error")
            if result.get("status") == "ERROR" and isinstance(detail, str):
                clean = "".join(c for c in detail if c.isprintable()).strip()
                if clean:
                    state.error = "antigravity: " + clean[:300]
            response = result.get("response")
            answered = (isinstance(response, str) and response.strip()) \
                or isinstance(result.get("structured_output"), dict)
            denied = _denied(result.get("denied_actions"))
            state.denied = [] if answered else denied

    @staticmethod
    def _agent_step(state: ParseState, step: dict) -> None:
        index = step.get("step_index")
        if "text" not in state.scratch or state.scratch.get("step") != index:
            state.scratch["step"] = index
            state.scratch["text"] = ""
        delta = step.get("text_delta")
        if isinstance(delta, str):
            state.scratch["text"] += delta
            state.text = state.scratch["text"].strip()
        u = step.get("usage")
        if step.get("state") == "DONE" and isinstance(u, dict):
            state.usage += Usage(as_int(u.get("input_tokens")),
                                 as_int(u.get("cache_read_tokens")),
                                 as_int(u.get("output_tokens")))


def _denied(actions) -> "list[str]":
    """The names of the refused actions, each once, in order."""
    names = []
    for entry in actions if isinstance(actions, list) else []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("action")
        if not isinstance(name, str):
            name = entry.get("display_name")
        if isinstance(name, str) and name not in names:
            names.append(name)
    return names
