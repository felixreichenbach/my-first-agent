"""The agent loop. This file is the point of the whole project.

    while not done:
        response = model(messages, tools)
        if the model asked for tools: run them, append the results, continue
        else: the model is finished -- return its answer
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import anthropic  # type: ignore[reportMissingImports]

from observability import Observability, Run
from tools import Tool, ToolError, truncate


class AgentError(Exception):
    """The run failed in a way the model cannot recover from (e.g. the API is down)."""


@dataclass
class RunResult:
    answer: str
    finished: bool          # False if we stopped because we hit the iteration cap
    iterations: int
    input_tokens: int
    output_tokens: int


def blocked_message(verdict: Any) -> str:
    detail = f" ({verdict.reason})" if verdict.reason else ""
    return f"I can't help with that request: it was blocked by a guard rule{detail}."


def run_agent(
    client: anthropic.Anthropic,
    task: str,
    registry: dict[str, Tool],
    *,
    model: str,
    system: str,
    max_iterations: int = 10,
    history: list[dict[str, Any]] | None = None,
    on_event: Callable[[dict[str, Any]], None] = lambda event: None,
    obs: Observability | None = None,
    conversation_id: str = "",
) -> RunResult:
    """Run the loop. `history` is earlier chat turns (plain user/assistant text), if any.

    Progress is reported through `on_event` so the CLI can print it and the web
    API can stream it; the loop itself does no I/O. `obs` records generations and tool
    calls for Grafana Agent Observability; it is a pass-through when not configured.
    """
    run = (obs or Observability()).start_run(conversation_id=conversation_id, model=model)
    # One parent span per run, so the guard check, model calls and tools share a trace.
    with run.scope():
        return _run_loop(client, run, task, registry, model=model, system=system,
                         max_iterations=max_iterations, history=history, on_event=on_event)


def _run_loop(
    client: anthropic.Anthropic,
    run: Run,
    task: str,
    registry: dict[str, Tool],
    *,
    model: str,
    system: str,
    max_iterations: int,
    history: list[dict[str, Any]] | None,
    on_event: Callable[[dict[str, Any]], None],
) -> RunResult:
    messages: list[dict[str, Any]] = [*(history or []), {"role": "user", "content": task}]
    tool_defs = [t.definition() for t in registry.values()]
    in_tok = out_tok = 0

    # Preflight guards check what the user sent, once, before any model call. A deny never reaches the model.
    verdict = run.preflight(system, messages)
    if verdict.denied:
        return RunResult(blocked_message(verdict), True, 0, 0, 0)
    if verdict.messages is not None:
        messages = verdict.messages  # a guard rewrote the input (e.g. redacted it): use that, not the original
    if verdict.system is not None:
        system = verdict.system

    for iteration in range(1, max_iterations + 1):
        on_event({"type": "iteration", "n": iteration})

        # 1. Ask the model what to do next. The SDK retries transient
        #    errors (429/5xx/network) with backoff; we only see the final failure.
        request = dict(model=model, max_tokens=2048, system=system,
                       messages=list(messages), tools=tool_defs)
        try:
            response = run.create_message(client, request, iteration)
        except anthropic.APIError as exc:
            raise AgentError(f"model API call failed: {exc}") from exc
        in_tok += response.usage.input_tokens
        out_tok += response.usage.output_tokens

        # Remember what the model said: the API is stateless, so we resend the whole history.
        messages.append({"role": "assistant", "content": response.content})

        for block in response.content:
            if block.type == "text" and block.text.strip():
                on_event({"type": "model_text", "text": block.text.strip()})

        # 2. No tool requests -> the model is done.
        tool_calls = [b for b in response.content if b.type == "tool_use"]
        if not tool_calls:
            answer = "".join(b.text for b in response.content if b.type == "text")
            if response.stop_reason == "max_tokens":
                answer += "\n[warning: answer was cut off by the token limit]"
            return RunResult(answer, True, iteration, in_tok, out_tok)

        # 3. Guards see the tool calls before anything runs. A deny means none of them run.
        verdict = run.postflight(system, messages, response)
        if verdict.denied:
            return RunResult(blocked_message(verdict), True, iteration, in_tok, out_tok)

        # 4. Run every requested tool and send all results back in ONE user message.
        results = [_run_tool(call, registry, on_event, run) for call in tool_calls]
        messages.append({"role": "user", "content": results})

    # Safety net: never loop forever (and never spend unbounded money).
    return RunResult(
        f"Stopped after {max_iterations} iterations without a final answer.",
        False, max_iterations, in_tok, out_tok,
    )


def _run_tool(call: Any, registry: dict[str, Tool], on_event: Callable[[dict[str, Any]], None],
              run: Run) -> dict[str, Any]:
    """Execute one tool call. Errors become results the model can read, not crashes."""
    on_event({"type": "tool_call", "name": call.name, "input": call.input})

    is_error = False
    tool = registry.get(call.name)
    skill_name = call.input.get("name", "") if call.name == "load_skill" and isinstance(call.input, dict) else ""
    with run.tool_execution(call.name, call.id, skill_name=skill_name if isinstance(skill_name, str) else "") as rec:
        try:
            if tool is None:
                raise ToolError(f"unknown tool {call.name!r}; available: {', '.join(registry)}")
            output = truncate(str(tool.func(**call.input)))
        except ToolError as exc:
            is_error, output = True, f"Error: {exc}"
        except TypeError as exc:  # model sent arguments that don't match the schema
            is_error, output = True, f"Error: bad arguments for {call.name}: {exc}"
        except Exception as exc:  # a bug in a tool must not kill the run
            is_error, output = True, f"Error: tool {call.name} failed: {exc}"
        rec.finish(call.input, output, is_error)

    on_event({"type": "tool_result", "name": call.name, "output": output, "is_error": is_error})
    return {"type": "tool_result", "tool_use_id": call.id, "content": output, "is_error": is_error}
