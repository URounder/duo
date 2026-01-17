# Duo Architecture

## Why Adversarial?

Duo uses two LLMs with opposing objectives:

| Agent | Role | Objective |
|-------|------|-----------|
| **Claude** | Author | Implement the task efficiently |
| **Codex** | Auditor | Find flaws, reject insufficient work |

This is deliberate. A single agent optimizes for completion. Two adversarial agents optimize for **correctness**.

### The Problem with Single-Agent Systems

When one LLM plans, implements, and reviews its own work:
- It confirms its own assumptions
- It overlooks edge cases it didn't consider
- It approves code that "looks right" without fresh eyes
- Errors compound silently

### How Adversarial Review Fixes This

```
Claude writes code
       ↓
Codex reviews (different model, different biases)
       ↓
   Issues found? → Claude revises → Codex re-reviews
       ↓
   No issues? → Proceed to testing
```

Codex has no investment in Claude's implementation. It only succeeds by finding real problems. This creates genuine tension that produces better code.

## Why CLI-Only?

Duo wraps CLI tools (`claude`, `codex`), not API SDKs.

### Benefits

1. **No API costs** — Uses your existing subscriptions
2. **No key management** — CLI handles auth
3. **No SDK drift** — CLIs are stable interfaces
4. **Auditable** — Every call is a subprocess with logs
5. **Interruptible** — PGID-based timeout kills cleanly

### Enforcement

```python
# cli.py - fails if keys detected with DUO_NO_API=1
if os.environ.get("DUO_NO_API") == "1":
    if os.environ.get("OPENAI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ERROR: API keys detected in CLI-only mode")
```

The `bin/duo_safe` wrapper strips keys automatically.

## Phase Flow

```
CONTEXT_EXPANSION  →  Claude requests files/searches (JSON)
        ↓
    PLANNING       →  Claude creates implementation plan
        ↓
     DEBATE        →  Codex critiques ↔ Claude defends (up to 5 rounds)
        ↓
   CONSENSUS       →  Claude finalizes checklist
        ↓
 IMPLEMENTING      →  Claude writes code (allow_edits=True)
        ↓
  CODE_REVIEW      →  Codex reviews diff (structured JSON)
        ↓
   [REVISION]      →  Claude fixes issues (if needed)
        ↓
    TESTING        →  Run tests, fix failures
```

### Why These Phases?

| Phase | Purpose | Why It Exists |
|-------|---------|---------------|
| CONTEXT_EXPANSION | Gather only needed context | Prevents bloated prompts, reduces latency |
| PLANNING | Create explicit plan | Makes implementation auditable against intent |
| DEBATE | Stress-test the plan | Catches architectural flaws before code exists |
| CONSENSUS | Lock in scope | Prevents scope creep during implementation |
| IMPLEMENTING | Write code | Actual work happens here |
| CODE_REVIEW | Independent audit | Different model catches different bugs |
| REVISION | Address findings | Feedback loop with bounded iterations |
| TESTING | Verify correctness | External validation (tests don't lie) |

## Diff Review Design

### Problem: Context Limits

Large diffs exceed prompt budgets. Naive truncation loses important changes.

### Solution: Per-File Packing

```python
# diff_tools.py - get_diff()
1. Get all changed files with churn stats
2. Sort by churn (most changed first)
3. Pack complete file diffs until budget exhausted
4. Never include partial file diffs
5. Track omitted files explicitly
```

This ensures:
- High-churn files (likely important) are included first
- No file is partially reviewed
- Omissions are honest and visible

### Follow-Up Review

When diffs are truncated, Codex can request omitted files:

```
Initial review (truncated diff)
       ↓
Codex requests ["file_a.py", "file_b.py"]  (max 3, from omitted only)
       ↓
Duo fetches those files
       ↓
Follow-up review (single pass)
       ↓
Merge findings (conservative approval)
```

Constraints:
- Single follow-up pass (no recursion)
- Only from `omitted_files` (not oversize)
- Max 3 files per request
- Both passes must approve for final approval

## Timeout Handling

Every agent call has a phase-specific timeout:

```python
# process.py
TimeoutConfig:
    context_expansion: 60s
    planning: 180s
    debate: 240s
    implementation: 300s
    review: 180s
```

On timeout:
1. Kill process group (PGID)
2. For DEBATE: non-fatal, proceed to CONSENSUS
3. For others: retry with reduced context or escalate

## Why Not Just Use One Smart Model?

"Why not use Opus for everything?"

1. **Cost** — Opus is expensive; Sonnet handles most work fine
2. **Speed** — Smaller models respond faster
3. **Diversity** — Different models have different blind spots
4. **Accountability** — Separation of author/reviewer prevents self-approval

The adversarial design isn't about capability—it's about **incentive alignment**.

## Design Principles

### 1. Explicit Over Implicit

Every phase, timeout, and decision is logged. Nothing happens silently.

### 2. Bounded Over Unbounded

- Max 5 debate rounds
- Max 3 revision iterations
- Max 3 follow-up files
- Single follow-up pass

Loops terminate. Always.

### 3. Conservative Over Optimistic

- Approval requires both passes
- Plan match failures trigger revision
- Timeouts are visible, not hidden

Fail loud, fail early.

### 4. CLI Over SDK

- No API keys in normal operation
- Subprocess isolation
- Clean kill semantics

External tools are more predictable than library calls.

## Future Considerations

### What This Architecture Enables

- **Parallel task processing** — Multiple tasks with independent agents
- **Custom rubrics** — Different review criteria per task type
- **Model swapping** — Replace Claude/Codex without changing flow
- **Audit trails** — Every decision is in `.duo/runs/`

### What This Architecture Prevents

- **Silent failures** — Timeouts and errors are explicit
- **Self-approval** — Author cannot review own work
- **Unbounded loops** — Hard limits everywhere
- **API cost surprises** — CLI-only by design

## Summary

Duo is adversarial because single-agent systems self-approve.
Duo is CLI-only because API keys are a liability.
Duo has phases because unstructured agents drift.
Duo has limits because unbounded loops don't terminate.

The architecture exists to make reliable automation possible, not to be clever.
