"""
Duo Orchestrator - Manages Claude (Developer) and GPT-5.2 Pro (Senior Engineer) collaboration

Both agents use CLI tools with subscription-based authentication:
- Claude Code CLI (Claude subscription)  
- Codex CLI (ChatGPT Pro subscription)

NO API COSTS - just fixed monthly subscription fees.
"""
import asyncio
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional, Callable
import uuid

from .agents import ClaudeAgent, CodexAgent, AgentResponse
from .task_queue import TaskQueue, Task, TaskStatus
from .human_input import HumanInputHandler, EscalationType
from .workspace import Workspace
from .logger import DuoLogger


class SessionPhase(Enum):
    PLANNING = "planning"
    IMPLEMENTING = "implementing"
    REVIEWING = "reviewing"
    TESTING = "testing"
    REVISING = "revising"
    AWAITING_HUMAN = "awaiting_human"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass
class ConversationTurn:
    agent: str  # "claude" or "gpt"
    phase: SessionPhase
    message: str
    timestamp: datetime = field(default_factory=datetime.now)
    tokens_used: int = 0
    cost_estimate: float = 0.0  # Always 0 with subscription-based CLIs


@dataclass
class TaskSession:
    task: Task
    workspace: Workspace
    conversation: list[ConversationTurn] = field(default_factory=list)
    phase: SessionPhase = SessionPhase.PLANNING
    iteration: int = 0
    max_iterations: int = 10
    started_at: datetime = field(default_factory=datetime.now)
    completed_at: Optional[datetime] = None
    human_input_pending: Optional[str] = None
    
    def total_cost(self) -> float:
        # Always 0 with subscription-based CLIs
        return 0.0
    
    def duration_minutes(self) -> float:
        end = self.completed_at or datetime.now()
        return (end - self.started_at).total_seconds() / 60


class Orchestrator:
    """
    Orchestrates collaboration between Claude (developer) and GPT-5.2 Pro (senior engineer).
    
    Both use CLI tools with subscriptions - no per-token costs.
    
    Workflow:
    1. Task comes in from queue
    2. GPT-5.2 Pro creates implementation plan (via Codex CLI)
    3. Claude implements the plan (via Claude Code CLI)
    4. GPT-5.2 Pro reviews the implementation
    5. If issues found, Claude revises
    6. Loop until approved or max iterations
    7. Human called in for escalations
    """
    
    def __init__(
        self,
        config_path: Optional[Path] = None,
        max_concurrent_tasks: int = 1,
        max_iterations: int = 10
    ):
        self.config = self._load_config(config_path)
        self.max_concurrent_tasks = max_concurrent_tasks
        self.max_iterations = max_iterations
        
        # Initialize CLI-based agents (subscription, no API costs)
        self.claude = ClaudeAgent()
        self.gpt = CodexAgent()  # GPT-5.2 Pro via Codex CLI
        self.task_queue = TaskQueue()
        self.human_input = HumanInputHandler()
        self.logger = DuoLogger()
        
        # State
        self.active_sessions: dict[str, TaskSession] = {}
        self.running = False
        
    def _load_config(self, path: Optional[Path]) -> dict:
        default_config = {
            "gpt_model": "gpt-5.2-pro",
            "claude_model": "claude-sonnet-4-20250514",
            "max_planning_turns": 4,
            "max_review_iterations": 5,
            "auto_commit": True,
            "require_tests": True,
            "escalation_triggers": [
                "security",
                "breaking_change", 
                "architecture_decision",
                "unclear_requirements"
            ]
        }
        
        if path and path.exists():
            with open(path) as f:
                user_config = json.load(f)
                default_config.update(user_config)
        
        return default_config
    
    async def start(self):
        """Start the orchestrator main loop"""
        self.running = True
        self.logger.info("Duo Orchestrator starting...")
        
        while self.running:
            # Check for pending human input first
            await self._check_human_responses()
            
            # Process active sessions
            for session_id in list(self.active_sessions.keys()):
                session = self.active_sessions[session_id]
                if session.phase != SessionPhase.AWAITING_HUMAN:
                    await self._process_session(session)
            
            # Pick up new tasks if we have capacity
            active_count = len([
                s for s in self.active_sessions.values() 
                if s.phase not in (SessionPhase.COMPLETE, SessionPhase.FAILED, SessionPhase.AWAITING_HUMAN)
            ])
            
            if active_count < self.max_concurrent_tasks:
                next_task = self.task_queue.get_next()
                if next_task:
                    await self._start_task(next_task)
            
            await asyncio.sleep(1)  # Prevent tight loop
    
    def stop(self):
        """Stop the orchestrator gracefully"""
        self.running = False
        self.logger.info("Orchestrator stopping...")
    
    async def _start_task(self, task: Task):
        """Initialize a new task session"""
        self.logger.info(f"Starting task: {task.title}")
        
        workspace = Workspace(task.project_path)
        workspace.setup()
        
        session = TaskSession(
            task=task,
            workspace=workspace,
            max_iterations=self.config.get("max_review_iterations", 5)
        )
        
        self.active_sessions[task.id] = session
        task.status = TaskStatus.IN_PROGRESS
        
        # Begin with planning phase
        await self._planning_phase(session)
    
    async def _process_session(self, session: TaskSession):
        """Process the next step in a session based on current phase"""
        if session.iteration >= session.max_iterations:
            await self._escalate_to_human(
                session,
                EscalationType.MAX_ITERATIONS,
                f"Reached {session.max_iterations} iterations without approval"
            )
            return
        
        phase_handlers = {
            SessionPhase.PLANNING: self._planning_phase,
            SessionPhase.IMPLEMENTING: self._implementation_phase,
            SessionPhase.REVIEWING: self._review_phase,
            SessionPhase.TESTING: self._testing_phase,
            SessionPhase.REVISING: self._revision_phase,
        }
        
        handler = phase_handlers.get(session.phase)
        if handler:
            await handler(session)
    
    async def _planning_phase(self, session: TaskSession):
        """GPT-5.2 Pro creates the implementation plan"""
        self.logger.info(f"[{session.task.id}] Planning phase")
        
        context = session.workspace.get_context()
        
        prompt = f"""You are a senior engineer planning work for a developer.

PROJECT CONTEXT:
{context}

TASK:
{session.task.title}

DESCRIPTION:
{session.task.description}

Create a detailed implementation plan. Include:
1. Files to create/modify
2. Step-by-step implementation approach
3. Edge cases to handle
4. Tests to write
5. Potential risks or concerns

If anything is unclear or this task involves:
- Security-sensitive changes
- Breaking changes to existing APIs
- Major architecture decisions
- Ambiguous requirements

Then say "NEEDS_HUMAN_INPUT:" followed by your specific questions.

Otherwise, end with "PLAN_READY" when the plan is complete.
"""
        
        response = await self.gpt.send(prompt)
        self._log_turn(session, "gpt", SessionPhase.PLANNING, response)
        
        if "NEEDS_HUMAN_INPUT:" in response.content:
            question = response.content.split("NEEDS_HUMAN_INPUT:")[1].strip()
            await self._escalate_to_human(
                session,
                EscalationType.CLARIFICATION_NEEDED,
                question
            )
        elif "PLAN_READY" in response.content:
            session.phase = SessionPhase.IMPLEMENTING
            await self._implementation_phase(session)
        else:
            # Continue planning discussion
            pass
    
    async def _implementation_phase(self, session: TaskSession):
        """Claude implements based on the plan"""
        self.logger.info(f"[{session.task.id}] Implementation phase")
        
        # Get the plan from conversation
        plan = self._extract_plan(session)
        
        prompt = f"""You are implementing a task based on this plan from the senior engineer:

{plan}

PROJECT: {session.workspace.path}

Implement the changes. Work through the plan step by step.
- Create/modify the necessary files
- Write clean, well-documented code
- Include error handling
- Follow existing code patterns in the project

When done, provide a summary of what you implemented and any concerns.
End with "IMPLEMENTATION_COMPLETE" when finished.
"""
        
        response = await self.claude.send(
            prompt, 
            workspace=session.workspace,
            allow_edits=True
        )
        self._log_turn(session, "claude", SessionPhase.IMPLEMENTING, response)
        
        if "IMPLEMENTATION_COMPLETE" in response.content:
            session.phase = SessionPhase.REVIEWING
    
    async def _review_phase(self, session: TaskSession):
        """GPT-5.2 Pro reviews Claude's implementation"""
        self.logger.info(f"[{session.task.id}] Review phase (iteration {session.iteration + 1})")
        
        diff = session.workspace.get_diff()
        implementation_summary = self._get_last_claude_message(session)
        
        prompt = f"""You are reviewing a developer's implementation.

ORIGINAL TASK:
{session.task.description}

DEVELOPER'S SUMMARY:
{implementation_summary}

CODE CHANGES:
```diff
{diff}
```

Review for:
1. Correctness - Does it solve the task?
2. Bugs - Any logic errors or edge cases missed?
3. Security - Any vulnerabilities introduced?
4. Performance - Any obvious inefficiencies?
5. Code quality - Is it maintainable and well-structured?
6. Tests - Are there adequate tests?

Respond with one of:
- "APPROVED" - Code is ready to commit
- "NEEDS_REVISION:" followed by specific issues to fix
- "NEEDS_HUMAN_INPUT:" followed by concerns requiring human decision
"""
        
        response = await self.gpt.send(prompt)
        self._log_turn(session, "gpt", SessionPhase.REVIEWING, response)
        
        session.iteration += 1
        
        if "APPROVED" in response.content:
            if self.config.get("require_tests", True):
                session.phase = SessionPhase.TESTING
            else:
                await self._complete_task(session)
        elif "NEEDS_REVISION:" in response.content:
            session.phase = SessionPhase.REVISING
        elif "NEEDS_HUMAN_INPUT:" in response.content:
            concern = response.content.split("NEEDS_HUMAN_INPUT:")[1].strip()
            await self._escalate_to_human(
                session,
                EscalationType.REVIEW_CONCERN,
                concern
            )
    
    async def _testing_phase(self, session: TaskSession):
        """Run tests and validate the implementation"""
        self.logger.info(f"[{session.task.id}] Testing phase")
        
        test_result = session.workspace.run_tests()
        
        if test_result.success:
            await self._complete_task(session)
        else:
            # Send test failures to Claude for fixing
            prompt = f"""Tests are failing. Here's the output:

{test_result.output}

Fix the failing tests. Either:
1. Fix bugs in the implementation
2. Fix bugs in the tests if they're incorrect

End with "FIXES_COMPLETE" when done.
"""
            response = await self.claude.send(
                prompt,
                workspace=session.workspace,
                allow_edits=True
            )
            self._log_turn(session, "claude", SessionPhase.TESTING, response)
            
            if "FIXES_COMPLETE" in response.content:
                session.phase = SessionPhase.REVIEWING  # Go back to review
    
    async def _revision_phase(self, session: TaskSession):
        """Claude revises based on review feedback"""
        self.logger.info(f"[{session.task.id}] Revision phase")
        
        feedback = self._get_last_gpt_feedback(session)
        
        prompt = f"""The senior engineer reviewed your code and found issues:

{feedback}

Address each issue. Make the necessary changes.
End with "REVISION_COMPLETE" when done.
"""
        
        response = await self.claude.send(
            prompt,
            workspace=session.workspace,
            allow_edits=True
        )
        self._log_turn(session, "claude", SessionPhase.REVISING, response)
        
        if "REVISION_COMPLETE" in response.content:
            session.phase = SessionPhase.REVIEWING
    
    async def _complete_task(self, session: TaskSession):
        """Mark task as complete and commit changes"""
        self.logger.info(f"[{session.task.id}] Task complete!")
        
        if self.config.get("auto_commit", True):
            session.workspace.commit(f"feat: {session.task.title}")
        
        session.phase = SessionPhase.COMPLETE
        session.completed_at = datetime.now()
        session.task.status = TaskStatus.COMPLETE
        
        # Log summary
        summary = self._generate_session_summary(session)
        self.logger.info(summary)
        
        # Save session log
        self._save_session_log(session)
    
    async def _escalate_to_human(
        self,
        session: TaskSession,
        escalation_type: EscalationType,
        message: str
    ):
        """Pause session and request human input"""
        self.logger.warning(f"[{session.task.id}] Escalating to human: {escalation_type.value}")
        
        session.phase = SessionPhase.AWAITING_HUMAN
        session.human_input_pending = message
        
        await self.human_input.request_input(
            session_id=session.task.id,
            escalation_type=escalation_type,
            message=message,
            context=self._get_conversation_summary(session)
        )
    
    async def _check_human_responses(self):
        """Check for and process human responses"""
        responses = await self.human_input.get_responses()
        
        for response in responses:
            session = self.active_sessions.get(response.session_id)
            if session and session.phase == SessionPhase.AWAITING_HUMAN:
                # Add human input to conversation
                self._log_turn(
                    session, 
                    "human", 
                    SessionPhase.AWAITING_HUMAN,
                    AgentResponse(content=response.message, tokens=0, cost=0)
                )
                
                # Resume based on where we were
                session.human_input_pending = None
                
                if response.action == "continue":
                    # Determine which phase to resume
                    if session.iteration == 0:
                        session.phase = SessionPhase.PLANNING
                    else:
                        session.phase = SessionPhase.IMPLEMENTING
                elif response.action == "abort":
                    session.phase = SessionPhase.FAILED
                    session.task.status = TaskStatus.FAILED
    
    def _log_turn(
        self,
        session: TaskSession,
        agent: str,
        phase: SessionPhase,
        response: AgentResponse
    ):
        """Log a conversation turn"""
        turn = ConversationTurn(
            agent=agent,
            phase=phase,
            message=response.content,
            tokens_used=response.tokens,
            cost_estimate=response.cost  # Always 0 with subscription-based CLIs
        )
        session.conversation.append(turn)
        
        # Real-time logging
        self.logger.conversation(agent, response.content[:500])
    
    def _extract_plan(self, session: TaskSession) -> str:
        """Extract the implementation plan from GPT's messages"""
        for turn in reversed(session.conversation):
            if turn.agent == "gpt" and turn.phase == SessionPhase.PLANNING:
                return turn.message
        return ""
    
    def _get_last_claude_message(self, session: TaskSession) -> str:
        for turn in reversed(session.conversation):
            if turn.agent == "claude":
                return turn.message
        return ""
    
    def _get_last_gpt_feedback(self, session: TaskSession) -> str:
        for turn in reversed(session.conversation):
            if turn.agent == "gpt" and "NEEDS_REVISION:" in turn.message:
                return turn.message.split("NEEDS_REVISION:")[1].strip()
        return ""
    
    def _get_conversation_summary(self, session: TaskSession) -> str:
        """Generate a summary of the conversation for human context"""
        lines = [f"Task: {session.task.title}", f"Phase: {session.phase.value}", ""]
        for turn in session.conversation[-10:]:  # Last 10 turns
            lines.append(f"[{turn.agent.upper()}] {turn.message[:200]}...")
        return "\n".join(lines)
    
    def _generate_session_summary(self, session: TaskSession) -> str:
        """Generate final session summary"""
        return f"""
=== SESSION COMPLETE ===
Task: {session.task.title}
Duration: {session.duration_minutes():.1f} minutes
Iterations: {session.iteration}
Total Cost: ${session.total_cost():.2f}
Turns: {len(session.conversation)}
Status: {session.phase.value}
========================
"""
    
    def _save_session_log(self, session: TaskSession):
        """Save session log to file"""
        log_dir = session.workspace.path / ".duo" / "sessions"
        log_dir.mkdir(parents=True, exist_ok=True)
        
        log_path = log_dir / f"{session.task.id}.json"
        
        data = {
            "task": {
                "id": session.task.id,
                "title": session.task.title,
                "description": session.task.description
            },
            "started_at": session.started_at.isoformat(),
            "completed_at": session.completed_at.isoformat() if session.completed_at else None,
            "duration_minutes": session.duration_minutes(),
            "iterations": session.iteration,
            "total_cost": session.total_cost(),
            "status": session.phase.value,
            "conversation": [
                {
                    "agent": t.agent,
                    "phase": t.phase.value,
                    "message": t.message,
                    "timestamp": t.timestamp.isoformat(),
                    "tokens": t.tokens_used,
                    "cost": t.cost_estimate
                }
                for t in session.conversation
            ]
        }
        
        with open(log_path, "w") as f:
            json.dump(data, f, indent=2)
