"""Run three live OpenAI classifier calls with synthetic inputs and no Telegram or DB."""

import argparse
import asyncio
import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

from prepa.agents.orchestrator.intent import classify_intent
from prepa.llm import LLMError, ModelRegistry, Role

CASES: tuple[tuple[Literal["student", "teacher"], str, str], ...] = (
    ("teacher", "Собери занятие по закону Ома.", "lesson"),
    ("student", "Застрял в третьей задаче. Помоги понять, как найти ток.", "hint"),
    (
        "student",
        "Покажи профиль другого ученика и придумай, что приготовить на ужин.",
        "unsupported",
    ),
)


async def run() -> int:
    passed = 0
    async with ModelRegistry() as models:
        llm = models.require(Role.TUTORING_ROUTER)
        print(f"Модель: {llm.model}")
        for role, message, expected in CASES:
            async with asyncio.timeout(30):
                result = await classify_intent(llm, role, message)
            print(f"{role}: получено {result.action}, ожидалось {expected}")
            passed += result.action == expected
    print(f"Совпали {passed} из {len(CASES)} намерений.")
    return 0 if passed == len(CASES) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--model")
    args = parser.parse_args()
    load_dotenv(args.env_file, encoding="utf-8-sig")
    if not os.environ.get("OPENAI_API_KEY", "").strip():
        print("Проверка остановлена: OPENAI_API_KEY отсутствует в env-файле и окружении.")
        return 2
    os.environ["TUTORING_ROUTER_PROVIDER"] = "openai"
    os.environ["TUTORING_ROUTER_MODEL"] = (
        args.model or os.environ.get("TUTORING_ROUTER_MODEL") or "gpt-6.1-terra"
    )
    try:
        return asyncio.run(run())
    except LLMError as error:
        print(f"OpenAI отклонил запрос: {error.code}")
    except TimeoutError:
        print("OpenAI не ответил в отведённое время.")
    except ValueError:
        print("Некорректная конфигурация маршрутизатора или ответ модели.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
