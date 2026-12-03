# Dionisiu Secretary

Личный секретарь на A2A: Gmail, Google Календарь, Google Tasks и долговременная память. Понимает русский и английский, отвечает владельцу по-русски.

Это чистый шаблон для развёртывания: код, профиль агента по умолчанию (`profile/`) и файлы деплоя — без памяти, секретов и личных данных. Полная карта репозитория — в [docs/STRUCTURE.md](docs/STRUCTURE.md).

## Быстрый старт

```bash
./scripts/setup.sh        # зависимости + .env с новыми ключами
uv run secretary serve    # сервер в одном терминале
uv run secretary chat     # чат в другом
```

`setup.sh` создаёт `.env` с токеном доступа и ключом шифрования. Если сервер модели требует ключ — задайте `LLM_API_KEY`.

## Что умеет

- **Gmail**: поиск писем и цепочек, вложения, черновики, отправка и ответы, метки и прочитанность.
- **Календарь**: события (включая повторяющиеся), свободные слоты, участники, Meet, RSVP, цвета, несколько календарей.
- **Google Tasks**: списки и задачи, сроки, завершение и удаление.
- **Память**: автосохранение запросов с редакцией секретов, факты, предпочтения, обязательства.
- **Скиллы**: сводки, обзоры, планирование, подготовка встреч, поиск по всем сервисам.

## Google

1. Заполните `.env`: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_ACCOUNT_EMAIL`.
2. Включите нужные сервисы: `GMAIL_ENABLED`, `CALENDAR_ENABLED`, `TASKS_ENABLED` (для чтения без записи — `TASKS_READ_ONLY=true`).
3. Выполните `uv run secretary auth google` и перезапустите сервер.

Подробно — [docs/GOOGLE.md](docs/GOOGLE.md).

## Контейнер

```bash
./scripts/start.sh     # собрать и запустить
./scripts/stop.sh      # остановить
./scripts/update.sh    # пересобрать и перезапустить
uv run secretary status    # или doctor
```

## Где что лежит

| Папка | Что это | В контейнере |
| --- | --- | --- |
| `profile/` | шаблон агента в git: инструкции и `skills/` | через образ и `init-config.sh` |
| `config/` | живой профиль — то, что видит агент | `/app/content`, только чтение |
| `data/` | память, история, аудит, OAuth-токены | `/app/data`, чтение и запись |
| `.env` | секреты и настройки | переменные окружения |

Поменять поведение: правьте `config/IDENTITY.md`, `SOUL.md`, `USER.md`, `TOOLS.md`, `MEMORY.md` или добавляйте `config/skills/<id>/SKILL.md`, затем `./scripts/compose.sh restart secretary`. Профиль намеренно только для чтения — агент не может менять собственные инструкции, это делает владелец.

## Доступ

Один API-ключ — `AUTH_BEARER_TOKEN` в `.env`. Передаётся как `X-API-Key: <ключ>` или `Authorization: Bearer <ключ>`.

```bash
curl -H "X-API-Key: $TOKEN" "http://localhost:8100/audit?limit=1"
```

Без ключа открыты только `/healthz`, `/.well-known/agent-card.json` и `POST /auth/token`; всё остальное отвечает 401. Для доступа снаружи нужен HTTPS-прокси, `APP_PUBLIC_URL` с его адресом и отключённая буферизация SSE. По умолчанию порт слушает только localhost (`APP_BIND_HOST`).

Вход по PIN вместо копирования ключа: `uv run secretary auth pin-hash`, затем `AUTH_ALLOW_PIN=true`.

## Память и бэкапы

```bash
uv run secretary memory export > memory.json
./scripts/backup.sh
./scripts/restore.sh backups/<имя> --confirm RESTORE
uv run secretary memory clear --confirm CLEAR                     # при остановленном сервисе
uv run secretary history prune --older-than-days 90 --confirm PRUNE
```

`data/` хранит SQLite-базы и зашифрованные Google-токены; ключ шифрования держите отдельно от бэкапов.

## Расписание

Сервис сам по расписанию ничего не запускает: планировщик — это внешний cron или systemd-таймер, который отправляет обычный A2A-запрос к работающему серверу. Для этого есть одноразовая команда `secretary ask`:

```bash
uv run secretary ask "Дай краткую сводку на сегодня"
```

В `deploy/` лежат готовые юниты `dionisiu-briefing.service` и `dionisiu-briefing.timer` (ежедневно в 09:00, текст запроса — в `scripts/briefing.sh`). Установка:

```bash
cp deploy/dionisiu-briefing.service deploy/dionisiu-briefing.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now dionisiu-briefing.timer
journalctl --user -u dionisiu-briefing -n 50    # результат
```

Альтернатива — строка в `crontab -e`:

```cron
0 9 * * * cd /home/dionisiu/Agents/dionisiu-secretary-agent && ./scripts/briefing.sh >> data/briefing.log 2>&1
```

Плановые запросы должны быть **только на чтение**: подтверждения для записи в неинтерактивном режиме некому дать. Текст сводки задаётся в `scripts/briefing.sh` или аргументом команды; доставка — журнал systemd или файл.

## Проверки

```bash
uv sync --locked
uv run pytest -q
./scripts/smoke-container.sh
```

Тесты используют моки внешних сервисов. Smoke-тест проверяет образ, read-only профиль, постоянный `data/`, Agent Card и авторизацию.

## OpenCode

В проекте есть `opencode.json` и команда `/secretary`. Запустите `uv run secretary serve`, затем `opencode --standalone mcp list` — сервер `dionisiu-secretary` должен появиться как connected.

## Как устроено

```mermaid
flowchart LR
    Client["A2A-клиент / OpenCode"] --> Api["FastAPI · A2A SDK"]
    Api --> Graph["LangGraph · модель"]
    Graph --> Google["Gmail · Календарь · Tasks"]
    Api --> Sqlite["SQLite: память · история · аудит"]
```

Инструкции агента собираются из `IDENTITY.md`, `SOUL.md`, `USER.md`, `TOOLS.md`, `MEMORY.md` и метаданных скиллов в активном профиле.

## Ссылки

- [Карта репозитория](docs/STRUCTURE.md)
- [Настройка Google](docs/GOOGLE.md)
- [A2A Python SDK](https://a2a-protocol.org/latest/sdk/python/)
- [LangChain create_agent](https://reference.langchain.com/python/langchain/agents/factory/create_agent)
