@AGENTS.md

## Claude-specific

How "Running agents" in AGENTS.md maps to Claude Code:

- **Implementers:** Sonnet (`model: "sonnet"` on the Agent tool).
- **Planners and reviewers of sensitive logic:** Opus (`model: "opus"`).
- **Reviewers of low-risk changes** (UI-only, docs, scripts, tests): Sonnet. **Mechanical work:** Haiku (`model: "haiku"`).
- **The lead session:** Opus, where the session lets you choose.
- **Fresh agents:** start them with `subagent_type: "general-purpose"` and a brief, not `"fork"` (a fork copies the whole conversation).
- **Reviewers:** point them to `.agents/skills/review-pr/SKILL.md`.
