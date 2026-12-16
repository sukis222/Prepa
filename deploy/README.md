# Развёртывание

Бот работает на VPS (Ubuntu 24.04, 1 vCPU, 2 ГБ ОЗУ + 2 ГБ swap) в Docker Compose:
контейнеры `bot` и `postgres` из [`compose.yaml`](../compose.yaml), политика
`restart: unless-stopped`, наружу порты не открыты — бот сам опрашивает Telegram.
Модели вызываются через OpenAI API по ролям ([docs/llm.md](../docs/llm.md)).

## Первый запуск

```bash
apt-get install -y docker.io docker-compose-v2 git
git clone https://github.com/sukis222/Prepa.git /opt/prepa && cd /opt/prepa
cp .env.example .env   # заполнить токен бота, пароль PostgreSQL, OPENAI_API_KEY, модели ролей
docker compose up -d --build
docker compose logs --tail 50 bot
```

Compose применяет миграции до запуска бота. Данные PostgreSQL лежат в именованном томе.

## Автообновление

[`prepa-update.sh`](prepa-update.sh) с таймером systemd ([`prepa-update.timer`](prepa-update.timer),
[`prepa-update.service`](prepa-update.service)) раз в 5 минут:

1. забирает `main` с GitHub;
2. выкатывает новый коммит, только если все его проверки CI на GitHub успешны;
3. пересобирает образ и пересоздаёт контейнер бота, PostgreSQL не трогает;
4. через 45 секунд проверяет, что бот работает без перезапусков; иначе возвращает
   прошлый развёрнутый коммит и больше не пробует неудачный.

```bash
install -m 755 deploy/prepa-update.sh /usr/local/bin/prepa-update
cp deploy/prepa-update.service deploy/prepa-update.timer /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now prepa-update.timer
journalctl -u prepa-update      # история выкаток
```
