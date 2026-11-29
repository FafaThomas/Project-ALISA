"""OpenAI-compatible backend: request format, adapting to what a model accepts, errors, and fallback."""

import io
import json
from urllib.error import HTTPError

import pytest
from conftest import CALC, ScriptedLLM

from coding_agent import CodingAgent, CodingRequest, InvocationContext, InvocationSource
from coding_agent.core import openai_compat
from coding_agent.core.llm import (
    FallbackClient, LLMError, ModelRouter, OutputLimitError, ProviderUnavailableError, RateLimitError,
    default_client_factory, resolve_alias, split_provider,
)
from coding_agent.core.openai_compat import OpenAICompatClient, _duration
from coding_agent.core.prompts import FILES_SCHEMA
from coding_agent.core.quota import tracker

UI = InvocationContext(source=InvocationSource.UI)


def reply(obj, finish="stop", reasoning=0):
    return {"choices": [{"message": {"content": json.dumps(obj)}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                      "completion_tokens_details": {"reasoning_tokens": reasoning}}}


def http_error(code, error=None, headers=None):
    body = json.dumps({"error": error or {"message": "nope"}}).encode()
    return HTTPError("https://x", code, "err", headers or {}, io.BytesIO(body))


@pytest.fixture
def client(monkeypatch):
    for name in ("OPENAI_API_BASE", "OPENAI_REASONING_EFFORT", "OPENAI_MAX_OUTPUT_TOKENS", "OPENAI_RETRIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    c = OpenAICompatClient("big-model", timeout=5)
    c.sent, c.replies, c.sleeps = [], [], []
    c.sleep = c.sleeps.append

    def fake_post(payload):
        c.sent.append(json.loads(json.dumps(payload)))
        item = c.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    c._post = fake_post
    return c


def test_the_openai_prefix_and_named_models(monkeypatch):
    assert split_provider("openai:gpt-x") == ("openai", "gpt-x")
    monkeypatch.setenv("FORGE_OPENAI_REASONING_MODEL", "gpt-x")
    assert resolve_alias("openai:@reasoning") == ("openai:gpt-x", ".env FORGE_OPENAI_REASONING_MODEL")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert isinstance(default_client_factory("openai:gpt-x"), OpenAICompatClient)


def test_request_format_usage_and_reply(client):
    client.replies.append(reply({"summary": "ok", "files": []}, reasoning=7))
    assert client.generate_json("SYS", "PROMPT", schema=FILES_SCHEMA, temperature=0.2) == {"summary": "ok", "files": []}
    sent = client.sent[0]
    assert sent["model"] == "big-model" and sent["temperature"] == 0.2
    assert sent["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "PROMPT"}]
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["schema"] == FILES_SCHEMA
    assert sent["response_format"]["json_schema"]["strict"] is False
    assert "reasoning_effort" not in sent and "max_completion_tokens" not in sent
    assert client.last_usage == {"prompt": 100, "output": 20, "thinking": 7, "total": 120}


def test_reasoning_effort_and_output_cap_come_from_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENAI_MAX_OUTPUT_TOKENS", "32000")
    sent = OpenAICompatClient("m")._payload("s", "p", None, None)
    assert sent["reasoning_effort"] == "high" and sent["max_completion_tokens"] == 32000


def test_a_refused_parameter_is_dropped_and_stays_dropped(client):
    client.replies += [
        http_error(400, {"message": "Unsupported value: 'temperature' does not support 0.2 with this model.",
                         "param": "temperature", "code": "unsupported_value"}),
        reply({"a": 1}), reply({"b": 2})]
    assert client.generate_json("s", "p", schema=FILES_SCHEMA, temperature=0.2) == {"a": 1}
    assert "temperature" in client.sent[0] and "temperature" not in client.sent[1]
    client.generate_json("s", "p", schema=FILES_SCHEMA, temperature=0.2)
    assert "temperature" not in client.sent[2] and client.sleeps == []


def test_what_a_model_refuses_is_remembered_by_the_next_process(client, monkeypatch):
    client.replies += [http_error(400, {"message": "Unsupported value: 'temperature'", "param": "temperature"}),
                       reply({"a": 1})]
    client.generate_json("s", "p", schema=FILES_SCHEMA, temperature=0.2)
    later = OpenAICompatClient("big-model")  # e.g. after the service restarted
    assert "temperature" not in later._payload("s", "p", FILES_SCHEMA, 0.2)
    elsewhere = OpenAICompatClient("big-model", base_url="https://openrouter.ai/api/v1")
    assert elsewhere._payload("s", "p", FILES_SCHEMA, 0.2)["temperature"] == 0.2  # another server: not assumed


def test_without_json_schema_support_the_schema_goes_into_the_prompt(client):
    client.replies += [
        http_error(400, {"message": "response_format json_schema is not supported", "param": "response_format"}),
        reply({"summary": "ok", "files": []})]
    client.generate_json("SYS", "p", schema=FILES_SCHEMA)
    retry = client.sent[1]
    assert retry["response_format"] == {"type": "json_object"}
    system = retry["messages"][0]["content"]
    assert system.startswith("SYS") and "JSON Schema" in system and '"files"' in system


def test_without_any_response_format_the_text_is_parsed(client):
    client.schema_mode = "json_object"
    client.replies += [http_error(400, {"message": "unknown field response_format"}),
                       {"choices": [{"message": {"content": '```json\n{"ok": true}\n```'}, "finish_reason": "stop"}]}]
    assert client.generate_json("s", "p", schema=FILES_SCHEMA) == {"ok": True}
    assert "response_format" not in client.sent[1] and "JSON object" in client.sent[1]["messages"][0]["content"]


def test_other_bad_requests_are_errors_not_retries(client):
    client.replies.append(http_error(400, {"message": "This model's maximum context length is 128000 tokens"}))
    with pytest.raises(LLMError, match="HTTP 400") as info:
        client.generate_json("s", "p")
    assert not isinstance(info.value, ProviderUnavailableError)


def test_reply_errors(client):
    client.replies += [reply({}, finish="length"), {"choices": []},
                       {"choices": [{"message": {"content": None, "refusal": "I can't"}, "finish_reason": "stop"}]}]
    with pytest.raises(OutputLimitError):
        client.generate_json("s", "p")
    for message in ("no choices", "refused"):
        with pytest.raises(LLMError, match=message):
            client.generate_json("s", "p")


def test_overload_is_retried_then_falls_back(client):
    client.replies += [http_error(503), http_error(502), reply({"ok": True})]
    assert client.generate_json("s", "p") == {"ok": True}
    assert client.sleeps == [2.0, 5.0]
    client.replies += [TimeoutError("read timed out")] * 3
    with pytest.raises(ProviderUnavailableError, match="unavailable after 3 attempt"):
        client.generate_json("s", "p")


def test_a_short_rate_limit_is_waited_out_a_long_one_falls_back(client):
    client.replies += [http_error(429, headers={"retry-after": "3"}), reply({"ok": True})]
    assert client.generate_json("s", "p") == {"ok": True}
    assert client.sleeps == [3.0]
    client.replies.append(http_error(429, headers={"x-ratelimit-reset-requests": "6m0s"}))
    with pytest.raises(RateLimitError):
        client.generate_json("s", "p")
    assert tracker().usage("openai:big-model")["benched_until"] > 0  # later calls go straight to the fallback


def test_a_spent_balance_benches_the_model(client):
    client.replies.append(http_error(429, {"message": "You exceeded your current quota", "code": "insufficient_quota"}))
    with pytest.raises(RateLimitError):
        client.generate_json("s", "p")
    assert tracker().usage("openai:big-model").get("exhausted") is True


@pytest.mark.parametrize("code", [401, 403, 404])
def test_a_rejected_key_or_unknown_model_falls_back(client, code):
    client.replies.append(http_error(code))
    local = ScriptedLLM({}, model="qwen3:8b")
    wrapped = FallbackClient(client, lambda: local, "openai:big-model")
    assert wrapped.generate_json("You are the Tech Lead on ALISA Forge", "p")["summary"]
    assert wrapped.used_model == "qwen3:8b" and f"HTTP {code}" in wrapped.fallback_reason


def test_a_missing_key_falls_back_but_a_local_server_needs_none(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    with pytest.raises(ProviderUnavailableError, match="OPENAI_API_KEY is not set"):
        OpenAICompatClient("m").generate_json("s", "p")
    local_server = OpenAICompatClient("m", base_url="http://127.0.0.1:1234/v1")
    local_server._post = lambda payload: reply({"ok": True})
    assert local_server.generate_json("s", "p") == {"ok": True}


def test_openai_down_tries_gemini_then_the_local_model(monkeypatch):
    monkeypatch.setenv("FORGE_OPENAI_FALLBACK_MODEL", "gemini:@general")
    monkeypatch.setenv("FORGE_GEMINI_GENERAL_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("FORGE_CODING_AGENT_PLANNING_MODEL", "qwen3:8b")
    up = {"gemini:gemini-3.5-flash-lite", "qwen3:8b"}

    class Down:
        def __init__(self, model):
            self.model = model

        def generate_json(self, system, prompt, **kwargs):
            raise ProviderUnavailableError(f"{self.model}: OPENAI_API_KEY is not set")

        def unload(self):
            return True

    def factory(model):
        return ScriptedLLM({}, model=model) if model in up else Down(model)

    client, _ = ModelRouter(client_factory=factory).resolve("planning", "openai:gpt-x", "unit")
    client.generate_json("You are the Engineering Director of ALISA Forge", "p", schema=None)
    assert client.used_model == "gemini:gemini-3.5-flash-lite" and client.fallback_kind == "hosted"
    assert "OPENAI_API_KEY is not set" in client.fallback_reason
    up.discard("gemini:gemini-3.5-flash-lite")
    client, _ = ModelRouter(client_factory=factory).resolve("planning", "openai:gpt-x", "unit")
    client.generate_json("You are the Engineering Director of ALISA Forge", "p", schema=None)
    assert client.used_model == "qwen3:8b" and client.fallback_kind == "local"
    monkeypatch.setenv("FORGE_OPENAI_FALLBACK_MODEL", "qwen3:8b")  # local: the tier fallback covers that
    from coding_agent.core.llm import hosted_fallback_model
    assert hosted_fallback_model("openai") == "openai:qwen3:8b"  # no prefix: read as the same provider's model
    monkeypatch.setenv("FORGE_OPENAI_FALLBACK_MODEL", "ollama:qwen3:8b")
    assert hosted_fallback_model("openai") is None


# ---------------------------------------------------------------- spending budget (OPENAI_BUDGET_USD)
def budget_client(monkeypatch, budget="0.05", name="test", output_cap="1000", price="8,0.40,40"):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("OPENAI_BUDGET_USD", budget)
    monkeypatch.setenv("OPENAI_BUDGET_NAME", name)
    if output_cap:
        monkeypatch.setenv("OPENAI_MAX_OUTPUT_TOKENS", output_cap)
    if price:
        monkeypatch.setenv("OPENAI_PRICE_BIG_MODEL", price)
    c = OpenAICompatClient("big-model", timeout=5)
    c.sent, c.replies, c.sleeps = [], [], []
    c.sleep = c.sleeps.append

    def fake_post(payload):
        c.sent.append(payload)
        item = c.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    c._post = fake_post
    return c


def usage_reply(prompt=100, cached=0, output=500):
    return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output,
                      "prompt_tokens_details": {"cached_tokens": cached}}}


def spent(name="test"):
    return tracker().budgets().get(f"budget:openai:{name}", {}).get("spent", 0.0)


def test_spending_stops_before_the_budget_is_crossed(monkeypatch):
    from coding_agent.core.quota import BudgetExhaustedError
    client = budget_client(monkeypatch)  # $0.05; each request may cost up to ~$0.041 (1,000 output tokens at $40/1M)
    client.replies.append(usage_reply(prompt=100, output=500))
    assert client.generate_json("s", "p") == {"ok": True}
    assert client.sent[0]["max_completion_tokens"] == 1000  # the cap that makes the cost bounded
    assert spent() == pytest.approx((100 * 8 + 500 * 40) / 1e6)  # the real cost, not the reservation
    with pytest.raises(BudgetExhaustedError, match=r"of the \$0.05 budget is spent"):
        client.generate_json("s", "p")  # $0.0208 spent + up to $0.041 would cross $0.05
    assert len(client.sent) == 1  # the refused request was never sent


def test_without_an_output_cap_setting_a_budget_still_caps_each_request(monkeypatch):
    client = budget_client(monkeypatch, budget="3", output_cap="")
    assert client._payload("s", "p", None, None)["max_completion_tokens"] == openai_compat.BUDGET_MAX_OUTPUT_TOKENS


def test_cached_input_is_charged_at_its_own_price(monkeypatch):
    client = budget_client(monkeypatch, budget="3")
    client.replies.append(usage_reply(prompt=1000, cached=800, output=100))
    client.generate_json("s", "p")
    assert client.last_cost == pytest.approx((200 * 8 + 800 * 0.40 + 100 * 40) / 1e6)
    assert spent() == pytest.approx(client.last_cost)


def test_a_budget_refuses_what_it_cannot_price_or_bound(monkeypatch):
    from coding_agent.core.quota import BudgetExhaustedError
    unpriced = budget_client(monkeypatch, budget="3", price="")
    with pytest.raises(BudgetExhaustedError, match="OPENAI_PRICE_BIG_MODEL"):
        unpriced.generate_json("s", "p")
    uncapped = budget_client(monkeypatch, budget="3")
    uncapped.dropped.add("max_completion_tokens")  # a server that refused the output cap
    with pytest.raises(BudgetExhaustedError, match="could cost up to"):
        uncapped.generate_json("s", "p")  # 128,000 tokens at $40/1M can't fit in $3
    assert unpriced.sent == [] and uncapped.sent == []


def test_error_responses_cost_nothing_but_timeouts_count_in_full(monkeypatch):
    client = budget_client(monkeypatch, budget="3")
    client.replies += [http_error(400, {"message": "context too long"}), http_error(503), http_error(503),
                       http_error(503)]
    with pytest.raises(LLMError):
        client.generate_json("s", "p")
    with pytest.raises(ProviderUnavailableError):
        client.generate_json("s", "p")
    assert spent() == 0.0  # error responses aren't billed
    client.replies += [TimeoutError("read timed out")] * 3
    with pytest.raises(ProviderUnavailableError):
        client.generate_json("s", "p")
    held = client.last_cost
    assert held > 0 and spent() == pytest.approx(3 * held)  # each may have been processed: the most it could cost


def test_spending_survives_a_restart_and_a_new_name_starts_at_zero(monkeypatch):
    first = budget_client(monkeypatch, budget="3", name="config-3")
    first.replies.append(usage_reply(prompt=100, output=500))
    first.generate_json("s", "p")
    later = budget_client(monkeypatch, budget="3", name="config-3")  # e.g. after the service restarted
    later.replies.append(usage_reply(prompt=100, output=500))
    later.generate_json("s", "p")
    assert spent("config-3") == pytest.approx(2 * (100 * 8 + 500 * 40) / 1e6)
    assert spent("config-2") == 0.0


def test_the_budget_command_shows_what_is_spent(monkeypatch, capsys):
    from coding_agent.cli import main
    client = budget_client(monkeypatch, budget="3", name="config-3")
    client.replies.append(usage_reply(prompt=100, output=500))
    client.generate_json("s", "p")
    assert main(["budget"]) == 0
    assert "openai:config-3: $0.0208 of $3.00 spent, $2.9792 left over 1 request(s) (active)" in capsys.readouterr().out


def test_with_fallback_off_a_hosted_model_that_cannot_answer_fails_the_call(monkeypatch, tmp_path):
    monkeypatch.setenv("FORGE_CODING_AGENT_FALLBACK", "off")
    monkeypatch.setenv("FORGE_CODING_AGENT_CODING_MODEL", "local-coder")
    local = ScriptedLLM({}, model="local-coder")
    client = budget_client(monkeypatch, budget="0.0001")  # too small for any request

    def factory(model):
        return client if model.startswith("openai:") else local

    routed, source = ModelRouter(client_factory=factory).resolve("coding", "openai:big-model", "unit")
    assert routed.primary is client and source.endswith("(fallback off)")
    assert routed.model == "openai:big-model"  # the report still says which provider it was
    monkeypatch.setenv("FORGE_CODING_AGENT_DEVELOPMENT_PYTHON_DEVELOPER_MODEL", "openai:big-model")
    report = CodingAgent(ModelRouter(client_factory=factory)).unit("python_developer").run(
        CodingRequest(task="calc", workspace=str(tmp_path)), UI)
    assert report.status == "failed" and "budget" in report.outputs[0].error
    assert report.outputs[0].model == "openai:big-model"
    assert local.calls == []  # nothing went to the local model


def test_with_fallback_off_the_report_keeps_the_provider_and_the_tokens(monkeypatch, tmp_path):
    monkeypatch.setenv("FORGE_CODING_AGENT_FALLBACK", "off")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("FORGE_CODING_AGENT_DEVELOPMENT_PYTHON_DEVELOPER_MODEL", "openai:big-model")
    files = {"summary": "ok", "files": [{"path": "c.py", "action": "create", "content": CALC}]}
    monkeypatch.setattr(openai_compat.OpenAICompatClient, "_post", lambda self, payload: reply(files))
    report = CodingAgent(ModelRouter()).unit("python_developer").run(
        CodingRequest(task="calc", workspace=str(tmp_path)), UI)
    output = report.outputs[0]
    assert report.status == "completed", report.error
    assert output.model == "openai:big-model" and output.model_source.endswith("(fallback off)")
    assert output.tokens["total"] == 120


# ---------------------------------------------------------------- more OpenAI-compatible servers (hybrid setups)
def test_a_compatible_provider_is_a_prefix_with_its_own_settings(monkeypatch):
    from coding_agent.core.llm import compatible_providers
    assert split_provider("colibri:qwen36-35b") == ("ollama", "colibri:qwen36-35b")  # undeclared: an Ollama name
    monkeypatch.setenv("FORGE_OPENAI_COMPATIBLE_PROVIDERS", "colibri, LMStudio, openai, bad name")
    assert compatible_providers() == ("colibri", "lmstudio")  # built-in and malformed names are ignored
    assert split_provider("colibri:qwen36-35b") == ("colibri", "qwen36-35b")
    monkeypatch.setenv("COLIBRI_API_BASE", "http://127.0.0.1:8000/v1/")
    monkeypatch.setenv("COLIBRI_TIMEOUT", "3600")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    client = default_client_factory("colibri:qwen36-35b")
    assert isinstance(client, OpenAICompatClient)
    assert (client.label, client.base_url, client.timeout, client.api_key) == (
        "colibri:qwen36-35b", "http://127.0.0.1:8000/v1", 3600.0, "")  # OpenAI's key never goes to it
    monkeypatch.setenv("FORGE_COLIBRI_LOCAL_MODEL", "qwen36-35b")
    assert resolve_alias("colibri:@local") == ("colibri:qwen36-35b", ".env FORGE_COLIBRI_LOCAL_MODEL")


def test_a_compatible_provider_needs_its_address(monkeypatch):
    monkeypatch.setenv("FORGE_OPENAI_COMPATIBLE_PROVIDERS", "colibri")
    with pytest.raises(ProviderUnavailableError, match="COLIBRI_API_BASE is not set"):
        default_client_factory("colibri:qwen36-35b").generate_json("s", "p")


def test_a_hybrid_setup_sends_each_unit_to_its_own_server(monkeypatch, tmp_path):
    """OpenAI for the planning roles, a local OpenAI-compatible server (Colibri) for the developers."""
    monkeypatch.setenv("FORGE_CODING_AGENT_FALLBACK", "off")
    monkeypatch.setenv("FORGE_OPENAI_COMPATIBLE_PROVIDERS", "colibri")
    monkeypatch.setenv("COLIBRI_API_BASE", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("FORGE_CODING_AGENT_DEVELOPMENT_MODEL", "colibri:qwen36-35b")
    seen = []
    files = {"summary": "ok", "files": [{"path": "c.py", "action": "create", "content": CALC}]}

    def fake_post(self, payload):
        seen.append((self.base_url, payload["model"], self.api_key))
        return reply(files)

    monkeypatch.setattr(openai_compat.OpenAICompatClient, "_post", fake_post)
    report = CodingAgent(ModelRouter()).unit("python_developer").run(
        CodingRequest(task="calc", workspace=str(tmp_path)), UI)
    assert report.status == "completed", report.error
    assert report.outputs[0].model == "colibri:qwen36-35b"
    assert seen[0] == ("http://127.0.0.1:8000/v1", "qwen36-35b", "")  # the local server, with its own model id
    planner, _ = ModelRouter().resolve("planning", "openai:planner-model", "unit")
    planner.generate_json("You are the Tech Lead on ALISA Forge", "p")
    assert seen[-1] == ("https://api.openai.com/v1", "planner-model", "openai-key")


def test_budgets_learned_settings_and_schema_mode_are_per_provider(monkeypatch):
    monkeypatch.setenv("FORGE_OPENAI_COMPATIBLE_PROVIDERS", "colibri")
    monkeypatch.setenv("COLIBRI_API_BASE", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("OPENAI_BUDGET_USD", "3")
    monkeypatch.setenv("OPENAI_PRICE_SAME_NAME", "8,0.40,40")
    local, remote = OpenAICompatClient("same-name", provider="colibri"), OpenAICompatClient("same-name")
    assert local.budget is None and remote.budget is not None  # the OpenAI budget doesn't cover a local server
    assert local.max_output_tokens is None and local.quota_key != remote.quota_key
    monkeypatch.setenv("COLIBRI_SCHEMA_MODE", "text")  # for a server that ignores response_format silently
    payload = OpenAICompatClient("same-name", provider="colibri")._payload("SYS", "p", FILES_SCHEMA, None)
    assert "response_format" not in payload and "JSON Schema" in payload["messages"][0]["content"]
    assert OpenAICompatClient("same-name")._payload("SYS", "p", FILES_SCHEMA, None)["response_format"]["type"] == "json_schema"


def test_rate_limit_durations():
    assert [_duration(t) for t in ("20", "1.5s", "6m0s", "250ms", "1h2m", "", "soon")] == [
        20.0, 1.5, 360.0, 0.25, 3720.0, None, None]


def test_units_on_openai_use_it_and_fall_back_when_it_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("FORGE_OPENAI_REASONING_MODEL", "big-model")
    monkeypatch.setenv("FORGE_CODING_AGENT_DEVELOPMENT_PYTHON_DEVELOPER_MODEL", "openai:@reasoning")
    monkeypatch.setenv("FORGE_CODING_AGENT_CODING_MODEL", "local-coder")
    files = {"summary": "ok", "files": [{"path": "c.py", "action": "create", "content": CALC}]}
    monkeypatch.setattr(openai_compat.OpenAICompatClient, "_post", lambda self, payload: reply(files))
    report = CodingAgent(ModelRouter()).unit("python_developer").run(
        CodingRequest(task="calc", workspace=str(tmp_path / "a")), UI)
    assert report.status == "completed", report.error
    assert report.outputs[0].model == "openai:big-model"
    assert report.outputs[0].model_source == (".env FORGE_CODING_AGENT_DEVELOPMENT_PYTHON_DEVELOPER_MODEL -> "
                                              ".env FORGE_OPENAI_REASONING_MODEL")

    def unavailable(self, payload):
        raise http_error(503)

    monkeypatch.setattr(openai_compat.OpenAICompatClient, "_post", unavailable)
    monkeypatch.setattr(openai_compat.time, "sleep", lambda s: None)
    local = ScriptedLLM({"python_developer": files}, model="local-coder")

    def factory(model):
        return OpenAICompatClient(model.split(":", 1)[1]) if model.startswith("openai:") else local

    report = CodingAgent(ModelRouter(client_factory=factory)).unit("python_developer").run(
        CodingRequest(task="calc", workspace=str(tmp_path / "b")), UI)
    assert report.status == "completed", report.error
    assert report.outputs[0].model == "local-coder"
    assert "openai:big-model unavailable, fell back to the coding default" in report.outputs[0].model_source
