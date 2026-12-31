"""Observability tests: no network, a capturing exporter stands in for Grafana."""
import pytest
from agento11y import Client, ClientConfig
from agento11y.client import NoopGenerationExporter
from agento11y.errors import Agento11yError

import observability
from loop import run_agent
from observability import ActiveObservability, Observability, setup_observability
from test_loop import FakeClient, echo_registry, text, tool_use


class CapturingExporter(NoopGenerationExporter):
    def __init__(self):
        super().__init__()
        self.generations = []
        self.steps = []

    def export_generations(self, request):
        self.generations.extend(request.generations)
        return super().export_generations(request)

    def export_workflow_steps(self, request):
        self.steps.extend(request.workflow_steps)
        return super().export_workflow_steps(request)


@pytest.fixture
def active():
    exporter = CapturingExporter()
    client = Client(ClientConfig(generation_exporter=exporter, agent_name="my-first-agent", agent_version="9.9.9"))
    return ActiveObservability(client, "test", "9.9.9"), client, exporter


def test_disabled_without_endpoint(monkeypatch):
    monkeypatch.delenv("AGENTO11Y_ENDPOINT", raising=False)
    obs = setup_observability("cli")
    assert isinstance(obs, Observability) and not obs.enabled
    run = obs.start_run("conv", "model")
    fake = FakeClient([text("hi")])
    assert run.create_message(fake, {"messages": []}, 1).content[0].text == "hi"
    with run.tool_execution("t", "id") as rec:
        rec.finish({}, "out", False)  # no-op, must not raise
    obs.shutdown()


def test_setup_failure_falls_back_to_disabled(monkeypatch, capsys):
    monkeypatch.setenv("AGENTO11Y_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")  # no real exporters in a unit test
    monkeypatch.setattr("agento11y.Client", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    obs = setup_observability("cli")
    assert not obs.enabled and "setup failed" in capsys.readouterr().err


def test_full_run_is_recorded(active):
    obs, client, exporter = active
    fake = FakeClient([tool_use("echo", {"text": "hi"}), text("done")])
    result = run_agent(fake, "task", echo_registry(), model="fake-model", system="s",
                       obs=obs, conversation_id="conv-1")
    assert result.answer == "done" and result.finished
    client.flush()
    assert len(exporter.generations) == 2          # one generation per model call
    gen = exporter.generations[0]
    assert gen.conversation_id == "conv-1"
    assert gen.agent_name == "my-first-agent" and gen.agent_version == "9.9.9"
    assert gen.model.name == "fake-model"
    assert gen.usage.input_tokens == 10 and gen.usage.output_tokens == 5


def test_workflow_steps_form_a_linked_graph(active):
    """decide(1) -> tool:echo -> decide(2), each decide linked to its generation."""
    obs, client, exporter = active
    fake = FakeClient([tool_use("echo", {"text": "hi"}), text("done")])
    run_agent(fake, "task", echo_registry(), model="m", system="s", obs=obs, conversation_id="conv-2")
    client.flush()

    by_name = list(exporter.steps)
    assert [s.step_name for s in by_name] == ["decide", "tool:echo", "decide"]
    decide1, tool, decide2 = by_name

    assert decide1.parent_step_ids == []
    assert tool.parent_step_ids == [decide1.id]            # the tool runs because decide(1) asked for it
    assert decide2.parent_step_ids == [tool.id]            # the next decision follows the tool result
    assert all(s.conversation_id == "conv-2" and s.framework == "custom" for s in by_name)

    generation_ids = [g.id for g in exporter.generations]
    assert decide1.linked_generation_ids == [generation_ids[0]]
    assert decide2.linked_generation_ids == [generation_ids[1]]
    assert decide1.output_state["tool_calls"] == ["echo"] and decide1.output_state["stop_reason"] == "tool_use"
    assert decide2.output_state["tool_calls"] == [] and decide2.output_state["stop_reason"] == "end_turn"
    assert tool.output_state == {"is_error": False, "output_chars": len("HI")}


def test_each_model_call_points_at_the_previous_one_in_the_same_run(active):
    obs, client, exporter = active
    fake = FakeClient([tool_use("echo", {"text": "hi"}), tool_use("echo", {"text": "yo"}), text("done")])
    run_agent(fake, "task", echo_registry(), model="m", system="s", obs=obs, conversation_id="conv-p")
    client.flush()
    first, second, third = exporter.generations
    assert first.parent_generation_ids == []
    assert second.parent_generation_ids == [first.id]
    assert third.parent_generation_ids == [second.id]


def test_a_new_run_does_not_link_to_the_previous_run(active):
    obs, client, exporter = active
    for conversation in ("conv-a", "conv-b"):
        run_agent(FakeClient([text("hi")]), "task", echo_registry(), model="m", system="s",
                  obs=obs, conversation_id=conversation)
    client.flush()
    assert [g.parent_generation_ids for g in exporter.generations] == [[], []]


def test_parallel_tools_fan_in_to_the_next_decision(active):
    from anthropic.types import ToolUseBlock
    from test_loop import msg

    obs, client, exporter = active
    two_tools = msg([ToolUseBlock(type="tool_use", id="a", name="echo", input={"text": "1"}),
                     ToolUseBlock(type="tool_use", id="b", name="echo", input={"text": "2"})], "tool_use")
    run_agent(FakeClient([two_tools, text("done")]), "task", echo_registry(), model="m", system="s", obs=obs)
    client.flush()
    decide1, tool_a, tool_b, decide2 = exporter.steps
    assert tool_a.parent_step_ids == tool_b.parent_step_ids == [decide1.id]
    assert sorted(decide2.parent_step_ids) == sorted([tool_a.id, tool_b.id])


def test_tool_error_is_marked_on_the_step(active):
    from tools import ToolError
    obs, client, exporter = active

    def boom(text):
        raise ToolError("secret detail")

    run_agent(FakeClient([tool_use("echo", {"text": "x"}), text("ok")]), "task", echo_registry(boom),
              model="m", system="s", obs=obs)
    client.flush()
    tool = [s for s in exporter.steps if s.step_name == "tool:echo"][0]
    assert tool.error == "tool returned an error"
    assert "secret detail" not in str(tool.output_state) + tool.error   # no tool content in step state


def test_recording_failure_does_not_break_the_run(active, monkeypatch):
    obs, _, _ = active

    def explode(client, request, call, options=None):
        call(request)  # the model answers...
        raise Agento11yError("enqueue failed")  # ...but recording it fails

    monkeypatch.setattr("agento11y_anthropic.messages.create", explode)
    result = run_agent(FakeClient([text("still fine")]), "task", echo_registry(), model="m", system="s", obs=obs)
    assert result.answer == "still fine"


def test_workflow_step_failure_does_not_break_the_run(active, monkeypatch):
    obs, client, _ = active
    monkeypatch.setattr(client, "enqueue_workflow_step", lambda step: (_ for _ in ()).throw(RuntimeError("nope")))
    result = run_agent(FakeClient([tool_use("echo", {"text": "x"}), text("fine")]), "task", echo_registry(),
                       model="m", system="s", obs=obs)
    assert result.answer == "fine"


def test_model_failure_still_propagates_and_is_recorded(active):
    import anthropic, httpx
    obs, client, exporter = active
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))
    with pytest.raises(Exception) as info:
        run_agent(FakeClient([err]), "task", echo_registry(), model="m", system="s", obs=obs)
    assert "model API call failed" in str(info.value)
    client.flush()
    assert [s.error for s in exporter.steps] == ["APIConnectionError"]


def test_unconfigured_module_is_importable():
    assert observability.AGENT_NAME == "my-first-agent"


@pytest.mark.parametrize("raw,expected", [
    ("Authorization=Basic MTIzNDo0NTY=", "Authorization=Basic%20MTIzNDo0NTY="),   # as printed by the Grafana UI
    ("'Authorization=Basic MTIzNDo0NTY='", "Authorization=Basic%20MTIzNDo0NTY="),  # quotes left in by a shell
    ("Authorization=Basic%20MTIzNDo0NTY=", "Authorization=Basic%20MTIzNDo0NTY="),  # already encoded: unchanged
    ("a=b c, d=e", "a=b%20c,d=e"),
])
def test_otlp_headers_are_normalized(raw, expected):
    assert observability.normalize_otlp_headers(raw) == expected


def test_normalized_header_is_accepted_by_the_otel_sdk():
    from opentelemetry.util.re import parse_env_headers
    headers = parse_env_headers(observability.normalize_otlp_headers("Authorization=Basic MTIzNDo0NTY="))
    assert headers == {"authorization": "Basic MTIzNDo0NTY="}


def _capture_tool_starts(client, monkeypatch):
    """Record every ToolExecutionStart, still passing it to the real SDK so it validates it."""
    starts, real = [], client.start_tool_execution

    def spy(start):
        starts.append(start)
        return real(start)

    monkeypatch.setattr(client, "start_tool_execution", spy)
    return starts


def test_load_skill_is_reported_as_a_skill_execution(active, monkeypatch):
    from agento11y import ToolExecutionKind
    from skills import Skill, skill_tool

    obs, client, exporter = active
    starts = _capture_tool_starts(client, monkeypatch)
    registry = {"load_skill": skill_tool({"alpha": Skill("alpha", "Use for alpha.", "Do A.")})}
    result = run_agent(FakeClient([tool_use("load_skill", {"name": "alpha"}), text("done")]), "task", registry,
                       model="m", system="s", obs=obs, conversation_id="conv-3")
    client.flush()
    assert result.finished
    (start,) = starts
    assert start.tool_name == "load_skill"
    assert start.execution_kind == ToolExecutionKind.LOAD_SKILL and start.skill_name == "alpha"


def test_ordinary_tools_are_not_reported_as_skills(active, monkeypatch):
    obs, client, _ = active
    starts = _capture_tool_starts(client, monkeypatch)
    run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("done")]), "task", echo_registry(),
              model="m", system="s", obs=obs)
    (start,) = starts
    assert start.execution_kind is None and start.skill_name == ""


def test_unknown_skill_name_still_reports_and_does_not_break_the_run(active, monkeypatch):
    from skills import Skill, skill_tool

    obs, client, _ = active
    starts = _capture_tool_starts(client, monkeypatch)
    registry = {"load_skill": skill_tool({"alpha": Skill("alpha", "d", "b")})}
    result = run_agent(FakeClient([tool_use("load_skill", {"name": "nope"}), text("ok")]), "task", registry,
                       model="m", system="s", obs=obs)
    assert result.finished and starts[0].skill_name == "nope"


# --- guards (Agent Observability hooks) --------------------------------------------------------

def _guarded(monkeypatch, response=None, error=None, fail_open=True, phases=("preflight", "postflight")):
    """An active run whose guard service is faked: returns `response`, or raises `error`.

    `response` may be a callable taking the request, to answer each phase differently."""
    from agento11y import HooksConfig

    exporter = CapturingExporter()
    client = Client(ClientConfig(generation_exporter=exporter, agent_name="my-first-agent", agent_version="9.9.9",
                                 hooks=HooksConfig(enabled=True, phases=list(phases), fail_open=fail_open)))
    calls = []

    def fake_evaluate(request, **kw):
        calls.append(request)
        if error is not None:
            raise error
        return response(request) if callable(response) else response

    monkeypatch.setattr(client, "evaluate_hook", fake_evaluate)
    obs = ActiveObservability(client, "test", "9.9.9")
    obs.exporter = exporter  # so tests can read back the recorded workflow steps
    return obs, calls


def _allow():
    from agento11y.hooks import HookEvaluateResponse
    return HookEvaluateResponse(action="allow")


def test_denied_request_never_reaches_the_model(monkeypatch):
    from agento11y.hooks import HookEvaluateResponse

    obs, calls = _guarded(monkeypatch, HookEvaluateResponse(action="deny", rule_id="email_input_block",
                                                            reason="email address in input"))
    fake = FakeClient([text("should never be used")])
    result = run_agent(fake, "I am Jane, jane@example.ch", echo_registry(), model="m", system="s",
                       obs=obs, conversation_id="conv-g")
    assert fake.requests == []                       # the model was not called
    assert result.finished and result.iterations == 0
    assert "blocked by a guard rule" in result.answer and "email address in input" in result.answer

    (request,) = calls                               # and the guard saw the right thing
    assert request.phase == "preflight"
    assert request.context.agent_name == "my-first-agent" and request.context.conversation_id == "conv-g"
    assert request.context.model.name == "m" and request.context.tags == {"entrypoint": "test"}
    assert request.input.system_prompt == "s"
    assert request.input.messages[-1].parts[0].text == "I am Jane, jane@example.ch"
    assert request.input.conversation_preview == "I am Jane, jane@example.ch"


def test_allowed_request_runs_normally_and_preflight_is_called_once(monkeypatch):
    obs, calls = _guarded(monkeypatch, _allow())
    fake = FakeClient([tool_use("echo", {"text": "hi"}), text("done")])
    result = run_agent(fake, "task", echo_registry(), model="m", system="s", obs=obs)
    assert result.answer == "done" and result.iterations == 2
    # Preflight once per run, not once per model call; postflight only for the answer that asked for tools.
    assert [c.phase for c in calls] == ["preflight", "postflight"]


def test_history_is_sent_to_the_guard(monkeypatch):
    obs, calls = _guarded(monkeypatch, _allow())
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "reply"}]
    run_agent(FakeClient([text("ok")]), "now", echo_registry(), model="m", system="s", obs=obs, history=history)
    assert [m.parts[0].text for m in calls[0].input.messages] == ["earlier", "reply", "now"]
    assert [c.phase for c in calls] == ["preflight"]   # a plain answer has no tool calls to check
    assert [m.role.value for m in calls[0].input.messages] == ["user", "assistant", "user"]


def test_guard_can_rewrite_the_input(monkeypatch):
    from agento11y import HookInput, Message, MessageRole, text_part
    from agento11y.hooks import HookEvaluateResponse

    redacted = HookInput(messages=[Message(role=MessageRole.USER, parts=[text_part("I am [REDACTED]")])])
    obs, _ = _guarded(monkeypatch, HookEvaluateResponse(action="allow", transformed_input=redacted))
    fake = FakeClient([text("ok")])
    run_agent(fake, "I am Jane, jane@example.ch", echo_registry(), model="m", system="s", obs=obs)
    assert fake.requests[0] == [{"role": "user", "content": "I am [REDACTED]"}]   # the model never sees the original


def test_unreachable_guard_fails_open_by_default(monkeypatch):
    obs, _ = _guarded(monkeypatch, error=RuntimeError("guard down"))
    fake = FakeClient([text("fine")])
    assert run_agent(fake, "task", echo_registry(), model="m", system="s", obs=obs).answer == "fine"


def test_unreachable_guard_blocks_when_fail_closed(monkeypatch):
    obs, _ = _guarded(monkeypatch, error=RuntimeError("guard down"), fail_open=False)
    fake = FakeClient([text("must not run")])
    result = run_agent(fake, "task", echo_registry(), model="m", system="s", obs=obs)
    assert fake.requests == [] and "blocked by a guard rule" in result.answer


def test_guards_off_means_the_guard_is_not_called(active, monkeypatch):
    obs, client, _ = active                          # the default test client has hooks disabled
    monkeypatch.setattr(client, "evaluate_hook", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert run_agent(FakeClient([text("ok")]), "task", echo_registry(), model="m", system="s", obs=obs).answer == "ok"


def test_disabled_observability_never_blocks():
    fake = FakeClient([text("ok")])
    assert run_agent(fake, "task", echo_registry(), model="m", system="s").answer == "ok"


@pytest.mark.parametrize("env,enabled,fail_open", [
    ({}, True, True),                                              # on by default with observability
    ({"AGENTO11Y_GUARDS_ENABLED": "false"}, False, True),
    ({"AGENTO11Y_GUARDS_FAIL_OPEN": "0"}, True, False),
])
def test_guard_settings_come_from_the_environment(monkeypatch, env, enabled, fail_open):
    monkeypatch.setenv("AGENTO11Y_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    obs = setup_observability("test")
    try:
        assert obs.enabled
        assert (obs.client.hooks_config.enabled, obs.client.hooks_config.fail_open) == (enabled, fail_open)
        assert obs.client.hooks_config.phases == ["preflight", "postflight"]   # the SDK default would skip tool-call rules
    finally:
        obs.shutdown()


# --- one parent span per run -----------------------------------------------------------------

@pytest.fixture
def traced():
    """An active observability whose SDK client and run spans go to one in-memory tracer."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    tracer = provider.get_tracer("test")
    from agento11y import HooksConfig
    client = Client(ClientConfig(generation_exporter=CapturingExporter(), agent_name="my-first-agent",
                                 agent_version="9.9.9", tracer=tracer, hooks=HooksConfig(enabled=True)))
    seen = []  # the span that was active when the guard was asked

    def fake_evaluate(request, **kw):
        from opentelemetry import trace
        seen.append(trace.get_current_span().get_span_context())
        return _allow()

    client.evaluate_hook = fake_evaluate
    return ActiveObservability(client, "test", "9.9.9", tracer=tracer), spans, seen


def test_guard_generation_and_tool_share_one_trace(traced):
    obs, spans, seen = traced
    run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("done")]), "task", echo_registry(),
              model="m", system="s", obs=obs, conversation_id="conv-t")
    finished = spans.get_finished_spans()
    (root,) = [s for s in finished if s.name == "my-first-agent run"]
    assert root.parent is None
    assert root.attributes["gen_ai.conversation.id"] == "conv-t"
    assert root.attributes["gen_ai.agent.name"] == "my-first-agent" and root.attributes["gen_ai.agent.version"] == "9.9.9"
    assert "gen_ai.operation.name" not in root.attributes      # an unrecognized value would show as `unknown`

    children = [s for s in finished if s is not root]
    assert len(children) == 3                                   # 2 generations + 1 tool execution
    assert {s.context.trace_id for s in children} == {root.context.trace_id}
    assert all(s.parent.span_id == root.context.span_id for s in children)

    (guard_ctx,) = seen                                         # the guard saw the run span, so the SDK
    assert guard_ctx.trace_id == root.context.trace_id          # sends its trace and span id with the request
    assert guard_ctx.span_id == root.context.span_id


def test_denied_run_still_has_a_span_the_guard_check_is_linked_to(traced):
    from agento11y.hooks import HookEvaluateResponse

    from opentelemetry import trace

    obs, spans, seen = traced

    def deny(request, **kw):
        seen.append(trace.get_current_span().get_span_context())
        return HookEvaluateResponse(action="deny", reason="no")

    obs.client.evaluate_hook = deny
    run_agent(FakeClient([text("never")]), "task", echo_registry(), model="m", system="s", obs=obs)
    (root,) = spans.get_finished_spans()                        # only the run span: no model call happened
    assert root.name == "my-first-agent run" and seen[0].trace_id == root.context.trace_id


def test_a_failed_run_marks_the_span_as_an_error(traced):
    import anthropic
    import httpx
    from loop import AgentError
    from opentelemetry.trace import StatusCode

    obs, spans, _ = traced
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))
    with pytest.raises(AgentError):
        run_agent(FakeClient([err]), "task", echo_registry(), model="m", system="s", obs=obs)
    (root,) = [s for s in spans.get_finished_spans() if s.name == "my-first-agent run"]
    assert root.status.status_code == StatusCode.ERROR


def test_a_broken_tracer_does_not_break_the_run(active):
    obs, _, _ = active

    class Broken:
        def start_as_current_span(self, *a, **k):
            raise RuntimeError("tracer down")

    obs.tracer = Broken()
    assert run_agent(FakeClient([text("fine")]), "task", echo_registry(), model="m", system="s", obs=obs).answer == "fine"


# --- the `guard` workflow step ---------------------------------------------------------------

def _steps(obs):
    obs.client.flush()
    return list(obs.exporter.steps)


def _rewrite(text_):
    from agento11y import HookInput, Message, MessageRole, text_part
    from agento11y.hooks import HookEvaluateResponse, HookEvaluation

    changed = HookInput(messages=[Message(role=MessageRole.USER, parts=[text_part(text_)])])
    return HookEvaluateResponse(action="allow", transformed_input=changed, evaluations=[
        HookEvaluation(rule_id="redact_pii", evaluator_id="redact", evaluator_kind="redact", passed=True)])


def test_allowed_run_has_a_guard_step_that_is_the_parent_of_the_first_decide(monkeypatch):
    obs, _ = _guarded(monkeypatch, _allow())
    run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("done")]), "task", echo_registry(),
              model="m", system="s", obs=obs)
    guard, decide1, post, tool, decide2 = _steps(obs)
    assert [s.step_name for s in (guard, decide1, post, tool, decide2)] == ["guard", "decide", "guard", "tool:echo", "decide"]
    assert guard.parent_step_ids == [] and decide1.parent_step_ids == [guard.id]
    assert post.parent_step_ids == [decide1.id] and tool.parent_step_ids == [post.id]   # the tool hangs off its guard
    assert decide2.parent_step_ids == [tool.id]
    assert guard.input_state == {"phase": "preflight"}
    assert guard.output_state["outcome"] == "allow" and guard.error == ""
    assert post.input_state == {"phase": "postflight", "tool_calls": ["echo"]} and post.output_state["outcome"] == "allow"


def test_a_rewritten_input_is_reported_as_redacted_without_the_text(monkeypatch):
    obs, _ = _guarded(monkeypatch, _rewrite("my email is [REDACTED]"))
    fake = FakeClient([text("ok")])
    run_agent(fake, "my email is jane@example.ch", echo_registry(), model="m", system="s", obs=obs)
    guard = _steps(obs)[0]
    assert guard.output_state["outcome"] == "redacted" and guard.output_state["rules"] == ["redact_pii"]
    assert "jane" not in str(guard.output_state) + str(guard.input_state) + guard.error   # metadata only
    assert fake.requests[0][0]["content"] == "my email is [REDACTED]"                    # and the model got the redacted text


def test_an_unchanged_rewrite_counts_as_allow(monkeypatch):
    obs, _ = _guarded(monkeypatch, _rewrite("hello"))
    run_agent(FakeClient([text("ok")]), "hello", echo_registry(), model="m", system="s", obs=obs)
    assert _steps(obs)[0].output_state["outcome"] == "allow"


def test_unreachable_guard_is_visible_when_it_fails_open(monkeypatch):
    obs, _ = _guarded(monkeypatch, error=RuntimeError("secret-host.internal refused"))
    result = run_agent(FakeClient([text("fine")]), "task", echo_registry(), model="m", system="s", obs=obs)
    guard = _steps(obs)[0]
    assert result.answer == "fine"                                   # the run went ahead, unguarded...
    assert guard.output_state["outcome"] == "error" and guard.output_state["fail_open"] is True
    assert guard.error == "guard check failed" and "secret-host" not in str(guard.output_state) + guard.error


def test_unreachable_guard_is_visible_when_it_fails_closed(monkeypatch):
    obs, _ = _guarded(monkeypatch, error=RuntimeError("down"), fail_open=False)
    result = run_agent(FakeClient([text("never")]), "task", echo_registry(), model="m", system="s", obs=obs)
    (guard,) = _steps(obs)
    assert "blocked by a guard rule" in result.answer
    assert guard.output_state["outcome"] == "error" and guard.output_state["fail_open"] is False


def test_a_server_denial_adds_no_guard_step_of_ours(monkeypatch):
    from agento11y.hooks import HookEvaluateResponse

    obs, _ = _guarded(monkeypatch, HookEvaluateResponse(action="deny", rule_id="r", reason="no"))
    run_agent(FakeClient([text("never")]), "task", echo_registry(), model="m", system="s", obs=obs)
    assert _steps(obs) == []        # Agent Observability records its own "Guard: <rule>" step for denials


def test_no_guard_step_when_guards_are_off(active):
    obs, client, exporter = active
    run_agent(FakeClient([text("ok")]), "task", echo_registry(), model="m", system="s", obs=obs)
    client.flush()
    assert [s.step_name for s in exporter.steps] == ["decide"]


# --- postflight guards: the tool calls the model proposes ----------------------------------------

def _deny_tools(request):
    from agento11y.hooks import HookEvaluateResponse

    if request.phase == "postflight":
        return HookEvaluateResponse(action="deny", rule_id="block_all_tool_calls", reason="tool calls are not allowed")
    return _allow()


def test_postflight_deny_stops_the_tools_from_running(monkeypatch):
    obs, calls = _guarded(monkeypatch, _deny_tools)
    ran = []
    registry = echo_registry(lambda text: ran.append(text) or text)
    fake = FakeClient([tool_use("echo", {"text": "hi"}), text("must not be reached")])
    result = run_agent(fake, "task", registry, model="m", system="s", obs=obs)
    assert ran == []                                           # the tool never executed
    assert len(fake.requests) == 1                             # and the model was not asked again
    assert result.finished and result.iterations == 1
    assert "blocked by a guard rule" in result.answer and "tool calls are not allowed" in result.answer
    assert [c.phase for c in calls] == ["preflight", "postflight"]


def test_postflight_request_carries_the_proposed_tool_calls(monkeypatch):
    import json

    obs, calls = _guarded(monkeypatch, _allow())
    run_agent(FakeClient([tool_use("echo", {"text": "hi"}, "tu_9"), text("done")]), "do it", echo_registry(),
              model="m", system="sys", obs=obs, conversation_id="conv-p")
    post = calls[1]
    assert post.phase == "postflight" and post.context.conversation_id == "conv-p"
    assert post.input.system_prompt == "sys" and post.input.messages[-1].parts[0].text == "do it"
    (out,) = post.input.output
    assert out.role.value == "assistant"
    (part,) = out.parts
    assert part.kind.value == "tool_call" and part.tool_call.name == "echo" and part.tool_call.id == "tu_9"
    assert json.loads(part.tool_call.input_json) == {"text": "hi"}


def test_postflight_is_checked_on_every_round_of_tool_calls(monkeypatch):
    obs, calls = _guarded(monkeypatch, _allow())
    run_agent(FakeClient([tool_use("echo", {"text": "a"}, "1"), tool_use("echo", {"text": "b"}, "2"), text("ok")]),
              "task", echo_registry(), model="m", system="s", obs=obs)
    assert [c.phase for c in calls] == ["preflight", "postflight", "postflight"]


def test_postflight_is_skipped_when_the_phase_is_not_configured(monkeypatch):
    obs, calls = _guarded(monkeypatch, _allow(), phases=("preflight",))
    run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("done")]), "task", echo_registry(),
              model="m", system="s", obs=obs)
    assert [c.phase for c in calls] == ["preflight"]
    assert [s.step_name for s in _steps(obs)] == ["guard", "decide", "tool:echo", "decide"]   # no phantom guard step


def test_unreachable_postflight_guard_fails_open_and_is_visible(monkeypatch):
    def flaky(request):
        if request.phase == "postflight":
            raise RuntimeError("secret-host.internal refused")
        return _allow()

    obs, _ = _guarded(monkeypatch, flaky)
    result = run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("done")]), "task", echo_registry(),
                       model="m", system="s", obs=obs)
    post = [s for s in _steps(obs) if s.step_name == "guard"][1]
    assert result.answer == "done"
    assert post.output_state["outcome"] == "error" and post.output_state["fail_open"] is True
    assert "secret-host" not in str(post.output_state) + post.error


def test_unreachable_postflight_guard_blocks_the_tools_when_fail_closed(monkeypatch):
    def flaky(request):
        if request.phase == "postflight":
            raise RuntimeError("down")
        return _allow()

    obs, _ = _guarded(monkeypatch, flaky, fail_open=False)
    ran = []
    result = run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("never")]), "task",
                       echo_registry(lambda text: ran.append(text) or text), model="m", system="s", obs=obs)
    assert ran == [] and "blocked by a guard rule" in result.answer


def test_a_postflight_denial_adds_no_guard_step_of_ours(monkeypatch):
    obs, _ = _guarded(monkeypatch, _deny_tools)
    run_agent(FakeClient([tool_use("echo", {"text": "hi"}), text("never")]), "task", echo_registry(),
              model="m", system="s", obs=obs)
    assert [s.step_name for s in _steps(obs)] == ["guard", "decide"]   # preflight allow + the decide; Grafana adds its own deny step


# --- agent version follows the system prompt ---------------------------------------------------

def test_version_is_the_base_plus_a_hash_of_the_prompt(monkeypatch):
    monkeypatch.delenv("AGENT_VERSION", raising=False)
    first = observability.agent_version("You are helpful.")
    assert first.startswith("0.1.0+") and len(first) == len("0.1.0+") + 8
    assert observability.agent_version("You are helpful.") == first          # stable
    assert observability.agent_version("You are helpful!") != first          # any edit is a new version
    monkeypatch.setenv("AGENT_VERSION", "2.0.0")
    assert observability.agent_version("You are helpful.").startswith("2.0.0+")


def test_version_is_unchanged_without_a_prompt(monkeypatch):
    monkeypatch.delenv("AGENT_VERSION", raising=False)
    assert observability.agent_version() == "0.1.0"


def test_setup_reports_the_prompt_version(monkeypatch):
    monkeypatch.setenv("AGENTO11Y_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.delenv("AGENT_VERSION", raising=False)
    obs = setup_observability("test", "prompt text")
    try:
        assert obs.version == observability.agent_version("prompt text")
    finally:
        obs.shutdown()
