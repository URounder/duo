"""
Sub-Agents - Cheap, fast context gatherers

These run on smaller/faster models to:
1. Search the codebase
2. Summarize files
3. Find patterns
4. Answer specific questions

This saves context window in the main Claude/GPT debate.
"""
import asyncio
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import tempfile


@dataclass
class SearchResult:
    query: str
    matches: list[dict]  # {file, line, content, context}
    summary: Optional[str] = None


@dataclass
class FileSummary:
    path: str
    summary: str
    key_functions: list[str]
    imports: list[str]
    line_count: int


class CodeSearchAgent:
    """
    Fast codebase search using ripgrep + summarization.
    No LLM calls for search itself - just grep.
    """
    
    def __init__(self):
        self._check_ripgrep()
    
    def _check_ripgrep(self):
        """Check if ripgrep is available, fall back to grep"""
        try:
            subprocess.run(['rg', '--version'], capture_output=True)
            self.search_cmd = 'rg'
        except FileNotFoundError:
            self.search_cmd = 'grep'
    
    async def search(self, workspace: 'Workspace', query: str, max_results: int = 20) -> SearchResult:
        """
        Search codebase for a pattern or term.
        Returns matching lines with context.
        """
        matches = []
        
        # Build search command
        if self.search_cmd == 'rg':
            cmd = [
                'rg', '-i', '-n', '--context', '2',
                '--type-add', 'code:*.py,*.js,*.ts,*.go,*.rs,*.java',
                '--type', 'code',
                '-m', str(max_results),
                query
            ]
        else:
            cmd = ['grep', '-r', '-i', '-n', '-C', '2', query, '.']
        
        try:
            result = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace.path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await result.communicate()
            output = stdout.decode()
            
            # Parse results
            matches = self._parse_grep_output(output)
            
        except Exception as e:
            matches = [{"error": str(e)}]
        
        return SearchResult(query=query, matches=matches[:max_results])
    
    async def search_relevant(self, workspace: 'Workspace', task_description: str) -> str:
        """
        Search for files relevant to a task description.
        Extracts key terms and searches for them.
        """
        # Extract likely search terms (nouns, technical terms)
        terms = self._extract_search_terms(task_description)
        
        all_matches = []
        for term in terms[:5]:  # Limit to 5 terms
            result = await self.search(workspace, term, max_results=5)
            all_matches.extend(result.matches)
        
        # Dedupe and format
        seen_files = set()
        output_lines = []
        
        for match in all_matches:
            if isinstance(match, dict) and 'file' in match:
                if match['file'] not in seen_files:
                    seen_files.add(match['file'])
                    output_lines.append(f"\n## {match['file']}")
                output_lines.append(f"L{match.get('line', '?')}: {match.get('content', '')}")
        
        return "\n".join(output_lines) if output_lines else "No relevant code found."
    
    async def find_file(self, workspace: 'Workspace', pattern: str) -> list[str]:
        """Find files matching a pattern"""
        try:
            if self.search_cmd == 'rg':
                cmd = ['rg', '--files', '-g', f'*{pattern}*']
            else:
                cmd = ['find', '.', '-name', f'*{pattern}*', '-type', 'f']
            
            result = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace.path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await result.communicate()
            
            files = [f.strip() for f in stdout.decode().split('\n') if f.strip()]
            return files[:20]  # Limit results
            
        except Exception:
            return []
    
    async def find_pattern_usage(self, workspace: 'Workspace', pattern_name: str) -> str:
        """
        Find how a pattern/function/class is used elsewhere in the codebase.
        Useful for "how do we do X elsewhere?" questions.
        """
        # Search for the pattern
        result = await self.search(workspace, pattern_name, max_results=15)
        
        if not result.matches:
            return f"No usages of '{pattern_name}' found."
        
        # Group by file
        by_file = {}
        for match in result.matches:
            if isinstance(match, dict) and 'file' in match:
                f = match['file']
                if f not in by_file:
                    by_file[f] = []
                by_file[f].append(match)
        
        # Format output
        lines = [f"Found '{pattern_name}' in {len(by_file)} files:\n"]
        for file, matches in list(by_file.items())[:10]:
            lines.append(f"\n**{file}**")
            for m in matches[:3]:
                lines.append(f"  L{m.get('line', '?')}: {m.get('content', '')[:80]}")
        
        return "\n".join(lines)
    
    def _parse_grep_output(self, output: str) -> list[dict]:
        """Parse grep/ripgrep output into structured matches"""
        matches = []
        current_file = None
        
        for line in output.split('\n'):
            if not line.strip():
                continue
            
            # ripgrep format: file:line:content
            # or with context: file-line-content
            if ':' in line:
                parts = line.split(':', 2)
                if len(parts) >= 3:
                    matches.append({
                        'file': parts[0],
                        'line': parts[1],
                        'content': parts[2].strip()
                    })
                elif len(parts) == 2:
                    matches.append({
                        'file': parts[0],
                        'content': parts[1].strip()
                    })
        
        return matches
    
    def _extract_search_terms(self, text: str) -> list[str]:
        """Extract likely search terms from task description"""
        # Remove common words
        stopwords = {'the', 'a', 'an', 'to', 'for', 'and', 'or', 'in', 'on', 'with', 
                     'add', 'create', 'implement', 'fix', 'update', 'make', 'should',
                     'need', 'want', 'like', 'use', 'using', 'new', 'existing'}
        
        # Extract words that look like code terms
        words = re.findall(r'[a-zA-Z_][a-zA-Z0-9_]*', text)
        
        terms = []
        for word in words:
            w = word.lower()
            if w not in stopwords and len(w) > 2:
                # Prefer camelCase or snake_case terms
                if '_' in word or (word[0].isupper() and not word.isupper()):
                    terms.insert(0, word)  # Prioritize
                else:
                    terms.append(word)
        
        return list(dict.fromkeys(terms))  # Dedupe while preserving order


class ContextSummarizer:
    """
    Summarizes code files and search results to save context.
    Uses Claude CLI for summarization (cheap via subscription).
    """
    
    def __init__(self):
        pass
    
    async def summarize(self, content: str, max_tokens: int = 500, focus: Optional[str] = None) -> str:
        """
        Summarize content, optionally focusing on specific aspects.
        """
        if len(content) < max_tokens * 4:  # Rough char-to-token ratio
            return content  # Already short enough
        
        focus_instruction = ""
        if focus:
            focus_instruction = f"Focus especially on: {focus}\n"
        
        prompt = f"""Summarize this code/content concisely in under {max_tokens} tokens.
{focus_instruction}
Include:
- Main purpose/functionality
- Key functions/classes
- Important patterns used
- Dependencies

CONTENT:
{content[:15000]}  # Limit input size

SUMMARY:"""
        
        # Use claude CLI for summarization
        try:
            with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
                f.write(prompt)
                prompt_file = f.name
            
            result = await asyncio.create_subprocess_exec(
                'claude', '--print', '-p', f'@{prompt_file}',
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await result.communicate()
            
            os.unlink(prompt_file)
            
            summary = stdout.decode().strip()
            return summary if summary else content[:max_tokens * 4]
            
        except Exception as e:
            # Fallback: just truncate
            return f"[Summary failed: {e}]\n{content[:max_tokens * 4]}..."
    
    async def summarize_file(self, workspace: 'Workspace', file_path: str) -> FileSummary:
        """
        Create a structured summary of a code file.
        """
        full_path = workspace.path / file_path
        
        if not full_path.exists():
            return FileSummary(
                path=file_path,
                summary="File not found",
                key_functions=[],
                imports=[],
                line_count=0
            )
        
        content = full_path.read_text()
        lines = content.split('\n')
        
        # Extract imports
        imports = []
        for line in lines[:50]:  # Check first 50 lines
            if line.startswith('import ') or line.startswith('from '):
                imports.append(line.strip())
            elif line.startswith('const ') and 'require(' in line:
                imports.append(line.strip())
        
        # Extract function/class names
        key_functions = []
        for line in lines:
            # Python
            if match := re.match(r'^(?:async\s+)?def\s+(\w+)', line):
                key_functions.append(match.group(1))
            elif match := re.match(r'^class\s+(\w+)', line):
                key_functions.append(f"class {match.group(1)}")
            # JavaScript/TypeScript
            elif match := re.match(r'^(?:export\s+)?(?:async\s+)?function\s+(\w+)', line):
                key_functions.append(match.group(1))
            elif match := re.match(r'^(?:export\s+)?class\s+(\w+)', line):
                key_functions.append(f"class {match.group(1)}")
        
        # Get summary
        summary = await self.summarize(content, max_tokens=300)
        
        return FileSummary(
            path=file_path,
            summary=summary,
            key_functions=key_functions[:20],
            imports=imports[:15],
            line_count=len(lines)
        )
    
    async def summarize_diff(self, diff: str, max_tokens: int = 500) -> str:
        """Summarize a git diff"""
        return await self.summarize(
            diff, 
            max_tokens=max_tokens,
            focus="What changed and why it matters"
        )


class DependencyAnalyzer:
    """
    Analyze code dependencies - what imports what.
    """
    
    async def get_imports(self, workspace: 'Workspace', file_path: str) -> list[str]:
        """Get what a file imports"""
        full_path = workspace.path / file_path
        if not full_path.exists():
            return []
        
        content = full_path.read_text()
        imports = []
        
        for line in content.split('\n'):
            # Python imports
            if match := re.match(r'^from\s+([\w.]+)\s+import', line):
                imports.append(match.group(1))
            elif match := re.match(r'^import\s+([\w.]+)', line):
                imports.append(match.group(1))
            # JS/TS imports
            elif match := re.match(r"^import .* from ['\"]([^'\"]+)['\"]", line):
                imports.append(match.group(1))
            elif match := re.match(r"require\(['\"]([^'\"]+)['\"]\)", line):
                imports.append(match.group(1))
        
        return imports
    
    async def get_importers(self, workspace: 'Workspace', module_name: str) -> list[str]:
        """Find what files import a given module"""
        searcher = CodeSearchAgent()
        
        # Search for import statements
        patterns = [
            f"from {module_name}",
            f"import {module_name}",
            f"from '{module_name}'",
            f'from "{module_name}"',
            f"require('{module_name}')",
            f'require("{module_name}")'
        ]
        
        importers = set()
        for pattern in patterns:
            result = await searcher.search(workspace, pattern, max_results=10)
            for match in result.matches:
                if isinstance(match, dict) and 'file' in match:
                    importers.add(match['file'])
        
        return list(importers)


class PatternFinder:
    """
    Find how patterns are implemented elsewhere in the codebase.
    Answers "how do we do X elsewhere?" questions.
    """
    
    def __init__(self):
        self.searcher = CodeSearchAgent()
        self.summarizer = ContextSummarizer()
    
    async def find_similar_implementations(
        self, 
        workspace: 'Workspace', 
        pattern_description: str
    ) -> str:
        """
        Find similar implementations to a described pattern.
        E.g., "how do we handle authentication?" or "deduplication pattern"
        """
        # Extract key terms
        terms = self.searcher._extract_search_terms(pattern_description)
        
        results = []
        for term in terms[:3]:
            search_result = await self.searcher.search(workspace, term, max_results=10)
            
            # Group matches by file and get context
            by_file = {}
            for match in search_result.matches:
                if isinstance(match, dict) and 'file' in match:
                    f = match['file']
                    if f not in by_file:
                        by_file[f] = []
                    by_file[f].append(match)
            
            # Summarize most relevant files
            for file_path, matches in list(by_file.items())[:3]:
                file_summary = await self.summarizer.summarize_file(workspace, file_path)
                results.append(f"**{file_path}** ({file_summary.line_count} lines)\n{file_summary.summary}")
        
        if not results:
            return f"No similar implementations found for: {pattern_description}"
        
        return "\n\n---\n\n".join(results)
    
    async def find_error_handling_pattern(self, workspace: 'Workspace') -> str:
        """Find how errors are handled in the codebase"""
        return await self.find_similar_implementations(
            workspace, 
            "try except catch error handling raise exception"
        )
    
    async def find_test_patterns(self, workspace: 'Workspace') -> str:
        """Find testing patterns in the codebase"""
        return await self.find_similar_implementations(
            workspace,
            "test assert pytest unittest mock"
        )


class TestRunner:
    """
    Run tests and summarize results.
    """
    
    def __init__(self):
        self.summarizer = ContextSummarizer()
    
    async def run_and_summarize(self, workspace: 'Workspace', test_filter: Optional[str] = None) -> str:
        """
        Run tests and return a summarized result.
        """
        from .workspace import Workspace
        
        result = workspace.run_tests()
        
        if result.success:
            return f"All tests passed. ({result.output[:200]}...)"
        
        # Summarize failures
        summary = await self.summarizer.summarize(
            result.output,
            max_tokens=500,
            focus="What tests failed and why"
        )
        
        return f"TESTS FAILED:\n{summary}"


# Convenience class that bundles all sub-agents
class SubAgents:
    """Bundle of all sub-agents for easy access"""
    
    def __init__(self):
        self.search = CodeSearchAgent()
        self.summarizer = ContextSummarizer()
        self.deps = DependencyAnalyzer()
        self.patterns = PatternFinder()
        self.tests = TestRunner()
    
    async def answer_question(self, workspace: 'Workspace', question: str) -> str:
        """
        Route a question to the appropriate sub-agent.
        """
        q_lower = question.lower()
        
        if 'import' in q_lower or 'depend' in q_lower:
            # Dependency question
            if 'what imports' in q_lower:
                # Extract module name
                match = re.search(r'what imports (\w+)', q_lower)
                if match:
                    return str(await self.deps.get_importers(workspace, match.group(1)))
            return "Please specify a module name."
        
        elif 'test' in q_lower:
            if 'run' in q_lower:
                return await self.tests.run_and_summarize(workspace)
            else:
                return await self.patterns.find_test_patterns(workspace)
        
        elif 'error' in q_lower or 'exception' in q_lower:
            return await self.patterns.find_error_handling_pattern(workspace)
        
        elif 'how do we' in q_lower or 'pattern' in q_lower or 'similar' in q_lower:
            return await self.patterns.find_similar_implementations(workspace, question)
        
        elif 'find' in q_lower or 'search' in q_lower or 'where' in q_lower:
            # Extract search term
            terms = self.search._extract_search_terms(question)
            if terms:
                result = await self.search.search(workspace, terms[0])
                return f"Search results for '{terms[0]}':\n" + "\n".join([
                    f"{m.get('file', '?')}:{m.get('line', '?')}: {m.get('content', '')[:60]}"
                    for m in result.matches[:10]
                ])
        
        elif 'summarize' in q_lower or 'summary' in q_lower:
            # Try to find a file reference
            terms = self.search._extract_search_terms(question)
            files = await self.search.find_file(workspace, terms[0] if terms else '')
            if files:
                summary = await self.summarizer.summarize_file(workspace, files[0])
                return f"**{summary.path}**\n{summary.summary}\n\nFunctions: {', '.join(summary.key_functions[:10])}"
        
        # Default: search for relevant content
        return await self.search.search_relevant(workspace, question)
