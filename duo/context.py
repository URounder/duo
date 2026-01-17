"""
Context budgeting and caching for efficient prompt usage.

Provides:
- Character-based budgets (no tokenizer dependency)
- Token estimation for display (chars / 4)
- Static vs dynamic cache separation
- Git ls-files based repo index (replaces tree command)
- Priority-based context assembly with truncation
"""
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Optional, Dict, List, Any


class ContextPriority(IntEnum):
    """Priority levels for context sections (higher = more important)."""
    CRITICAL = 100    # Task description, explicitly referenced files
    HIGH = 80         # CLAUDE.md, AGENTS.md (project guidelines)
    MEDIUM = 60       # README summary, recent commits
    LOW = 40          # Repo structure, dependencies
    OPTIONAL = 20     # Similar code patterns, search results


@dataclass
class ContextSection:
    """A section of context with priority and size tracking."""
    name: str
    content: str
    priority: ContextPriority
    cached: bool = False
    truncated: bool = False
    original_chars: int = 0

    def __post_init__(self):
        if self.original_chars == 0:
            self.original_chars = len(self.content)

    @property
    def char_count(self) -> int:
        return len(self.content)

    @property
    def estimated_tokens(self) -> int:
        """Rough estimate: ~4 chars per token. Display only, not enforced."""
        return self.char_count // 4

    def truncate(self, max_chars: int) -> 'ContextSection':
        """Return a truncated copy of this section."""
        if len(self.content) <= max_chars:
            return self

        # Try to truncate at a line boundary
        truncated_content = self.content[:max_chars]
        last_newline = truncated_content.rfind('\n')
        if last_newline > max_chars * 0.8:  # Keep at least 80% of allowed chars
            truncated_content = truncated_content[:last_newline]

        truncated_content += f"\n... [{self.original_chars - len(truncated_content)} chars truncated]"

        return ContextSection(
            name=self.name,
            content=truncated_content,
            priority=self.priority,
            cached=self.cached,
            truncated=True,
            original_chars=self.original_chars,
        )


@dataclass
class ContextBudget:
    """
    Budget configuration for context assembly.

    Uses CHARACTERS (not tokens) internally for:
    - No tokenizer dependency
    - Deterministic enforcement
    - Fast computation

    Token estimates are computed for display only.
    """
    max_total_chars: int = 32000      # ~8k tokens
    max_section_chars: int = 8000     # ~2k tokens per section

    # Per-section limits (characters)
    limits: Dict[str, int] = field(default_factory=lambda: {
        "task": 4000,               # Task description
        "referenced_files": 8000,   # Files mentioned in task
        "agent_context": 6000,      # CLAUDE.md/AGENTS.md
        "readme_summary": 2000,     # README (summarized)
        "repo_index": 2000,         # Git ls-files summary
        "recent_commits": 1200,     # Recent git log
        "requested_files": 8000,    # Files model asked for (progressive)
        "search_results": 4000,     # Grep/search hits
        "dependencies": 800,        # package.json/requirements.txt summary
    })

    def get_limit(self, section_name: str) -> int:
        """Get character limit for a section."""
        return self.limits.get(section_name, self.max_section_chars)

    def estimate_tokens(self, chars: int) -> int:
        """Estimate token count from characters. Display only."""
        return chars // 4


class ContextCache:
    """
    Cache for static content, keyed by repo + HEAD + file mtimes.

    STATIC content (cache aggressively):
    - repo_index
    - readme_excerpt
    - claude_md / agents_md
    - dependencies

    DYNAMIC content (do NOT cache, or key by query+HEAD):
    - search results
    - requested files
    """

    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache_dir = cache_dir or Path.home() / ".duo" / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._memory_cache: Dict[str, tuple[str, datetime]] = {}
        self.ttl_seconds = 300  # 5 minute TTL for memory cache

    def _get_repo_state(self, repo_path: Path) -> str:
        """Get current repo state identifier (HEAD + key file mtimes)."""
        # Get HEAD commit
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=5,
            )
            head = result.stdout.strip()[:8] if result.returncode == 0 else "no-git"
        except Exception:
            head = "no-git"

        # Get mtime of key files
        key_files = [
            repo_path / "README.md",
            repo_path / "README.rst",
            repo_path / "CLAUDE.md",
            repo_path / ".claude" / "CLAUDE.md",
            repo_path / "AGENTS.md",
            repo_path / "package.json",
            repo_path / "pyproject.toml",
            repo_path / "requirements.txt",
        ]

        mtimes = []
        for f in key_files:
            if f.exists():
                mtimes.append(f"{f.name}:{int(f.stat().st_mtime)}")

        return f"{head}:{','.join(sorted(mtimes))}"

    def _cache_key(self, repo_path: Path, item_name: str) -> str:
        """Generate cache key from repo state."""
        repo_state = self._get_repo_state(repo_path)
        raw_key = f"{repo_path}:{item_name}:{repo_state}"
        return hashlib.md5(raw_key.encode()).hexdigest()

    def get(self, repo_path: Path, item_name: str) -> Optional[str]:
        """Get cached item if valid."""
        key = self._cache_key(repo_path, item_name)

        # Check memory cache first
        if key in self._memory_cache:
            content, cached_at = self._memory_cache[key]
            if (datetime.now() - cached_at).seconds < self.ttl_seconds:
                return content

        # Check disk cache
        cache_file = self.cache_dir / f"{key}.json"
        if cache_file.exists():
            try:
                with open(cache_file) as f:
                    data = json.load(f)
                content = data["content"]
                self._memory_cache[key] = (content, datetime.now())
                return content
            except Exception:
                pass

        return None

    def set(self, repo_path: Path, item_name: str, content: str):
        """Cache an item."""
        key = self._cache_key(repo_path, item_name)

        # Memory cache
        self._memory_cache[key] = (content, datetime.now())

        # Disk cache
        cache_file = self.cache_dir / f"{key}.json"
        try:
            with open(cache_file, "w") as f:
                json.dump({
                    "repo": str(repo_path),
                    "item": item_name,
                    "content": content,
                    "cached_at": datetime.now().isoformat(),
                }, f)
        except Exception:
            pass  # Non-critical failure

    def invalidate_all(self):
        """Clear memory cache (disk cache auto-invalidates via key)."""
        self._memory_cache.clear()


class RepoIndex:
    """
    Generate a compact repo index using git ls-files.

    Much more efficient than `tree` command for large repos:
    - Uses tracked files only (no .git, vendor, node_modules)
    - Groups by top-level directory
    - Shows file counts and key entry points
    - Detects languages from extensions
    """

    # Common entry point patterns
    ENTRY_POINTS = {
        "main.py", "app.py", "index.py", "cli.py", "run.py",
        "main.go", "main.rs", "main.ts", "main.js",
        "index.ts", "index.js", "app.ts", "app.js",
        "server.py", "server.ts", "server.js",
        "manage.py", "wsgi.py", "asgi.py",
    }

    # Extension to language mapping
    EXTENSIONS = {
        ".py": "Python",
        ".js": "JavaScript",
        ".ts": "TypeScript",
        ".tsx": "TypeScript/React",
        ".jsx": "JavaScript/React",
        ".go": "Go",
        ".rs": "Rust",
        ".java": "Java",
        ".kt": "Kotlin",
        ".rb": "Ruby",
        ".php": "PHP",
        ".c": "C",
        ".cpp": "C++",
        ".h": "C/C++ Header",
        ".cs": "C#",
        ".swift": "Swift",
        ".sh": "Shell",
        ".md": "Markdown",
        ".json": "JSON",
        ".yaml": "YAML",
        ".yml": "YAML",
        ".toml": "TOML",
    }

    @classmethod
    def generate(cls, repo_path: Path, max_files: int = 300) -> str:
        """
        Generate a compact repo index.

        Returns a structured summary like:
        ```
        ## Repository Index (127 files)

        Languages: Python (45), TypeScript (32), JSON (12)
        Entry points: main.py, cli.py

        ### Directories
        src/ (45 files)
        tests/ (22 files)
        docs/ (8 files)
        ```
        """
        try:
            result = subprocess.run(
                ["git", "ls-files"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return "Unable to index repo (git ls-files failed)"
            files = [f for f in result.stdout.strip().split('\n') if f]
        except subprocess.TimeoutExpired:
            return "Unable to index repo (git ls-files timed out)"
        except FileNotFoundError:
            return "Unable to index repo (git not found)"
        except Exception as e:
            return f"Unable to index repo: {e}"

        if not files:
            return "Empty repository (no tracked files)"

        # Count files per directory
        dir_counts: Dict[str, int] = {}
        lang_counts: Dict[str, int] = {}
        entry_points: List[str] = []

        for file_path in files[:max_files]:
            # Top-level directory (or root)
            parts = file_path.split('/')
            top_dir = parts[0] if len(parts) > 1 else "."
            dir_counts[top_dir] = dir_counts.get(top_dir, 0) + 1

            # Language detection
            ext = Path(file_path).suffix.lower()
            if ext in cls.EXTENSIONS:
                lang = cls.EXTENSIONS[ext]
                lang_counts[lang] = lang_counts.get(lang, 0) + 1

            # Entry point detection
            filename = Path(file_path).name
            if filename in cls.ENTRY_POINTS:
                entry_points.append(file_path)

        # Build output
        lines = [f"## Repository Index ({len(files)} tracked files)"]

        # Languages
        if lang_counts:
            top_langs = sorted(lang_counts.items(), key=lambda x: -x[1])[:5]
            lang_str = ", ".join(f"{lang} ({count})" for lang, count in top_langs)
            lines.append(f"\nLanguages: {lang_str}")

        # Entry points
        if entry_points:
            lines.append(f"Entry points: {', '.join(entry_points[:5])}")

        # Directory structure
        lines.append("\n### Directories")
        sorted_dirs = sorted(dir_counts.items(), key=lambda x: (-x[1], x[0]))

        for dir_name, count in sorted_dirs[:20]:
            if dir_name == ".":
                lines.append(f"  (root) - {count} files")
            else:
                lines.append(f"  {dir_name}/ - {count} files")

        if len(sorted_dirs) > 20:
            lines.append(f"  ... and {len(sorted_dirs) - 20} more directories")

        if len(files) > max_files:
            lines.append(f"\n({len(files) - max_files} files not shown)")

        return '\n'.join(lines)


@dataclass
class ContextBreakdown:
    """Breakdown of assembled context for audit/display."""
    sections: List[Dict[str, Any]]
    total_chars: int
    estimated_tokens: int
    dropped_sections: List[str]
    truncated_sections: List[str]
    budget_remaining: int

    def to_dict(self) -> dict:
        return {
            "sections": self.sections,
            "total_chars": self.total_chars,
            "estimated_tokens": self.estimated_tokens,
            "dropped_sections": self.dropped_sections,
            "truncated_sections": self.truncated_sections,
            "budget_remaining": self.budget_remaining,
        }

    def to_display(self) -> str:
        """Format for CLI display."""
        lines = ["Context breakdown (chars):"]
        for section in self.sections:
            cached = " (cached)" if section.get("cached") else ""
            truncated = " [truncated]" if section.get("truncated") else ""
            lines.append(f"  {section['name']}: {section['chars']:,}{cached}{truncated}")

        lines.append(f"  TOTAL: {self.total_chars:,} chars (~{self.estimated_tokens:,} tokens)")

        if self.dropped_sections:
            lines.append(f"\nDropped (over budget): {', '.join(self.dropped_sections)}")

        return '\n'.join(lines)


class ContextAssembler:
    """
    Assembles context sections within budget constraints.

    Strategy:
    1. Sort sections by priority (highest first)
    2. Add sections until budget exhausted
    3. Truncate sections that exceed their individual limits
    4. Drop low-priority sections if needed
    """

    def __init__(self, budget: Optional[ContextBudget] = None):
        self.budget = budget or ContextBudget()
        self.cache = ContextCache()

    def assemble(
        self,
        sections: List[ContextSection],
        repo_path: Optional[Path] = None,
    ) -> tuple[str, ContextBreakdown]:
        """
        Assemble context sections within budget.

        Args:
            sections: List of context sections to include
            repo_path: Optional repo path for caching

        Returns:
            Tuple of (assembled_context, breakdown)
        """
        # Sort by priority (descending)
        sorted_sections = sorted(sections, key=lambda s: s.priority, reverse=True)

        result_parts = []
        breakdown_sections = []
        dropped = []
        truncated = []
        total_chars = 0

        for section in sorted_sections:
            # Check if we have room
            remaining = self.budget.max_total_chars - total_chars
            if remaining <= 100:  # Leave some buffer
                dropped.append(section.name)
                continue

            # Get section limit
            section_limit = self.budget.get_limit(section.name)
            section_limit = min(section_limit, remaining)

            # Truncate if needed
            if section.char_count > section_limit:
                section = section.truncate(section_limit)
                truncated.append(section.name)

            # Add section
            result_parts.append(f"## {section.name}\n{section.content}")
            total_chars += section.char_count

            breakdown_sections.append({
                "name": section.name,
                "chars": section.char_count,
                "priority": section.priority,
                "cached": section.cached,
                "truncated": section.truncated,
            })

        assembled = "\n\n".join(result_parts)

        breakdown = ContextBreakdown(
            sections=breakdown_sections,
            total_chars=total_chars,
            estimated_tokens=self.budget.estimate_tokens(total_chars),
            dropped_sections=dropped,
            truncated_sections=truncated,
            budget_remaining=self.budget.max_total_chars - total_chars,
        )

        return assembled, breakdown


def build_minimal_context(
    repo_path: Path,
    task_title: str,
    task_description: str,
    cache: Optional[ContextCache] = None,
) -> tuple[str, ContextBreakdown]:
    """
    Build minimal context for CONTEXT_EXPANSION phase.

    Includes only:
    - Task description
    - Repo index (cached)
    - README summary (cached)
    - CLAUDE.md summary (cached)

    Target: ~2-4k chars
    """
    cache = cache or ContextCache()
    assembler = ContextAssembler(ContextBudget(
        max_total_chars=4000,
        max_section_chars=1500,
    ))

    sections = []

    # Task (always included, critical priority)
    task_content = f"Title: {task_title}\n\n{task_description or 'No description provided.'}"
    sections.append(ContextSection(
        name="task",
        content=task_content,
        priority=ContextPriority.CRITICAL,
    ))

    # Repo index (cached)
    cached_index = cache.get(repo_path, "repo_index")
    if cached_index:
        sections.append(ContextSection(
            name="repo_index",
            content=cached_index,
            priority=ContextPriority.LOW,
            cached=True,
        ))
    else:
        repo_index = RepoIndex.generate(repo_path)
        cache.set(repo_path, "repo_index", repo_index)
        sections.append(ContextSection(
            name="repo_index",
            content=repo_index,
            priority=ContextPriority.LOW,
        ))

    # README summary (cached)
    cached_readme = cache.get(repo_path, "readme_summary")
    if cached_readme:
        sections.append(ContextSection(
            name="readme_summary",
            content=cached_readme,
            priority=ContextPriority.MEDIUM,
            cached=True,
        ))
    else:
        readme = _find_and_summarize_readme(repo_path)
        if readme:
            cache.set(repo_path, "readme_summary", readme)
            sections.append(ContextSection(
                name="readme_summary",
                content=readme,
                priority=ContextPriority.MEDIUM,
            ))

    # CLAUDE.md / AGENTS.md (cached, high priority)
    cached_agent = cache.get(repo_path, "agent_context")
    if cached_agent:
        sections.append(ContextSection(
            name="agent_context",
            content=cached_agent,
            priority=ContextPriority.HIGH,
            cached=True,
        ))
    else:
        agent_ctx = _find_agent_context(repo_path)
        if agent_ctx:
            cache.set(repo_path, "agent_context", agent_ctx)
            sections.append(ContextSection(
                name="agent_context",
                content=agent_ctx,
                priority=ContextPriority.HIGH,
            ))

    return assembler.assemble(sections, repo_path)


def _find_and_summarize_readme(repo_path: Path, max_chars: int = 1500) -> Optional[str]:
    """Find and extract key parts of README."""
    readme_paths = [
        repo_path / "README.md",
        repo_path / "README.rst",
        repo_path / "README.txt",
        repo_path / "README",
    ]

    for readme_path in readme_paths:
        if readme_path.exists():
            try:
                content = readme_path.read_text()
                # Take first N chars, try to break at paragraph
                if len(content) > max_chars:
                    content = content[:max_chars]
                    last_para = content.rfind('\n\n')
                    if last_para > max_chars * 0.7:
                        content = content[:last_para]
                    content += "\n\n... [truncated]"
                return content
            except Exception:
                pass

    return None


def _find_agent_context(repo_path: Path, max_chars: int = 2000) -> Optional[str]:
    """Find CLAUDE.md or AGENTS.md agent context files."""
    agent_paths = [
        repo_path / "CLAUDE.md",
        repo_path / ".claude" / "CLAUDE.md",
        repo_path / "AGENTS.md",
        repo_path / ".github" / "AGENTS.md",
    ]

    for agent_path in agent_paths:
        if agent_path.exists():
            try:
                content = agent_path.read_text()
                if len(content) > max_chars:
                    content = content[:max_chars] + "\n\n... [truncated]"
                return content
            except Exception:
                pass

    return None
