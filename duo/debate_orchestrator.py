"""
Duo v2 - Debate-Driven Multi-Agent Orchestrator

Workflow:
- Claude (Planner/Implementer): Deep codebase knowledge, writes plans, implements
- GPT-5.2 Pro (Critic/Reviewer): Challenges plans, finds holes, reviews code
- Sub-agents: Search codebase, summarize context, answer specific questions

The agents debate and challenge each other until they reach agreement.

Updated with:
- Progressive context (CONTEXT_EXPANSION phase)
- Provider + model routing (Claude authors, Codex audits)
- First-class diff review via diff_tools
- Timeout handling and graceful fallback
"""
import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional, Dict, List, Any
import uuid

from .agents import ClaudeAgent, CodexAgent, AgentResponse
from .sub_agents import SubAgents, CodeSearchAgent, ContextSummarizer
from .task_queue import TaskQueue, Task, TaskStatus
from .human_input import HumanInputHandler, EscalationType
from .workspace import Workspace
from .logger import DuoLogger
from .process import TimeoutConfig, reduce_context
from .context import (
    ContextCache, ContextAssembler, ContextSection, ContextPriority,
    ContextBudget, ContextBreakdown, RepoIndex, build_minimal_context,
)
from .diff_tools import (
    get_diff, get_file_diffs, codex_review_diff, save_review_artifact,
    DiffResult, ReviewResult, FollowupInfo, RejectedFile
)


class Phase(Enum):
    CONTEXT_EXPANSION = "context_expansion"  # NEW: Progressive context gathering
    PLANNING = "planning"
    DEBATE = "debate"
    CONSENSUS = "consensus"
    IMPLEMENTING = "implementing"
    CODE_REVIEW = "code_review"
    REVISION = "revision"
    TESTING = "testing"
    COMPLETE = "complete"
    AWAITING_HUMAN = "awaiting_human"
    FAILED = "failed"


@dataclass
class DebateTurn:
    speaker: str  # "claude", "gpt", "search", "human"
    role: str     # "planner", "critic", "sub_agent"
    message: str
    phase: Phase
    timestamp: datetime = field(default_factory=datetime.now)
    context_used: list[str] = field(default_factory=list)  # Files/searches referenced


@dataclass
class TaskSession:
    task: Task
    workspace: Workspace
    debate_log: list[DebateTurn] = field(default_factory=list)
    phase: Phase = Phase.CONTEXT_EXPANSION  # Start with context expansion
    debate_rounds: int = 0
    max_debate_rounds: int = 5
    implementation_iterations: int = 0
    max_impl_iterations: int = 5
    current_plan: Optional[str] = None
    agreed_plan: Optional[str] = None
    started_at: datetime = field(default_factory=datetime.now)
    completed_at: Optional[datetime] = None
    # Progressive context
    expanded_context: Optional[str] = None
    context_breakdown: Optional[ContextBreakdown] = None
    requested_files: List[str] = field(default_factory=list)
    requested_searches: List[str] = field(default_factory=list)
    # Run artifacts directory
    run_dir: Optional[Path] = None
    # Last code review result (for revision phase)
    last_review: Optional['ReviewResult'] = None

    def duration_minutes(self) -> float:
        end = self.completed_at or datetime.now()
        return (end - self.started_at).total_seconds() / 60


class DebateOrchestrator:
    """
    Orchestrates debate between Claude (planner) and GPT (critic).

    Claude has deep codebase knowledge and proposes plans.
    GPT challenges, finds holes, and pushes back.
    They debate until reaching consensus, then Claude implements.

    Features:
    - Progressive context (minimal pack → model requests → expand)
    - Provider + model routing (Claude authors, Codex audits)
    - Timeout handling with graceful fallback
    - First-class diff review via diff_tools
    """

    def __init__(
        self,
        config_path: Optional[Path] = None,
        max_concurrent: int = 1,
        verbose: bool = False,
        dry_run: bool = False,
        codex_model: str = "gpt-5.2-codex",
        base_branch: str = "origin/main",  # For merge-base diff calculation
    ):
        self.config = self._load_config(config_path)
        self.max_concurrent = max_concurrent
        self.verbose = verbose
        self.dry_run = dry_run
        self.base_branch = base_branch

        # Timeout configuration
        self.timeout_config = TimeoutConfig()

        # Context infrastructure
        self.context_cache = ContextCache()
        self.context_assembler = ContextAssembler()

        # PROVIDER routing (which agent handles each phase)
        self.phase_provider: Dict[Phase, str] = {
            Phase.CONTEXT_EXPANSION: "claude",  # Claude requests files
            Phase.PLANNING: "claude",           # Claude creates plan
            Phase.DEBATE: "both",               # Claude defends, Codex critiques
            Phase.CONSENSUS: "claude",          # Claude finalizes
            Phase.IMPLEMENTING: "claude",       # Claude writes code
            Phase.CODE_REVIEW: "codex",         # Codex reviews diff
            Phase.REVISION: "claude",           # Claude fixes
            Phase.TESTING: "claude",            # Claude fixes tests
        }

        # MODEL routing (within Claude - sonnet for speed, opus for complex reasoning)
        self.claude_model_routing: Dict[Phase, str] = {
            Phase.CONTEXT_EXPANSION: "sonnet",  # Fast file requests
            Phase.PLANNING: "sonnet",           # Fast planning
            Phase.DEBATE: "sonnet",             # Fast defense
            Phase.CONSENSUS: "sonnet",          # Usually simple
            Phase.IMPLEMENTING: "sonnet",       # Sonnet default
            Phase.REVISION: "sonnet",
            Phase.TESTING: "sonnet",
        }

        # CODEX reasoning effort routing
        self.codex_effort_routing: Dict[Phase, str] = {
            Phase.DEBATE: "medium",             # Critique
            Phase.CODE_REVIEW: "high",          # Thorough review
        }

        # Create agents for each model tier
        self._claude_agents: Dict[str, ClaudeAgent] = {
            "sonnet": ClaudeAgent(
                model="sonnet",
                timeout_config=self.timeout_config,
            ),
            "opus": ClaudeAgent(
                model="opus",
                timeout_config=self.timeout_config,
            ),
        }

        self._codex_agents: Dict[str, CodexAgent] = {
            "medium": CodexAgent(
                model=codex_model,
                reasoning_effort="medium",
                timeout_config=self.timeout_config,
            ),
            "high": CodexAgent(
                model=codex_model,
                reasoning_effort="high",
                timeout_config=self.timeout_config,
            ),
        }

        # Default agents for backward compatibility
        self.claude = self._claude_agents["sonnet"]
        self.gpt = self._codex_agents["medium"]

        # Sub-agents for context gathering (bundled)
        self.sub_agents = SubAgents()

        # Infrastructure
        self.task_queue = TaskQueue()
        self.human_input = HumanInputHandler()
        self.logger = DuoLogger(verbose=verbose)

        self.active_sessions: dict[str, TaskSession] = {}
        self.running = False
    
    def _load_config(self, path: Optional[Path]) -> dict:
        default = {
            "max_debate_rounds": 5,
            "max_impl_iterations": 5,
            "debate_style": "adversarial",  # or "collaborative"
            "require_tests": True,
            "auto_commit": True
        }
        if path and path.exists():
            with open(path) as f:
                default.update(json.load(f))
        return default
    
    async def start(self):
        """Main orchestration loop"""
        self.running = True
        self.logger.info("Duo v2 starting - Debate-driven workflow")

        while self.running:
            await self._check_human_responses()

            for session in list(self.active_sessions.values()):
                if session.phase != Phase.AWAITING_HUMAN:
                    await self._process_session(session)

            # In dry_run mode, exit after processing one task
            if self.dry_run:
                completed = [s for s in self.active_sessions.values()
                            if s.phase == Phase.COMPLETE]
                if completed:
                    self.logger.info("Dry run complete")
                    self.running = False
                    break

            # Pick up new tasks
            active = len([s for s in self.active_sessions.values()
                         if s.phase not in (Phase.COMPLETE, Phase.FAILED)])

            if active < self.max_concurrent:
                task = self.task_queue.get_next()
                if task:
                    await self._start_task(task)

            await asyncio.sleep(1)
    
    def stop(self):
        self.running = False
    
    async def _start_task(self, task: Task):
        """Initialize a new task session"""
        self.logger.task_start(task.id, task.title)

        workspace = Workspace(task.project_path)
        workspace.setup()

        # Create run directory for artifacts
        run_dir = Path.home() / ".duo" / "runs" / datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir.mkdir(parents=True, exist_ok=True)

        session = TaskSession(
            task=task,
            workspace=workspace,
            max_debate_rounds=self.config.get("max_debate_rounds", 5),
            max_impl_iterations=self.config.get("max_impl_iterations", 5),
            run_dir=run_dir,
        )

        self.active_sessions[task.id] = session
        task.status = TaskStatus.IN_PROGRESS

        # Start with context expansion (progressive context)
        await self._context_expansion_phase(session)
    
    async def _process_session(self, session: TaskSession):
        """Route to appropriate phase handler"""
        handlers = {
            Phase.CONTEXT_EXPANSION: self._context_expansion_phase,
            Phase.PLANNING: self._planning_phase,
            Phase.DEBATE: self._debate_phase,
            Phase.CONSENSUS: self._consensus_phase,
            Phase.IMPLEMENTING: self._implementation_phase,
            Phase.CODE_REVIEW: self._code_review_phase,
            Phase.REVISION: self._revision_phase,
            Phase.TESTING: self._testing_phase,
        }

        handler = handlers.get(session.phase)
        if handler:
            await handler(session)

    def _get_claude_for_phase(self, phase: Phase) -> ClaudeAgent:
        """Get the appropriate Claude agent for a phase."""
        model = self.claude_model_routing.get(phase, "sonnet")
        return self._claude_agents.get(model, self._claude_agents["sonnet"])

    def _get_codex_for_phase(self, phase: Phase) -> CodexAgent:
        """Get the appropriate Codex agent for a phase."""
        effort = self.codex_effort_routing.get(phase, "medium")
        return self._codex_agents.get(effort, self._codex_agents["medium"])

    async def _context_expansion_phase(self, session: TaskSession):
        """
        Progressive context gathering: minimal pack → Claude requests files → expand.

        This is THE latency killer - instead of dumping everything upfront,
        we give Claude a minimal overview and let it request exactly what it needs.
        """
        self.logger.info(f"[{session.task.id}] Context expansion (progressive)...")

        # DRY RUN: Just show what would be included
        if self.dry_run:
            minimal_ctx, breakdown = build_minimal_context(
                session.workspace.path,
                session.task.title,
                session.task.description or "",
                self.context_cache,
            )
            # Save context breakdown artifact even in dry_run
            if session.run_dir:
                with open(session.run_dir / "context_breakdown.json", "w") as f:
                    json.dump(breakdown.to_dict(), f, indent=2)
            self._display_dry_run(session, "CONTEXT_EXPANSION", minimal_ctx, breakdown)
            session.phase = Phase.COMPLETE
            return

        # Step 1: Build minimal context (~2-4k chars)
        minimal_ctx, breakdown = build_minimal_context(
            session.workspace.path,
            session.task.title,
            session.task.description or "",
            self.context_cache,
        )
        session.context_breakdown = breakdown

        # Save context breakdown artifact (always, not just verbose)
        if session.run_dir:
            with open(session.run_dir / "context_breakdown.json", "w") as f:
                json.dump(breakdown.to_dict(), f, indent=2)

        # Step 2: Claude requests files/searches (JSON output required)
        prompt = f"""Review this task and tell me exactly what you need to see.

TASK: {session.task.title}

DESCRIPTION:
{session.task.description or "No description provided."}

REPO OVERVIEW:
{minimal_ctx}

---

Respond with a JSON object (and ONLY the JSON, no other text):

```json
{{
  "files": ["path/to/file1.py", "path/to/file2.ts"],
  "searches": ["pattern to grep for", "another pattern"],
  "questions": ["any clarifying questions about the task"]
}}
```

Guidelines:
- Request only files that are directly relevant to the task
- Keep file list to 5-10 files max
- Search patterns should be specific (function names, class names, etc.)
- If the task is clear, leave questions empty
"""

        claude = self._get_claude_for_phase(Phase.CONTEXT_EXPANSION)
        response = await claude.send(
            prompt,
            workspace=session.workspace,
            phase="context_expansion",
        )

        # Handle timeout/error
        if response.timed_out or response.failed:
            self.logger.warning(f"[{session.task.id}] Context expansion failed, using minimal context")
            session.expanded_context = minimal_ctx
            session.phase = Phase.PLANNING
            return

        # Step 3: Parse and validate JSON response
        requested, parse_error = self._parse_context_requests(response.content, session.run_dir)

        # If parsing failed, save raw response and try once more with strict prompt
        if parse_error:
            self.logger.warning(f"[{session.task.id}] Context request parse error: {parse_error}")

            # Save raw response for debugging
            if session.run_dir:
                with open(session.run_dir / "context_expansion_raw.txt", "w") as f:
                    f.write(f"# Parse Error: {parse_error}\n\n")
                    f.write(f"# Raw Response:\n{response.content}")

            # Re-prompt once with stricter instructions
            retry_prompt = """Your previous response could not be parsed. Respond with ONLY a JSON object, no other text.

Example of valid response:
```json
{
  "files": [],
  "searches": [],
  "questions": []
}
```

Do not include any explanation, markdown, or prose. Just the JSON object inside a ```json code fence.
"""
            retry_response = await claude.send(
                retry_prompt,
                workspace=session.workspace,
                phase="context_expansion",
            )

            if not retry_response.timed_out and not retry_response.failed:
                requested, retry_error = self._parse_context_requests(retry_response.content, session.run_dir)
                if retry_error:
                    self.logger.warning(f"[{session.task.id}] Retry also failed: {retry_error}, proceeding with empty requests")
                    # Append retry to raw artifact
                    if session.run_dir:
                        with open(session.run_dir / "context_expansion_raw.txt", "a") as f:
                            f.write(f"\n\n# Retry Parse Error: {retry_error}\n\n")
                            f.write(f"# Retry Response:\n{retry_response.content}")

        session.requested_files = requested.get("files", [])
        session.requested_searches = requested.get("searches", [])

        # Log what was requested
        self.logger.info(
            f"[{session.task.id}] Requested: {len(session.requested_files)} files, "
            f"{len(session.requested_searches)} searches"
        )

        # Step 4: Fetch requested context
        expanded_sections = [
            ContextSection(
                name="task",
                content=f"Title: {session.task.title}\n\n{session.task.description or ''}",
                priority=ContextPriority.CRITICAL,
            )
        ]

        # Add minimal context sections
        expanded_sections.append(ContextSection(
            name="repo_index",
            content=minimal_ctx,
            priority=ContextPriority.LOW,
            cached=True,
        ))

        # Fetch requested files
        for file_path in session.requested_files[:10]:  # Limit to 10
            full_path = session.workspace.path / file_path
            if full_path.exists() and full_path.is_file():
                try:
                    content = full_path.read_text()
                    expanded_sections.append(ContextSection(
                        name=f"file:{file_path}",
                        content=content,
                        priority=ContextPriority.HIGH,
                    ))
                except Exception as e:
                    self.logger.warning(f"Could not read {file_path}: {e}")

        # Run requested searches
        for pattern in session.requested_searches[:5]:  # Limit to 5
            try:
                result = await self.sub_agents.search.search(session.workspace, pattern)
                if result.matches:
                    search_content = "\n".join([
                        f"{m.get('file', '?')}:{m.get('line', '?')}: {m.get('content', '')}"
                        for m in result.matches[:20]  # Limit matches
                    ])
                    expanded_sections.append(ContextSection(
                        name=f"search:{pattern[:30]}",
                        content=search_content,
                        priority=ContextPriority.MEDIUM,
                    ))
            except Exception as e:
                self.logger.warning(f"Search failed for '{pattern}': {e}")

        # Assemble expanded context
        session.expanded_context, _ = self.context_assembler.assemble(
            expanded_sections,
            session.workspace.path,
        )

        # Save expanded context if verbose
        if self.verbose and session.run_dir:
            with open(session.run_dir / "expanded_context.txt", "w") as f:
                f.write(session.expanded_context)

        self._log_turn(session, "claude", "context_gatherer", response.content, Phase.CONTEXT_EXPANSION)
        session.phase = Phase.PLANNING

    def _parse_context_requests(
        self,
        response: str,
        run_dir: Optional[Path] = None,
    ) -> tuple[Dict[str, List[str]], Optional[str]]:
        """
        Parse and validate JSON context requests from Claude's response.

        Returns:
            Tuple of (parsed_result, error_message or None)
            - parsed_result always has "files", "searches", "questions" keys
            - error_message is set if parsing/validation failed
        """
        result = {"files": [], "searches": [], "questions": []}

        # Limits
        MAX_FILES = 10
        MAX_SEARCHES = 10
        MAX_QUESTIONS = 5
        MAX_STRING_LEN = 300

        # Try to extract JSON
        json_match = re.search(r'```json\s*(\{[\s\S]*?\})\s*```', response)
        if not json_match:
            # Try raw JSON (without fences)
            json_match = re.search(r'\{\s*"(?:files|searches|questions)"[\s\S]*?\}', response)

        if not json_match:
            return result, "No JSON object found in response"

        try:
            json_str = json_match.group(1) if '```json' in response else json_match.group(0)
            data = json.loads(json_str)
        except json.JSONDecodeError as e:
            return result, f"JSON parse error: {e}"

        # Validate and sanitize each field
        validation_errors = []

        for key, max_items in [("files", MAX_FILES), ("searches", MAX_SEARCHES), ("questions", MAX_QUESTIONS)]:
            raw_value = data.get(key, [])

            # Must be a list
            if not isinstance(raw_value, list):
                validation_errors.append(f"{key} must be a list, got {type(raw_value).__name__}")
                continue

            # Filter and validate items
            valid_items = []
            for i, item in enumerate(raw_value[:max_items]):
                # Must be string
                if not isinstance(item, str):
                    continue

                # Enforce max length
                if len(item) > MAX_STRING_LEN:
                    item = item[:MAX_STRING_LEN]

                # Path safety for files
                if key == "files":
                    # Must be relative (no leading /)
                    if item.startswith("/"):
                        continue
                    # Must not contain ..
                    if ".." in item:
                        continue
                    # Must not contain newlines
                    if "\n" in item:
                        continue

                valid_items.append(item.strip())

            result[key] = valid_items

        if validation_errors:
            return result, "; ".join(validation_errors)

        return result, None

    def _display_dry_run(
        self,
        session: TaskSession,
        phase: str,
        context: str,
        breakdown: Optional[ContextBreakdown] = None,
    ):
        """Display context in dry run mode."""
        from .logger import Colors

        border = "=" * 70
        print(f"\n{Colors.CYAN}{border}{Colors.RESET}")
        print(f"{Colors.BOLD}DRY RUN - {phase} PHASE{Colors.RESET}")
        print(f"{Colors.CYAN}{border}{Colors.RESET}")
        print(f"\nTask: {session.task.title}")
        print(f"Project: {session.workspace.path}")

        model = self.claude_model_routing.get(session.phase, "sonnet")
        print(f"\n{Colors.YELLOW}Would call: Claude {model}{Colors.RESET}")

        if breakdown:
            print(f"\n{Colors.GREEN}{breakdown.to_display()}{Colors.RESET}")

        if self.verbose:
            print(f"\n{Colors.CYAN}--- CONTEXT ({len(context)} chars) ---{Colors.RESET}")
            print(context[:2000])
            if len(context) > 2000:
                print(f"\n... [{len(context) - 2000} chars truncated]")
            print(f"\n{Colors.CYAN}--- END CONTEXT ---{Colors.RESET}")

        if session.run_dir:
            print(f"\nArtifacts: {session.run_dir}")

        print(f"\n{Colors.CYAN}{border}{Colors.RESET}\n")

    async def _planning_phase(self, session: TaskSession):
        """Claude creates the initial plan with expanded context from previous phase."""
        self.logger.info(f"[{session.task.id}] Claude creating plan...")

        # Use expanded context from CONTEXT_EXPANSION phase, or gather fresh if not available
        context = session.expanded_context or await self._gather_context(session)

        claude = self._get_claude_for_phase(Phase.PLANNING)

        prompt = f"""You are the lead developer on this project. You know this codebase intimately.

TASK: {session.task.title}

DESCRIPTION:
{session.task.description}

PROJECT CONTEXT:
{context}

Create a detailed implementation plan. Be specific about:
1. Exactly which files to create/modify (with paths)
2. The approach and why it fits this codebase's patterns
3. Edge cases and error handling
4. How to test it
5. Any concerns or risks

Be opinionated. Defend your choices. You know this code better than anyone.
"""

        response = await claude.send(
            prompt,
            workspace=session.workspace,
            phase="planning",
        )

        # Save prompt artifact if verbose
        if self.verbose and session.run_dir:
            with open(session.run_dir / "claude_planning_prompt.txt", "w") as f:
                f.write(prompt)

        self._log_turn(session, "claude", "planner", response.content, Phase.PLANNING)

        session.current_plan = response.content
        session.phase = Phase.DEBATE
        session.debate_rounds = 0
    
    async def _debate_phase(self, session: TaskSession):
        """GPT challenges Claude's plan, Claude defends or revises"""

        if session.debate_rounds >= session.max_debate_rounds:
            self.logger.warning(f"[{session.task.id}] Max debate rounds reached, forcing consensus")
            session.phase = Phase.CONSENSUS
            return

        session.debate_rounds += 1
        self.logger.info(f"[{session.task.id}] Debate round {session.debate_rounds}")

        # GPT critiques the plan
        critique_response = await self._gpt_critique(session)

        # Handle critique timeout - non-fatal, proceed to consensus
        if critique_response.timed_out or critique_response.failed:
            self.logger.warning(
                f"[{session.task.id}] Debate critique failed/timed out in round {session.debate_rounds}, "
                f"proceeding to consensus with current plan"
            )
            # Save timeout artifact
            if session.run_dir:
                import json
                timeout_info = {
                    "round": session.debate_rounds,
                    "error_type": critique_response.raw_response.get("error_type") if critique_response.raw_response else "unknown",
                    "elapsed_s": critique_response.raw_response.get("elapsed_s") if critique_response.raw_response else 0,
                    "phase": "debate",
                }
                with open(session.run_dir / "debate_timeout.json", "w") as f:
                    json.dump(timeout_info, f, indent=2)

            session.agreed_plan = session.current_plan
            session.phase = Phase.CONSENSUS
            return

        critique = critique_response.content
        self._log_turn(session, "gpt", "critic", critique, Phase.DEBATE)

        # Check if GPT is satisfied
        if self._is_approved(critique):
            self.logger.info(f"[{session.task.id}] GPT approved the plan")
            session.agreed_plan = session.current_plan
            session.phase = Phase.CONSENSUS
            return

        # Claude responds to critique
        defense = await self._claude_defend(session, critique)
        self._log_turn(session, "claude", "planner", defense, Phase.DEBATE)

        # Update the plan if Claude revised it
        if "REVISED PLAN:" in defense:
            session.current_plan = defense.split("REVISED PLAN:")[1].strip()
    
    async def _gpt_critique(self, session: TaskSession) -> 'AgentResponse':
        """GPT-5.2 Pro challenges the plan. Returns full response for timeout handling."""
        from .agents import AgentResponse

        # Let GPT search the codebase for context
        search_context = await self._gpt_search_context(session)

        # Keep prompt lean - only plan, search context, and recent debate
        # (NOT the full expanded_context from context expansion)
        prompt = f"""You are a senior engineer reviewing a proposed implementation plan.
Your job is to find problems, challenge assumptions, and make this plan better.

TASK: {session.task.title}

PROPOSED PLAN:
{session.current_plan}

CODEBASE CONTEXT YOU RESEARCHED:
{search_context}

PREVIOUS DEBATE:
{self._get_recent_debate(session, last_n=4)}

Challenge this plan:
1. What could go wrong? What edge cases are missed?
2. Does this fit the existing patterns in this codebase?
3. Are there simpler approaches?
4. What questions do you have about the implementation?
5. Any security, performance, or maintainability concerns?

Be tough but constructive. Push back on weak reasoning.

If the plan is solid and addresses your concerns, say "APPROVED" and explain why.
Otherwise, list your specific objections and questions.
"""

        return await self.gpt.send(prompt, workspace=session.workspace, phase="debate")
    
    async def _gpt_search_context(self, session: TaskSession) -> str:
        """GPT requests specific codebase searches to inform its critique"""
        
        # First, ask GPT what it wants to know
        prompt = f"""You're about to review this implementation plan:

TASK: {session.task.title}
PLAN SUMMARY: {session.current_plan[:500]}...

What specific things do you need to see in the codebase to evaluate this plan?
List 3-5 specific searches (file patterns, function names, patterns to grep for).

Format:
SEARCH: <what to search for>
REASON: <why you need this>
"""
        
        response = await self.gpt.send(prompt, phase="debate")

        # Parse searches and execute them
        searches = self._parse_searches(response.content)
        results = []
        
        for search_query, reason in searches[:5]:  # Limit to 5 searches
            result = await self.sub_agents.search.search(session.workspace, search_query)
            # Convert SearchResult matches to string for summarizer
            result_text = "\n".join([
                f"{m.get('file', '?')}:{m.get('line', '?')}: {m.get('content', '')}"
                for m in result.matches
            ]) if result.matches else "No matches found"
            summary = await self.sub_agents.summarizer.summarize(result_text, max_tokens=500)
            results.append(f"SEARCHED: {search_query}\nREASON: {reason}\nFOUND:\n{summary}\n")
        
        return "\n---\n".join(results) if results else "No additional context gathered."
    
    async def _claude_defend(self, session: TaskSession, critique: str) -> str:
        """Claude defends or revises plan based on GPT's critique"""
        
        prompt = f"""The senior engineer has challenged your plan.

YOUR PLAN:
{session.current_plan}

THEIR CRITIQUE:
{critique}

Respond to each point:
- If they're right, acknowledge it and revise your plan
- If you disagree, explain why with specific evidence from the codebase
- If you need more information, say what you need

Be willing to change, but also defend good decisions.

If you're revising the plan, end with:
REVISED PLAN:
<your updated plan>
"""

        response = await self.claude.send(prompt, workspace=session.workspace, phase="debate")
        return response.content
    
    async def _consensus_phase(self, session: TaskSession):
        """Finalize the agreed plan before implementation"""
        self.logger.info(f"[{session.task.id}] Reached consensus, finalizing plan")
        
        # Create a final, clean version of the plan
        prompt = f"""We've agreed on an implementation approach through debate.

FINAL AGREED PLAN:
{session.agreed_plan or session.current_plan}

KEY POINTS FROM DEBATE:
{self._get_debate_summary(session)}

Create a clean, actionable implementation checklist.
Number each step. Be specific about file paths and changes.
"""

        response = await self.claude.send(prompt, workspace=session.workspace, phase="consensus")

        session.agreed_plan = response.content
        self._log_turn(session, "claude", "planner", response.content, Phase.CONSENSUS)
        
        session.phase = Phase.IMPLEMENTING
    
    async def _implementation_phase(self, session: TaskSession):
        """Claude implements the agreed plan"""
        self.logger.info(f"[{session.task.id}] Claude implementing...")
        
        prompt = f"""Implement this plan. You have full access to modify the codebase.

AGREED PLAN:
{session.agreed_plan}

Work through each step. Create/modify files as needed.
Follow existing patterns in this codebase.
Add appropriate error handling and comments.

When done, summarize what you implemented.
End with: IMPLEMENTATION_COMPLETE
"""
        
        response = await self.claude.send(
            prompt,
            workspace=session.workspace,
            allow_edits=True,
            phase="implementation",
        )

        self._log_turn(session, "claude", "implementer", response.content, Phase.IMPLEMENTING)
        
        if "IMPLEMENTATION_COMPLETE" in response.content:
            session.phase = Phase.CODE_REVIEW
    
    async def _code_review_phase(self, session: TaskSession):
        """Codex reviews the actual code changes using first-class diff tools."""
        self.logger.info(f"[{session.task.id}] Codex reviewing code...")

        session.implementation_iterations += 1

        if session.implementation_iterations > session.max_impl_iterations:
            await self._escalate(session, "Max implementation iterations reached")
            return

        # Get diff with merge-base for accurate feature branch comparison
        diff = get_diff(
            session.workspace,
            base="auto",  # Uses merge-base with base_branch
            max_chars=16000,
            base_branch=self.base_branch,
        )

        if diff.error:
            self.logger.error(f"[{session.task.id}] Could not get diff: {diff.error}")
            # Fallback to workspace.get_diff() if our method fails
            old_diff = session.workspace.get_diff()
            diff = DiffResult(
                diff_text=old_diff,
                files_changed=[],
                insertions=0,
                deletions=0,
            )

        if diff.is_empty:
            self.logger.warning(f"[{session.task.id}] No changes to review")
            session.phase = Phase.TESTING
            return

        if diff.truncated:
            self.logger.warning(f"[{session.task.id}] Diff truncated to {len(diff.diff_text)} chars")

        # Use structured Codex review
        codex = self._get_codex_for_phase(Phase.CODE_REVIEW)

        review = await codex_review_diff(
            codex,
            diff,
            task_summary=session.task.title,
            agreed_plan=session.agreed_plan or "",
            rubric="bugs, security, patterns, tests, plan-match",
            workspace=session.workspace,
        )

        self._log_turn(session, "gpt", "reviewer", review.raw_response or review.summary, Phase.CODE_REVIEW)

        # Follow-up review pass if Codex requested omitted files (v1.0.1)
        if review.requested_files and not review.error:
            self.logger.info(
                f"[{session.task.id}] Codex requested {len(review.requested_files)} additional files: "
                f"{', '.join(review.requested_files)}"
            )

            # Fetch the requested files
            followup_diff = get_file_diffs(
                session.workspace,
                base=diff.base_ref,
                files=review.requested_files,
                max_chars_total=8000,
                max_file_chars=4000,
            )

            followup_info = FollowupInfo(
                attempted=True,
                provided_files=followup_diff.included_files,
                missing_files=followup_diff.omitted_files + followup_diff.oversize_files,
                rejected_files=review._rejected_requests,  # Files rejected during parsing
                reason="codex_request",
            )

            if followup_diff.diff_text.strip():
                self.logger.info(
                    f"[{session.task.id}] Running follow-up review with "
                    f"{len(followup_diff.included_files)} additional files"
                )

                # Run follow-up review with just the additional files
                followup_review = await codex_review_diff(
                    codex,
                    followup_diff,
                    task_summary=f"{session.task.title} (follow-up review of additional files)",
                    agreed_plan=session.agreed_plan or "",
                    rubric="bugs, security, patterns, tests, plan-match",
                    workspace=session.workspace,
                )

                self._log_turn(
                    session, "gpt", "reviewer",
                    followup_review.raw_response or followup_review.summary,
                    Phase.CODE_REVIEW
                )

                # Merge findings from both reviews
                review = self._merge_reviews(review, followup_review, followup_info)
            else:
                self.logger.warning(
                    f"[{session.task.id}] No diff content for requested files"
                )
                followup_info.reason = "no_diff_content"
                review.followup = followup_info

        # Save review artifact
        if session.run_dir:
            save_review_artifact(review, session.run_dir, diff)
            # Also save Codex prompt if verbose
            if self.verbose:
                with open(session.run_dir / "codex_review_prompt.txt", "w") as f:
                    f.write(f"Task: {session.task.title}\n\nDiff:\n{diff.diff_text[:5000]}")

        # Store review for revision phase
        session.last_review = review

        # Log findings summary
        if review.findings:
            self.logger.info(
                f"[{session.task.id}] Review findings: "
                f"{review.critical_count} critical, {review.warning_count} warnings"
            )

        # Gating: approved=false OR plan_match=false → REVISION
        # This ensures "warning-only but failed objective" doesn't get silently ignored
        needs_revision = not review.approved or not review.plan_match

        if needs_revision:
            self.logger.info(
                f"[{session.task.id}] Review result: approved={review.approved}, "
                f"plan_match={review.plan_match} → entering revision"
            )
            session.phase = Phase.REVISION
        else:
            session.phase = Phase.TESTING

    def _merge_reviews(
        self,
        initial: ReviewResult,
        followup: ReviewResult,
        followup_info: FollowupInfo,
    ) -> ReviewResult:
        """
        Merge findings from initial and follow-up reviews.

        Deduplication key: (severity, category, file, line, message)
        Approval: conservative (both must approve)
        Plan match: conservative (both must match)
        """
        # Deduplicate findings by (severity, category, file, line, message)
        # Including severity/category prevents losing signal if follow-up upgrades severity
        seen = set()
        merged_findings = []

        for finding in initial.findings + followup.findings:
            key = (finding.severity, finding.category, finding.file, finding.line, finding.message)
            if key not in seen:
                seen.add(key)
                merged_findings.append(finding)

        # Merge plan deviations
        merged_deviations = list(initial.plan_deviations)
        for dev in followup.plan_deviations:
            if dev not in merged_deviations:
                merged_deviations.append(dev)

        # Conservative approval: both must approve
        merged_approved = initial.approved and followup.approved
        merged_plan_match = initial.plan_match and followup.plan_match

        # Build summary
        if followup.findings:
            summary = f"{initial.summary} + {len(followup.findings)} findings from follow-up"
        else:
            summary = initial.summary

        return ReviewResult(
            approved=merged_approved,
            summary=summary,
            findings=merged_findings,
            plan_match=merged_plan_match,
            plan_deviations=merged_deviations,
            raw_response=initial.raw_response,  # Keep initial for reference
            reviewed_at=initial.reviewed_at,
            error=initial.error or followup.error,
            requested_files=[],  # Clear since follow-up was done
            followup=followup_info,
        )

    async def _revision_phase(self, session: TaskSession):
        """Claude fixes issues found in code review"""
        self.logger.info(f"[{session.task.id}] Claude revising...")

        review = session.last_review

        # If no review stored or review had an error, skip revision
        if not review or review.error:
            self.logger.warning(
                f"[{session.task.id}] No valid review available, skipping revision"
            )
            session.phase = Phase.TESTING
            return

        # Build revision prompt with structured feedback
        feedback_lines = [f"Summary: {review.summary}"]

        if not review.plan_match:
            feedback_lines.append(f"\nPlan Deviations:")
            for dev in review.plan_deviations:
                feedback_lines.append(f"  - {dev}")

        if review.findings:
            feedback_lines.append(f"\nFindings ({len(review.findings)} issues):")
            for f in review.findings:
                severity = f.severity.upper()
                location = f"{f.file}:{f.line}" if f.file and f.line else (f.file or "general")
                feedback_lines.append(f"  [{severity}] {location}: {f.message}")
                if f.suggestion:
                    feedback_lines.append(f"      Suggestion: {f.suggestion}")

        review_feedback = "\n".join(feedback_lines)

        prompt = f"""The code review found issues. Fix them.

REVIEW FEEDBACK:
{review_feedback}

Address each issue specifically.
When done, say: REVISION_COMPLETE
"""

        claude = self._get_claude_for_phase(Phase.REVISION)
        response = await claude.send(
            prompt,
            workspace=session.workspace,
            allow_edits=True,
            phase="revision",
        )

        self._log_turn(session, "claude", "implementer", response.content, Phase.REVISION)

        if "REVISION_COMPLETE" in response.content:
            session.phase = Phase.CODE_REVIEW
    
    async def _testing_phase(self, session: TaskSession):
        """Run tests and finalize"""
        self.logger.info(f"[{session.task.id}] Running tests...")
        
        if self.config.get("require_tests", True):
            test_result = session.workspace.run_tests()
            
            if not test_result.success:
                prompt = f"""Tests failed:

{test_result.output}

Fix the failing tests. Either fix bugs in implementation or fix incorrect tests.
Say TESTS_FIXED when done.
"""
                response = await self.claude.send(
                    prompt,
                    workspace=session.workspace,
                    allow_edits=True,
                    phase="testing",
                )
                self._log_turn(session, "claude", "implementer", response.content, Phase.TESTING)
                
                if "TESTS_FIXED" in response.content:
                    # Re-run tests
                    test_result = session.workspace.run_tests()
                    if not test_result.success:
                        session.implementation_iterations += 1
                        session.phase = Phase.CODE_REVIEW
                        return
        
        # All good - complete the task
        await self._complete_task(session)
    
    async def _complete_task(self, session: TaskSession):
        """Finalize and commit"""
        self.logger.info(f"[{session.task.id}] Task complete!")
        
        if self.config.get("auto_commit", True):
            session.workspace.commit(f"feat: {session.task.title}")
        
        session.phase = Phase.COMPLETE
        session.completed_at = datetime.now()
        session.task.status = TaskStatus.COMPLETE
        
        self._save_session(session)
        self.logger.task_complete(
            session.task.id,
            session.task.title,
            session.duration_minutes(),
            0.0  # No cost with CLI subscriptions
        )
    
    async def _gather_context(self, session: TaskSession) -> str:
        """Gather rich context for planning"""
        import re
        parts = []

        # FIRST: Check for file paths in task title/description and read them
        task_text = session.task.title + " " + (session.task.description or "")
        file_paths = re.findall(r'(/[\w/.~-]+(?:\.md|\.py|\.txt|\.json|\.yaml|\.yml))', task_text)
        for file_path in file_paths:
            # Expand ~ to home directory
            expanded_path = Path(file_path).expanduser()
            if expanded_path.exists():
                try:
                    content = expanded_path.read_text()
                    parts.append(f"## Referenced File: {file_path}\n\n{content}")
                    self.logger.info(f"Loaded referenced file: {file_path}")
                except Exception as e:
                    parts.append(f"## Referenced File: {file_path}\n\n[Error reading: {e}]")

        # Basic project structure
        parts.append("## Project Structure")
        parts.append(session.workspace._get_tree())
        
        # README and agent context
        readme = session.workspace._find_readme()
        if readme:
            summary = await self.sub_agents.summarizer.summarize(readme, max_tokens=500)
            parts.append(f"\n## README Summary\n{summary}")
        
        agent_ctx = session.workspace._find_agent_context()
        if agent_ctx:
            parts.append(f"\n## Project Guidelines (CLAUDE.md)\n{agent_ctx}")
        
        # Recent changes
        parts.append(f"\n## Recent Commits\n{session.workspace._get_recent_commits(5)}")
        
        # Task-relevant file search
        search_result = await self.sub_agents.search.search_relevant(
            session.workspace,
            session.task.title + " " + session.task.description
        )
        if search_result:
            summary = await self.sub_agents.summarizer.summarize(search_result, max_tokens=1000)
            parts.append(f"\n## Relevant Code\n{summary}")
        
        return "\n".join(parts)
    
    def _parse_searches(self, text: str) -> list[tuple[str, str]]:
        """Parse search requests from GPT"""
        searches = []
        lines = text.split("\n")
        current_search = None
        
        for line in lines:
            if line.startswith("SEARCH:"):
                current_search = line.replace("SEARCH:", "").strip()
            elif line.startswith("REASON:") and current_search:
                reason = line.replace("REASON:", "").strip()
                searches.append((current_search, reason))
                current_search = None
        
        return searches
    
    def _is_approved(self, critique: str) -> bool:
        """Check if GPT approved the plan"""
        return "APPROVED" in critique.upper()
    
    def _get_recent_debate(self, session: TaskSession, last_n: int = 4) -> str:
        """Get recent debate turns for context"""
        recent = session.debate_log[-last_n:]
        return "\n\n".join([
            f"[{t.speaker.upper()}]: {t.message[:500]}..."
            for t in recent
        ])
    
    def _get_debate_summary(self, session: TaskSession) -> str:
        """Summarize key points from debate"""
        debate_turns = [t for t in session.debate_log if t.phase == Phase.DEBATE]
        if not debate_turns:
            return "No debate occurred."
        
        return "\n".join([
            f"- {t.speaker}: {t.message[:200]}..."
            for t in debate_turns[-6:]
        ])
    
    def _get_last_message(self, session: TaskSession, speaker: str, phase: Phase) -> str:
        """Get last message from a speaker in a phase"""
        for turn in reversed(session.debate_log):
            if turn.speaker == speaker and turn.phase == phase:
                return turn.message
        return ""
    
    def _log_turn(self, session: TaskSession, speaker: str, role: str, message: str, phase: Phase):
        """Log a debate turn"""
        turn = DebateTurn(
            speaker=speaker,
            role=role,
            message=message,
            phase=phase
        )
        session.debate_log.append(turn)
        self.logger.conversation(speaker, message[:500])
    
    async def _escalate(self, session: TaskSession, reason: str):
        """Escalate to human"""
        session.phase = Phase.AWAITING_HUMAN
        await self.human_input.request_input(
            session_id=session.task.id,
            escalation_type=EscalationType.MAX_ITERATIONS,
            message=reason,
            context=self._get_recent_debate(session, 6)
        )
    
    async def _check_human_responses(self):
        """Check for human input"""
        responses = await self.human_input.get_responses()
        for resp in responses:
            session = self.active_sessions.get(resp.session_id)
            if session:
                self._log_turn(session, "human", "supervisor", resp.message, Phase.AWAITING_HUMAN)
                if resp.action == "continue":
                    session.phase = Phase.DEBATE
                elif resp.action == "abort":
                    session.phase = Phase.FAILED
    
    def _save_session(self, session: TaskSession):
        """Save session log"""
        log_dir = session.workspace.path / ".duo" / "sessions"
        log_dir.mkdir(parents=True, exist_ok=True)
        
        data = {
            "task": session.task.to_dict(),
            "started_at": session.started_at.isoformat(),
            "completed_at": session.completed_at.isoformat() if session.completed_at else None,
            "debate_rounds": session.debate_rounds,
            "implementation_iterations": session.implementation_iterations,
            "agreed_plan": session.agreed_plan,
            "debate_log": [
                {
                    "speaker": t.speaker,
                    "role": t.role,
                    "message": t.message,
                    "phase": t.phase.value,
                    "timestamp": t.timestamp.isoformat()
                }
                for t in session.debate_log
            ]
        }
        
        with open(log_dir / f"{session.task.id}.json", "w") as f:
            json.dump(data, f, indent=2)
