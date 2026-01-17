# Duo CLI

Debate-driven multi-agent orchestrator using Claude Code + OpenAI Codex CLIs.

## DO NOT USE APIs

**This project MUST NOT use `openai`, `anthropic`, or any paid SDK.**

All LLM interaction happens via **local CLIs only**:
- `claude` (Claude Code CLI) - your subscription
- `codex exec` (OpenAI Codex CLI) - your subscription

If API keys are detected with `DUO_NO_API=1`, the CLI will fail-fast.
Use `bin/duo_safe` to run Duo with keys automatically stripped.

## Architecture

```
Task Queue (.duo/tasks/)
        ↓
DebateOrchestrator (debate_orchestrator.py)
        ↓
┌─────────────────────────────────────────┐
│ Phases (in order):                      │
│  CONTEXT_EXPANSION → PLANNING →         │
│  DEBATE → CONSENSUS → IMPLEMENTING →    │
│  CODE_REVIEW → REVISION → TESTING       │
└─────────────────────────────────────────┘
        ↓                    ↓
   ClaudeAgent          CodexAgent
   (claude CLI)         (codex CLI)
```

## Non-Negotiable Invariants

1. **CLI-only execution** — never import `openai` or `anthropic` SDKs
2. **Orchestration in debate_orchestrator.py** — do not split or move phases
3. **Codex reviews all code** — Claude implements, Codex audits (CODE_REVIEW phase)
4. **Progressive context** — CONTEXT_EXPANSION must precede PLANNING
5. **Timeouts are mandatory** — all agent calls use process.py wrappers
6. **Per-file diff truncation** — no partial file diffs, churn-ordered packing
7. **Follow-up review is single-pass** — max 3 files, from omitted_files only

## Phase Semantics

Each phase has a specific purpose. Do not conflate them.

| Phase | Owner | Purpose |
|-------|-------|---------|
| CONTEXT_EXPANSION | Claude | Request files/searches only (JSON output) |
| PLANNING | Claude | Create implementation plan with available context |
| DEBATE | Both | Claude defends, Codex critiques (up to 5 rounds) |
| CONSENSUS | Claude | Finalize checklist, no new ideas |
| IMPLEMENTING | Claude | Write minimal code diffs, respect plan |
| CODE_REVIEW | Codex | Review diff (JSON structured output) |
| REVISION | Claude | Address findings only, no refactoring |
| TESTING | Claude | Fix failures, don't refactor |

## Diff + Review Rules

- Diffs may be truncated to fit context budget
- Files are packed churn-first (most changed → least)
- Omitted files are intentional (budget or oversize)
- Codex may request up to 3 omitted files for follow-up
- Follow-up review is **single-pass only** (no recursion)
- Approval is conservative: both passes must approve
- Dedup key includes severity/category to preserve upgrades

## Hard Rules

### Code
1. **MAX 500 lines per file** (target 400)
2. **Type hints on all functions**
3. **Async for all I/O** — consistency with agent calls
4. **No print() in library code** — use logging

### Changes
5. **Prefer small, localized diffs** — don't refactor unrelated code
6. **Don't rename files unless instructed**
7. **Don't introduce new dependencies without approval**
8. **Don't add error handling for impossible cases**

### Config
9. **All config from environment variables** — no hardcoded values
10. **Use bin/duo_safe for safe execution** — strips API keys

## Common Mistakes (don't do these)

- Don't assume API keys mean "use APIs" — Duo is CLI-only
- Don't create helper functions for one-time operations
- Don't over-engineer (this is a dev tool, not production infra)
- Don't add docstrings to simple/obvious functions
- Don't expand scope beyond the current task

## If Context Is Missing

When required context is not available:
1. Request it explicitly in CONTEXT_EXPANSION (JSON format)
2. Do not guess file contents or behavior
3. Do not proceed to implementation without confirmation
4. Ask clarifying questions only in CONTEXT_EXPANSION or via escalation

## Quick Commands

```bash
# Safe execution (recommended)
bin/duo_safe start --verbose
bin/duo_safe add "Implement feature X"

# Standard execution (only if you know keys are unset)
duo start --verbose
duo list
duo status
```

## Key Files

| File | Purpose |
|------|---------|
| `duo/debate_orchestrator.py` | Main orchestration logic, phase handlers |
| `duo/agents.py` | ClaudeAgent, CodexAgent (CLI wrappers) |
| `duo/diff_tools.py` | get_diff, codex_review_diff, ReviewResult |
| `duo/context.py` | Context budgeting, caching, progressive expansion |
| `duo/process.py` | Timeout handling, heartbeat display |
| `duo/cli.py` | CLI entry point, DUO_NO_API guardrail |

## Version

**v1.0.1** — Follow-up review for truncated diffs
- Codex can request omitted files
- Single-pass follow-up with merged findings
- Conservative approval gating
