"""
First-class diff tools for headless code review.

Provides:
- get_diff(): Fetch git diff with configurable base and scope
- codex_review_diff(): Send diff to Codex for structured review
- ReviewResult: Structured review findings

These tools are executed by the orchestrator (not by Claude running bash),
enabling stable automation and deterministic review scope.
"""
import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .agents import CodexAgent
    from .workspace import Workspace


@dataclass
class DiffResult:
    """Result of a git diff operation."""
    diff_text: str
    files_changed: List[str]
    insertions: int
    deletions: int
    truncated: bool = False
    base_ref: str = ""
    scope: str = ""
    error: Optional[str] = None

    @property
    def is_empty(self) -> bool:
        return len(self.diff_text.strip()) == 0 and not self.error

    @property
    def summary(self) -> str:
        if self.error:
            return f"Error: {self.error}"
        if self.is_empty:
            return "No changes"
        trunc = " (truncated)" if self.truncated else ""
        return f"{len(self.files_changed)} files, +{self.insertions}/-{self.deletions}{trunc}"


@dataclass
class ReviewFinding:
    """A single finding from code review."""
    severity: str  # "critical" | "warning" | "suggestion" | "note"
    category: str  # "bug" | "security" | "performance" | "style" | "logic" | "tests"
    file: Optional[str]
    line: Optional[int]
    message: str
    suggestion: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "severity": self.severity,
            "category": self.category,
            "file": self.file,
            "line": self.line,
            "message": self.message,
            "suggestion": self.suggestion,
        }


@dataclass
class ReviewResult:
    """Structured result from Codex diff review."""
    approved: bool
    summary: str
    findings: List[ReviewFinding] = field(default_factory=list)
    plan_match: bool = True
    plan_deviations: List[str] = field(default_factory=list)
    raw_response: str = ""
    reviewed_at: datetime = field(default_factory=datetime.now)
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "approved": self.approved,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "plan_match": self.plan_match,
            "plan_deviations": self.plan_deviations,
            "reviewed_at": self.reviewed_at.isoformat(),
            "error": self.error,
        }

    @property
    def critical_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "critical")

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "warning")


def get_merge_base(repo_path: Path, base_branch: str = "origin/main") -> Optional[str]:
    """
    Get the merge-base commit between HEAD and a base branch.

    This gives the most accurate diff for feature branches.
    """
    # Try common base branch names
    base_branches = [base_branch, "origin/master", "main", "master"]

    for branch in base_branches:
        try:
            result = subprocess.run(
                ["git", "merge-base", branch, "HEAD"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception:
            continue

    return None


def get_diff(
    workspace: 'Workspace',
    base: str = "auto",           # "auto" | "HEAD" | "HEAD~1" | "origin/main" | commit SHA
    scope: str = "all",           # "staged" | "unstaged" | "all"
    context_lines: int = 3,
    max_chars: int = 16000,       # Hard cap
    base_branch: str = "origin/main",  # For merge-base calculation
) -> DiffResult:
    """
    Get git diff with configurable base and scope.

    Args:
        workspace: Workspace instance with repo path
        base: Base reference for diff:
            - "auto": Use merge-base(origin/main, HEAD) for feature branches
            - "HEAD": Diff staged changes only
            - "HEAD~1": Diff against previous commit
            - Any commit SHA or ref
        scope: What to include:
            - "staged": Only staged changes
            - "unstaged": Only unstaged changes
            - "all": Both staged and unstaged (default)
        context_lines: Lines of context around changes
        max_chars: Maximum diff size (truncates if exceeded)
        base_branch: Base branch for merge-base calculation

    Returns:
        DiffResult with diff text, file list, and stats
    """
    repo_path = workspace.path

    # Resolve "auto" base to merge-base
    if base == "auto":
        merge_base = get_merge_base(repo_path, base_branch)
        base = merge_base or "HEAD~1"

    # Build diff command
    cmd = ["git", "diff", f"-U{context_lines}", "--stat-width=80"]

    if scope == "staged":
        cmd.extend(["--cached"])
        if base != "HEAD":
            cmd.append(base)
    elif scope == "unstaged":
        # Unstaged changes (working tree vs index)
        pass  # No base needed
    else:  # "all"
        if base == "HEAD":
            # Show staged + unstaged vs HEAD
            cmd.append("HEAD")
        else:
            cmd.append(base)

    try:
        # Get diff with stats
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )

        if result.returncode != 0:
            return DiffResult(
                diff_text="",
                files_changed=[],
                insertions=0,
                deletions=0,
                base_ref=base,
                scope=scope,
                error=f"git diff failed: {result.stderr}",
            )

        diff_text = result.stdout

        # Parse stats
        files_changed = []
        insertions = 0
        deletions = 0

        # Get numstat for accurate counts
        stat_cmd = cmd.copy()
        stat_cmd.append("--numstat")
        stat_result = subprocess.run(
            stat_cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )

        if stat_result.returncode == 0:
            for line in stat_result.stdout.strip().split('\n'):
                if not line:
                    continue
                parts = line.split('\t')
                if len(parts) >= 3:
                    add, remove, filename = parts[0], parts[1], parts[2]
                    files_changed.append(filename)
                    try:
                        insertions += int(add) if add != '-' else 0
                        deletions += int(remove) if remove != '-' else 0
                    except ValueError:
                        pass

        # Truncate if needed
        truncated = False
        if len(diff_text) > max_chars:
            diff_text = diff_text[:max_chars]
            # Try to break at a file boundary
            last_file = diff_text.rfind('\ndiff --git')
            if last_file > max_chars * 0.7:
                diff_text = diff_text[:last_file]
            diff_text += "\n\n... [diff truncated, see full diff with: git diff " + base + "]"
            truncated = True

        return DiffResult(
            diff_text=diff_text,
            files_changed=files_changed,
            insertions=insertions,
            deletions=deletions,
            truncated=truncated,
            base_ref=base,
            scope=scope,
        )

    except subprocess.TimeoutExpired:
        return DiffResult(
            diff_text="",
            files_changed=[],
            insertions=0,
            deletions=0,
            base_ref=base,
            scope=scope,
            error="git diff timed out",
        )
    except Exception as e:
        return DiffResult(
            diff_text="",
            files_changed=[],
            insertions=0,
            deletions=0,
            base_ref=base,
            scope=scope,
            error=str(e),
        )


async def codex_review_diff(
    codex: 'CodexAgent',
    diff: DiffResult,
    task_summary: str,
    agreed_plan: str,
    rubric: str = "bugs, security, patterns, tests, plan-match",
    workspace: Optional['Workspace'] = None,
) -> ReviewResult:
    """
    Send diff to Codex for structured review.

    Args:
        codex: CodexAgent instance
        diff: DiffResult from get_diff()
        task_summary: Brief description of the task
        agreed_plan: The implementation plan that was agreed upon
        rubric: What to review for
        workspace: Optional workspace for context

    Returns:
        ReviewResult with structured findings
    """
    if diff.error:
        return ReviewResult(
            approved=False,
            summary=f"Cannot review: {diff.error}",
            error=diff.error,
        )

    if diff.is_empty:
        return ReviewResult(
            approved=False,
            summary="No changes to review",
        )

    # Build review prompt with structured output request
    prompt = f"""Review this code implementation against the agreed plan.

## Task
{task_summary}

## Agreed Plan
{agreed_plan}

## Code Changes ({diff.summary})
```diff
{diff.diff_text}
```

## Review Rubric
Evaluate: {rubric}

## Required Output Format
Respond with a JSON object (and ONLY the JSON, no other text):

```json
{{
  "approved": true/false,
  "summary": "One sentence summary of review",
  "plan_match": true/false,
  "plan_deviations": ["list of deviations from plan, if any"],
  "findings": [
    {{
      "severity": "critical|warning|suggestion|note",
      "category": "bug|security|performance|style|logic|tests",
      "file": "path/to/file.py",
      "line": 42,
      "message": "Description of the issue",
      "suggestion": "How to fix it"
    }}
  ]
}}
```

Set "approved": true only if there are no critical or warning-level findings.
"""

    try:
        response = await codex.send(prompt, workspace=workspace, phase="review")
        raw_response = response.content

        # Parse JSON from response
        json_match = re.search(r'```json\s*(\{[\s\S]*?\})\s*```', raw_response)
        if not json_match:
            # Try to find raw JSON
            json_match = re.search(r'\{[\s\S]*"approved"[\s\S]*\}', raw_response)

        if json_match:
            try:
                data = json.loads(json_match.group(1) if '```' in raw_response else json_match.group(0))

                findings = []
                for f in data.get("findings", []):
                    findings.append(ReviewFinding(
                        severity=f.get("severity", "note"),
                        category=f.get("category", "logic"),
                        file=f.get("file"),
                        line=f.get("line"),
                        message=f.get("message", ""),
                        suggestion=f.get("suggestion"),
                    ))

                return ReviewResult(
                    approved=data.get("approved", False),
                    summary=data.get("summary", "Review completed"),
                    findings=findings,
                    plan_match=data.get("plan_match", True),
                    plan_deviations=data.get("plan_deviations", []),
                    raw_response=raw_response,
                )

            except json.JSONDecodeError:
                pass

        # Fallback: try to extract approval status from text
        approved = "APPROVED" in raw_response.upper() and "NOT APPROVED" not in raw_response.upper()
        needs_revision = "NEEDS_REVISION" in raw_response or "needs revision" in raw_response.lower()

        return ReviewResult(
            approved=approved and not needs_revision,
            summary="Review completed (unstructured response)",
            raw_response=raw_response,
        )

    except Exception as e:
        return ReviewResult(
            approved=False,
            summary=f"Review failed: {str(e)}",
            error=str(e),
        )


def save_review_artifact(
    review: ReviewResult,
    run_dir: Path,
    diff: Optional[DiffResult] = None,
) -> Path:
    """
    Save review result as JSON artifact.

    Args:
        review: ReviewResult to save
        run_dir: Directory for run artifacts (.duo/runs/<ts>/)
        diff: Optional diff to include

    Returns:
        Path to saved artifact
    """
    run_dir.mkdir(parents=True, exist_ok=True)

    artifact = {
        "review": review.to_dict(),
        "diff_summary": diff.summary if diff else None,
        "files_changed": diff.files_changed if diff else [],
    }

    artifact_path = run_dir / "review_findings.json"
    with open(artifact_path, "w") as f:
        json.dump(artifact, f, indent=2, default=str)

    return artifact_path
