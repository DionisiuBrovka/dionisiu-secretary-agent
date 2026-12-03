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

У сервиса есть **встроенный планировщик**: при старте он читает задачи из `HEARTBEAT.md` в активном профиле (`config/HEARTBEAT.md` в контейнере, `profile/HEARTBEAT.md` локально) и выполняет их через внутренний A2A-вызов. Задачи задаются в YAML-блоке файла:

```yaml
---
jobs:
  - id: morning-briefing
    schedule: "daily 09:00"          # daily HH:MM | weekly mon 09:00 | every 2h
    prompt: "Дай краткую утреннюю сводку: встречи на сегодня, важные письма и задачи на день."
    enabled: true
---
```

Результаты сохраняются в `data/scheduled/<id>-<время>.md` и попадают в журнал. Плановые задачи должны быть **только на чтение**: подтверждения для записи в неинтерактивном режиме некому дать. Файл читается при старте — после правок перезапустите сервис (`./scripts/update.sh` или `restart`).

Внешний вариант (cron/systemd) остаётся доступен через одноразовую команду `secretary ask` и юниты `deploy/dionisiu-briefing.*` — если нужно запускать задачи, не перезапуская сервис.

## Проверки

```bash
uv sync --locked
uv run pytest -q
./scripts/smoke-container.sh
```

Тесты используют моки внешних сервисов. Smoke-тест проверяет образ, read-only профиль, постоянный `data/`, Agent Card и авторизацию.

## OpenCode

В сервере есть встроенный MCP-эндпоинт `/mcp` (Streamable HTTP) — тот же инструмент `ask_secretary`, что и в локальном мосте. Подключить из OpenCode:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "dionisiu-secretary": {
        "type": "remote",
        "url": "http://<адрес сервера>:<порт>/mcp",
        "headers": { "X-API-Key": "<ключ>" },
        "timeout": 600000
      }
    }
  }
}
```

Конфиг кладётся в `opencode.json` проекта или в глобальный `~/.config/opencode/opencode.json` — тогда агент может жить на удалённом сервере, а локальная копия репозитория не нужна. Для разработки на той же машине остаётся локальный stdio-мост `uv run secretary mcp` (см. `opencode.json` в репозитории).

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
