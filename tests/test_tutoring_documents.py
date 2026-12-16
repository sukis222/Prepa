"""Local TeX is copied as data; student documents must never contain solution blocks."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from prepa.documents.delivery import Attachment
from prepa.schemas.tutoring import ToolRequest
from prepa.tutoring.catalog import BankDocuments, Card, LessonBuilder, LocalCatalog


def test_renderer_keeps_sections_and_projects_solutions(tmp_path, monkeypatch):
    style = tmp_path / "knowledge/physics/tex"
    style.mkdir(parents=True)
    (style / "fonts").mkdir()
    (style / "fonts/test.otf").write_bytes(b"font")
    (style / "physics-textbook.sty").write_text("style")
    source = tmp_path / "output/topics"
    source.mkdir(parents=True)
    (source / "figure.png").write_bytes(b"image")
    docs = BankDocuments(tmp_path, output_dir=str(tmp_path / "generated"))
    compile_pdf = AsyncMock(return_value=Attachment("result.pdf", b"%PDF-fixture"))
    monkeypatch.setattr(docs, "_compile", compile_pdf)
    lesson = (
        Card(
            "a",
            r"Question \includegraphics[width=2cm]{figure.png}",
            "SECRET-A",
            source,
            exam_number=21,
        ),
    )
    homework = (Card("b", "Homework", "SECRET-B", source),)
    results = asyncio.run(docs.render("preparation", r"Topic \input{secret}", lesson, homework))
    assert len(results) == 2
    assert [r.audience for r in results] == ["student", "teacher"]
    sources = [call.args[0] for call in compile_pdf.call_args_list]
    assert "SECRET" not in sources[0]
    assert "Question" in sources[0] and "Homework" in sources[0]
    assert r"\textbf{1.} (ЕГЭ №21) Question" in sources[0]
    assert r"\textbf{1.} Homework" in sources[0]
    assert r"\section*{Занятие}" in sources[0]
    assert r"\section*{Домашнее задание}" in sources[0]
    assert "SECRET-A" in sources[1] and "SECRET-B" in sources[1]
    assert r"Topic \input{secret}" not in sources[0]
    assert "asset-" in sources[0]
    directory = docs._write_source("tex", "preparation", 1, "lesson")
    assert (directory / "test.otf").read_bytes() == b"font"
    assert (directory / "physics-textbook.sty").read_text() == "style"
    for path in ("../../private.txt", "missing.png", "http://example/image.png"):
        with pytest.raises(ValueError):
            docs.relocate(r"\includegraphics{" + path + "}", source)
    compile_pdf.reset_mock()
    asyncio.run(docs.render("preparation", "topic", lesson, ()))
    assert compile_pdf.await_count == 2


def test_repository_bank_can_be_loaded_without_network():
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    assert len(catalog.candidates("егэ 4")) >= 10
    pascal = catalog.candidates("1.13.2")
    assert pascal and all(c.statement and c.solution for c in pascal)
    assert len({c.id for c in pascal}) == len(pascal)


@pytest.mark.parametrize(
    ("title", "numbers"),
    [("Первая часть ЕГЭ", range(1, 21)), ("Вторая часть ЕГЭ", range(21, 27))],
)
def test_repository_builds_a_complete_exam_part(title, numbers):
    catalog = LocalCatalog(Path(__file__).resolve().parents[1])
    renderer = AsyncMock()
    renderer.render.return_value = ()
    builder = LessonBuilder(catalog, renderer)
    request = ToolRequest(request_id="variant", topic=title)

    result = asyncio.run(builder(request))

    _, _, lesson, homework = renderer.render.await_args.args
    assert [card.exam_number for card in lesson] == list(numbers)
    assert not homework and not result.homework_ids
    assert len(set(result.lesson_ids)) == len(numbers)
    assert result.lesson_ids == tuple(card.id for card in lesson)
    assert asyncio.run(builder(request)).lesson_ids == result.lesson_ids


def test_incomplete_exam_variant_lists_missing_numbers(tmp_path):
    catalog = LocalCatalog(tmp_path)
    catalog.index.parent.mkdir()
    catalog.index.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="21, 22, 23, 24, 25, 26"):
        catalog.exam_variant(2, "variant")
