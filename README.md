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

2. **Frozen Snapshot на старте сессии (`SessionStart` hook)**
   - `hooks.json` запускает `scripts/session_start_hook.py` один раз при старте нового разговора.
   - Инжектит замороженный снимок `USER PROFILE` и `MEMORY` со счётчиками `[X% — A/B chars]` (для сохранения prefix cache). Изменения посреди сессии сразу пишутся на диск и попадают в снимок следующей сессии. Если память пуста — выводит `{}`.

3. **Правила и навыки (Skills)**
   - `rules/AGENTS.md` — дисциплина работы с памятью (без сохранения секретов), цикл самообучения, делегирование субагентам.
   - `skills/hermes-memory/` — работа с памятью, курация, дедупликация и поиск по прошлым сессиям.
   - `skills/skill-forge/` — самообучающийся цикл создания переиспользуемых `SKILL.md` из успешно решённых задач.
   - `skills/hermes-routines/` — шаблоны регулярных cron-автоматизаций через нативный sidecar `builtin: "schedule"`.
   - `skills/telegram-gateway/` — инструкция по подключению опционального Telegram Bot UI-шлюза.

4. **Параллельные специализированные субагенты (`agents/`)**
   - `hermes-researcher` — глубокий read-only исследователь по коду, памяти, прошлым чатам и вебу.
   - `hermes-reviewer` — строгий ревьюер кода, безопасности и архитектуры.
   - `hermes-automator` — специалист по Telegram/Gmail-рутинам и расписаниям (можно выбирать и как основного агента).

5. **Опциональный Telegram UI Bridge и установщик sidecar (`scripts/`)**
   - Плагин специально **не** содержит встроенную папку `sidecars/`, чтобы он включался сразу без блокирующего окна ревью разрешений.
   - Для установки Telegram-шлюза или cron-рутины в `~/.gemini/config/sidecars/<id>/` используйте `scripts/install_sidecar.py`:

```bash
# Предпросмотр конфига Telegram-моста
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py telegram --dry-run

# Установка standalone global sidecar для Telegram UI-моста
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py telegram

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
- Не сохраняйте пароли, токены и секреты в память `agy-hermes-kit-memory`.
