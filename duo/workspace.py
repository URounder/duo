"""
Workspace - Manages project directory, git operations, and context gathering
"""
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class TestResult:
    success: bool
    output: str
    exit_code: int


class Workspace:
    """
    Manages a project workspace - file operations, git, tests, context.
    """
    
    def __init__(self, path: Path | str):
        self.path = Path(path).resolve()
        self._original_branch: Optional[str] = None
    
    def setup(self):
        """Prepare workspace for work"""
        if not self.path.exists():
            raise ValueError(f"Project path does not exist: {self.path}")
        
        # Ensure we're in a git repo
        if not (self.path / ".git").exists():
            self._run_git("init")
        
        # Store original branch
        self._original_branch = self._get_current_branch()
        
        # Create .duo directory for our files
        duo_dir = self.path / ".duo"
        duo_dir.mkdir(exist_ok=True)
        (duo_dir / "sessions").mkdir(exist_ok=True)
    
    def get_context(self) -> str:
        """Gather project context for the agents"""
        context_parts = []
        
        # Project structure
        context_parts.append("## Project Structure")
        context_parts.append(self._get_tree())
        
        # README if exists
        readme = self._find_readme()
        if readme:
            context_parts.append("\n## README")
            context_parts.append(readme[:2000])  # Truncate if long
        
        # CLAUDE.md / AGENTS.md if exists
        agent_context = self._find_agent_context()
        if agent_context:
            context_parts.append("\n## Agent Context")
            context_parts.append(agent_context)
        
        # Recent git log
        context_parts.append("\n## Recent Commits")
        context_parts.append(self._get_recent_commits())
        
        # Package info
        pkg_info = self._get_package_info()
        if pkg_info:
            context_parts.append("\n## Dependencies")
            context_parts.append(pkg_info)
        
        return "\n".join(context_parts)
    
    def get_diff(self, staged_only: bool = False) -> str:
        """Get current git diff"""
        args = ["diff"]
        if staged_only:
            args.append("--staged")
        return self._run_git(*args)
    
    def get_file(self, relative_path: str) -> Optional[str]:
        """Read a file from the workspace"""
        file_path = self.path / relative_path
        if file_path.exists() and file_path.is_file():
            try:
                return file_path.read_text()
            except Exception:
                return None
        return None
    
    def write_file(self, relative_path: str, content: str):
        """Write a file to the workspace"""
        file_path = self.path / relative_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content)
    
    def run_tests(self) -> TestResult:
        """Run project tests and return results"""
        # Detect test framework and run appropriate command
        test_commands = [
            # Python
            (self.path / "pytest.ini", ["pytest", "-v"]),
            (self.path / "pyproject.toml", ["pytest", "-v"]),
            (self.path / "setup.py", ["python", "-m", "pytest", "-v"]),
            # Node
            (self.path / "package.json", ["npm", "test"]),
            # Rust
            (self.path / "Cargo.toml", ["cargo", "test"]),
            # Go
            (self.path / "go.mod", ["go", "test", "./..."]),
            # Generic make
            (self.path / "Makefile", ["make", "test"]),
        ]
        
        for marker_file, command in test_commands:
            if marker_file.exists():
                try:
                    result = subprocess.run(
                        command,
                        cwd=self.path,
                        capture_output=True,
                        text=True,
                        timeout=300  # 5 minute timeout
                    )
                    return TestResult(
                        success=result.returncode == 0,
                        output=result.stdout + result.stderr,
                        exit_code=result.returncode
                    )
                except subprocess.TimeoutExpired:
                    return TestResult(
                        success=False,
                        output="Test execution timed out after 5 minutes",
                        exit_code=-1
                    )
                except FileNotFoundError:
                    continue  # Try next command
        
        return TestResult(
            success=True,
            output="No test framework detected",
            exit_code=0
        )
    
    def commit(self, message: str):
        """Stage all changes and commit"""
        self._run_git("add", "-A")
        self._run_git("commit", "-m", message)
    
    def create_branch(self, branch_name: str):
        """Create and checkout a new branch"""
        self._run_git("checkout", "-b", branch_name)
    
    def checkout(self, branch: str):
        """Checkout a branch"""
        self._run_git("checkout", branch)
    
    def stash(self):
        """Stash current changes"""
        self._run_git("stash")
    
    def stash_pop(self):
        """Pop stashed changes"""
        self._run_git("stash", "pop")
    
    def reset_hard(self):
        """Reset to HEAD, discarding all changes"""
        self._run_git("reset", "--hard", "HEAD")
    
    def _run_git(self, *args) -> str:
        """Run a git command"""
        result = subprocess.run(
            ["git", *args],
            cwd=self.path,
            capture_output=True,
            text=True
        )
        return result.stdout
    
    def _get_current_branch(self) -> str:
        return self._run_git("rev-parse", "--abbrev-ref", "HEAD").strip()
    
    def _get_tree(self, max_depth: int = 3) -> str:
        """Get directory tree"""
        try:
            result = subprocess.run(
                ["tree", "-L", str(max_depth), "-I", "node_modules|__pycache__|.git|venv|.venv"],
                cwd=self.path,
                capture_output=True,
                text=True
            )
            return result.stdout
        except FileNotFoundError:
            # tree not installed, use find
            result = subprocess.run(
                ["find", ".", "-maxdepth", str(max_depth), 
                 "-not", "-path", "*/node_modules/*",
                 "-not", "-path", "*/__pycache__/*",
                 "-not", "-path", "*/.git/*"],
                cwd=self.path,
                capture_output=True,
                text=True
            )
            return result.stdout
    
    def _find_readme(self) -> Optional[str]:
        """Find and read README file"""
        readme_names = ["README.md", "README.rst", "README.txt", "README"]
        for name in readme_names:
            readme_path = self.path / name
            if readme_path.exists():
                return readme_path.read_text()
        return None
    
    def _find_agent_context(self) -> Optional[str]:
        """Find CLAUDE.md or AGENTS.md"""
        context_files = [
            "CLAUDE.md",
            ".claude/CLAUDE.md",
            "AGENTS.md",
            ".agents/AGENTS.md"
        ]
        for name in context_files:
            path = self.path / name
            if path.exists():
                return path.read_text()
        return None
    
    def _get_recent_commits(self, count: int = 10) -> str:
        """Get recent commit log"""
        return self._run_git("log", f"-{count}", "--oneline")
    
    def _get_package_info(self) -> Optional[str]:
        """Get dependency information"""
        # Python
        if (self.path / "requirements.txt").exists():
            return (self.path / "requirements.txt").read_text()
        if (self.path / "pyproject.toml").exists():
            content = (self.path / "pyproject.toml").read_text()
            # Extract dependencies section
            if "[project.dependencies]" in content or "[tool.poetry.dependencies]" in content:
                return content[:1500]  # Truncate
        
        # Node
        if (self.path / "package.json").exists():
            import json
            pkg = json.loads((self.path / "package.json").read_text())
            deps = pkg.get("dependencies", {})
            dev_deps = pkg.get("devDependencies", {})
            return f"Dependencies: {list(deps.keys())}\nDevDependencies: {list(dev_deps.keys())}"
        
        return None
    
    def cleanup(self):
        """Cleanup workspace after task"""
        # Could reset to original branch, remove temp files, etc.
        if self._original_branch:
            try:
                self.checkout(self._original_branch)
            except Exception:
                pass
