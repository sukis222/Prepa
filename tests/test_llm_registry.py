"""Role registry, per-call accounting and image input; no network calls."""

import asyncio
import base64
import json
import logging

import httpx
import pytest

from prepa.agents.contracts import ImageInput
from prepa.llm import LLMError, ModelRegistry, Role, roles
from prepa.llm.fallback import RateLimitFallbackLLM
from prepa.llm.images import MAX_IMAGE_BYTES, check_images, user_content
from prepa.llm.ollama import OllamaLLM, OllamaSettings
from prepa.llm.openai import OpenAILLM
from prepa.llm.openrouter import DEFAULT_MODEL, OpenRouterLLM, OpenRouterSettings, PaidRouteSettings
from prepa.llm.usage import MeteredLLM, RoleTotals, report_usage

PNG = ImageInput("image/png", b"\x89PNG fake")
ENV = (
    "LLM_PROVIDER",
    "OPENROUTER_MODEL",
    "OPENROUTER_BASE_URL",
    "TUTORING_SUMMARIZER",
    "TUTORING_SUMMARIZER_MODEL",
    "HOMEWORK_CHECK_MODEL",
    "HOMEWORK_CHECK_PROVIDER",
    "HOMEWORK_CHECK_REASONING",
    "HOMEWORK_CHECK_IMAGE_DETAIL",
    "HOMEWORK_CHECK_MAX_TOKENS",
    "HOMEWORK_CHECK_INPUT_PRICE",
    "HOMEWORK_CHECK_OUTPUT_PRICE",
    "HOMEWORK_CHECK_OPENROUTER_PROVIDERS",
    "HINT_MODEL",
    "HINT_PROVIDER",
    "HINT_REASONING",
    "HINT_MAX_TOKENS",
    "HINT_INPUT_PRICE",
    "HINT_OUTPUT_PRICE",
    "LLM_MODEL",
    "TUTORING_ROUTER_PROVIDER",
    "TUTORING_ROUTER_MODEL",
    "TUTORING_SUMMARIZER_REASONING",
    "OLLAMA_MODEL",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "router-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")


def run(coroutine):
    return asyncio.run(coroutine)


def inner(llm):
    assert isinstance(llm, MeteredLLM)
    return llm.inner


@pytest.mark.parametrize(
    ("provider", "kind"),
    [("openrouter", OpenRouterLLM), ("ollama", OllamaLLM), ("auto", RateLimitFallbackLLM)],
)
def test_preparation_keeps_llm_provider_meaning(monkeypatch, provider, kind):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    registry = ModelRegistry()
    llm = registry.get(Role.PREPARATION)
    assert isinstance(inner(llm), kind)
    assert llm.role == "preparation" and registry.get(Role.PREPARATION) is llm
    run(registry.aclose())


def test_unknown_preparation_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gpt")
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        ModelRegistry().get(Role.PREPARATION)


def test_free_model_is_shared_between_tutoring_roles(monkeypatch):
    monkeypatch.setenv("TUTORING_SUMMARIZER", "openrouter")
    registry = ModelRegistry()
    router, summary = registry.get(Role.TUTORING_ROUTER), registry.get(Role.TUTORING_SUMMARY)
    assert router is not summary and inner(router) is inner(summary)
    assert inner(router).settings.model == DEFAULT_MODEL
    run(registry.aclose())


@pytest.mark.parametrize(
    ("summarizer", "model", "expected"),
    [
        ("local", "", None),
        ("openrouter", "openrouter/auto", None),
        ("openrouter", "openai/gpt-6.1-terra", "openai/gpt-6.1-terra"),
    ],
)
def test_tutoring_summary_configuration(monkeypatch, summarizer, model, expected):
    monkeypatch.setenv("TUTORING_SUMMARIZER", summarizer)
    monkeypatch.setenv("TUTORING_SUMMARIZER_MODEL", model)
    llm = ModelRegistry().get(Role.TUTORING_SUMMARY)
    assert (llm and llm.model) == expected


def test_homework_role_is_off_without_model():
    registry = ModelRegistry()
    assert registry.get(Role.HOMEWORK_CHECK) is None
    with pytest.raises(ValueError, match="homework_check"):
        registry.require(Role.HOMEWORK_CHECK)


def test_homework_openai_profile(monkeypatch):
    monkeypatch.setenv("HOMEWORK_CHECK_MODEL", "gpt-vision")
    monkeypatch.setenv("HOMEWORK_CHECK_REASONING", "low")
    monkeypatch.setenv("HOMEWORK_CHECK_IMAGE_DETAIL", "auto")
    monkeypatch.setenv("HOMEWORK_CHECK_MAX_TOKENS", "2048")
    monkeypatch.setenv("HOMEWORK_CHECK_INPUT_PRICE", "2")
    monkeypatch.setenv("HOMEWORK_CHECK_OUTPUT_PRICE", "8")
    llm = ModelRegistry().require(Role.HOMEWORK_CHECK)
    settings = inner(llm).settings
    assert isinstance(inner(llm), OpenAILLM) and llm.provider == "openai"
    assert (settings.model, settings.reasoning_effort, settings.image_detail) == (
        "gpt-vision",
        "low",
        "auto",
    )
    assert (settings.max_output_tokens, settings.input_price, settings.output_price) == (
        2048,
        2.0,
        8.0,
    )
    assert "openai-secret" not in repr(settings)


def test_hint_role_reads_its_own_prefix(monkeypatch):
    assert ModelRegistry().get(Role.HINT) is None
    monkeypatch.setenv("HINT_MODEL", "gpt-text")
    monkeypatch.setenv("HINT_REASONING", "minimal")
    monkeypatch.setenv("HOMEWORK_CHECK_MODEL", "gpt-vision")
    registry = ModelRegistry()
    hint, check = registry.require(Role.HINT), registry.require(Role.HOMEWORK_CHECK)
    assert (inner(hint).settings.model, inner(hint).settings.max_output_tokens) == (
        "gpt-text",
        4000,
    )
    assert inner(hint).settings.reasoning_effort == "minimal"
    assert inner(check).settings.max_output_tokens == 16000 and hint.role == Role.HINT
    monkeypatch.setenv("HINT_MAX_TOKENS", "many")
    with pytest.raises(ValueError, match="HINT_MAX_TOKENS"):
        ModelRegistry().get(Role.HINT)


def test_homework_ollama_profile(monkeypatch):
    monkeypatch.setenv("HOMEWORK_CHECK_MODEL", "qwen-vl")
    monkeypatch.setenv("HOMEWORK_CHECK_PROVIDER", "ollama")
    llm = ModelRegistry().require(Role.HOMEWORK_CHECK)
    assert isinstance(inner(llm), OllamaLLM) and inner(llm).settings.model == "qwen-vl"


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("HOMEWORK_CHECK_PROVIDER", "anthropic", "PROVIDER"),
        ("HOMEWORK_CHECK_REASONING", "max", "REASONING"),
        ("HOMEWORK_CHECK_IMAGE_DETAIL", "full", "DETAIL"),
        ("HOMEWORK_CHECK_MAX_TOKENS", "lots", "MAX_TOKENS"),
        ("HOMEWORK_CHECK_INPUT_PRICE", "cheap", "INPUT_PRICE"),
    ],
)
def test_homework_configuration_errors(monkeypatch, name, value, message):
    monkeypatch.setenv("HOMEWORK_CHECK_MODEL", "gpt-vision")
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=message):
        ModelRegistry().get(Role.HOMEWORK_CHECK)


def test_registry_closes_every_adapter_once_and_reports_first_error(monkeypatch):
    closed = []

    class Adapter:
        def __init__(self, settings, fail=False):
            self.settings, self.fail = settings, fail

        async def aclose(self):
            closed.append(self)
            if self.fail:
                raise RuntimeError("close failed")

    monkeypatch.setattr(roles, "OpenRouterLLM", lambda settings: Adapter(settings, fail=True))
    monkeypatch.setenv("TUTORING_SUMMARIZER", "openrouter")
    monkeypatch.setenv("HOMEWORK_CHECK_MODEL", "gpt-vision")
    monkeypatch.setattr(roles, "OpenAILLM", Adapter)

    async def scenario():
        async with ModelRegistry() as registry:
            for role in Role:
                registry.get(role)

    with pytest.raises(RuntimeError, match="close failed"):
        run(scenario())
    assert len(closed) == 2  # one OpenRouter client shared by three roles, one OpenAI client


class Fake:
    def __init__(self, *, error=None, usage=None):
        self.error, self.usage, self.calls = error, usage, []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.usage is not None:
            report_usage(**self.usage)
        if self.error is not None:
            raise self.error
        return {"ok": True}

    async def check_model(self):
        self.calls.append("check")

    async def aclose(self):
        pass


def metered(adapter, totals=None):
    ticks = iter([10.0, 12.5])
    return MeteredLLM(
        adapter,
        role="homework_check",
        provider="openai",
        model="m",
        totals=totals or RoleTotals(),
        clock=lambda: next(ticks),
    )


def test_metering_logs_tokens_cost_latency_without_content(caplog):
    caplog.set_level(logging.INFO, "prepa.llm.usage")
    adapter = Fake(usage={"input_tokens": 1200, "output_tokens": 300, "cost_usd": 0.004})
    llm = metered(adapter)
    args = {"system_prompt": "secret prompt", "user_prompt": "u", "response_schema": {}}
    assert run(llm.generate(**args)) == {"ok": True}
    assert "images" not in adapter.calls[0]
    run(llm.check_model())
    assert adapter.calls[-1] == "check"
    (record,) = caplog.records
    message = record.getMessage()
    assert "role=homework_check" in message and "outcome=ok" in message
    assert "input_tokens=1200 output_tokens=300 cost_usd=0.004000 latency_s=2.50" in message
    assert "secret prompt" not in message
    totals = llm.totals
    assert (totals.calls, totals.errors, totals.input_tokens, totals.cost_usd) == (
        1,
        0,
        1200,
        0.004,
    )


@pytest.mark.parametrize(
    ("error", "outcome"), [(LLMError("rate_limit"), "rate_limit"), (TimeoutError(), "timeout")]
)
def test_metering_counts_failures_and_unknown_cost(caplog, error, outcome):
    caplog.set_level(logging.INFO, "prepa.llm.usage")
    llm = metered(Fake(error=error))
    with pytest.raises(type(error)):
        run(llm.generate(system_prompt="s", user_prompt="u", response_schema={}, images=[PNG]))
    assert llm.inner.calls[0]["images"] == [PNG]
    assert f"outcome={outcome}" in caplog.text and "cost_usd=unknown" in caplog.text
    assert (llm.totals.errors, llm.totals.calls_without_cost) == (1, 1)


def test_report_usage_ignores_invalid_values_and_calls_outside_metering():
    report_usage(input_tokens=5)  # no active call: nothing happens
    llm = metered(Fake(usage={"input_tokens": -1, "output_tokens": True, "cost_usd": "1"}))
    run(llm.generate(system_prompt="s", user_prompt="u", response_schema={}))
    assert (llm.totals.input_tokens, llm.totals.calls_without_cost) == (0, 1)


@pytest.mark.parametrize(
    ("images", "code"),
    [
        ([PNG] * 11, "too_many_images"),
        ([ImageInput("image/gif", b"x")], "invalid_image"),  # type: ignore[arg-type]
        ([ImageInput("image/png", b"")], "invalid_image"),
        ([ImageInput("image/png", b"x" * (MAX_IMAGE_BYTES + 1))], "image_too_large"),
    ],
)
def test_image_limits(images, code):
    with pytest.raises(LLMError) as error:
        check_images(images)
    assert error.value.code == code


def test_user_content_without_images_is_the_plain_prompt():
    assert user_content("u", []) == "u"
    url = user_content("u", [PNG])[1]["image_url"]["url"]
    assert url == "data:image/png;base64," + base64.b64encode(PNG.data).decode()


def test_openrouter_sends_images_and_reports_usage():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 20, "cost": 0},
            },
        )

    settings = OpenRouterSettings(api_key="router-secret")
    llm = OpenRouterLLM(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    totals = RoleTotals()
    wrapped = MeteredLLM(llm, role="r", provider="openrouter", model="m", totals=totals)
    run(wrapped.generate(system_prompt="s", user_prompt="u", response_schema={}, images=[PNG]))
    content = bodies[0]["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "u"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert (totals.input_tokens, totals.output_tokens, totals.cost_usd) == (900, 20, 0.0)


def test_ollama_sends_images_and_reports_local_usage():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "done": True,
                "done_reason": "stop",
                "message": {"role": "assistant", "content": '{"ok":true}'},
                "prompt_eval_count": 50,
                "eval_count": 7,
            },
        )

    llm = OllamaLLM(
        OllamaSettings(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    totals = RoleTotals()
    wrapped = MeteredLLM(llm, role="r", provider="ollama", model="m", totals=totals)
    run(wrapped.generate(system_prompt="s", user_prompt="u", response_schema={}, images=[PNG]))
    assert bodies[0]["messages"][1]["images"] == [base64.b64encode(PNG.data).decode()]
    assert (totals.input_tokens, totals.output_tokens, totals.cost_usd) == (50, 7, 0.0)


def test_fallback_passes_images_to_the_local_model():
    calls = []

    class Primary:
        async def generate(self, **kwargs):
            raise LLMError("rate_limit")

    class Local:
        async def check_model(self):
            pass

        async def generate(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True}

    llm = RateLimitFallbackLLM(Primary(), Local())  # type: ignore[arg-type]
    run(llm.generate(system_prompt="s", user_prompt="u", response_schema={}, images=[PNG]))
    assert calls[0]["images"] == [PNG]


# Provider per role ----------------------------------------------------------------------


def test_preparation_on_openai_needs_its_model(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(ValueError, match="LLM_MODEL"):
        ModelRegistry().get(Role.PREPARATION)
    monkeypatch.setenv("LLM_MODEL", "gpt-text")
    llm = ModelRegistry().require(Role.PREPARATION)
    assert isinstance(inner(llm), OpenAILLM) and inner(llm).settings.max_output_tokens == 8192


@pytest.mark.parametrize(
    ("provider", "model", "kind"),
    [("openai", "gpt-nano", OpenAILLM), ("ollama", "qwen", OllamaLLM)],
)
def test_router_can_leave_openrouter(monkeypatch, provider, model, kind):
    monkeypatch.setenv("TUTORING_ROUTER_PROVIDER", provider)
    with pytest.raises(ValueError, match="TUTORING_ROUTER_MODEL"):
        ModelRegistry().get(Role.TUTORING_ROUTER)
    monkeypatch.setenv("TUTORING_ROUTER_MODEL", model)
    llm = ModelRegistry().require(Role.TUTORING_ROUTER)
    assert isinstance(inner(llm), kind) and llm.provider == provider


def test_router_paid_openrouter_route(monkeypatch):
    monkeypatch.setenv("TUTORING_ROUTER_MODEL", "openai/gpt-5.4-nano")
    with pytest.raises(ValueError, match="TUTORING_ROUTER_INPUT_PRICE"):
        ModelRegistry().get(Role.TUTORING_ROUTER)
    monkeypatch.setenv("TUTORING_ROUTER_INPUT_PRICE", "0.2")
    monkeypatch.setenv("TUTORING_ROUTER_OUTPUT_PRICE", "1.25")
    settings = inner(ModelRegistry().require(Role.TUTORING_ROUTER)).settings
    assert isinstance(settings, PaidRouteSettings) and settings.max_tokens == 1024


@pytest.mark.parametrize(("mode", "kind"), [("openai", OpenAILLM), ("ollama", OllamaLLM)])
def test_summary_on_openai_or_ollama(monkeypatch, mode, kind):
    monkeypatch.setenv("TUTORING_SUMMARIZER", mode)
    assert ModelRegistry().get(Role.TUTORING_SUMMARY) is None  # no model: local selection
    monkeypatch.setenv("TUTORING_SUMMARIZER_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("TUTORING_SUMMARIZER_REASONING", "low")
    llm = ModelRegistry().require(Role.TUTORING_SUMMARY)
    assert isinstance(inner(llm), kind)
    if kind is OpenAILLM:
        assert inner(llm).settings.reasoning_effort == "low"


def test_summary_with_broken_openai_settings_falls_back_to_local(monkeypatch):
    monkeypatch.setenv("TUTORING_SUMMARIZER", "openai")
    monkeypatch.setenv("TUTORING_SUMMARIZER_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("TUTORING_SUMMARIZER_REASONING", "max")
    assert ModelRegistry().get(Role.TUTORING_SUMMARY) is None


def test_homework_and_hints_on_one_openrouter_key(monkeypatch):
    for prefix in ("HOMEWORK_CHECK", "HINT"):
        monkeypatch.setenv(f"{prefix}_PROVIDER", "openrouter")
        monkeypatch.setenv(f"{prefix}_MODEL", "openai/gpt-6.1-terra")
    with pytest.raises(ValueError, match="HOMEWORK_CHECK_INPUT_PRICE"):
        ModelRegistry().get(Role.HOMEWORK_CHECK)
    for prefix in ("HOMEWORK_CHECK", "HINT"):
        monkeypatch.setenv(f"{prefix}_INPUT_PRICE", "1")
        monkeypatch.setenv(f"{prefix}_OUTPUT_PRICE", "5")
    monkeypatch.setenv("HOMEWORK_CHECK_OPENROUTER_PROVIDERS", "openai, azure")
    monkeypatch.setenv("HOMEWORK_CHECK_REASONING", "medium")
    monkeypatch.delenv("OPENAI_API_KEY")
    registry = ModelRegistry()
    check, hint = registry.require(Role.HOMEWORK_CHECK), registry.require(Role.HINT)
    route = inner(check).settings
    assert isinstance(route, PaidRouteSettings) and check.provider == "openrouter"
    assert (route.providers, route.effort, route.image_detail, route.max_tokens) == (
        ("openai", "azure"),
        "medium",
        "high",
        16000,
    )
    assert inner(hint).settings.max_tokens == 4000 and inner(hint) is not inner(check)
    assert route.api_key == "router-secret"
