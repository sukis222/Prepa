"""Measure tutoring quote selection on synthetic cases with a resumable USD budget.

Run on macOS/Linux. Only this experiment makes paid calls. The bot keeps its own
free-only OpenRouter settings. Run --help for the CLI and supply a private key file.
"""

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
from dotenv import dotenv_values

from prepa.llm import LLMError
from prepa.llm.openrouter import BASE_URL
from prepa.schemas.tutoring import ToolRequest
from prepa.tutoring import summary as summary_module
from prepa.tutoring.summary import SELECTION_PROMPT, QuoteSelection, TutorSummarizer

if __package__:
    from .tutoring_local_models import displayed_scores, scores
else:
    from tutoring_local_models import displayed_scores, scores

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures/tutoring_quote_benchmark.json"
MAX_OUTPUT = 256
MILLION = Decimal(1_000_000)


def now():
    return datetime.now(UTC).isoformat()


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def amount(value):
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid USD amount")
    return result


def read_key(path):
    # Do not source shell code or modify the environment.
    values = dotenv_values(path, interpolate=False)
    key = values.get("OPENROUTER_API_KEY") or path.read_text().strip()
    if not key.startswith("sk-or-") or len(key.split()) != 1:
        raise ValueError("Expected an OpenRouter key or OPENROUTER_API_KEY in --key-file")
    return key


def record(file, event):
    file.write(json.dumps(event | {"timestamp": now()}, ensure_ascii=False) + "\n")
    file.flush()
    os.fsync(file.fileno())


def sample_id(row):
    return row["model"], row["case"], row["trial"]


def update_failures(failures, row):
    """Skip a fixed bad route or two consecutive infrastructure failures for one model."""
    if not row["called"]:
        return
    model = row["model"]
    status = row["http_status"]
    if status in (400, 403, 404):
        failures[model] = 2
    elif row["status"] in ("transport_error", "http_error") or (
        row["cost_usd"] is None and row["raw"] is None
    ):
        failures[model] = failures.get(model, 0) + 1
    else:
        failures[model] = 0


def read_ledger(file, manifest):
    file.seek(0)
    rows = [json.loads(line) for line in file]
    if not rows:
        record(file, manifest)
    elif any(rows[0].get(k) != v for k, v in manifest.items()):
        raise ValueError("Run settings changed. Resume with identical CLI, fixtures and code.")
    # Every reserve survives a process or network failure; no paid attempt is silently repeated.
    accounted = {}
    finished = set()
    failures = {}
    for entry in rows[1:]:
        key = sample_id(entry)
        if entry["event"] == "reserve":
            if key in accounted:
                raise ValueError("Duplicate reservation in existing ledger")
            accounted[key] = amount(entry["reserve_usd"])
        elif entry["event"] == "result":
            if key in finished or (entry["called"] and key not in accounted):
                raise ValueError("Inconsistent result in existing ledger")
            finished.add(key)
            update_failures(failures, entry)
            if entry["cost_usd"] is not None:
                accounted[key] = amount(entry["cost_usd"])
        else:
            raise ValueError("Unrecognised ledger event")
    return set(accounted) | finished, sum(accounted.values(), Decimal(0)), failures


class ReplayLLM:
    """Capture the exact production request; optionally replay the received raw response."""

    def __init__(self, raw='{"selected":[]}'):
        self.payload = None
        self.raw = raw

    async def generate(self, *, system_prompt, user_prompt, response_schema):
        self.payload = system_prompt, user_prompt, response_schema
        if self.raw is None:
            raise LLMError("experiment_request_failed")
        return self.raw


async def prepare(fixtures):
    cases = []
    for case in fixtures["cases"]:
        request = ToolRequest(
            request_id=case["id"], work=case["transcript"], student_context=case.get("context", "")
        )
        capture = ReplayLLM()
        local = await TutorSummarizer()(request)
        await TutorSummarizer(capture)(request)
        payload = capture.payload
        candidates = json.loads(payload[1])["candidates"] if payload else []
        quotes = {item["quote"] for item in candidates}
        if bool(payload) == case["early_exit"] or not set(case["targets"]) <= quotes:
            raise ValueError(f"Fixture and production candidate extraction disagree: {case['id']}")
        if len(quotes) != len(candidates) or set(case["targets"]) & set(case["forbidden"]):
            raise ValueError(f"Ambiguous gold quotes in case {case['id']}")
        cases.append((case, request, payload, candidates, local))
    if len({case[0]["id"] for case in cases}) != len(cases):
        raise ValueError("Duplicate fixture IDs")
    return cases


def route_price(model, rates):
    prompt, completion = amount(rates["prompt"]), amount(rates["completion"])
    free = model.endswith(":free")
    if (
        amount(rates.get("request", 0))
        or free != (prompt == completion == 0)
        or prompt * MILLION > Decimal("1.2")
        or completion * MILLION > 3
    ):
        return None
    return prompt, completion


def prices(model, entry, endpoints=None):
    if entry is None:
        return None, "missing_from_catalog"
    required = {"structured_outputs", "response_format"}
    if not required <= set(entry.get("supported_parameters", ())):
        return None, "structured_outputs_unavailable"

    # Rank standard routes by a fixed input:output weighting for this short-output task.
    # Take the price pair from the same route. Catalog minima can belong to different hosts.
    routes = []
    for endpoint in endpoints or []:
        if endpoint.get("status", 0) != 0 or not endpoint.get("tag"):
            continue
        if not (required | {"temperature"}) <= set(endpoint.get("supported_parameters") or ()):
            continue
        rate = route_price(model, endpoint["pricing"])
        if rate:
            flex = endpoint.get("service_tier") not in (None, "default", "standard")
            routes.append((flex, rate[0] * 8 + rate[1], endpoint["tag"], rate, endpoint["pricing"]))
    routes.sort(key=lambda r: r[:3])
    if routes:
        # Distinct eligible providers allow price sorting without automatic request retries.
        routes = [r for r in routes if r[0] == routes[0][0]][:3]
        tags = [r[2] for r in routes]
        prompt = max(r[3][0] for r in routes)
        completion = max(r[3][1] for r in routes)
        terms = [r[4] for r in routes]
        source = "public_endpoints"
    else:
        if endpoints is not None:
            return None, "no_compatible_affordable_route"
        rate = route_price(model, entry["pricing"])
        if rate is None:
            return None, "unexpected_price"
        tags = []
        # Some model variants publish only aggregate rates; allow a bounded routing margin.
        prompt = min(rate[0] * 2, Decimal("1.2") / MILLION)
        completion = min(rate[1] * 2, Decimal(3) / MILLION)
        terms = [entry["pricing"]]
        source = "catalog_with_price_ceiling"

    # Reserve the full advertised context, not a heuristic token estimate. An ambiguous
    # network failure retains this amount, while confirmed usage releases the difference.
    contexts = [int(entry["context_length"])]
    contexts.extend(
        int(ep["context_length"])
        for ep in endpoints or ()
        if ep.get("tag") in tags and ep.get("context_length")
    )
    context = max(contexts)
    if context <= 0:
        return None, "invalid_context_length"
    input_rate = max(
        prompt,
        *(amount(r.get(k, 0)) for r in terms for k in ("input_cache_read", "input_cache_write")),
    )
    output_rate = max(completion, *(amount(r.get("internal_reasoning", 0)) for r in terms))
    return {
        "prompt": str(prompt),
        "completion": str(completion),
        "routes": tags,
        "source": source,
        "context_length": context,
        "input_cap": str(input_rate),
        "output_cap": str(output_rate),
        "reserve": str(input_rate * context + output_rate * MAX_OUTPUT),
    }, None


async def tariff_for(http, model, entry):
    # This GET is public. The API key is sent only to official completion / generation routes.
    endpoints = None
    if entry:
        try:
            response = await http.get(f"{BASE_URL}/models/{model}/endpoints")
            if response.status_code == 200:
                endpoints = response.json()["data"]["endpoints"]
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            pass
    try:
        return prices(model, entry, endpoints)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None, "invalid_catalog_pricing"


def completion_body(model, tariff, payload, prompt=None):
    system, user, schema = payload
    system = prompt or system
    # Match the production OpenRouterLLM.generate prompt, temperature, and schema mode.
    system += "\nТочная JSON Schema результата (объект без Markdown и обёрток):\n"
    system += json.dumps(schema, ensure_ascii=False)
    return {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.2,
        "max_tokens": MAX_OUTPUT,
        "provider": {
            "allow_fallbacks": False,
            "require_parameters": True,
            **({"only": tariff["routes"]} if tariff["routes"] else {}),
            "sort": "price",
            "max_price": {
                "prompt": float(amount(tariff["prompt"]) * MILLION),
                "completion": float(amount(tariff["completion"]) * MILLION),
                "request": 0,
            },
        },
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema["title"], "strict": False, "schema": schema},
        },
    }


def score_raw(row):
    if isinstance(row["raw"], str):
        try:
            selection = QuoteSelection.model_validate_json(row["raw"])
            by_id = {c["id"]: c["quote"] for c in row["candidates"]}
            row["selected_quotes"] = [by_id[i] for i in selection.selected]
            row["selected_ids"] = list(selection.selected)
            row["schema_valid"] = True
        except (ValueError, KeyError):
            pass
    if row["status"] == "ok" and not row["schema_valid"]:
        row["status"] = "invalid_response"
    row["model_scores"] = scores(row, set(row["selected_quotes"]))
    row["model_scores"]["strict"] &= row["schema_valid"] and row["status"] == "ok"
    if not row["targets"] and row["selected_quotes"]:
        row["model_scores"]["strict"] = False


async def recover_cost(http, key, row):
    """A read-only lookup can recover billing metadata without generating a second response."""
    try:
        response = await http.get(
            BASE_URL + "/generation",
            params={"id": row["generation_id"]},
            headers={"Authorization": "Bearer " + key},
        )
        if response.status_code == 200:
            info = response.json()["data"]
            if info.get("id") == row["generation_id"] and info.get("total_cost") is not None:
                row["cost_usd"] = str(amount(info["total_cost"]))
                row["billing_source"] = "generation.total_cost"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError):
        pass  # Keep the entire reserve when the router cannot confirm the cost.


async def complete(http, key, body, row):
    started = time.monotonic()
    try:
        # httpx performs no automatic retries or off-origin redirects.
        response = await http.post(
            BASE_URL + "/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json=body,
        )
        row["http_status"] = response.status_code
        if response.status_code != 200:
            row["status"] = "http_error"
            return
        value = response.json()
        row["generation_id"] = value.get("id")
        row["actual_model"] = value.get("model")
        row["provider"] = value.get("provider")
        usage = value.get("usage")
        if isinstance(usage, dict):
            row["usage"] = usage
            if usage.get("cost") is not None:
                row["cost_usd"] = str(amount(usage["cost"]))
                row["billing_source"] = "usage.cost"
        choice = value["choices"][0]
        row["finish_reason"] = choice.get("finish_reason")
        content = choice["message"].get("content")
        row["raw"] = content if isinstance(content, str) else None
        row["status"] = "ok" if row["finish_reason"] == "stop" else "incomplete"
    except httpx.HTTPError as error:
        row["status"] = "transport_error"
        row["error_type"] = type(error).__name__
    except (ValueError, KeyError, IndexError, TypeError, ArithmeticError):
        row["status"] = "invalid_response"
    finally:
        row["seconds"] = round(time.monotonic() - started, 3)
        if row["cost_usd"] is None and row["generation_id"]:
            await recover_cost(http, key, row)


async def run(args):
    cases = await prepare(json.loads(args.fixtures.read_bytes()))
    models = list(dict.fromkeys(args.models))
    limit = amount(args.budget_usd)
    if args.repeats < 1 or limit <= 0 or limit > 5 or len(models) != len(args.models):
        raise ValueError("Specify unique model IDs, positive repeats and a USD budget of at most 5")
    key = read_key(args.key_file)
    prompt_path = getattr(args, "prompt_file", None)
    prompt = prompt_path.read_text(encoding="utf-8").strip() if prompt_path else SELECTION_PROMPT
    if (
        not prompt
        or len(prompt) > 16000
        or "sk-or-" in prompt
        or "openrouter_api_key" in prompt.lower()
    ):
        raise ValueError("Invalid benchmark prompt file")
    manifest = {
        "event": "manifest",
        "version": 1,
        "models": models,
        "fixture_sha256": file_hash(args.fixtures),
        "summary_sha256": file_hash(summary_module.__file__),
        "scoring_sha256": file_hash(HERE / "tutoring_local_models.py"),
        "prompt_variant": prompt_path.name if prompt_path else "production",
        "system_prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "runner_sha256": file_hash(__file__),
        "repeats": args.repeats,
        "budget_usd": str(limit.normalize()),
        "max_tokens": MAX_OUTPUT,
        "temperature": 0.2,
    }
    args.output.parent.mkdir(exist_ok=True, parents=True)
    async with httpx.AsyncClient(timeout=80, follow_redirects=False) as http:
        catalog = await http.get(BASE_URL + "/models")
        catalog.raise_for_status()
        entries = {item["id"]: item for item in catalog.json()["data"]}
        tariffs = {model: await tariff_for(http, model, entries.get(model)) for model in models}
        with args.output.open("a+", encoding="utf-8") as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            done, spent, failures = read_ledger(file, manifest)
            for trial in range(1, args.repeats + 1):
                for i, prepared in enumerate(cases):
                    case, request, payload, candidates, local = prepared
                    offset = (i + trial - 1) % len(models)
                    for model in models[offset:] + models[:offset]:
                        if (model, case["id"], trial) in done:
                            continue
                        tariff, reason = tariffs[model]
                        sample = {"model": model, "case": case["id"], "trial": trial}
                        row = {
                            **sample,
                            "event": "result",
                            "called": False,
                            "status": "early_exit",
                            "properties": case["properties"],
                            "targets": case["targets"],
                            "forbidden": case["forbidden"],
                            "early_exit": case["early_exit"],
                            "candidates": candidates,
                            "selected_ids": [],
                            "selected_quotes": [],
                            "schema_valid": False,
                            "provider": None,
                            "actual_model": None,
                            "finish_reason": None,
                            "generation_id": None,
                            "raw": None,
                            "http_status": None,
                            "usage": {},
                            "seconds": None,
                            "cost_usd": "0",
                            "billing_source": None,
                            "catalog": tariff,
                            "local_scores": displayed_scores(case, local),
                        }
                        if payload and reason:
                            row["status"] = reason
                        elif payload and failures.get(model, 0) >= 2:
                            row["status"] = "route_skipped_after_failures"
                        elif payload and spent + amount(tariff["reserve"]) > limit:
                            row["status"] = "budget_skipped"
                        elif payload:
                            reserve = amount(tariff["reserve"])
                            record(file, sample | {"event": "reserve", "reserve_usd": str(reserve)})
                            row.update(called=True, cost_usd=None)
                            await complete(
                                http, key, completion_body(model, tariff, payload, prompt), row
                            )
                            spent += reserve if row["cost_usd"] is None else amount(row["cost_usd"])
                        score_raw(row)
                        final = await TutorSummarizer(
                            ReplayLLM(row["raw"] if row["status"] == "ok" else None)
                        )(request)
                        row.update(
                            summary=final.summary,
                            compact=final.compact,
                            display=final.text,
                            final_scores=displayed_scores(case, final),
                        )
                        record(file, row)
                        update_failures(failures, row)
                        print(
                            trial,
                            model,
                            case["id"],
                            row["status"],
                            f"accounted=${spent}",
                            flush=True,
                        )
                        if row["http_status"] in (401, 402) or spent > limit:
                            raise RuntimeError(
                                "Experiment stopped: credentials, balance or cost ceiling"
                            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True, metavar="MODEL_ID")
    parser.add_argument("--budget-usd", required=True, metavar="USD")
    parser.add_argument("--output", type=Path, required=True, help="Append-only resumable JSONL")
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument(
        "--prompt-file",
        type=Path,
        help="Override the system prompt for this benchmark; keep the quote-selection schema",
    )
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
