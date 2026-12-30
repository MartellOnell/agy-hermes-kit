---
name: skill-forge
description: >-
  Distill a solved multi-step problem or repeatable workflow into a reusable
  SKILL.md skill (Hermes-style self-improvement loop). Use when the user asks
  to save a workflow as a skill, turn a solution into a reusable playbook, or
  after successfully solving a tricky repeatable task.
---

# Skill Forge (Self-Improving Skill Loop)

Turn battle-tested solutions into concise, discoverable Antigravity skills so future sessions solve the same class of problem reliably on the first try.

## Where to Save the New Skill

- **Project-specific workflow** (tied to a repo): `<workspace>/.agents/skills/<skill-name>/SKILL.md`
- **Personal / global reusable workflow**: `~/.gemini/config/plugins/agy-hermes-kit/skills/<skill-name>/SKILL.md` (bundled cleanly with Hermes Kit) or `~/.gemini/config/skills/<skill-name>/SKILL.md` if standalone.

Use lowercase `kebab-case` for `<skill-name>`.

## Steps

1. **Check for duplicates first**: Check existing skills in `~/.gemini/config/plugins/agy-hermes-kit/skills/` and workspace `.agents/skills/`. Extend an existing skill instead of creating a near-duplicate.
2. **Extract only the durable signal**:
   - Exact trigger conditions (when should the agent load this skill?).
   - Verified commands, flags, file paths, or API shapes.
   - Gotchas and failure modes encountered during the session.
   - Clear verification step to confirm success.
3. **Write `SKILL.md` with strict YAML frontmatter**:
   ```markdown
   ---
   name: <skill-name>
   description: >-
     Clear third-person description of what the skill does AND exactly when
     to use it. Include keywords the user would naturally mention.
   ---
   ```
   - Keep `SKILL.md` concise and actionable (progressive disclosure).
   - Move bulky reference material into `references/` and repeatable shell/Python helpers into `scripts/` (link with relative paths like `./scripts/helper.py`).
4. **Verify**:
   - Read back the created `SKILL.md` to ensure valid YAML frontmatter (`name` matches directory name, `description` is non-empty).
   - If the skill includes a script, mark it executable (`chmod +x`) and syntax-check or dry-run it.
   - Save a short `memory_save` note (`category="procedure"`, `tags="skill-forge,<skill-name>"`) recording what problem the skill solves.
5. **Report to the user**: Provide a clickable `file://` link to the created `SKILL.md` and mention it can be invoked via `/<skill-name>` or automatically when relevant.
