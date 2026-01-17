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
    # Per-file tracking for honest review coverage
    included_files: List[str] = field(default_factory=list)
    omitted_files: List[str] = field(default_factory=list)
    oversize_files: List[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return len(self.diff_text.strip()) == 0 and not self.error

    @property
    def summary(self) -> str:
        if self.error:
            return f"Error: {self.error}"
        if self.is_empty:
            return "No changes"
        parts = [f"{len(self.files_changed)} files", f"+{self.insertions}/-{self.deletions}"]
        if self.truncated:
            included = len(self.included_files)
            omitted = len(self.omitted_files) + len(self.oversize_files)
            parts.append(f"(showing {included}/{included + omitted})")
        return ", ".join(parts)

    @property
    def coverage_info(self) -> str:
        """Human-readable coverage summary for prompts."""
        if not self.truncated:
            return f"Full diff of {len(self.files_changed)} files included."

        lines = [f"Partial diff: {len(self.included_files)} of {len(self.files_changed)} files included."]
        if self.omitted_files:
            lines.append(f"Omitted (budget): {', '.join(self.omitted_files[:5])}")
            if len(self.omitted_files) > 5:
                lines.append(f"  ... and {len(self.omitted_files) - 5} more")
        if self.oversize_files:
            lines.append(f"Omitted (oversize): {', '.join(self.oversize_files[:3])}")
        return "\n".join(lines)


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
class RejectedFile:
    """A file that was requested but rejected."""
    file: str
    reason: str  # "not_in_omitted" | "invalid_path" | "not_string"

    def to_dict(self) -> dict:
        return {"file": self.file, "reason": self.reason}


@dataclass
class FollowupInfo:
    """Information about a follow-up review pass."""
    attempted: bool = False
    provided_files: List[str] = field(default_factory=list)
    missing_files: List[str] = field(default_factory=list)
    rejected_files: List[RejectedFile] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        result = {
            "attempted": self.attempted,
            "provided_files": self.provided_files,
            "missing_files": self.missing_files,
            "reason": self.reason,
        }
        if self.rejected_files:
            result["rejected_files"] = [rf.to_dict() for rf in self.rejected_files]
        return result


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
    # Optional: files Codex requested to see (for follow-up review)
    requested_files: List[str] = field(default_factory=list)
    # Internal: files rejected during parsing (transferred to FollowupInfo by orchestrator)
    _rejected_requests: List[RejectedFile] = field(default_factory=list)
    # Follow-up tracking
    followup: Optional[FollowupInfo] = None

    def to_dict(self) -> dict:
        result = {
            "approved": self.approved,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "plan_match": self.plan_match,
            "plan_deviations": self.plan_deviations,
            "reviewed_at": self.reviewed_at.isoformat(),
            "error": self.error,
        }
        if self.requested_files:
            result["requested_files"] = self.requested_files
        if self.followup:
            result["followup"] = self.followup.to_dict()
        return result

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
    max_file_chars: int = 8000,   # Max chars per single file diff
) -> DiffResult:
    """
    Get git diff with per-file truncation (no partial file diffs).

    Strategy: Build diff as a pack of complete per-file diffs ordered by churn,
    until budget is reached. Never include partial file diffs.

    Args:
        workspace: Workspace instance with repo path
        base: Base reference for diff
        scope: What to include ("staged" | "unstaged" | "all")
        context_lines: Lines of context around changes
        max_chars: Maximum total diff size
        base_branch: Base branch for merge-base calculation
        max_file_chars: Max chars for a single file diff (larger = oversize)

    Returns:
        DiffResult with complete per-file diffs and coverage tracking
    """
    repo_path = workspace.path

    # Resolve "auto" base to merge-base
    if base == "auto":
        merge_base = get_merge_base(repo_path, base_branch)
        base = merge_base or "HEAD~1"

    # Build base diff command args
    diff_args = [f"-U{context_lines}"]
    if scope == "staged":
        diff_args.append("--cached")
        if base != "HEAD":
            diff_args.append(base)
    elif scope == "unstaged":
        pass  # No base needed
    else:  # "all"
        if base == "HEAD":
            diff_args.append("HEAD")
        else:
            diff_args.append(base)

    try:
        # Step 1: Get numstat to know all files and their churn
        numstat_cmd = ["git", "diff", "--numstat"] + diff_args
        numstat_result = subprocess.run(
            numstat_cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )

        if numstat_result.returncode != 0:
            return DiffResult(
                diff_text="",
                files_changed=[],
                insertions=0,
                deletions=0,
                base_ref=base,
                scope=scope,
                error=f"git diff failed: {numstat_result.stderr}",
            )

        # Parse numstat: additions \t deletions \t filename
        file_stats = []  # [(filename, insertions, deletions, churn)]
        total_insertions = 0
        total_deletions = 0

        for line in numstat_result.stdout.strip().split('\n'):
            if not line:
                continue
            parts = line.split('\t')
            if len(parts) >= 3:
                add_str, del_str, filename = parts[0], parts[1], parts[2]
                try:
                    add = int(add_str) if add_str != '-' else 0
                    delete = int(del_str) if del_str != '-' else 0
                    total_insertions += add
                    total_deletions += delete
                    file_stats.append((filename, add, delete, add + delete))
                except ValueError:
                    # Binary file
                    file_stats.append((filename, 0, 0, 0))

        files_changed = [f[0] for f in file_stats]

        if not files_changed:
            return DiffResult(
                diff_text="",
                files_changed=[],
                insertions=0,
                deletions=0,
                base_ref=base,
                scope=scope,
            )

        # Step 2: Sort by churn (descending) - most changed files first
        file_stats.sort(key=lambda x: x[3], reverse=True)

        # Step 3: Build diff per-file until budget is reached
        included_files = []
        omitted_files = []
        oversize_files = []
        diff_parts = []
        remaining_budget = max_chars

        for filename, _, _, churn in file_stats:
            # Get this file's complete diff
            file_diff_cmd = ["git", "diff"] + diff_args + ["--", filename]
            file_result = subprocess.run(
                file_diff_cmd,
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )

            if file_result.returncode != 0:
                omitted_files.append(filename)
                continue

            file_diff = file_result.stdout

            # Check if this single file is oversize
            if len(file_diff) > max_file_chars:
                oversize_files.append(filename)
                continue

            # Check if it fits in remaining budget
            if len(file_diff) <= remaining_budget:
                diff_parts.append(file_diff)
                included_files.append(filename)
                remaining_budget -= len(file_diff)
            else:
                omitted_files.append(filename)

        # Combine diffs
        diff_text = "".join(diff_parts)
        truncated = bool(omitted_files or oversize_files)

        # Add coverage note if truncated
        if truncated:
            note_lines = ["\n\n# Diff Coverage Note"]
            note_lines.append(f"# Included: {len(included_files)} files")
            if omitted_files:
                note_lines.append(f"# Omitted (budget): {', '.join(omitted_files[:10])}")
                if len(omitted_files) > 10:
                    note_lines.append(f"#   ... and {len(omitted_files) - 10} more")
            if oversize_files:
                note_lines.append(f"# Omitted (oversize): {', '.join(oversize_files)}")
            note_lines.append(f"# To see full diff: git diff {base}")
            diff_text += "\n".join(note_lines)

        return DiffResult(
            diff_text=diff_text,
            files_changed=files_changed,
            insertions=total_insertions,
            deletions=total_deletions,
            truncated=truncated,
            base_ref=base,
            scope=scope,
            included_files=included_files,
            omitted_files=omitted_files,
            oversize_files=oversize_files,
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


def get_file_diffs(
    workspace: 'Workspace',
    base: str,
    files: List[str],
    context_lines: int = 3,
    max_chars_total: int = 8000,
    max_file_chars: int = 4000,
) -> DiffResult:
    """
    Get diffs for specific files only (for follow-up review).

    Uses the same per-file packing logic as get_diff() but only for
    the explicitly requested files. Intended for fetching omitted files
    that Codex requested to see.

    Args:
        workspace: Workspace instance with repo path
        base: Base reference for diff (e.g., merge-base commit)
        files: List of specific file paths to include
        context_lines: Lines of context around changes
        max_chars_total: Maximum total diff size for all files
        max_file_chars: Max chars for a single file diff

    Returns:
        DiffResult with complete per-file diffs for requested files
    """
    repo_path = workspace.path

    if not files:
        return DiffResult(
            diff_text="",
            files_changed=[],
            insertions=0,
            deletions=0,
            base_ref=base,
            scope="requested",
        )

    try:
        included_files = []
        omitted_files = []
        oversize_files = []
        diff_parts = []
        remaining_budget = max_chars_total
        total_insertions = 0
        total_deletions = 0

        for filename in files:
            # Get this file's complete diff
            file_diff_cmd = [
                "git", "diff", f"-U{context_lines}", base, "--", filename
            ]
            file_result = subprocess.run(
                file_diff_cmd,
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )

            if file_result.returncode != 0:
                omitted_files.append(filename)
                continue

            file_diff = file_result.stdout

            if not file_diff.strip():
                # No diff for this file (maybe already committed or no changes)
                omitted_files.append(filename)
                continue

            # Parse insertions/deletions from the diff
            add_count = file_diff.count('\n+') - file_diff.count('\n+++')
            del_count = file_diff.count('\n-') - file_diff.count('\n---')

            # Check if this single file is oversize
            if len(file_diff) > max_file_chars:
                oversize_files.append(filename)
                continue

            # Check if it fits in remaining budget
            if len(file_diff) <= remaining_budget:
                diff_parts.append(file_diff)
                included_files.append(filename)
                remaining_budget -= len(file_diff)
                total_insertions += max(0, add_count)
                total_deletions += max(0, del_count)
            else:
                omitted_files.append(filename)

        # Combine diffs
        diff_text = "".join(diff_parts)
        truncated = bool(omitted_files or oversize_files)

        return DiffResult(
            diff_text=diff_text,
            files_changed=files,
            insertions=total_insertions,
            deletions=total_deletions,
            truncated=truncated,
            base_ref=base,
            scope="requested",
            included_files=included_files,
            omitted_files=omitted_files,
            oversize_files=oversize_files,
        )

    except subprocess.TimeoutExpired:
        return DiffResult(
            diff_text="",
            files_changed=files,
            insertions=0,
            deletions=0,
            base_ref=base,
            scope="requested",
            error="git diff timed out",
        )
    except Exception as e:
        return DiffResult(
            diff_text="",
            files_changed=files,
            insertions=0,
            deletions=0,
            base_ref=base,
            scope="requested",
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

    # Build coverage note for truncated diffs
    coverage_note = ""
    requested_files_schema = ""
    if diff.truncated:
        coverage_note = f"""
## IMPORTANT: Partial Diff Coverage
{diff.coverage_info}

Note: Your review only covers the files shown above. If you need to see specific
omitted files to complete your review, you may request them (max 3 files).
"""
        # Only allow requesting from omitted_files (not oversize) for v1.0.1
        if diff.omitted_files:
            omitted_list = ", ".join(f'"{f}"' for f in diff.omitted_files[:10])
            requested_files_schema = f""",
  "requested_files": ["file1.py", "file2.py"]  // Optional: up to 3 files from [{omitted_list}]"""

    # Build review prompt with structured output request
    prompt = f"""Review this code implementation against the agreed plan.

## Task
{task_summary}

## Agreed Plan
{agreed_plan}
{coverage_note}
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
  ]{requested_files_schema}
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

                # Parse and validate requested_files (v1.0.1: only from omitted_files)
                requested_files = []
                rejected_requests = []
                raw_requested = data.get("requested_files", [])
                if isinstance(raw_requested, list):
                    allowed_set = set(diff.omitted_files) if diff.omitted_files else set()
                    for rf in raw_requested[:3]:  # Max 3 files
                        if not isinstance(rf, str):
                            rejected_requests.append(RejectedFile(
                                file=str(rf)[:100],
                                reason="not_string"
                            ))
                        elif rf not in allowed_set:
                            rejected_requests.append(RejectedFile(
                                file=rf,
                                reason="not_in_omitted"
                            ))
                        else:
                            requested_files.append(rf)

                return ReviewResult(
                    approved=data.get("approved", False),
                    summary=data.get("summary", "Review completed"),
                    findings=findings,
                    plan_match=data.get("plan_match", True),
                    plan_deviations=data.get("plan_deviations", []),
                    raw_response=raw_response,
                    requested_files=requested_files,
                    _rejected_requests=rejected_requests,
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
