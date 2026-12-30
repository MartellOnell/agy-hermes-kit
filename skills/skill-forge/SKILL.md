---
name: skill-forge
description: >-
  Distill a solved multi-step problem or repeatable workflow into a reusable
  SKILL.md skill (Hermes-style self-improvement loop) using the `skill_manage`
  MCP tool. Use when the user asks to save a workflow as a skill, turn a
  solution into a reusable playbook, audit stale skills, or after successfully
  solving a tricky repeatable task.
---

# Skill Forge (Self-Improving Skill Loop)

Turn battle-tested solutions into concise, discoverable Antigravity skills so future sessions solve the same class of problem reliably on the first try.

## Primary Tool: `skill_manage` (MCP)

Use `skill_manage` from `agy-hermes-kit-memory` as the primary lifecycle tool:

- `list` — inspect active skills with freshness telemetry (`active`, `stale` >= 14d, `archive_candidate` >= 30d, `archived`).
- `read` — read a skill's `SKILL.md` (or a supporting file via `file_path`); automatically bumps `use_count` and `last_used_at`.
- `write_file` / `remove_file` — create, overwrite, or delete supporting files (e.g. `references/api.md`, `scripts/check.py`) inside an active skill directory (blocks traversal, hidden paths, `SKILL.md`, secrets, and prompt injections).
- `create` — create a new skill (validates lowercase `kebab-case`, YAML frontmatter, secrets, and prompt-injection markers).
- `patch` — update an existing skill via unique `old_text`/`new_text`, `append_text`, or updated `description`.
- `touch` — record skill usage without reading full content.
- `archive` / `restore` — move skills to/from `<skills_dir>/.archive/` (hidden from auto-discovery).
- `sweep` — audit stale skills (`dry_run: true` by default; `dry_run: false` archives candidates >= `archive_days`).
- `delete` — permanently delete an active or archived skill.

## Where Skills Live

- **Personal / global user skills** (`scope: "global"`, default): `~/.gemini/config/skills/<skill-name>/SKILL.md` (kept outside the plugin folder so plugin updates never overwrite user-forged skills).
- **Project-specific workflow** (`scope: "workspace"`): `<workspace>/.agents/skills/<skill-name>/SKILL.md` (pass `workspace_path`).

Use lowercase `kebab-case` for `<skill-name>`.

## Steps

1. **Check for duplicates first**: Call `skill_manage(action="list")` (and check workspace skills if relevant). Patch an existing skill instead of creating a near-duplicate.
2. **Extract only the durable signal**:
   - Exact trigger conditions (when should the agent load this skill?).
   - Verified commands, flags, file paths, or API shapes.
   - Gotchas and failure modes encountered during the session.
   - Clear verification step to confirm success.
3. **Create or patch via `skill_manage`**:
   ```json
   {
     "action": "create",
     "name": "<skill-name>",
     "scope": "global",
     "description": "Clear third-person description of what the skill does and exactly when to use it.",
     "body": "# Skill Title\n\n## Steps\n..."
   }
   ```
   - `skill_manage` writes atomically and enforces YAML frontmatter (`name` matches directory, non-empty `description`) plus secret/prompt-injection guards.
   - Keep `SKILL.md` concise and actionable (progressive disclosure). Move bulky reference material into `references/` and helpers into `scripts/`.
4. **Freshness lifecycle**:
   - Skills unused for **14 days** are flagged `stale`.
   - Skills unused for **30 days** become `archive_candidate`. Run `skill_manage(action="sweep", dry_run=true)` to preview, and `dry_run=false` to safely archive them into `.archive/`.
5. **Verify & report**:
   - Save a short `memory_save` note (`category="procedure"`, `tags="skill-forge,<skill-name>"`) when helpful.
   - Give the user a clickable `file://` link to the created/patched `SKILL.md` and note it can be invoked via `/<skill-name>` or automatically when relevant.
