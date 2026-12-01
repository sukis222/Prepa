"""Local TeX is copied as data; student documents must never contain solution blocks."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from prepa.documents.delivery import Attachment
from prepa.tutoring.catalog import BankDocuments, Card, LocalCatalog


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
    lesson = (Card("a", r"Question \includegraphics[width=2cm]{figure.png}", "SECRET-A", source),)
    homework = (Card("b", "Homework", "SECRET-B", source),)
    results = asyncio.run(docs.render("preparation", r"Topic \input{secret}", lesson, homework))
    assert len(results) == 2
    assert [r.audience for r in results] == ["student", "teacher"]
    sources = [call.args[0] for call in compile_pdf.call_args_list]
    assert "SECRET" not in sources[0]
    assert "Question" in sources[0] and "Homework" in sources[0]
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
