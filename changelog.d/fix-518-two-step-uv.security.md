- Every documented start of a shipped Python script (`SKILL.md`, `references/`,
  `commands/work-update.md`) now uses the two-step uv form, which finds a system
  interpreter from the skill directory before `uv run`, so a `.venv` in the
  session directory is no longer executed
  ([lufox-digital/skill-repo-skill#518](https://github.com/lufox-digital/skill-repo-skill/issues/518)).
  The `Bash(uv run …)` grants in `allowed-tools` are removed, so Claude Code asks
  before each script start.
