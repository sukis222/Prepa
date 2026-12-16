"""Transcribe a finished Telegram recording using OpenAI."""

import httpx


async def transcribe_audio(api_key: str, name: str, data: bytes) -> str:
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            data={"model": "gpt-transcribe", "language": "ru"},
            files={"file": (name, data)},
        )
        response.raise_for_status()
        text = response.json().get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Empty transcription")
        return text.strip()
