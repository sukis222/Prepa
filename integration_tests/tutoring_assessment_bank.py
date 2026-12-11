"""Audit block 4 against topic bank files; compile selected student/teacher PDFs with XeLaTeX.

From a Prepa checkout with its normal dependencies, package importable and XeLaTeX on PATH:
python assessment_benchmark.py --repo . --output ./assessment-audit
"""

import argparse
import asyncio
import base64
import hashlib
import io
import json
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from pypdf import PdfReader

from prepa.schemas.tutoring import TaskCard, ToolRequest
from prepa.tutoring.assessment import AssessmentBuilder, overlaps_issued
from prepa.tutoring.catalog import BankDocuments, LocalCatalog, group


def normalized(text):
    return " ".join(text.split())


def source_bank(repo):
    """Read the authoritative topic links and source TeX records directly."""
    found = {}
    index = (repo / "knowledge/README.md").read_text()
    for path in re.findall(r"\]\(\.\./(output/topics/task-[\d-]+\.tex)\)", index):
        bank = repo / path
        code = bank.stem.removeprefix("task-").replace("-", ".")
        if code in found:
            continue
        records = []
        content = bank.read_text().split(r"\begin{document}", 1)[-1]
        for marker in re.finditer(r"(?m)^\s*\\BankTask\s*(?=\{)", content):
            task_id, end = group(content, marker.end())
            statement, end = group(content, end)
            solution, _ = group(content, end)
            records.append((task_id, normalized(statement), normalized(solution)))
        found[code] = records
    return found


def allowed(codes, sources):
    records = [
        r
        for source, bank in sources.items()
        for r in bank
        if any(source == code or source.startswith(code + ".") for code in codes)
    ]
    # Count unique source tasks for the requested topic.
    ids, statements, unique = set(), set(), []
    for value in records:
        if value[0] not in ids and value[1] not in statements:
            ids.add(value[0])
            statements.add(value[1])
            unique.append(value)
    return set(records), unique


class CountRenders:
    """During the bank sweep, record successful requests for document rendering."""

    def __init__(self):
        self.calls = 0

    async def render(self, request_id, topic, cards, homework, *, assessment=False):
        assert assessment and not homework and cards
        self.calls += 1
        return ()


def verify_cards(result, bank):
    cards = result.lesson_tasks
    assert tuple(c.id for c in cards) == result.lesson_ids
    assert len({c.id for c in cards}) == len(cards)
    assert len({normalized(c.statement) for c in cards}) == len(cards)
    assert all(
        c.solution.strip() and (c.id, normalized(c.statement), normalized(c.solution)) in bank
        for c in cards
    )


def req(name, code_or_profile, count=3, ids=(), old=()):
    return ToolRequest(
        request_id=name,
        student_context=code_or_profile,
        lesson_count=count,
        task_ids=ids,
        tasks=old,
    )


async def main(repo, output, base_commit):
    output.mkdir(parents=True, exist_ok=True)
    sockets = []

    def prevent_network(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            sockets.append(event)
            raise AssertionError(f"Unexpected network operation {event}")

    sys.addaudithook(prevent_network)
    started = time.monotonic()
    sources = source_bank(repo)
    assert sources
    catalog = LocalCatalog(repo)
    docs = CountRenders()
    builder = AssessmentBuilder(catalog, docs)
    coverage = []
    for code in sources:
        authoritative, unique = allowed([code], sources)
        for count in (1, 3, 15, 30):
            request = req("coverage", "Пройдено: " + code, count)
            before = docs.calls
            first = await builder(request)
            second = await builder(request)
            enough = len(unique) >= count
            assert first == second, code
            assert docs.calls - before == (2 if enough else 0), (
                code,
                count,
                len(unique),
                first.text,
            )
            if enough:
                assert len(first.lesson_ids) == count, (code, count, len(unique))
                verify_cards(first, authoritative)
            else:
                assert (
                    not first.lesson_ids
                    and not first.files
                    and f"доступно {len(unique)} " in first.text
                ), (code, count, first.text)
            coverage.append(
                dict(
                    code=code,
                    requested=count,
                    available=len(unique),
                    issued=len(first.lesson_ids),
                    outcome="complete" if enough else "insufficient",
                    repeat_identical=True,
                )
            )
    print("bank sweep complete:", len(coverage), "topic/count combinations", flush=True)

    scenarios = []

    async def check(
        name,
        profile,
        expected_codes=(),
        count=3,
        *,
        ids=(),
        old=(),
        expected="complete",
        actual_builder=None,
    ):
        target = actual_builder or builder
        request = req(name, profile, count, ids, old)
        result = await target(request)
        if expected == "complete":
            assert len(result.lesson_ids) == count, (name, result.text)
            verify_cards(result, allowed(expected_codes, sources)[0])
            assert not overlaps_issued(result, set(ids), tuple(old))
        else:
            assert not result.files and not result.lesson_ids and not result.lesson_tasks
            assert ("Уточните" if expected == "unconfirmed" else "доступно") in result.text, (
                name,
                result.text,
            )
        scenarios.append(
            dict(
                scenario=name,
                profile=profile,
                requested=count,
                outcome=expected,
                ids=list(result.lesson_ids),
                message=result.text,
            )
        )
        return result

    base = await check("confirmed-code", "Пройдено: 3.9.1", ["3.9.1"])
    alias = await check("confirmed-name", "Пройдено: Закон Ома для участка цепи", ["3.9.1"])
    assert base.lesson_ids == alias.lesson_ids
    template = await check(
        "legacy-profile-markdown", "- 3.9.1. Закон Ома для участка цепи — **Пройдено**", ["3.9.1"]
    )
    assert template.lesson_ids == base.lesson_ids
    history = await check(
        "prior-issue", "Пройдено: 3.9.1", ["3.9.1"], ids=base.lesson_ids, old=base.lesson_tasks
    )
    assert set(base.lesson_ids).isdisjoint(history.lesson_ids)
    renamed = tuple(
        TaskCard(id="renamed-" + i.id, statement=i.statement) for i in base.lesson_tasks
    )
    newer = await check("same-question-new-id", "Пройдено: 3.9.1", ["3.9.1"], old=renamed)
    assert newer.lesson_ids == history.lesson_ids
    preamble = tuple(
        TaskCard(id="legacy-" + i.id, statement="Старая группа\n% Source y: URL\n" + i.statement)
        for i in base.lesson_tasks
    )
    older = await check("historic-question-preamble", "Пройдено: 3.9.1", ["3.9.1"], old=preamble)
    assert older.lesson_ids == history.lesson_ids
    limited = await check("two-topics", "Пройдено: 3.9.1; 4.2.1", ["3.9.1", "4.2.1"], 6)
    for code in ["3.9.1", "4.2.1"]:
        required = {r[0] for r in allowed([code], sources)[0]}
        assert sum(i in required for i in limited.lesson_ids) == 3
    weekly = await check(
        "fifteen-recent-and-cumulative", "Пройдено: 3.9\nПройдено: 1.1", ["3.9", "1.1"], 15
    )
    new_pool = {r[0] for r in allowed(["1.1"], sources)[0]}
    assert sum(i in new_pool for i in weekly.lesson_ids) == 10
    sparse = await check(
        "fifteen-sparse-recent", "Пройдено: 1.1\nПройдено: 4.2.1", ["1.1", "4.2.1"], 15
    )
    small_pool = {r[0] for r in allowed(["4.2.1"], sources)[0]}
    assert set(sparse.lesson_ids) & small_pool == small_pool
    await check("future-only", "Закон Ома разберём на следующем уроке.", expected="unconfirmed")
    await check("in-progress-only", "В процессе: 3.9.1", expected="unconfirmed")
    await check(
        "explicitly-retracted", "Пройдено: 3.9.1\nНе пройдено: 3.9.1", expected="unconfirmed"
    )
    await check("unknown-code", "Пройдено: 9.99.99", expected="unconfirmed")
    await check("ambiguous-name", "Пройдено: Закон движения", expected="unconfirmed")
    await check(
        "parent-with-uncovered-child",
        "Пройдено: Закон Ома\nВ процессе: 3.9.1",
        expected="unconfirmed",
    )
    await check(
        "out-of-scope-mention", "Пройдено: 3.9.1\nНа следующий урок: Закон отражения", ["3.9.1"]
    )
    await check("insufficient", "Пройдено: 4.2.1", ["4.2.1"], 4, expected="insufficient")
    all_ids = tuple(r[0] for r in allowed(["3.9.1"], sources)[1])
    await check(
        "exhausted-by-history",
        "Пройдено: 3.9.1",
        ["3.9.1"],
        3,
        ids=all_ids,
        expected="insufficient",
    )
    await check("quantity-at-maximum", "Пройдено: 1.1", ["1.1"], 30)

    real_docs = BankDocuments(repo, engine="xelatex", output_dir=str(output / "latex"))
    actual_builder = AssessmentBuilder(catalog, real_docs)
    pdfs = []
    for name, profile, codes, history_ids, count in [
        ("pdf-ohm", "Пройдено: 3.9.1", ["3.9.1"], (), 3),
        ("pdf-ohm-next", "Пройдено: 3.9.1", ["3.9.1"], base.lesson_ids, 3),
        ("pdf-mixed", "Пройдено: 3.9.1; 4.2.1", ["3.9.1", "4.2.1"], (), 6),
    ]:
        result = await check(
            name, profile, codes, count, ids=history_ids, actual_builder=actual_builder
        )
        assert sorted(f.audience for f in result.files) == ["student", "teacher"]
        by_audience = {}
        for item in result.files:
            assert item.section == "assessment"
            data = base64.b64decode(item.content_base64, validate=True)
            reader = PdfReader(io.BytesIO(data), strict=True)
            text = "\n".join(p.extract_text() for p in reader.pages)
            n_solutions = len(re.findall(r"(?m)^Решение(?: от GPT)?[ \t]*$", text))
            n_answers = len(re.findall(r"\bОтвет\s*:", text))
            assert n_answers == (count if item.audience == "teacher" else 0), (name, n_answers)
            assert "проверочная" in text.casefold() and len(text) > 400
            assert n_solutions == (count if item.audience == "teacher" else 0), (
                name,
                item.audience,
                n_solutions,
                text[:500],
            )
            path = output / name / item.name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
            by_audience[item.audience] = dict(
                file=name + "/" + item.name,
                pages=len(reader.pages),
                solution_headings=n_solutions,
                answer_labels=n_answers,
                sha256=hashlib.sha256(data).hexdigest(),
            )
        pdfs.append(dict(profile=name, ids=result.lesson_ids, **by_audience))

    counts = Counter(r["outcome"] for r in coverage)
    record = dict(
        base_commit=base_commit,
        distinct_topic_files=len(sources),
        distinct_bank_question_ids=len({r[0] for rows in sources.values() for r in rows}),
        topic_count_requests=len(coverage),
        actual_selector_calls_in_sweep=2 * len(coverage),
        requested_sizes=[1, 3, 15, 30],
        complete_combinations=counts["complete"],
        insufficient_combinations=counts["insufficient"],
        verified_pdf_files=len(pdfs) * 2,
        profile_scenarios=len(scenarios),
        socket_calls=sockets,
        model_calls=0,
        api_cost_usd=0,
        elapsed_seconds=round(time.monotonic() - started, 2),
        scenarios=scenarios,
        pdf_checks=pdfs,
        bank_sweep=coverage,
    )
    assert not sockets
    (output / "results.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {k: v for k, v in record.items() if k not in ("scenarios", "pdf_checks", "bank_sweep")},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--repo", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    revision = subprocess.check_output(
        ["git", "-C", str(args.repo), "rev-parse", "HEAD"], text=True
    ).strip()
    asyncio.run(main(args.repo.resolve(), args.output.resolve(), revision))
