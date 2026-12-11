"""CHECK_HOMEWORK tool: photos from Telegram → model check → draft for the teacher."""

from collections.abc import Awaitable, Callable

from prepa.agents.contracts import ImageInput, ImageType
from prepa.agents.homework_checker import HomeworkChecker, feedback
from prepa.agents.runtime import AgentResponseError
from prepa.llm import LLMError
from prepa.llm.images import MAX_IMAGE_BYTES, MAX_IMAGES
from prepa.schemas.tutoring import ToolRequest, ToolResult, Upload

Fetch = Callable[[Upload], Awaitable[bytes | None]]

MANUAL = (
    "Автопроверка недоступна: работа получена, оценка не выставлена. "
    "Преподаватель должен ввести собственный результат проверки."
)


def image_type(data: bytes) -> ImageType | None:
    """Trust the bytes, not the file name: only real JPEG, PNG and WebP reach the model."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class HomeworkTool:
    def __init__(self, checker: HomeworkChecker | None, fetch: Fetch) -> None:
        self.checker = checker
        self.fetch = fetch

    async def images(self, uploads: tuple[Upload, ...]) -> tuple[list[ImageInput], int]:
        images: list[ImageInput] = []
        skipped = 0
        for upload in uploads:
            if upload.kind not in ("photo", "document") or len(images) >= MAX_IMAGES:
                skipped += 1
                continue
            data = await self.fetch(upload)
            media = image_type(data) if data and len(data) <= MAX_IMAGE_BYTES else None
            if data is None or media is None:
                skipped += 1
                continue
            images.append(ImageInput(media, data))
        return images, skipped

    async def __call__(self, request: ToolRequest) -> ToolResult:
        if self.checker is None:
            return ToolResult(is_stub=True, text=MANUAL)
        if not request.tasks:
            return ToolResult(
                is_stub=True, text="Условия задач для этой работы не найдены. " + MANUAL
            )
        images, skipped = await self.images(request.uploads)
        if not images and not request.work.strip():
            return ToolResult(
                is_stub=True,
                text="Не удалось прочитать ни одного фото решения (нужны JPG, PNG или WebP). "
                + MANUAL,
            )
        try:
            check = await self.checker.check(request.tasks, request.work, images)
        except (AgentResponseError, LLMError, TimeoutError, ValueError):
            return ToolResult(is_stub=True, text=MANUAL)
        note = (
            f"\n\nНе проверено вложений: {skipped} (нужны фото JPG, PNG или WebP)."
            if skipped
            else ""
        )
        return ToolResult(text=feedback(check, limit=4000 - len(note)) + note)
