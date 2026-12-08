"""Replay the three measured input windows on the frozen synthetic fixture and a bounded budget."""

import hashlib
import json
import os
import re
from copy import deepcopy

import tutoring_openrouter_models as runner

HOLDOUT_SHA = "f9fae6e400a41bf3d81ec12e2f4f94e0a7f6ec7a45638e13cba94e78bf675003"
DEV_SHA = "78a93ef9e57b273d758a23af5a33ee3f0b3ab92e2e17d19d74d9fc5877db3a8a"
BASE_RUNNER_SHA = "3d6f5a7e8de1aacb35c1d421ba446e9cdfbf5e5628cb850ea5acd402c8be5334"
WIDTH = {"width32": 32, "width48": 48, "all_with_transcript": 100000}
# Only these explicitly named mainstream routes may exceed the original economical caps.
# Rates are hard provider ceilings per million tokens, including zero flat per-request fee.
G5 = "openai/gpt-5.4-mini"
PREMIUM_RATES = {
    "openai/gpt-4.1": ("2", "8"),
    G5: ("0.75", "4.5"),
    "anthropic/claude-haiku-4.5": ("1", "5"),
    "anthropic/claude-sonnet-4.6": ("3", "15"),
}
CONTROLS = set(WIDTH)


def safe_error(response):
    """Retain finite diagnostics only; provider messages can echo request text or account info."""
    try:
        error = response.json()["error"]
        details = error.get("metadata")
        details = details if isinstance(details, dict) else {}
        diagnostic = str(error.get("message", "")) + " " + str(details.get("raw", ""))
        categories = {
            "schema_or_format": r"schema|response_format|structured.output",
            "unique_items": r"uniqueitems",
            "token_limit": r"max.tokens|token.limit|context.length",
            "provider_route": r"endpoint|provider.*rout|routing",
            "policy": r"privacy|consent|data.policy|moderation",
            "reasoning": r"thinking|reasoning",
            "model_parameter": r"temperature|unsupported.parameter|parameter.*not.supported",
            "access_or_region": r"region|jurisdiction|geograph",
            "account": r"credit|balance|quota|limit for free|payment",
            "transient_upstream": r"upstream|overload|unavailab|rate.limit",
        }
        code = error.get("code")
        return {
            "code": code if type(code) is int else None,
            "categories": [
                name
                for name, regex in categories.items()
                if re.search(regex, diagnostic, re.IGNORECASE)
            ],
            "message_hash": hashlib.sha256(diagnostic.encode()).hexdigest(),
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"code": None, "categories": [], "message_hash": None}


def guarded_http(http, row):
    class ObservedHTTP:
        async def post(self, url, **kwargs):
            response = await http.post(url, **kwargs)
            if response.status_code != 200:
                row["api_error"] = safe_error(response)
            return response

        async def get(self, url, **kwargs):
            return await http.get(url, **kwargs)

    return ObservedHTTP()


def install(control):
    if control not in CONTROLS:
        raise ValueError("Unregistered supplement control")
    if runner.file_hash(runner.__file__) != BASE_RUNNER_SHA:
        raise RuntimeError("Base runner no longer matches the validated protocol")
    runner.MAX_OUTPUT = 256
    runner.summary_module._MAX_CANDIDATES = WIDTH[control]
    original_body, original_complete = runner.completion_body, runner.complete
    original_ledger, original_prepare, original_record = (
        runner.read_ledger,
        runner.prepare,
        runner.record,
    )
    original_price, original_prices = runner.route_price, runner.prices

    def route_price(model, rates):
        if model not in PREMIUM_RATES:
            return original_price(model, rates)
        prompt, completion = (
            runner.amount(rates["prompt"]),
            runner.amount(rates["completion"]),
        )
        cap_in, cap_out = map(runner.amount, PREMIUM_RATES[model])
        if (
            runner.amount(rates.get("request", 0))
            or prompt * runner.MILLION > cap_in
            or completion * runner.MILLION > cap_out
        ):
            return None
        return prompt, completion

    def prices(model, entry, endpoints=None):
        if model == G5 and entry:
            if "none" not in entry.get("reasoning", {}).get("supported_efforts", ()):
                return None, "reasoning_none_unavailable"
            if endpoints:
                # The common benchmark requires temperature support. For GPT-5.4-mini
                # only, swap that gate for reasoning (effort none); never send temperature.
                endpoints = [
                    dict(
                        ep,
                        supported_parameters=list(ep.get("supported_parameters") or ())
                        + ["temperature"],
                    )
                    for ep in endpoints
                    if "reasoning" in (ep.get("supported_parameters") or ())
                    or "reasoning_effort" in (ep.get("supported_parameters") or ())
                ]
        if model in PREMIUM_RATES and not endpoints:
            # Validated provider endpoint tariff is required for higher-price references.
            return None, "verified_reference_route_unavailable"
        return original_prices(model, entry, endpoints)

    runner.route_price, runner.prices = route_price, prices

    def ledger(file, manifest):
        allowed = {HOLDOUT_SHA, DEV_SHA} if control == "width32" else {HOLDOUT_SHA}
        if manifest["fixture_sha256"] not in allowed:
            raise ValueError(
                "Full-context experiments accept only the preregistered synthetic source"
            )
        return original_ledger(
            file,
            manifest
            | {
                "control": control,
                "control_sha256": runner.file_hash(__file__),
                "candidate_limit": WIDTH.get(control, 32),
                "synthetic_transcript_in_prompt": control == "all_with_transcript",
                "claude_wire_schema": (
                    "portable: types, required, additionalProperties only; full production schema "
                    "repeated in system and applied to every output"
                ),
                "gpt54mini_settings": {
                    "temperature": "omitted",
                    "reasoning_effort": "none",
                },
                "reference_tariff_caps_per_million": {k: list(v) for k, v in PREMIUM_RATES.items()},
            },
        )

    async def prepare(fixtures):
        if control not in WIDTH:
            return await original_prepare(fixtures)
        # Keep the gold for every source lesson, including targets omitted by sampling.
        # The original preflight validates all reachable targets; run its other checks here.
        fixture_by_id = {c["id"]: c for c in fixtures["cases"]}
        lightweight = {"cases": [c | {"targets": []} for c in fixtures["cases"]]}
        prepared = await original_prepare(lightweight)
        output = []
        for c, request, payload, candidates, local in prepared:
            case = fixture_by_id[c["id"]]
            if control == "all_with_transcript" and payload:
                system, user, schema = payload
                json_input = json.loads(user) | {"transcript": case["transcript"]}
                payload = system, json.dumps(json_input, ensure_ascii=False), schema
            output.append((case, request, payload, candidates, local))
        return output

    def body(model, tariff, payload, prompt=None):
        value = original_body(model, tariff, payload, prompt)
        if model.startswith("anthropic/"):
            # Native constrained decoding supports a narrower JSON Schema subset. Keep
            # all original restrictions in the system prompt and the production validator.
            schema = deepcopy(value["response_format"]["json_schema"]["schema"])
            items = schema["properties"]["selected"]
            items.pop("maxItems", None)
            items.pop("uniqueItems", None)
            items["items"].pop("minimum", None)
            value["response_format"]["json_schema"]["schema"] = schema
        if model == G5:
            value.pop("temperature")
            value["reasoning"] = {"effort": "none"}
        return value

    async def complete(http, key, body, row):
        await original_complete(guarded_http(http, row), key, body, row)

    def record(file, row):
        if row.get("event") == "result":
            pool = {entry["quote"] for entry in row["candidates"]}
            row = row | {
                "reachable_targets": len(pool & set(row["targets"])),
                "control": control,
            }
        return original_record(file, row)

    runner.read_ledger, runner.prepare = ledger, prepare
    runner.completion_body, runner.complete, runner.record = body, complete, record


if __name__ == "__main__":
    install(os.environ["PREPA_BENCHMARK_CONTROL"])
    runner.main()
