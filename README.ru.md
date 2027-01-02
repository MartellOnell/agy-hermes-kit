# AGY Hermes Kit

[English](README.md) | **Русский**

Нативный, на 100% соответствующий Условиям использования Google Antigravity плагин, который переносит ключевые возможности Hermes Agent внутрь официального Antigravity harness — без проксирования OAuth-токенов, без `/v1/chat/completions`-обёрток и без внешних Python-зависимостей (только стандартная библиотека Python 3 + встроенный SQLite FTS5).

## Установка

```bash
git clone https://github.com/MartellOnell/agy-hermes-kit.git ~/.gemini/config/plugins/agy-hermes-kit
```

Для пользователей `agy` CLI также доступна установка командой:

```bash
agy plugin install https://github.com/MartellOnell/agy-hermes-kit
# или из локальной копии:
agy plugin install ./agy-hermes-kit
```

Для локальной разработки можно синхронизировать репозиторий в каталог плагина командой `./scripts/deploy_local.sh`.

## Что внутри

1. **Двухуровневая память (идентична архитектуре Hermes Agent)**
   - **Tier 1 — кураторская ограниченная память (`MEMORY.md` ≤ 2 200 символов, `USER.md` ≤ 1 375 символов)** в `~/.gemini/config/plugin-data/agy-hermes-kit/memories/`:
     - `memory(action="add"|"replace"|"remove", target="memory"|"user", content?, old_text?)` — точное обновление и удаление записей, защита от дубликатов, переполнения лимита, секретов (токенов/ключей) и prompt-injection маркеров.
     - `memory_read(target="all"|"memory"|"user")` — просмотр записей и заполненности лимитов (`X/Y chars (Z%)`).
   - **Tier 2 — полнотекстовый FTS5-индекс по ВСЕЙ истории диалогов (`session_search`)**:
     - Инкрементально индексирует все локальные `~/.gemini/antigravity/brain`, `~/.gemini/antigravity-cli/brain` и `~/.gemini/antigravity-ide/brain` (`*/.system_generated/logs/transcript.jsonl`, переопределяется через `HERMES_BRAIN_DIR` / `HERMES_BRAIN_DIRS`; включая сводки `tool_calls` с маскировкой секретов и авто-переиндексацией по `parser_version`) в SQLite FTS5 (`unicode61`) и возвращает BM25-ранжированные окна переписки (`±context_window` соседних сообщений) со ссылками `conversation://`.
     - Поддерживает фильтры `role_filter="user"|"assistant"|"tool"`, `after`, `before`, `conversation_id`, `include_tools`.
   - **Структурированный архив** (`~/.gemini/config/plugin-data/agy-hermes-kit/memory.db`):
     - `memory_save` (с дедупликацией), `memory_update`, `memory_search`, `memory_list_recent`, `memory_delete`, плюс совместимые `memory_get_profile`, `memory_set_profile`, `memory_search_transcripts`.

2. **Lifecycle Hooks & External Agent Loop Controls (`hooks.json`)**
   - `hermes-memory-bootstrap` (`SessionStart` → `scripts/session_start_hook.py`): один раз на старте разговора инжектит замороженный снимок `USER PROFILE` и `MEMORY` со счётчиками `[X% — A/B chars]` для защиты prefix cache. Изменения посреди сессии сразу пишутся на диск и попадают в снимок следующей сессии.
   - `hermes-runtime-nudges` (`PreInvocation` / `PostInvocation` / `Stop` → `scripts/runtime_nudge_hook.py` + `scripts/loop_control.py`):
     - **Mid-loop steering и реальный `/stop`** — сообщения во время активного хода инжектятся в следующий `PreInvocation`/`PostInvocation` как `userMessage`; `/stop` ставит флаг отмены и реально останавливает цикл через `"terminationBehavior": "terminate"`.
     - **Stuck-loop breaker** — 3 подряд одинаковые ошибки инструмента инжектят `<hermes_loop_breaker>` со сменой стратегии.
     - **Memory flush nudge (steps + real context tokens)** — срабатывает по порогам шагов (`HERMES_MEMORY_NUDGE_STEPS`, по умолчанию 35) **и** реальному размеру контекста из хвоста транскрипта (`HERMES_MEMORY_NUDGE_TOKENS`, по умолчанию `100000` токенов по `input_tokens + cache_read_tokens`; дебаунс по бакетам, только на `invocationNum == 0`).
     - **Skill forge nudge** — после сложного многошагового хода (`HERMES_SKILL_NUDGE_TOOL_STEPS`, по умолчанию 12 вызовов инструментов) ставит в очередь напоминание проверить, стоит ли оформить решение как скилл через `skill_manage` (неинтрузивно на следующем `PreInvocation`, либо принудительный `continue` при `HERMES_STOP_FORCE_REVIEW=1`).
     - **Async Background Review (`scripts/review_queue.py` + `hermes-cron-daemon`)** — при активном `hermes-cron-daemon` (свежий heartbeat, режим `HERMES_BACKGROUND_REVIEW=auto|on|off`) `Stop` тихо ставит очищенный от секретов дайджест хода (включая `### Tool Errors & Failures` из `transcript_full.jsonl` при усечении) в `review_queue.json`, а демон запускает отдельный невидимый `agentapi new-conversation` (модель `HERMES_REVIEW_MODEL=gemini-helium-high`, с маркером `<hermes_background_review>` для защиты от рекурсии) для обновления памяти/скиллов без прерывания основного чата. При выключенном демоне срабатывает мягкий fallback на `PreInvocation`.
     - **Аварийный flush** — при `MAX_TOKEN_BUDGET_EXCEEDED` / `MAX_INVOCATIONS` дайджест хода автоматически уходит в очередь `review_queue.json`.
     - Отключается переменной `HERMES_DISABLE_NUDGES=1` (реальный `/stop` и mid-loop steering остаются активными).
   - `hermes-tool-loop-guard` (`PreToolUse` / `PostToolUse` → `scripts/tool_loop_hook.py`):
     - **Единый Smart Safety Gate (`scripts/safety_gate.py`)** — Локальный интерактивный `run_command` на 100% делегирует проверки разрешений нативным пресетам Antigravity (AG/AGY: `Turbo`/`Auto`/`Request Review`) и спискам Allow/Ask/Deny (без Hermes `deny`/`force_ask`; вернуть старое поведение можно через `HERMES_LOCAL_SAFETY_GATE=1`). Локальный интерактивный `exec_backend` (`profile="local"`) читает активный пресет и правила `command(...)` из AG/AGY (`~/.gemini/config/config.json`, соответствующего `~/.gemini/config/projects/*.json` или `~/.gemini/antigravity-cli/settings.json`). Headless-сессии Telegram/cron (`loop_control.mark_headless`) и удалённые/sandbox бэкенды `exec_backend` (`docker`, `ssh`, `modal`, `daytona`, `singularity`, включая `auto_route`) сохраняют полный Hermes Safety Gate (`deny` для удаления `/` / `~`, `--no-preserve-root`, fork bomb, `mkfs`/`wipefs`, `dd of=/dev/...`, `chmod -R 777 /`, `reboot`/`shutdown`; `force_ask` для `curl | sh`, `base64 -d | sh`, `git push --force` / `reset --hard` / `clean -fd`, не-root `chmod -R 777`, сетевой утечки ключей/`.env`, деструктивных `kubectl`/`terraform`/`docker system prune -a`/`DROP TABLE`). В headless-сессиях `force_ask` автоматически переводится в `deny` (управляется через `HERMES_HEADLESS_SAFETY_POLICY=deny|ask|allow`). Отключается переменной `HERMES_DISABLE_SAFETY_GATE=1`.
     - **Прозрачный `terminal.backend` (`set_auto_route`)** — `PreToolUse` перезаписывает `CommandLine` через `exec_backends.py --exec-profile <profile> --session-id ar-<profile>-<hash> --prechecked --b64 ...`, переиспользуя один persistent-контейнер на диалог с авто-перезапуском при смерти контейнера, маскировкой секретов и лимитом вывода.
     - **Авто-свежесть скиллов** — `PostToolUse` на `read_file` для `SKILL.md` автоматически обновляет `use_count` и `last_used_at`.

3. **Самообучающиеся скиллы (`skill_manage`), динамический Cron (`cron_manage`) и 6 бэкендов (`exec_backend`) в MCP**
   - **`skill_manage`** (`scripts/skill_store.py`) в MCP-сервере `agy-hermes-kit-memory`: `list`, `read` (включая `file_path`), `create`, `patch`, `touch`, `archive`, `restore`, `sweep`, `delete`, `write_file`, `remove_file` (для вспомогательных файлов вроде `references/` и `scripts/`). По умолчанию хранит пользовательские скиллы в `~/.gemini/config/skills/` (или `<workspace>/.agents/skills/` при `scope="workspace"`), валидирует `kebab-case`-имена, YAML frontmatter, секреты и prompt-инъекции; отслеживает свежесть (`stale` ≥ 14 дней, `archive_candidate` ≥ 30 дней) с архивацией в `.archive/`.
   - **`cron_manage`** (`scripts/cron_store.py`) + **`scripts/cron_daemon.py`**: динамическое создание/обновление/пауза/возобновление/удаление/`run_now` cron-задач в `cron_jobs.json` (поддержка `CRON_TZ=UTC|UTC+6|IANA`, `@hourly/@daily/@weekly/@monthly`, **one-shot `run_at`** в ISO-8601 или `+30m/+2h/+1d` с `delete_after_run`, и **catch-up** пропущенных запусков в окне `catch_up_window_m`). Один раз одобряете sidecar `hermes-cron-daemon`, который отслеживает реальный статус транскрипта, пишет heartbeat и исполняет фоновый background review.
   - **`exec_backend`** (`scripts/exec_backends.py`): все **6 бэкендов исполнения Hermes** — `local`, защищённый `docker` (`--cap-drop=ALL`, `no-new-privileges`, `pids/memory/cpu` лимиты), `ssh` (ControlMaster multiplexing + `scp`), `modal` (serverless GPU/CPU через опциональный SDK), `daytona` (REST/Toolbox API на stdlib или SDK), `singularity` (Apptainer/Singularity HPC с `--containall`, `--cleanenv`, `--nv`). Поддерживает сохранение `cwd` в рамках сессии, фоновые процессы (`start_bg`, `poll_bg`, `kill_bg`, `list_bg`), автоочистку простаивающих сессий (`cleanup_idle` / `HERMES_EXEC_SESSION_TTL_S=1800`, также вызывается в `cron_daemon`) и единый Safety Gate. Профили хранятся в `exec_backends.json` (сырые секреты запрещены — только `api_key_env` и пути `identity_file`).

4. **Правила и навыки (Skills)**
   - `rules/AGENTS.md` — дисциплина работы с памятью (без сохранения секретов), цикл самообучения, делегирование субагентам.
   - `skills/hermes-memory/` — работа с памятью, курация, дедупликация и поиск по прошлым сессиям.
   - `skills/skill-forge/` — самообучающийся цикл создания и поддержки скиллов через `skill_manage`.
   - `skills/hermes-routines/` — шаблоны регулярных cron-автоматизаций через нативный sidecar `builtin: "schedule"`.
   - `skills/telegram-gateway/` — инструкция по подключению опционального Telegram Bot UI-шлюза.
   - `skills/hermes-backends/` — настройка и использование 6 бэкендов исполнения (`local`/`docker`/`ssh`/`modal`/`daytona`/`singularity`).

5. **Параллельные специализированные субагенты (`agents/`)**
   - `hermes-researcher` — глубокий read-only исследователь по коду, памяти, прошлым чатам и вебу.
   - `hermes-reviewer` — строгий ревьюер кода, безопасности и архитектуры.
   - `hermes-automator` — специалист по Telegram/Gmail-рутинам и расписаниям (можно выбирать и как основного агента).

6. **Опциональный Telegram UI Bridge и установщик sidecar (`scripts/`)**
   - Поддерживает **inbound debounce** (`TELEGRAM_DEBOUNCE_S`, по умолчанию `1.8`с), **персистентный `offset`** (`telegram_offset.json`), **форум-топики** (`message_thread_id`), **подписи (`caption`)**, **контекст ответа (`reply_to_message`)**, скачивание **фото/документов/голосовых/аудио** (до 20 МБ, с подсказкой читать голосовые через нативный `read_file`), **отправку файлов и медиа** через `MEDIA:<path>` / `[send_file:<path>]` (с блокировкой чувствительных путей/ключей, `TELEGRAM_OUTBOUND_MEDIA`), команды `/model`, `/new`, `/reset`, `/sessions`, `/switch`, `/retry`, `/cron`, `/backend`, `/rollover`, **реальный `/stop`**, `/status`, **mid-loop steering** (`TELEGRAM_MID_LOOP_STEERING`), **внешний context rollover** (`TELEGRAM_ROLLOVER_TOKENS=220000`), ранний выход при `CANCELED` / `ERROR_MESSAGE` (с grace window для retry) и живой редактируемый статус прогресса с превью промежуточного текста (`TELEGRAM_PROGRESS_UPDATES`, `TELEGRAM_STREAM_PREVIEW`).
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

> **Примечание для `agy` CLI:** Antigravity CLI не запускает sidecar-процессы App (`sidecar.json` / `agentapi`). В CLI-окружении запускайте `scripts/telegram_bridge.py` и `scripts/cron_daemon.py` напрямую через свой супервизор (`launchd`, `systemd` или `tmux`) с `BRIDGE_BACKEND=agy` — они автоматически используют `~/.gemini/antigravity-cli/brain` (с fallback на каталоги App и IDE; переопределение через `HERMES_BRAIN_DIR` / `HERMES_BRAIN_DIRS`).

## Безопасность и ToS

- Никаких OAuth-перехватов, никаких OpenAI-совместимых прокси поверх подписки.
- Telegram-мост и cron-демон — сторонние UI-шлюзы поверх **немодифицированного** `agentapi` или `agy -p --output-format json --sandbox` со строгим allowlist (`TELEGRAM_ALLOWED_USER_IDS`, который также проверяется для Telegram-уведомлений из cron наряду с `TELEGRAM_DEFAULT_CHAT_ID` / `TELEGRAM_ALLOWED_CHAT_IDS`). Исходящая доставка файлов `MEDIA:` по умолчанию ограничена каталогами `telegram_outbox/` и `telegram_media/` (переопределяется через `TELEGRAM_OUTBOUND_ALLOWED_ROOTS`).
- Токены бота автоматически маскируются в логах и сообщениях об ошибках.
- Не сохраняйте пароли, токены и секреты в память `agy-hermes-kit-memory` и пользовательские скиллы.
