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

| Роль | Где используется | Выбор провайдера | Модель |
|---|---|---|---|
| `preparation` | Старый бот: разбор запроса, отбор задач, теория, задания, проверка, итог урока | `LLM_PROVIDER`: `openrouter` (по умолчанию), `ollama`, `auto`, `openai` | `OPENROUTER_MODEL` / `OLLAMA_MODEL`; для `openai` — `LLM_MODEL` |
| `tutoring_router` | Разбор свободного текста и уточнений для занятия. `TUTORING_ROUTER=auto` подключает доступную модель, `llm` требует модель, `commands` оставляет команды и кнопки. | `TUTORING_ROUTER_PROVIDER`: `openrouter` (по умолчанию), `openai`, `ollama` | пусто — общая бесплатная `OPENROUTER_MODEL`; иначе `TUTORING_ROUTER_MODEL` |
| `tutoring_summary` | Новый бот: выбор цитат для итога занятия | `TUTORING_SUMMARIZER`: `local` (без модели), `openrouter`, `openai`, `ollama` | `TUTORING_SUMMARIZER_MODEL` |
| `homework_check` | Проверка ДЗ по фото | `HOMEWORK_CHECK_PROVIDER`: `openai` (по умолчанию), `openrouter`, `ollama` | `HOMEWORK_CHECK_MODEL`, пусто — выключено |
| `hint` | Наводка ученику по задаче ДЗ (`/hint`) | `HINT_PROVIDER`: `openai` (по умолчанию), `openrouter`, `ollama` | `HINT_MODEL`, пусто — общая наводка |

Значения по умолчанию сохраняют прежнее поведение. Роли, которые настраиваются через
`ПРЕФИКС_*` (`LLM`, `TUTORING_ROUTER`, `TUTORING_SUMMARIZER`, `HOMEWORK_CHECK`, `HINT`),
понимают одни и те же переменные:

| Переменная | Смысл |
|---|---|
| `ПРЕФИКС_MODEL` | ID модели: `gpt-6.1-terra` для OpenAI, `openai/gpt-6.1-terra` для OpenRouter |
| `ПРЕФИКС_REASONING` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh` — какие принимает модель, решает она (gpt-5.4: `none`…`xhigh`); пусто — по умолчанию модели |
| `ПРЕФИКС_MAX_TOKENS` | лимит ответа |
| `ПРЕФИКС_INPUT_PRICE`, `ПРЕФИКС_OUTPUT_PRICE` | USD за миллион токенов. Для OpenAI — учёт стоимости в логе; для OpenRouter обязательны — это потолок цены, дороже OpenRouter запрос не отправит |
| `ПРЕФИКС_OPENROUTER_PROVIDERS` | только для OpenRouter: через запятую провайдеры, которым можно отправлять запрос, например `openai` — чтобы поведение совпадало с замерами |
| `ПРЕФИКС_IMAGE_DETAIL` | детализация картинок: `low`, `high` (по умолчанию), `auto` |

Платная модель итога занятия через OpenRouter (`TUTORING_SUMMARIZER=openrouter` с
`TUTORING_SUMMARIZER_MODEL`) сохраняет собственный замеренный маршрут из
[tutoring-quote-models.md](tutoring-quote-models.md). Роли с одинаковыми настройками
используют один HTTP-клиент; реестр закрывает все клиенты при выходе.

Новая задача для модели — новая роль: значение в `Role` и метод сборки в
`src/prepa/llm/roles.py`, строка в таблице выше и переменные в `.env.example`.

## Ключи и общий запуск

Ключи хранятся только в `.env`, который не попадает в Git. Для разработки каждый
использует свой ключ. Для общего запуска достаточно одного ключа проекта —
любого из двух:

- **только OpenRouter** (`OPENROUTER_API_KEY`): `HOMEWORK_CHECK_PROVIDER=openrouter`,
  `HINT_PROVIDER=openrouter`, модели `openai/gpt-6.1-terra` с ценами `1` и `5`;
  итог занятия и разбор текста — как раньше. Работает из стран, где прямой
  OpenAI API недоступен; OpenRouter берёт около 5,5 % при пополнении.
- **только OpenAI** (`OPENAI_API_KEY`): проверка ДЗ и подсказки — по умолчанию;
  `TUTORING_SUMMARIZER=openai` с `TUTORING_SUMMARIZER_MODEL=gpt-6.1-terra` и
  `TUTORING_SUMMARIZER_REASONING=low`; разбор текста — `TUTORING_ROUTER=llm`,
  `TUTORING_ROUTER_PROVIDER=openai`, `TUTORING_ROUTER_MODEL=gpt-5.4-nano`,
  `TUTORING_ROUTER_REASONING=none` (11 из 12 фраз верно, промахи уходят в `/help`,
  около $0.00006 за фразу); старый бот — `LLM_PROVIDER=openai`, `LLM_MODEL`.

Замеры проверки ДЗ и подсказок сделаны на прямом OpenAI, итога занятия — через
OpenRouter; модель везде одна (`gpt-6.1-terra`). Роли без ключа или без модели
выключены, остальная часть бота работает. Лимит расходов стоит задать у самого
ключа в кабинете провайдера.

## Учёт вызовов

Каждый вызов пишет в лог `prepa.llm.usage` одну строку: роль, провайдер, модель, исход,
токены входа и выхода, стоимость и задержку. Промпты, ответы и ключи в лог не попадают.

```text
llm_call role=homework_check provider=openai model=... outcome=ok input_tokens=1840
output_tokens=412 cost_usd=0.006980 latency_s=4.12
```

Стоимость OpenRouter берётся из ответа провайдера. У прямого OpenAI её считает код по
ценам `ПРЕФИКС_INPUT_PRICE` и `ПРЕФИКС_OUTPUT_PRICE` (USD за миллион токенов); без цен
стоимость записывается как `unknown`. Локальная Ollama стоит $0.
Суммы по ролям за время работы процесса доступны в `ModelRegistry.usage`.

## Картинки

`images=[ImageInput("image/jpeg", data)]`: PNG, JPEG или WebP, до 10 картинок по 8 МБ.
Лимиты проверяются до отправки. Без картинок запрос не меняется.
