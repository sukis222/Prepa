"""Direct OpenAI adapter through httpx.MockTransport; no network or real key."""

import asyncio
import json

import httpx
import pytest

from prepa.agents.contracts import ImageInput
from prepa.llm import LLMError
from prepa.llm.openai import OpenAILLM, OpenAISettings
from prepa.llm.usage import MeteredLLM, RoleTotals

PNG = ImageInput("image/png", b"\x89PNG fake")


def run(coroutine):
    return asyncio.run(coroutine)


def answer(content='{"verdict":"ok"}', finish="stop", **message):
    return {
        "choices": [{"finish_reason": finish, "message": {"content": content, **message}}],
        "usage": {"prompt_tokens": 1500, "completion_tokens": 500},
    }


def client(handler, **settings):
    options = {"api_key": "openai-secret", "model": "gpt-vision", **settings}
    return OpenAILLM(
        OpenAISettings(**options), http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


def test_wire_format_images_and_cost():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "gpt-vision"})
        return httpx.Response(200, json=answer())

    llm = client(handler, reasoning_effort="low", image_detail="low", input_price=2, output_price=8)
    totals = RoleTotals()
    metered = MeteredLLM(llm, role="homework_check", provider="openai", model="m", totals=totals)
    run(metered.check_model())
    result = run(
        metered.generate(
            system_prompt="s", user_prompt="u", response_schema={"title": "Check"}, images=[PNG]
        )
    )
    assert result == {"verdict": "ok"}
    check, post = requests
    assert str(check.url).endswith("/v1/models/gpt-vision")
    assert post.headers["authorization"] == "Bearer openai-secret"
    body = json.loads(post.content)
    assert body["model"] == "gpt-vision" and body["max_completion_tokens"] == 4096
    assert body["reasoning_effort"] == "low"
    assert body["response_format"]["json_schema"]["name"] == "Check"
    assert body["messages"][0]["content"].startswith("s\n")
    user = body["messages"][1]["content"]
    assert user[0] == {"type": "text", "text": "u"}
    assert user[1]["image_url"]["detail"] == "low"
    assert totals.cost_usd == pytest.approx((1500 * 2 + 500 * 8) / 1e6)
    assert "openai-secret" not in repr(llm.settings)
    run(llm.aclose())


def test_text_only_call_and_unknown_cost():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=answer())

    totals = RoleTotals()
    llm = MeteredLLM(client(handler), role="r", provider="openai", model="m", totals=totals)
    run(llm.generate(system_prompt="s", user_prompt="u", response_schema={}))
    assert bodies[0]["messages"][1]["content"] == "u"
    assert "reasoning_effort" not in bodies[0]
    assert bodies[0]["response_format"]["json_schema"]["name"] == "PrepaResponse"
    assert totals.calls_without_cost == 1


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(401), "authentication"),
        (httpx.Response(429), "rate_limit"),
        (httpx.Response(500), "provider_unavailable"),
        (httpx.Response(418), "unavailable"),
        (httpx.Response(200, content=b"x" * 1_000_001), "response_too_large"),
        (httpx.Response(200, content=b"not json"), "invalid_response"),
        (httpx.Response(200, json={"error": {}}), "invalid_response"),
        (httpx.Response(200, json=answer(finish="length")), "incomplete_response"),
        (httpx.Response(200, json=answer(refusal="no")), "refused"),
        (httpx.Response(200, json=answer(content="[1]")), "invalid_response"),
        (httpx.Response(200, json=answer(content=None)), "invalid_response"),
        (httpx.Response(200, json={"choices": []}), "invalid_response"),
    ],
)
def test_errors_are_sanitized(response, code):
    llm = client(lambda request: response)
    with pytest.raises(LLMError) as error:
        run(llm.generate(system_prompt="s", user_prompt="u", response_schema={}))
    assert error.value.code == code and str(error.value) == f"OpenAI: {code}"
    assert "openai-secret" not in str(error.value)


@pytest.mark.parametrize(
    ("exception", "code"),
    [(httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectError("down"), "unavailable")],
)
def test_network_errors(exception, code):
    def handler(request):
        raise exception

    with pytest.raises(LLMError) as error:
        run(client(handler).generate(system_prompt="s", user_prompt="u", response_schema={}))
    assert error.value.code == code


def test_input_limit_is_checked_before_sending():
    llm = client(lambda request: pytest.fail("no request expected"))
    with pytest.raises(LLMError, match="input_too_large"):
        run(llm.generate(system_prompt="s", user_prompt="x" * 300_001, response_schema={}))


@pytest.mark.parametrize(
    "options",
    [
        {"api_key": " "},
        {"model": "two words"},
        {"timeout_seconds": 0},
        {"max_output_tokens": 10},
        {"input_price": -1},
    ],
)
def test_bad_settings(options):
    with pytest.raises(ValueError):
        OpenAISettings(**{"api_key": "k", "model": "m", **options})


def test_cost_needs_both_prices_and_token_counts():
    priced = OpenAISettings(api_key="k", model="m", input_price=1, output_price=2)
    assert priced.cost(None, 5) is None
    assert OpenAISettings(api_key="k", model="m").cost(1, 1) is None
