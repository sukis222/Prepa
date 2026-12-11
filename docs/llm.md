# Доступ к моделям

Все вызовы моделей проходят через `prepa.llm`. Код приложения не выбирает провайдера и не
читает ключи: он просит у реестра модель для своей **роли** и получает клиент или `None`,
если роль в текущей настройке выключена.

```python
from prepa.llm import ModelRegistry, Role

async with ModelRegistry() as models:
    llm = models.get(Role.TUTORING_SUMMARY)  # None — роль выключена
    checker = models.require(Role.HOMEWORK_CHECK)  # ValueError, если модель не задана
    result = await checker.generate(
        system_prompt=..., user_prompt=..., response_schema=..., images=[photo]
    )
```

Клиент реализует `StructuredLLM`, а с картинками — `VisionLLM` из
`prepa.agents.contracts`. Ответ — JSON по переданной схеме; проверять его через Pydantic
по-прежнему обязан вызывающий код.

## Роли

| Роль | Где используется | Настройка |
|---|---|---|
| `preparation` | Старый бот: разбор запроса, отбор задач источника, итог урока | `LLM_PROVIDER` (`openrouter`, `ollama`, `auto`), `OPENROUTER_*`, `OLLAMA_*` |
| `tutoring_router` | Новый бот: разбор намерения при `TUTORING_ROUTER=llm` | `OPENROUTER_*` |
| `tutoring_summary` | Новый бот: выбор цитат для итога занятия | `TUTORING_SUMMARIZER=openrouter`; `TUTORING_SUMMARIZER_MODEL` — платная модель с собственным маршрутом, пусто — общая бесплатная |
| `homework_check` | Проверка решения по фотографии | `HOMEWORK_CHECK_MODEL` (пусто — выключено), `HOMEWORK_CHECK_PROVIDER` (`openai`, `ollama`), `OPENAI_API_KEY`, `HOMEWORK_CHECK_*` |
| `hint` | Наводка ученику по задаче ДЗ (`/hint`) | `HINT_MODEL` (пусто — общая наводка), `HINT_PROVIDER`, `OPENAI_API_KEY`, `HINT_*` |

Переменные первых трёх ролей сохранили прежний смысл: перенос в реестр не меняет запросы
к провайдерам. Роли с одинаковыми настройками используют один HTTP-клиент; реестр
закрывает все клиенты при выходе.

Новая задача для модели — новая роль: значение в `Role` и метод сборки в
`src/prepa/llm/roles.py`, строка в таблице выше и переменные в `.env.example`.

## Ключи и общий запуск

Ключи хранятся только в `.env`, который не попадает в Git. Для разработки каждый
использует свой ключ. Для общего запуска на сервере нужен один ключ проекта:

- `OPENROUTER_API_KEY` — все роли через OpenRouter, включая платную модель итога занятия;
- `OPENAI_API_KEY` — проверка ДЗ и подсказки при провайдере `openai`.

Роли без ключа или без модели выключены, остальная часть бота работает. Лимит расходов
стоит задать у самого ключа в кабинете провайдера.

## Учёт вызовов

Каждый вызов пишет в лог `prepa.llm.usage` одну строку: роль, провайдер, модель, исход,
токены входа и выхода, стоимость и задержку. Промпты, ответы и ключи в лог не попадают.

```text
llm_call role=homework_check provider=openai model=... outcome=ok input_tokens=1840
output_tokens=412 cost_usd=0.006980 latency_s=4.12
```

Стоимость OpenRouter берётся из ответа провайдера. У прямого OpenAI её считает код по
ценам `HOMEWORK_CHECK_INPUT_PRICE` и `HOMEWORK_CHECK_OUTPUT_PRICE` (USD за миллион
токенов); без цен стоимость записывается как `unknown`. Локальная Ollama стоит $0.
Суммы по ролям за время работы процесса доступны в `ModelRegistry.usage`.

## Картинки

`images=[ImageInput("image/jpeg", data)]`: PNG, JPEG или WebP, до 10 картинок по 8 МБ.
Лимиты проверяются до отправки. Без картинок запрос не меняется.
