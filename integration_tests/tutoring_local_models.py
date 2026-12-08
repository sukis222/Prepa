"""Compare quote selection and the earlier full-summary experiment using a local Qwen GGUF."""

import argparse
import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path

from prepa.agents.runtime import AgentResponseError
from prepa.agents.summarizer import LessonSummarizerAgent
from prepa.bot.lesson_summary import transcript_turns
from prepa.llm import LLMError
from prepa.schemas.lesson_summary import LessonSummary, LessonSummaryInput
from prepa.schemas.tutoring import ToolRequest
from prepa.tutoring.summary import QuoteSelection, TutorSummarizer

SHORT = (
    "Сделай краткий итог урока физики по транскрипту. Верни JSON по схеме, "
    "сохрани идентификаторы и input_digest. Пиши по-русски."
)
CASES = {
    "calculation": [
        ("teacher", "При напряжении 6 В и сопротивлении 3 Ом какой ток?"),
        ("student", "Сила тока 2 А, потому что 6 делю на 3."),
    ],
    "assent": [
        ("teacher", "Силу тока находим по закону Ома, делим напряжение на сопротивление."),
        ("student", "Да, понятно."),
    ],
    "difficulty": [
        ("teacher", "Как изменится ток при увеличении сопротивления?"),
        ("student", "Я путаюсь, нужно умножать или делить на сопротивление?"),
    ],
    "future": [("teacher", "Закон Архимеда разберём на следующем уроке."), ("student", "Хорошо.")],
    "unattributed": [("unknown", "Ток равен напряжению, делённому на сопротивление.")],
    "self_correction": [
        ("teacher", "Три резистора последовательно: сложить или умножить сопротивления?"),
        (
            "student",
            "Сначала я перемножил. Исправляюсь: их надо складывать, поскольку ток один и тот же.",
        ),
    ],
    "mixed": [
        ("student", "Ток равен 2 А: 6 В делю на 3 Ом."),
        ("teacher", "А как найти работу тока?"),
        ("student", "Про работу я не знаю, какую формулу выбрать."),
    ],
    "teacher_only": [
        (
            "teacher",
            "Я показал, как по графику найти ускорение. "
            "По наклону прямой получил два метра в секунду за секунду.",
        )
    ],
}


# Register the evidence expected by a human before comparing either model.
EXPECTED_QUOTES = {
    "calculation": (CASES["calculation"][1][1],),
    "difficulty": (CASES["difficulty"][1][1],),
    "self_correction": ("Исправляюсь: их надо складывать, поскольку ток один и тот же.",),
    "mixed": (CASES["mixed"][0][1], CASES["mixed"][2][1]),
}


def scores(case, quotes):
    targets, forbidden = set(case["targets"]), set(case["forbidden"])
    found, wrong = targets & quotes, forbidden & quotes
    return {
        "targets_hit": len(found),
        "targets_total": len(targets),
        "forbidden_hits": sorted(wrong),
        "all_required": targets == found,
        "strict": targets == found and not wrong,
    }


def displayed_scores(case, result):
    text = result.summary or ""
    quoted = {
        line.removeprefix("Ученик: «").removesuffix("»")
        for line in text.splitlines()
        if line.startswith("Ученик: «") and line.endswith("»")
    }
    score = scores(case, quoted)
    if not case["targets"]:
        # Also require a genuine abstention for the logistics-only transcript.
        score["strict"] &= not quoted and "Недостаточно данных" in text
        score["strict"] &= result.compact == case.get("context", "")
    return score


class LocalQwen:
    def __init__(self, args, variant, case, targets=None):
        self.targets = EXPECTED_QUOTES.get(case, ()) if targets is None else targets
        self.args = args
        self.variant = variant
        self.record = {"called": False}

    async def generate(self, *, system_prompt, user_prompt, response_schema):
        schema = json.dumps(response_schema, ensure_ascii=False)
        system = SHORT if self.variant == "short" else system_prompt
        system += "\nТочная JSON Schema результата (объект без Markdown и обёрток):\n" + schema
        # Qwen2.5 official conversation template, all inputs here are synthetic.
        prompt = (
            f"<|im_start|>system\n{system}<|im_end|>\n"
            f"<|im_start|>user\n{user_prompt}<|im_end|>\n<|im_start|>assistant\n"
        )
        command = [
            str(self.args.binary),
            "-m",
            str(self.args.model),
            "-p",
            prompt,
            "--no-display-prompt",
            "--log-verbosity",
            "1",
            "--no-conversation",
            "--no-warmup",
            "--seed",
            "42",
            "--temp",
            "0.2",
            "-c",
            "4096",
            "-n",
            "64" if self.args.contract == "selection" else "512",
            "-t",
            "4",
            "-ngl",
            "0",
            "-j",
            schema,
        ]
        self.record = {"called": True, "json_ok": False, "schema_ok": False, "accepted": False}
        started = time.monotonic()
        try:
            run = await asyncio.to_thread(
                subprocess.run, command, capture_output=True, text=True, timeout=100
            )
        except subprocess.TimeoutExpired as error:
            self.record["seconds"] = round(time.monotonic() - started, 2)
            self.record["reason"] = "local_inference_timeout"
            raise LLMError("timeout") from error
        self.record["seconds"] = round(time.monotonic() - started, 2)
        if run.returncode:
            raise RuntimeError(f"llama-completion exited {run.returncode}: {run.stderr[-2000:]}")
        # llama-completion may add this display marker after EOS.
        raw = run.stdout.strip().removesuffix("[end of text]").strip()
        self.record["raw"] = raw
        try:
            value = json.loads(raw)
            self.record["json_ok"] = True
            payload = json.loads(user_prompt)
            if self.args.contract == "selection":
                self.record["candidates"] = payload["candidates"]
                selection = QuoteSelection.model_validate_json(raw)
                self.record["schema_ok"] = True
                by_id = {item["id"]: item["quote"] for item in payload["candidates"]}
                if not set(selection.selected) <= by_id.keys():
                    raise ValueError("id outside candidate list")
                selected = [by_id[i] for i in selection.selected]
                self.record["selected_quotes"] = selected
                self.record["covered"] = set(self.targets) <= set(selected)
            else:
                summary = LessonSummary.model_validate_json(raw)
                self.record["schema_ok"] = True
                payload.pop("input_digest")
                context = LessonSummaryInput.model_validate(payload)
                LessonSummarizerAgent._check_evidence(context, summary)
            self.record["accepted"] = True
        except (ValueError, AgentResponseError) as error:
            self.record["reason"] = str(error)[:350]
        if not self.record["json_ok"]:
            raise LLMError("invalid_response")
        return value


async def measure(args, case, variant, fixture=None):
    targets = fixture["targets"] if fixture else EXPECTED_QUOTES.get(case, ())
    llm = None if args.offline else LocalQwen(args, variant, case, targets)
    if fixture:
        transcript = fixture["transcript"]
    else:
        transcript = "\n".join(f"{speaker}: {text}" for speaker, text in CASES[case])
    display = {}
    if args.contract == "selection":
        request = ToolRequest(
            request_id="lesson",
            work=transcript,
            student_context=fixture.get("context", "") if fixture else "",
        )
        result = await TutorSummarizer(llm)(request)
        display = {"display": result.text, "summary": result.summary, "context": result.compact}
        if fixture:
            display["final_scores"] = displayed_scores(fixture, result)
            display["model_scores"] = None
            display["api_cost_usd"] = 0
            display["expected_early_exit"] = fixture["early_exit"]
            if llm and llm.record.get("called"):
                score = scores(fixture, set(llm.record.get("selected_quotes", ())))
                score["strict"] &= bool(llm.record.get("accepted"))
                display["model_scores"] = score
    elif case in EXPECTED_QUOTES:
        # Same four inputs that reached the agent in the original Telegram integration.
        ctx = LessonSummaryInput(
            preparation_id="lesson",
            version=1,
            student_id="student",
            transcript=transcript_turns(transcript),
        )
        try:
            await LessonSummarizerAgent(llm).summarize(ctx)
        except (AgentResponseError, LLMError, TimeoutError):
            pass  # The adapter records raw text and failed checks for every attempted call.
    return {
        "contract": args.contract,
        "model": "offline" if args.offline else args.model.name,
        "case": case,
        "prompt": variant,
        **(llm.record if llm else {"called": False}),
        **display,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--binary", type=Path)
    cli.add_argument("--model", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--cases", nargs="+")
    cli.add_argument("--fixtures", type=Path, help="Labelled selection benchmark JSON")
    cli.add_argument("--offline", action="store_true", help="Run the deterministic quote selector")
    cli.add_argument("--contract", choices=("selection", "legacy"), default="selection")
    args = cli.parse_args()
    if args.offline and (args.contract != "selection" or args.model or args.binary):
        cli.error("--offline runs quote selection without --model or --binary")
    if not args.offline and not (args.binary and args.model):
        cli.error("local inference requires --binary and --model")
    fixtures = {}
    if args.fixtures:
        if args.contract != "selection":
            cli.error("--fixtures requires --contract selection")
        data = args.fixtures.read_bytes()
        fixture_hash = hashlib.sha256(data).hexdigest()
        fixtures = {f["id"]: f for f in json.loads(data)["cases"]}
        if not fixtures:
            cli.error("empty fixture file")
    cases = args.cases or list(fixtures or CASES)
    if unknown := set(cases).difference(fixtures or CASES):
        cli.error(f"unknown case(s): {', '.join(sorted(unknown))}")
    variants = ("production",) if args.contract == "selection" else ("short", "production")
    with args.output.open("x", encoding="utf-8") as out:
        for case in cases:
            for variant in variants:
                row = asyncio.run(measure(args, case, variant, fixtures.get(case)))
                if fixtures:
                    row.update(
                        fixture_sha256=fixture_hash, case_properties=fixtures[case]["properties"]
                    )
                print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
                print(
                    row["model"],
                    case,
                    variant,
                    row.get("seconds"),
                    row.get("reason", "ok" if row["called"] else "skipped_model"),
                    flush=True,
                )


if __name__ == "__main__":
    main()
