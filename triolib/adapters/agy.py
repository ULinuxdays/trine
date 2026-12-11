import json

from triolib.usage import Usage
from .base import Adapter, JobSpec, ParseState, as_int, dash_safe


class AgyAdapter(Adapter):
    name = "antigravity"
    live_usage = True
    cumulative = False
    read_only_note = ("This job cannot run shell commands or use tools that need approval: "
                      "one attempt ends the job with no answer. Read files instead, and say "
                      "what you could not check.")

    def command(self, bin: str, spec: JobSpec) -> "list[str]":
        cmd = [bin, "-p", dash_safe(spec.prompt), "--output-format", "stream-json",
               "--effort", spec.tier, "--mode", "plan" if spec.read_only else "auto"]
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
                state.session_id = event["conversation_id"]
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
                state.structured = result["structured_output"]
            if result.get("status") != "SUCCESS":
                state.error = f"antigravity ended with status {result.get('status')}"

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
