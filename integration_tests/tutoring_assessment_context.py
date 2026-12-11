"""Replay the tutoring commands on two real bank topics with XeLaTeX and synthetic pupils.

From a checkout with dev dependencies and xelatex on PATH, run:
PYTHONPATH=src:tests python integration_tests/tutoring_assessment_context.py --output /tmp/context
"""

import argparse
import asyncio
import base64
import io
import json
import re
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock

from pypdf import PdfReader
from test_tutoring import MemoryRepository

from prepa.tutoring.assessment import AssessmentBuilder
from prepa.tutoring.catalog import BankDocuments, LessonBuilder, LocalCatalog
from prepa.tutoring.orchestrator import Orchestrator
from prepa.tutoring.state import Pupil, Workspace
from prepa.tutoring.summary import TutorSummarizer
from prepa.tutoring.tools import build_router
from prepa.tutoring.worker import Worker

TOPICS = {"newton": "1.8.2", "bohr": "6.6.1"}
NOTES = {
    "newton": (
        "Учитель: Разобрали второй закон Ньютона.\n"
        "Ученик: Я делю силу на массу, поэтому получил ускорение два метра в секунду за секунду.\n"
        "Ученик: Я пока не понимаю, как выбрать направление силы."
    ),
    "bohr": (
        "Учитель: Разобрали постулаты Бора.\n"
        "Учитель: В следующий раз разберём отражение света.\n"
        "Ученик: При переходе на нижний уровень атом испускает фотон с энергией, "
        "равной разности энергий уровней.\n"
        "Ученик: Я пока не понимаю, почему разрешены только определённые энергии."
    ),
}


async def replay(repo_root, output):
    output.mkdir(parents=True, exist_ok=True)
    bank = LocalCatalog(repo_root)
    docs = BankDocuments(repo_root, engine="xelatex", output_dir=str(output / "latex"))
    ids = {name: {c.id for c in bank.candidates(code)} for name, code in TOPICS.items()}
    assert not ids["newton"] & ids["bohr"]
    repo = MemoryRepository()
    ws = Workspace()
    for user, pupil in [(10, "sasha"), (20, "misha")]:
        ws.students[pupil] = Pupil(id=pupil, name=pupil, username=pupil, user_id=user)
        repo.bindings[user] = (1, pupil)
    repo.states[1] = ws.model_dump(mode="json")
    router = build_router(
        LessonBuilder(bank, docs),
        examiner=AssessmentBuilder(bank, docs),
        summarizer=TutorSummarizer(),
    )
    worker = Worker(repo, router, AsyncMock())
    orch = Orchestrator(repo, frozenset({1}), "test", "topics")
    sequence = count()

    async def say(text):
        await orch.handle(1, text, event_id=str(next(sequence)))

    async def draft(command, transcript=None):
        await say(command)
        if transcript is not None:
            await say(transcript)
        assert await worker.process(1)
        job = list(repo.read().jobs.values())[-1]
        assert job.status == "ready" and job.result
        return job

    async def note(pupil, topic):
        j = await draft("/summary " + pupil, NOTES[topic])
        await say("/confirm_summary " + j.id)
        return j

    async def assessment(label, pupil, expected, suffix=""):
        j = await draft("/assessment " + pupil + suffix)
        profile = repo.read().students[pupil].compact
        assert j.request.student_context == profile
        assert "отражение" not in profile.casefold()
        n = sum(expected.values())
        assert len(j.result.lesson_ids) == n, (pupil, suffix, j.result.text, j.result.lesson_ids)
        take = set(j.result.lesson_ids)
        counts = {name: len(take & pool) for name, pool in ids.items()}
        assert counts == expected, (pupil, expected, counts)
        assert len(j.result.lesson_tasks) == len(take) == n
        files = {}
        for f in j.result.files:
            blob = base64.b64decode(f.content_base64)
            doc = PdfReader(io.BytesIO(blob))
            content = "\n".join(page.extract_text() or "" for page in doc.pages)
            name = f"{label}-{f.audience}.pdf"
            files[f.audience] = {
                "file": name,
                "pages": len(doc.pages),
                "solutions": len(re.findall(r"(?m)^Решение(?: от GPT)?[ \t]*$", content)),
                "answers": len(re.findall(r"\bОтвет\s*:", content)),
            }
            (output / name).write_bytes(blob)
        assert files["teacher"]["solutions"] == n and files["student"]["solutions"] == 0, files
        return j, {
            "pupil": pupil,
            "command": "/assessment " + pupil + suffix,
            "topics": counts,
            "ids": j.result.lesson_ids,
            "files": files,
        }

    missing = await draft("/assessment sasha")
    assert not missing.result.files
    await note("sasha", "newton")
    pending = await draft("/summary sasha", NOTES["bohr"])
    assert len(repo.read().students["sasha"].journal) == 1
    _, old = await assessment("before-second-confirmation", "sasha", {"newton": 1, "bohr": 0}, " 1")
    await say("/confirm_summary " + pending.id)
    missing_other = await draft("/assessment misha")
    assert not missing_other.result.files
    _, small = await assessment(
        "after-second-confirmation", "sasha", {"newton": 0, "bohr": 1}, " 1"
    )
    first, detail1 = await assessment("first-default", "sasha", {"newton": 5, "bohr": 10})
    await say("/send " + first.id + " sasha")
    second, detail2 = await assessment("next-default", "sasha", {"newton": 5, "bohr": 10})
    assert set(first.result.lesson_ids).isdisjoint(second.result.lesson_ids)
    assert {x.statement for x in first.result.lesson_tasks}.isdisjoint(
        x.statement for x in second.result.lesson_tasks
    )
    await note("misha", "bohr")
    await note("misha", "newton")
    _, inverse = await assessment("reversed-order", "misha", {"newton": 10, "bohr": 5})
    result = {
        "before_confirm": len(missing.result.files),
        "without_profile_of_other_pupil": len(missing_other.result.files),
        "before_second_confirm": old,
        "single_after_second_confirm": small,
        "first_default": detail1,
        "next_default": detail2,
        "other_pupil_reversed_recency": inverse,
        "cross_repeat": 0,
        "bank_unique_ids": {k: len(v) for k, v in ids.items()},
        "approved_sasha": repo.read().students["sasha"].compact,
        "approved_misha": repo.read().students["misha"].compact,
    }
    (output / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--repo", type=Path, default=Path.cwd())
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    asyncio.run(replay(args.repo.resolve(), args.output.resolve()))
