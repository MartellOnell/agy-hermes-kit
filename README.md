# AGY Hermes Kit

Нативный, на 100% соответствующий Условиям использования Google Antigravity плагин, который переносит ключевые возможности Hermes Agent внутрь официального Antigravity harness — без проксирования OAuth-токенов, без `/v1/chat/completions`-обёрток и без внешних Python-зависимостей (только стандартная библиотека Python 3 + встроенный SQLite FTS5).

## Установка

```bash
git clone https://github.com/MartellOnell/agy-hermes-kit.git ~/.gemini/config/plugins/agy-hermes-kit
```

Для локальной разработки можно синхронизировать репозиторий в каталог плагина командой `./scripts/deploy_local.sh`.

## Что внутри

1. **Двухуровневая память (идентична архитектуре Hermes Agent)**
   - **Tier 1 — кураторская ограниченная память (`MEMORY.md` ≤ 2 200 символов, `USER.md` ≤ 1 375 символов)** в `~/.gemini/config/plugin-data/agy-hermes-kit/memories/`:
     - `memory(action="add"|"replace"|"remove", target="memory"|"user", content?, old_text?)` — точное обновление и удаление записей, защита от дубликатов, переполнения лимита, секретов (токенов/ключей) и prompt-injection маркеров.
     - `memory_read(target="all"|"memory"|"user")` — просмотр записей и заполненности лимитов (`X/Y chars (Z%)`).
   - **Tier 2 — полнотекстовый FTS5-индекс по ВСЕЙ истории диалогов (`session_search`)**:
     - Инкрементально индексирует все локальные `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl` в SQLite FTS5 (`unicode61`) и возвращает BM25-ранжированные окна переписки (`±context_window` соседних сообщений) со ссылками `conversation://`.
   - **Структурированный архив** (`~/.gemini/config/plugin-data/agy-hermes-kit/memory.db`):
     - `memory_save` (с дедупликацией), `memory_update`, `memory_search`, `memory_list_recent`, `memory_delete`, плюс совместимые `memory_get_profile`, `memory_set_profile`, `memory_search_transcripts`.

2. **Lifecycle Hooks: Frozen Snapshot + Runtime Nudges (`hooks.json`)**
   - `hermes-memory-bootstrap` (`SessionStart` → `scripts/session_start_hook.py`): один раз на старте разговора инжектит замороженный снимок `USER PROFILE` и `MEMORY` со счётчиками `[X% — A/B chars]` для защиты prefix cache. Изменения посреди сессии сразу пишутся на диск и попадают в снимок следующей сессии.
   - `hermes-runtime-nudges` (`PreInvocation` / `Stop` → `scripts/runtime_nudge_hook.py`):
     - **Memory flush nudge (steps + real context tokens)** — срабатывает по порогам шагов (`HERMES_MEMORY_NUDGE_STEPS`, по умолчанию 35) **и** реальному размеру контекста из хвоста транскрипта (`HERMES_MEMORY_NUDGE_TOKENS`, по умолчанию `100000` токенов по `input_tokens + cache_read_tokens`; дебаунс по бакетам, только на `invocationNum == 0`).
     - **Skill forge nudge** — после сложного многошагового хода (`HERMES_SKILL_NUDGE_TOOL_STEPS`, по умолчанию 12 вызовов инструментов) ставит в очередь напоминание проверить, стоит ли оформить решение как скилл через `skill_manage` (неинтрузивно на следующем `PreInvocation`, либо принудительный `continue` при `HERMES_STOP_FORCE_REVIEW=1`).
     - Отключается переменной `HERMES_DISABLE_NUDGES=1`.

3. **Самообучающиеся скиллы (`skill_manage`) и динамический Cron (`cron_manage`) в MCP**
   - **`skill_manage`** (`scripts/skill_store.py`) в MCP-сервере `agy-hermes-kit-memory`: `list`, `read`, `create`, `patch`, `touch`, `archive`, `restore`, `sweep`, `delete`. По умолчанию хранит пользовательские скиллы в `~/.gemini/config/skills/` (или `<workspace>/.agents/skills/` при `scope="workspace"`), валидирует `kebab-case`-имена, YAML frontmatter, секреты и prompt-инъекции; отслеживает свежесть (`stale` ≥ 14 дней, `archive_candidate` ≥ 30 дней) с архивацией в `.archive/`.
   - **`cron_manage`** (`scripts/cron_store.py`) + **`scripts/cron_daemon.py`**: динамическое создание/обновление/пауза/возобновление/удаление/`run_now` cron-задач в `cron_jobs.json` (поддержка `CRON_TZ=UTC|UTC+6|IANA` и `@hourly/@daily/@weekly/@monthly`). Один раз одобряете sidecar `hermes-cron-daemon`, после чего агент и `/cron` в Telegram управляют задачами мгновенно.

4. **Правила и навыки (Skills)**
   - `rules/AGENTS.md` — дисциплина работы с памятью (без сохранения секретов), цикл самообучения, делегирование субагентам.
   - `skills/hermes-memory/` — работа с памятью, курация, дедупликация и поиск по прошлым сессиям.
   - `skills/skill-forge/` — самообучающийся цикл создания и поддержки скиллов через `skill_manage`.
   - `skills/hermes-routines/` — шаблоны регулярных cron-автоматизаций через нативный sidecar `builtin: "schedule"`.
   - `skills/telegram-gateway/` — инструкция по подключению опционального Telegram Bot UI-шлюза.

5. **Параллельные специализированные субагенты (`agents/`)**
   - `hermes-researcher` — глубокий read-only исследователь по коду, памяти, прошлым чатам и вебу.
   - `hermes-reviewer` — строгий ревьюер кода, безопасности и архитектуры.
   - `hermes-automator` — специалист по Telegram/Gmail-рутинам и расписаниям (можно выбирать и как основного агента).

6. **Опциональный Telegram UI Bridge и установщик sidecar (`scripts/`)**
   - Поддерживает **inbound debounce** (`TELEGRAM_DEBOUNCE_S`, по умолчанию `1.8`с), **подписи (`caption`)**, **контекст ответа (`reply_to_message`)**, скачивание **фото/документов/голосовых/аудио** (до 20 МБ, с подсказкой читать голосовые через нативный `read_file`), команды `/model`, `/new`, `/reset`, `/sessions`, `/switch`, `/retry`, `/cron`, **неблокирующий `/stop`**, `/status`, ранний выход при `CANCELED` / `ERROR_MESSAGE` (с grace window для retry) и живой редактируемый статус прогресса (`TELEGRAM_PROGRESS_UPDATES`).
   - Плагин специально **не** содержит встроенную папку `sidecars/`, чтобы он включался сразу без блокирующего окна ревью разрешений.
   - Для установки Telegram-шлюза, динамического `hermes-cron-daemon` или одиночной cron-рутины в `~/.gemini/config/sidecars/<id>/` используйте `scripts/install_sidecar.py`:

```bash
# Предпросмотр конфига Telegram-моста и cron-демона
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py telegram --dry-run
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py cron-daemon --dry-run

# Установка standalone global sidecars
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py telegram
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py cron-daemon

# Установка cron-рутины (пример: утренняя сводка в 09:00)
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py routine \
  --id morning-briefing \
  --name "Morning Briefing" \
  --cron "CRON_TZ=UTC 0 9 * * *" \
  --prompt "Сделай краткую утреннюю сводку: непрочитанные важные письма, задачи из памяти и отправь мне в Telegram." \
  --grant "mcp(agy-hermes-kit-memory/*)" \
  --grant "mcp(telegram/telegram-send-message)"
```

После установки откройте вкладку **Automations** в Antigravity App, заполните параметры (если есть), просмотрите запрошенные разрешения и включите sidecar.

## Безопасность и ToS

- Никаких OAuth-перехватов, никаких OpenAI-совместимых прокси поверх подписки.
- Telegram-мост — это сторонний UI-шлюз поверх **немодифицированного** `agentapi` или `agy -p --output-format json --sandbox` со строгим allowlist (`TELEGRAM_ALLOWED_USER_IDS`).
- Токены бота автоматически маскируются в логах и сообщениях об ошибках.
- Не сохраняйте пароли, токены и секреты в память `agy-hermes-kit-memory` и пользовательские скиллы.
