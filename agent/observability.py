"""Grafana Agent Observability wiring.

Off unless AGENTO11Y_ENDPOINT is set, in which case every method here is a plain
pass-through and the agent behaves exactly as it does without telemetry. When on,
a failure in recording is logged and swallowed: observability must never break a run.

Two independent channels, both configured only through environment variables:
  * generations, tool executions and workflow steps -> AGENTO11Y_* via the agento11y SDK
  * OTel traces and metrics                         -> OTEL_EXPORTER_OTLP_*

A run is a graph of workflow steps, which Grafana draws in the conversation's Workflow tab:

    guard -> decide(1) -> guard -> tool:calculator -> decide(2)

The first `guard` step is the preflight check on the user's input, the second the postflight check
on the tool calls the model asked for. Each `decide` step is linked to the generation (model call)
it wraps; each tool step has the postflight guard (or, with guards off, the `decide` step that
requested it) as its parent, and the next `decide` has the tool steps as parents.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

log = logging.getLogger("observability")

AGENT_NAME = "my-first-agent"
FRAMEWORK = "custom"  # a hand-written loop: no framework adapter fills the steps in for us


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _NoopToolRecorder:
    def finish(self, arguments: dict[str, Any], output: str, is_error: bool) -> None:
        pass


@dataclass
class Verdict:
    """What a guard decided about a request. The default is "allow, unchanged"."""

    denied: bool = False
    reason: str = ""
    rule_id: str = ""
    messages: list[dict[str, Any]] | None = None  # set when a guard rewrote the input
    system: str | None = None


class Run:
    """Disabled implementation: calls straight through, records nothing."""

    @contextlib.contextmanager
    def scope(self) -> Iterator[None]:
        yield

    def preflight(self, system: str, messages: list[dict[str, Any]]) -> Verdict:
        return Verdict()

    def postflight(self, system: str, messages: list[dict[str, Any]], response: Any) -> Verdict:
        return Verdict()

    def create_message(self, client: Any, request: dict[str, Any], iteration: int) -> Any:
        return client.messages.create(**request)

    @contextlib.contextmanager
    def tool_execution(self, name: str, call_id: str, skill_name: str = "") -> Iterator[_NoopToolRecorder]:
        yield _NoopToolRecorder()


class Observability:
    """Disabled implementation. `ActiveObservability` below does the real work."""

    enabled = False

    def start_run(self, conversation_id: str = "", model: str = "") -> Run:
        return Run()

    def shutdown(self) -> None:
        pass


class _RecorderCapturingClient:
    """Wraps the SDK client so we can read the generation id back from the recorder.

    The Anthropic wrapper only needs `start_generation`, and does not return the recorder or the
    generation id. We need the id to link a workflow step to the generation it contains.
    """

    def __init__(self, inner: Any, parent_generation_ids: list[str] | None = None) -> None:
        self._inner = inner
        self._parents = list(parent_generation_ids or [])
        self.recorder: Any = None

    def start_generation(self, start: Any) -> Any:
        # The wrapper does not expose parent links, so set them on the start record here.
        if self._parents and not start.parent_generation_ids:
            start.parent_generation_ids = list(self._parents)
        self.recorder = self._inner.start_generation(start)
        return self.recorder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ToolRecorder:
    def __init__(self, recorder: Any, tool_end: Any) -> None:
        self._recorder, self._tool_end = recorder, tool_end
        self.is_error = False
        self.output_chars = 0

    def finish(self, arguments: dict[str, Any], output: str, is_error: bool) -> None:
        self.is_error, self.output_chars = is_error, len(output)
        try:
            if is_error:
                self._recorder.set_exec_error(RuntimeError(output))
            else:
                self._recorder.set_result(self._tool_end(arguments=arguments, result=output))
        except Exception as exc:  # telemetry must never break the run
            log.warning("observability: recording tool result failed: %s", exc)


class ActiveRun(Run):
    def __init__(self, obs: "ActiveObservability", conversation_id: str, model: str) -> None:
        self._obs, self._conversation_id, self._model = obs, conversation_id, model
        self._decide_step_id = ""            # the decide step whose tools are running now
        self._gate_step_id = ""              # the postflight guard step for those tools, if one ran
        self._last_generation_id = ""        # the previous model call of this run: parent of the next one
        self._tool_step_ids: list[str] = []  # tool steps since that decide: parents of the next one

    def _enqueue_step(self, **fields: Any) -> str:
        from agento11y import WorkflowStep

        step_id = f"wfs_{uuid.uuid4().hex[:16]}"
        try:
            self._obs.client.enqueue_workflow_step(WorkflowStep(
                id=step_id, conversation_id=self._conversation_id, framework=FRAMEWORK,
                agent_name=AGENT_NAME, agent_version=self._obs.version,
                tags={"entrypoint": self._obs.entrypoint}, **fields,
            ))
        except Exception as exc:
            log.warning("observability: recording workflow step failed: %s", exc)
        return step_id

    def _record_guard_step(self, started: datetime, outcome: str, rules: list[str], *, phase: str = "preflight",
                           tool_calls: list[str] | None = None, fail_open: bool | None = None) -> None:
        """A `guard` step in the run graph, so it shows where each check sat.

        Preflight sits ahead of the first `decide`; postflight sits between a `decide` and the tools it
        requested. Only metadata (outcome, rule ids, timing, tool names): never the text that was
        checked or rewritten. Server-side denials are not recorded here; Agent Observability writes
        its own "Guard: <rule>" step for those.
        """
        completed = _now()
        output: dict[str, Any] = {"outcome": outcome, "rules": rules,
                                  "latency_ms": int((completed - started).total_seconds() * 1000)}
        if fail_open is not None:
            output["fail_open"] = fail_open
        input_state: dict[str, Any] = {"phase": phase}
        if tool_calls is not None:
            input_state["tool_calls"] = tool_calls
        postflight = phase == "postflight"
        step_id = self._enqueue_step(
            step_name="guard", started_at=started, completed_at=completed,
            error="guard check failed" if outcome == "error" else "",
            input_state=input_state, output_state=output,
            parent_step_ids=[self._decide_step_id] if postflight and self._decide_step_id else [],
        )
        if postflight:
            self._gate_step_id = step_id     # parent of the tool steps that follow
        else:
            self._tool_step_ids = [step_id]  # parent of the first decide step

    def _guard_enabled(self, phase: str) -> bool:
        config = self._obs.client.hooks_config
        return bool(config.enabled and phase in (config.phases or ["preflight"]))

    def _guard_context(self) -> Any:
        from agento11y import HookContext, HookModel

        return HookContext(
            agent_name=AGENT_NAME, agent_version=self._obs.version,
            model=HookModel(provider="anthropic", name=self._model),
            conversation_id=self._conversation_id, tags={"entrypoint": self._obs.entrypoint},
        )

    def _guard_failed(self, started: datetime, phase: str, exc: Exception,
                      tool_calls: list[str] | None = None) -> Verdict:
        """The evaluator could not be reached: follow the fail_open setting."""
        fail_open = self._obs.client.hooks_config.fail_open
        self._record_guard_step(started, "error", [], phase=phase, tool_calls=tool_calls, fail_open=fail_open)
        if fail_open:
            log.warning("observability: %s guard check failed, allowing: %s", phase, exc)
            return Verdict()
        log.warning("observability: %s guard check failed, blocking: %s", phase, exc)
        return Verdict(denied=True, reason="the guard service could not be reached")

    @contextlib.contextmanager
    def scope(self) -> Iterator[None]:
        """One parent span around the whole run.

        Without it the guard check, each model call and each tool execution start separate traces,
        so nothing connects a guard decision to the generation it allowed. With it they share a
        trace: the guard request carries this span's trace and span id (the SDK reads the active
        span), and generations and tool executions become its children. No gen_ai.operation.name:
        the UI would classify an unrecognized value as `unknown`.
        """
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(self._obs.tracer.start_as_current_span(f"{AGENT_NAME} run", attributes={
                "gen_ai.conversation.id": self._conversation_id,
                "gen_ai.agent.name": AGENT_NAME,
                "gen_ai.agent.version": self._obs.version,
            }))
        except Exception as exc:  # tracing must never stop a run
            log.warning("observability: starting the run span failed: %s", exc)
        with stack:  # ends the span; an exception from the run is recorded on it and re-raised
            yield

    def preflight(self, system: str, messages: list[dict[str, Any]]) -> Verdict:
        """Ask Agent Observability's guard rules whether this input may go to the model.

        Recording a generation does not run a guard: the SDK only evaluates rules when we call
        evaluate_hook before the model call. Only plain-text turns are sent (that is all a user
        types); a guard that rewrites the input comes back as `Verdict.messages`.
        """
        from agento11y import (HookEvaluateRequest, HookInput, HookPhase, Message, MessageRole,
                               hook_denied_from_response, text_part)

        client = self._obs.client
        started = _now()
        try:
            if not self._guard_enabled("preflight"):
                return Verdict()
            roles = {"user": MessageRole.USER, "assistant": MessageRole.ASSISTANT}
            sdk_messages = [Message(role=roles[m["role"]], parts=[text_part(str(m["content"]))])
                            for m in messages if m["role"] in roles and isinstance(m["content"], str)]
            last = messages[-1]["content"] if messages and isinstance(messages[-1]["content"], str) else ""
            response = client.evaluate_hook(HookEvaluateRequest(
                phase=HookPhase.PREFLIGHT.value, context=self._guard_context(),
                input=HookInput(messages=sdk_messages, system_prompt=system, conversation_preview=last[:200]),
            ))
        except Exception as exc:  # the evaluator being down follows the fail_open setting
            return self._guard_failed(started, "preflight", exc)

        denied = hook_denied_from_response(response)
        if denied is not None:
            return Verdict(denied=True, reason=response.reason, rule_id=response.rule_id)
        rules = sorted({e.rule_id for e in response.evaluations if e.rule_id})
        changed = response.transformed_input
        if changed is None:
            self._record_guard_step(started, "allow", rules)
            return Verdict()
        rewritten = [{"role": m.role.value, "content": "".join(p.text for p in m.parts if p.text)}
                     for m in changed.messages if m.role in (MessageRole.USER, MessageRole.ASSISTANT)]
        sent = [{"role": m["role"], "content": m["content"]} for m in messages
                if m["role"] in roles and isinstance(m["content"], str)]
        # A guard may hand back the input unchanged; only a real difference counts as a redaction.
        self._record_guard_step(started, "redacted" if rewritten and rewritten != sent else "allow", rules)
        return Verdict(messages=rewritten or None, system=changed.system_prompt or None)

    def postflight(self, system: str, messages: list[dict[str, Any]], response: Any) -> Verdict:
        """Ask the guard rules whether the tool calls the model just proposed may run.

        Preflight only sees what the user sent. A rule on tool calls (block a tool, require approval)
        is a postflight rule, evaluated only when we send the model's answer here, so the loop calls
        this after any response that asks for tools. On deny the tools must not run. A guard's
        rewrite of the output is not applied: only allow or deny is acted on.
        """
        from agento11y import (HookEvaluateRequest, HookInput, HookPhase, Message, MessageRole, ToolCall,
                               hook_denied_from_response, text_part, tool_call_part)

        client = self._obs.client
        started = _now()
        names = [b.name for b in response.content if getattr(b, "type", "") == "tool_use"]
        try:
            if not self._guard_enabled("postflight"):
                return Verdict()
            roles = {"user": MessageRole.USER, "assistant": MessageRole.ASSISTANT}
            sdk_messages = [Message(role=roles[m["role"]], parts=[text_part(str(m["content"]))])
                            for m in messages if m["role"] in roles and isinstance(m["content"], str)]
            parts = []
            for block in response.content:
                if block.type == "text" and block.text.strip():
                    parts.append(text_part(block.text))
                elif block.type == "tool_use":
                    parts.append(tool_call_part(ToolCall(name=block.name, id=block.id,
                                                         input_json=json.dumps(block.input).encode())))
            last = next((m["content"] for m in reversed(messages)
                         if m["role"] == "user" and isinstance(m["content"], str)), "")
            result = client.evaluate_hook(HookEvaluateRequest(
                phase=HookPhase.POSTFLIGHT.value, context=self._guard_context(),
                input=HookInput(messages=sdk_messages, system_prompt=system, conversation_preview=last[:200],
                                output=[Message(role=MessageRole.ASSISTANT, parts=parts)]),
            ))
        except Exception as exc:
            return self._guard_failed(started, "postflight", exc, names)

        if hook_denied_from_response(result) is not None:
            return Verdict(denied=True, reason=result.reason, rule_id=result.rule_id)
        rules = sorted({e.rule_id for e in result.evaluations if e.rule_id})
        self._record_guard_step(started, "allow", rules, phase="postflight", tool_calls=names)
        return Verdict()

    def create_message(self, client: Any, request: dict[str, Any], iteration: int) -> Any:
        from agento11y_anthropic import AnthropicOptions
        from agento11y_anthropic import messages as anthropic_messages

        captured: dict[str, Any] = {}

        def call_model(req: dict[str, Any]) -> Any:
            captured["response"] = client.messages.create(**req)
            return captured["response"]

        proxy = _RecorderCapturingClient(self._obs.client, [self._last_generation_id] if self._last_generation_id else [])
        options = AnthropicOptions(
            conversation_id=self._conversation_id, agent_name=AGENT_NAME, agent_version=self._obs.version,
            tags={"entrypoint": self._obs.entrypoint},
        )
        started, error = _now(), ""
        try:
            return anthropic_messages.create(proxy, request, call_model, options)
        except Exception as exc:
            if "response" in captured:
                # The model answered; only recording failed (the SDK re-raises its own errors).
                log.warning("observability: recording generation failed: %s", exc)
                return captured["response"]
            error = type(exc).__name__  # the model call itself failed: let the loop handle it
            raise
        finally:
            self._record_decide_step(proxy, captured.get("response"), iteration, started, error)

    def _record_decide_step(self, proxy: _RecorderCapturingClient, response: Any, iteration: int,
                            started: datetime, error: str) -> None:
        generation_ids: list[str] = []
        try:
            generation = proxy.recorder.last_generation if proxy.recorder is not None else None
            if generation is not None and generation.id:
                generation_ids = [generation.id]
                self._last_generation_id = generation.id
        except Exception as exc:
            log.warning("observability: could not read generation id: %s", exc)

        tool_calls = [b.name for b in getattr(response, "content", []) if getattr(b, "type", "") == "tool_use"]
        # Only metadata in the step state (no prompt or tool content): same default as the generations.
        self._decide_step_id = self._enqueue_step(
            step_name="decide", started_at=started, completed_at=_now(), error=error,
            input_state={"iteration": iteration},
            output_state={"stop_reason": str(getattr(response, "stop_reason", "")), "tool_calls": tool_calls},
            linked_generation_ids=generation_ids, parent_step_ids=list(self._tool_step_ids),
        )
        self._tool_step_ids = []
        self._gate_step_id = ""

    @contextlib.contextmanager
    def tool_execution(self, name: str, call_id: str, skill_name: str = "") -> Iterator[Any]:
        from agento11y import ToolExecutionEnd, ToolExecutionKind, ToolExecutionStart

        # A skill load is reported as such so Grafana's Skills page can count it. The SDK never
        # infers the kind from the tool name, so we say it explicitly.
        skill = {"execution_kind": ToolExecutionKind.LOAD_SKILL, "skill_name": skill_name} if skill_name else {}

        started = _now()
        try:
            recorder = self._obs.client.start_tool_execution(ToolExecutionStart(
                tool_name=name, tool_call_id=call_id, conversation_id=self._conversation_id,
                agent_name=AGENT_NAME, agent_version=self._obs.version,
                request_model=self._model, request_provider="anthropic", **skill,
            ))
        except Exception as exc:
            log.warning("observability: starting tool execution failed: %s", exc)
            recorder = None
        tool = _ToolRecorder(recorder, ToolExecutionEnd) if recorder is not None else _NoopToolRecorder()
        try:
            yield tool
        finally:
            if recorder is not None:
                try:
                    recorder.end()
                except Exception as exc:
                    log.warning("observability: ending tool execution failed: %s", exc)
            is_error = getattr(tool, "is_error", False)
            parent = self._gate_step_id or self._decide_step_id  # the postflight guard if one ran
            self._tool_step_ids.append(self._enqueue_step(
                step_name=f"tool:{name}", started_at=started, completed_at=_now(),
                error="tool returned an error" if is_error else "",
                input_state={"tool": name},
                output_state={"is_error": is_error, "output_chars": getattr(tool, "output_chars", 0)},
                parent_step_ids=[parent] if parent else [],
            ))


class ActiveObservability(Observability):
    enabled = True

    def __init__(self, client: Any, entrypoint: str, version: str, providers: tuple[Any, ...] = (),
                 tracer: Any = None) -> None:
        from opentelemetry import trace

        self.client, self.entrypoint, self.version = client, entrypoint, version
        self._providers = providers
        self.tracer = tracer or trace.get_tracer(AGENT_NAME)

    def start_run(self, conversation_id: str = "", model: str = "") -> Run:
        return ActiveRun(self, conversation_id or str(uuid.uuid4()), model)

    def shutdown(self) -> None:
        """Flush queued generations and steps, then the OTel providers, before the process exits."""
        try:
            self.client.shutdown()
        except Exception as exc:
            log.warning("observability: client shutdown failed: %s", exc)
        for provider in self._providers:
            try:
                provider.force_flush()
                provider.shutdown()
            except Exception as exc:
                log.warning("observability: provider shutdown failed: %s", exc)


def _env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value not in ("0", "false", "no", "off")


def normalize_otlp_headers(value: str) -> str:
    """Accept OTEL_EXPORTER_OTLP_HEADERS as Grafana's UI prints it.

    The UI gives `Authorization=Basic <base64>` with a literal space, but the OTel SDK requires
    URL-encoded values and silently drops a header containing a raw space (the OTLP export then
    fails with a 401). Encode spaces so the value can be pasted unchanged.
    """
    pairs = []
    for pair in value.strip().strip("'\"").split(","):
        key, sep, val = pair.partition("=")
        pairs.append(f"{key.strip()}{sep}{val.strip().replace(' ', '%20')}")
    return ",".join(pairs)


def agent_version(system_prompt: str = "") -> str:
    """AGENT_VERSION (default 0.1.0) plus a short hash of the system prompt: `0.1.0+a3f9c2d1`.

    Grafana tells versions apart only by this string, so a prompt edit that left it unchanged would
    be invisible in the per-version charts. Same prompt, same version; any edit, a new one.
    """
    base = os.getenv("AGENT_VERSION", "").strip() or "0.1.0"
    if not system_prompt:
        return base
    return f"{base}+{hashlib.sha256(system_prompt.encode('utf-8')).hexdigest()[:8]}"


def setup_observability(entrypoint: str, system_prompt: str = "") -> Observability:
    """Return an active instance if AGENTO11Y_ENDPOINT is set, else a disabled one.

    `system_prompt` is the full text the model receives (skills included); it sets the agent version.
    """
    if not os.getenv("AGENTO11Y_ENDPOINT"):
        print("observability: disabled (set AGENTO11Y_ENDPOINT to enable)", file=sys.stderr)
        return Observability()

    if os.getenv("OTEL_EXPORTER_OTLP_HEADERS"):
        os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = normalize_otlp_headers(os.environ["OTEL_EXPORTER_OTLP_HEADERS"])

    try:
        from agento11y import Client, ClientConfig, HooksConfig
        from opentelemetry import metrics, trace
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        # Without these providers the SDK's spans and metrics go to a no-op and are lost silently.
        # Both must exist before the Client is built. Endpoint and auth come from OTEL_EXPORTER_OTLP_*.
        resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", AGENT_NAME)})
        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(tracer_provider)
        meter_provider = MeterProvider(resource=resource,
                                       metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())])
        metrics.set_meter_provider(meter_provider)

        version = agent_version(system_prompt)
        # Guards are on by default when observability is: the SDK ships with them off, which is why a
        # configured guard rule never fired. Fail-open (default) lets a request through if the guard
        # service is unreachable; set AGENTO11Y_GUARDS_FAIL_OPEN=false to block instead.
        # Both phases: the SDK only evaluates the phases listed here and defaults to preflight alone,
        # which silently allows every tool call (a rule on tool calls is a postflight rule).
        hooks = HooksConfig(enabled=_env_flag("AGENTO11Y_GUARDS_ENABLED", True),
                            phases=["preflight", "postflight"],
                            fail_open=_env_flag("AGENTO11Y_GUARDS_FAIL_OPEN", True))
        client = Client(ClientConfig(agent_name=AGENT_NAME, agent_version=version, hooks=hooks,
                                     tags={"entrypoint": entrypoint}))
    except Exception as exc:  # a misconfiguration must not stop the agent from running
        print(f"observability: disabled, setup failed: {exc}", file=sys.stderr)
        return Observability()

    print(f"observability: enabled ({entrypoint}, version {version})", file=sys.stderr)
    return ActiveObservability(client, entrypoint, version, (tracer_provider, meter_provider))
