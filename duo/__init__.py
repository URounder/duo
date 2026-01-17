"""
Duo - Claude + GPT-5.2 Pro Debate-Driven Development

A multi-agent development system where:
- Claude (Planner/Implementer): Deep codebase knowledge, writes plans, implements
- GPT-5.2 Pro (Critic/Reviewer): Challenges plans, finds holes, reviews code
- Sub-agents: Search codebase, summarize context, answer questions

Both main agents use CLI tools with subscription-based authentication:
- Claude Code CLI (Claude subscription)
- Codex CLI (ChatGPT Pro subscription)

NO API COSTS - just fixed monthly subscription fees.
"""

__version__ = "0.2.0"

from .debate_orchestrator import DebateOrchestrator, Phase, TaskSession, DebateTurn
from .agents import ClaudeAgent, CodexAgent, GPTAgent, AgentPair, AgentResponse
from .sub_agents import (
    SubAgents, 
    CodeSearchAgent, 
    ContextSummarizer, 
    DependencyAnalyzer,
    PatternFinder,
    TestRunner
)
from .task_queue import TaskQueue, Task, TaskBuilder, TaskPriority, TaskStatus
from .workspace import Workspace, TestResult
from .human_input import HumanInputHandler, EscalationType, EscalationRequest
from .logger import DuoLogger

__all__ = [
    # Main orchestrator
    "DebateOrchestrator",
    "Phase",
    "TaskSession",
    "DebateTurn",
    # Agents
    "ClaudeAgent",
    "CodexAgent",
    "GPTAgent",
    "AgentPair",
    "AgentResponse",
    # Sub-agents
    "SubAgents",
    "CodeSearchAgent",
    "ContextSummarizer",
    "DependencyAnalyzer",
    "PatternFinder",
    "TestRunner",
    # Task management
    "TaskQueue",
    "Task",
    "TaskBuilder",
    "TaskPriority",
    "TaskStatus",
    # Infrastructure
    "Workspace",
    "TestResult",
    "HumanInputHandler",
    "EscalationType",
    "EscalationRequest",
    "DuoLogger",
]
