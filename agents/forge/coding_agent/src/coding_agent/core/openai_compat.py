"""OpenAI-compatible Chat Completions client for units whose model is ``openai:<model>``.

    FORGE_OPENAI_REASONING_MODEL=<a model id your key can use>
    FORGE_CODING_AGENT_QUALITY_DEBUGGING_SPECIALIST_MODEL=openai:@reasoning

Works with OpenAI and with any server that speaks its Chat Completions API: point
``OPENAI_API_BASE`` at OpenRouter (https://openrouter.ai/api/v1), DeepSeek, Groq, or a
local LM Studio or vLLM server.

To use OpenAI *and* another such server in one setup (API models for some units, a local server
for others), name the other server in ``FORGE_OPENAI_COMPATIBLE_PROVIDERS``:

    FORGE_OPENAI_COMPATIBLE_PROVIDERS=colibri
    COLIBRI_API_BASE=http://127.0.0.1:8000/v1
    FORGE_CODING_AGENT_DEVELOPMENT_MODEL=colibri:qwen36-35b

It then reads every setting below with its own prefix (``COLIBRI_TIMEOUT``, ``COLIBRI_API_KEY``,
``COLIBRI_BUDGET_USD`` ...). Its address has no default.

Environment:

- ``OPENAI_API_KEY``            the key; servers that need none (local ones) work without it
- ``OPENAI_API_BASE``           default https://api.openai.com/v1
- ``OPENAI_TIMEOUT``            seconds per request (default 300: reasoning models think first)
- ``OPENAI_RETRIES``            retries on overload, timeouts and short rate limits (default 2)
- ``OPENAI_REASONING_EFFORT``   optional, e.g. ``low``/``medium``/``high``; sent as reasoning_effort
- ``OPENAI_MAX_OUTPUT_TOKENS``  optional output cap; unset leaves the model's own limit
- ``OPENAI_QUOTA_<MODEL>``      optional rpm,tpm,rpd limits for quota-aware routing (core/quota.py)
- ``OPENAI_SCHEMA_MODE``        optional: ``json_object`` or ``text`` puts the reply's JSON Schema in the
                                prompt, for servers that ignore ``response_format`` without an error

Replies follow the agent's JSON Schema through ``response_format`` (json_schema, not strict:
strict mode needs every field required, and the agent's schemas have optional ones). Models
and servers differ in what they accept, so the client adapts once and remembers it:

- a parameter the model refuses (``temperature`` on reasoning models, ``reasoning_effort`` on
  others) is dropped;
- no json_schema support: json_object, with the schema written into the system message;
- no response_format at all: plain text, parsed as JSON.

Overloads, timeouts and short rate limits are retried. A missing key, a rejected key, an
unknown model, a spent quota or a persistent failure raise ``ProviderUnavailableError``, so
the router falls back to the unit's local model and the report says why.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .env import env_value, load_local_env
from .llm import LLMError, OutputLimitError, ProviderUnavailableError, RateLimitError, _positive_env, parse_json_object
from .quota import BudgetExhaustedError, budget_for, limits_for, prices_for, tracker

LOGGER = logging.getLogger(__name__)
DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_TIMEOUT = 300.0
RETRY_DELAYS = (2.0, 5.0, 10.0)
MAX_RATE_LIMIT_WAIT = 20.0  # a 429 asking to wait longer than this falls back to the local model instead
DROPPABLE = ("temperature", "reasoning_effort", "max_completion_tokens")
# With a budget, each request's output is capped so its cost has a known ceiling (reasoning tokens count).
BUDGET_MAX_OUTPUT_TOKENS = 16_000
UNBOUNDED_OUTPUT_TOKENS = 128_000  # assumed when the server refused an output cap: such calls can't fit a budget


def _duration(text: str) -> float | None:
    """Seconds from '20', '1.5s', '6m0s' or '250ms' (OpenAI's rate-limit headers), or None."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    total, found = 0.0, False
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", text):
        found = True
        total += float(amount) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


class OpenAICompatClient:
    """One model on an OpenAI-compatible server. ``provider`` names the server and the prefix of its
    settings: ``openai`` reads ``OPENAI_*``; a compatible provider named in
    ``FORGE_OPENAI_COMPATIBLE_PROVIDERS`` (``colibri``) reads ``COLIBRI_*`` and has no default address."""

    def __init__(self, model: str, *, provider: str = "openai", api_key: str | None = None,
                 base_url: str | None = None, timeout: float | None = None) -> None:
        load_local_env()
        self.model = model
        self.provider = provider
        self.env = provider.upper()  # settings prefix: OPENAI_API_BASE, COLIBRI_API_BASE, ...
        self.label = f"{provider}:{model}"
        self.api_key = api_key or env_value(f"{self.env}_API_KEY") or ""
        default_base = DEFAULT_BASE if provider == "openai" else ""
        self.base_url = (base_url or env_value(f"{self.env}_API_BASE") or default_base).rstrip("/")
        self.timeout = float(timeout or _positive_env(f"{self.env}_TIMEOUT", DEFAULT_TIMEOUT, float))
        retries = env_value(f"{self.env}_RETRIES")
        self.retries = int(retries) if retries and retries.isdigit() else 2
        self.reasoning_effort = (env_value(f"{self.env}_REASONING_EFFORT") or "").strip()
        cap = env_value(f"{self.env}_MAX_OUTPUT_TOKENS")
        self.max_output_tokens = int(cap) if cap and cap.isdigit() and int(cap) > 0 else None
        self.sleep = time.sleep
        self.quota_key = self.label
        self.last_usage: dict[str, int] = {}
        self.last_cost = 0.0  # USD, when prices are set
        # A hard spending cap (<PROVIDER>_BUDGET_USD): every request's output must be capped to price it.
        self.budget = budget_for(provider)
        self.prices = prices_for(provider, self.model)
        if self.budget and self.max_output_tokens is None:
            self.max_output_tokens = BUDGET_MAX_OUTPUT_TOKENS
        # What earlier processes learned about this model on this server (no 400 to relearn it).
        learned = tracker().learned(self.quota_key)
        same_server = learned.get("base") == self.base_url
        self.schema_mode = (learned.get("schema_mode") if same_server else None) or "json_schema"  # then json_object, text
        self.dropped: set[str] = set(learned.get("dropped") or []) if same_server else set()
        # A server that ignores response_format without an error (so nothing teaches the client) can be
        # set to put the schema in the prompt instead: <PROVIDER>_SCHEMA_MODE=json_object or text.
        forced = (env_value(f"{self.env}_SCHEMA_MODE") or "").strip().lower()
        if forced in ("json_schema", "json_object", "text"):
            self.schema_mode = forced

    def unload(self) -> bool:
        return True  # nothing held locally

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = Request(f"{self.base_url}/chat/completions", data=json.dumps(payload).encode("utf-8"),
                          headers=headers, method="POST")
        with urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    # ----------------------------------------------------------------- request
    def _payload(self, system: str, prompt: str, schema: Mapping[str, Any] | None,
                 temperature: float | None) -> dict[str, Any]:
        if self.schema_mode == "json_schema" and schema is not None:
            response_format = {"type": "json_schema",
                               "json_schema": {"name": "reply", "schema": dict(schema), "strict": False}}
        else:
            # json_object (OpenAI wants the word JSON in the messages for it), or plain text.
            response_format = {"type": "json_object"} if self.schema_mode != "text" else None
            system += ("\n\nReply with one JSON object that matches this JSON Schema, and nothing else:\n"
                       f"{json.dumps(schema)}" if schema is not None else
                       "\n\nReply with one JSON object, and nothing else.")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        }
        if response_format:
            payload["response_format"] = response_format
        optional = {"temperature": temperature, "reasoning_effort": self.reasoning_effort or None,
                    "max_completion_tokens": self.max_output_tokens}
        payload.update({k: v for k, v in optional.items() if v is not None and k not in self.dropped})
        return payload

    def _adapt(self, error: dict[str, Any], payload: dict[str, Any]) -> bool:
        """After HTTP 400: drop what the model or server refused, and remember it. True when there is
        something to retry."""
        param = str(error.get("param") or "")
        message = str(error.get("message") or "")
        adapted = False
        for name in DROPPABLE:
            if name in payload and (param == name or name in message):
                self.dropped.add(name)
                LOGGER.info("%s does not accept %s; sending without it", self.label, name)
                adapted = True
                break
        if not adapted and "response_format" in payload and (
                param.startswith("response_format") or "response_format" in message
                or "json_schema" in message or "json_object" in message):
            self.schema_mode = "json_object" if self.schema_mode == "json_schema" else "text"
            LOGGER.info("%s: structured output not supported as sent; using %s", self.label, self.schema_mode)
            adapted = True
        if adapted:
            tracker().remember(self.quota_key, base=self.base_url, dropped=sorted(self.dropped),
                               schema_mode=self.schema_mode)
        return adapted

    # ------------------------------------------------------------------- reply
    def generate_json(
        self, system: str, prompt: str, *, schema: Mapping[str, Any] | None = None,
        think: bool | None = None, temperature: float | None = None,
    ) -> dict[str, Any]:
        if not prompt.strip():
            raise ValueError("prompt must not be empty")
        if not self.base_url:
            raise ProviderUnavailableError(
                f"{self.env}_API_BASE is not set (needed for {self.label}): add the server's address to the "
                "ALISA .env, e.g. http://127.0.0.1:8000/v1")
        if not self.api_key and self.base_url == DEFAULT_BASE:
            raise ProviderUnavailableError(
                f"{self.env}_API_KEY is not set (needed for {self.label}); add it to the ALISA .env")
        self.last_usage, self.last_cost = {}, 0.0
        estimated = (len(system) + len(prompt)) // 4 + 1024
        tracker().before_call(self.quota_key, limits_for(self.provider, self.model), estimated)
        started = time.monotonic()
        data = self._send(lambda: self._payload(system, prompt, schema, temperature), started)
        usage = data.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        self.last_usage = {
            "prompt": int(usage.get("prompt_tokens") or 0),
            "output": int(usage.get("completion_tokens") or 0),
            "thinking": int(details.get("reasoning_tokens") or 0),
            "total": int(usage.get("total_tokens") or 0),
        }
        tracker().record(self.quota_key, self.last_usage["total"] or estimated)

        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"{self.label} returned no choices")
        message = choices[0].get("message") or {}
        if message.get("refusal"):
            raise LLMError(f"{self.label} refused: {str(message['refusal'])[:200]}")
        text = message.get("content") or ""
        if choices[0].get("finish_reason") == "length":
            raise OutputLimitError(f"{self.label} hit its output limit before the JSON finished")
        if not text.strip():
            raise LLMError(f"{self.label} returned an empty answer ({choices[0].get('finish_reason')})")
        LOGGER.info("%s finished in %.1fs (prompt_chars=%d, response_chars=%d)",
                    self.label, time.monotonic() - started, len(prompt), len(text))
        return parse_json_object(text)

    def _send(self, build, started: float) -> dict[str, Any]:
        """POST, adapting to refused parameters and retrying overloads, timeouts and short rate limits."""
        attempt, adaptations = 0, 0
        while True:
            payload = build()
            held = self._reserve(payload)
            try:
                data = self._post(payload)
            except HTTPError as exc:
                self._settle(held, 0.0)  # an error response is not billed
                body = exc.read().decode("utf-8", errors="replace")
                detail = " ".join(body.split())[:300]
                try:
                    error = (json.loads(body) or {}).get("error") or {}
                except ValueError:
                    error = {}
                error = error if isinstance(error, dict) else {"message": str(error)}
                if exc.code == 400 and adaptations < 4 and self._adapt(error, payload):
                    adaptations += 1
                    continue
                if exc.code == 429:
                    wait = self._rate_limited(exc, error, detail)
                    if wait is not None and attempt < self.retries:
                        self.sleep(wait)
                        attempt += 1
                        continue
                    raise RateLimitError(f"{self.label} rate limited: {detail}") from exc
                if exc.code in (401, 403, 404):
                    # A rejected key or a model this key can't use: the unit's local model answers instead.
                    raise ProviderUnavailableError(f"{self.label} returned HTTP {exc.code}: {detail}") from exc
                if exc.code < 500:
                    raise LLMError(f"{self.label} returned HTTP {exc.code}: {detail}") from exc
                problem = f"HTTP {exc.code} {detail}"
            except (URLError, TimeoutError, OSError) as exc:
                self._settle(held, held)  # it may have been processed and billed: count the most it could cost
                problem = f"request failed ({exc})"
            except BaseException:
                self._settle(held, held)
                raise
            else:
                self._settle(held, self._cost(data, held))
                return data
            if attempt >= self.retries:
                raise ProviderUnavailableError(
                    f"{self.label} unavailable after {attempt + 1} attempt(s) "
                    f"and {time.monotonic() - started:.0f}s: {problem}")
            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            LOGGER.warning("%s: %s; retrying in %.0fs", self.label, problem, delay)
            self.sleep(delay)
            attempt += 1

    # ------------------------------------------------------------------ budget
    def _reserve(self, payload: dict[str, Any]) -> float:
        """Hold the most this request could cost against the budget (USD), or refuse it. 0 without a budget."""
        if not self.budget:
            return 0.0
        if self.prices is None:
            raise BudgetExhaustedError(
                f"{self.label} has no price, so {self.env}_BUDGET_USD can't be enforced for it: set "
                f"{self.env}_PRICE_{re.sub(r'[^A-Za-z0-9]+', '_', self.model).upper()}=input,cached_input,output "
                "(USD per 1M tokens)")
        output_cap = int(payload.get("max_completion_tokens") or UNBOUNDED_OUTPUT_TOKENS)
        input_tokens = len(json.dumps(payload)) // 3 + 16  # generous: a token is usually about 4 characters
        amount = self.prices.cost(input_tokens, 0, output_cap)
        tracker().reserve(self.budget[0], self.budget[1], amount, f"this {self.label} request")
        return amount

    def _settle(self, held: float, actual: float) -> None:
        if self.budget:
            tracker().settle(self.budget[0], held, actual)
            self.last_cost = actual

    def _cost(self, data: dict[str, Any], held: float) -> float:
        """What a reply cost, from its usage figures; the amount held when it has none."""
        usage = data.get("usage")
        if not self.prices or not isinstance(usage, dict) or "prompt_tokens" not in usage:
            return held
        cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        cost = self.prices.cost(int(usage.get("prompt_tokens") or 0), cached, int(usage.get("completion_tokens") or 0))
        if self.budget:
            spent = tracker().budgets().get(self.budget[0], {}).get("spent", 0.0)
            LOGGER.info("%s cost $%.4f; budget %s: $%.4f of $%.2f spent", self.label, cost,
                        self.budget[0].removeprefix("budget:"), float(spent) + cost, self.budget[1])
        return cost

    def _rate_limited(self, exc: HTTPError, error: dict[str, Any], detail: str) -> float | None:
        """Seconds to wait before retrying a 429, or None to fall back now (and bench the model)."""
        if error.get("code") == "insufficient_quota" or error.get("type") == "insufficient_quota":
            tracker().bench(self.quota_key, 3600.0, daily=True)  # billing: not something waiting fixes
            return None
        headers = exc.headers or {}
        wait = next((d for d in (_duration(headers.get(h, "")) for h in (
            "retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens")) if d is not None), None)
        if wait is not None and wait <= MAX_RATE_LIMIT_WAIT:
            return max(wait, 0.5)
        tracker().bench(self.quota_key, wait)
        LOGGER.warning("%s rate limited (%s); benched", self.label, detail)
        return None
