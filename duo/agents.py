"""
Agent wrappers for Claude Code CLI and Codex CLI

Both agents use their respective CLI tools authenticated via subscriptions:
- Claude Code CLI: Uses your Claude/Anthropic subscription
- Codex CLI: Uses your ChatGPT Pro subscription ($200/mo for unlimited GPT-5.2 Pro)

NO API CALLS = NO PER-TOKEN COSTS

Updated with:
- Timeout handling via process wrapper
- Heartbeat display during long operations
- Error classification (timeout vs nonzero_exit vs exception)
"""
import asyncio
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from .process import (
    run_with_timeout,
    HeartbeatDisplay,
    TimeoutConfig,
    ProcessResult,
    ProcessStatus,
)

if TYPE_CHECKING:
    from .logger import DuoLogger


@dataclass
class AgentResponse:
    content: str
    tokens: int  # Estimated, CLIs don't always report
    cost: float  # $0 for subscription-based CLI usage
    raw_response: Optional[dict] = None

    @property
    def timed_out(self) -> bool:
        """Check if this response was due to a timeout."""
        return self.raw_response and self.raw_response.get("error_type") == "timeout"

    @property
    def failed(self) -> bool:
        """Check if this response failed (non-zero exit or exception)."""
        if not self.raw_response:
            return False
        return self.raw_response.get("error_type") in ("nonzero_exit", "exception", "timeout")


class ClaudeAgent:
    """
    Claude Code CLI wrapper - uses your Claude subscription.

    Authenticates via: claude (already logged in via `claude` command)

    Features:
    - Timeout handling with configurable per-phase limits
    - Heartbeat display during long operations (to stderr)
    - Error classification for graceful fallback
    """

    def __init__(
        self,
        model: str = "sonnet",
        timeout_config: Optional[TimeoutConfig] = None,
        logger: Optional['DuoLogger'] = None,
    ):
        self.model = model  # sonnet, opus, haiku
        self.timeout_config = timeout_config or TimeoutConfig()
        self.logger = logger
        self.conversation_file: Optional[Path] = None
        self._verify_cli()
    
    def _verify_cli(self):
        """Verify Claude CLI is installed and authenticated"""
        try:
            result = subprocess.run(
                ['claude', '--version'],
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode != 0:
                raise RuntimeError("Claude CLI not properly installed")
        except FileNotFoundError:
            raise RuntimeError(
                "Claude CLI not found. Install with:\n"
                "  npm install -g @anthropic-ai/claude-code\n"
                "Then authenticate with: claude"
            )
    
    async def send(
        self,
        message: str,
        workspace: Optional['Workspace'] = None,
        allow_edits: bool = False,
        system_prompt: Optional[str] = None,
        phase: str = "default",  # For timeout lookup
    ) -> AgentResponse:
        """
        Send a message to Claude via CLI (non-interactive print mode).

        Args:
            message: The prompt to send
            workspace: Project workspace for file operations
            allow_edits: Whether Claude can modify files
            system_prompt: Custom system prompt
            phase: Current phase name for timeout lookup
        """
        cwd = str(workspace.path) if workspace else os.getcwd()

        # Build the full prompt (system prompt prepended if provided)
        full_prompt = ""
        if system_prompt:
            full_prompt = f"SYSTEM CONTEXT:\n{system_prompt}\n\n---\n\n"
        full_prompt += message

        # Build command
        # See: claude --help
        cmd = ['claude', '--print']  # -p/--print for non-interactive output

        # Set model (sonnet is fast, opus is smart, haiku is fastest)
        cmd.extend(['--model', self.model])

        # Permission mode - only restrict when actually editing files
        # Note: 'plan' mode blocks general reasoning, so only use for edits
        if allow_edits:
            cmd.extend(['--permission-mode', 'acceptEdits'])  # Auto-accept edits

        # Add system prompt if provided (separate from main prompt)
        if system_prompt:
            cmd.extend(['--append-system-prompt', system_prompt])
            # Use just the message as the prompt in this case
            prompt_to_send = message
        else:
            prompt_to_send = full_prompt

        # The prompt is passed as positional argument
        cmd.append(prompt_to_send)

        # Get timeout for this phase
        timeout_s = self.timeout_config.get(phase)

        # Create heartbeat display
        heartbeat = HeartbeatDisplay(
            phase=phase,
            agent=f"Claude ({self.model})",
            logger=self.logger,
        )

        # Run with timeout and heartbeat
        result = await run_with_timeout(
            cmd=cmd,
            cwd=cwd,
            timeout_s=timeout_s,
            heartbeat=heartbeat,
        )

        # Handle result
        if result.timed_out:
            return AgentResponse(
                content=f"Request timed out after {timeout_s}s",
                tokens=0,
                cost=0.0,
                raw_response={
                    "error_type": "timeout",
                    "elapsed_s": result.elapsed_s,
                    "timeout_s": timeout_s,
                    "phase": phase,
                }
            )

        if result.status == ProcessStatus.ERROR:
            if result.error_type == "nonzero_exit":
                content = f"CLI Error (exit {result.rc}): {result.stderr}\n\nPartial output:\n{result.stdout}"
            else:
                content = f"Error: {result.stderr}"

            return AgentResponse(
                content=content,
                tokens=0,
                cost=0.0,
                raw_response={
                    "error_type": result.error_type,
                    "rc": result.rc,
                    "stderr": result.stderr[-500:] if result.stderr else "",
                    "elapsed_s": result.elapsed_s,
                }
            )

        # Success
        content = result.stdout

        # Estimate tokens (CLI doesn't report them)
        estimated_tokens = len(message.split()) + len(content.split())

        return AgentResponse(
            content=content,
            tokens=estimated_tokens,
            cost=0.0,  # Subscription-based, no per-token cost
            raw_response={
                "stdout": content,
                "stderr": result.stderr,
                "rc": result.rc,
                "elapsed_s": result.elapsed_s,
            }
        )
    
    def reset_conversation(self):
        """Clear conversation state"""
        self.conversation_file = None


class CodexAgent:
    """
    OpenAI Codex CLI wrapper - uses your ChatGPT Pro subscription.

    With ChatGPT Pro ($200/mo), you get unlimited access via Codex CLI.

    Authenticates via: codex (sign in with ChatGPT account)

    Features:
    - Timeout handling with configurable per-phase limits
    - Heartbeat display during long operations (to stderr)
    - Error classification for graceful fallback
    """

    def __init__(
        self,
        model: str = "gpt-5.2",
        reasoning_effort: str = "medium",
        timeout_config: Optional[TimeoutConfig] = None,
        logger: Optional['DuoLogger'] = None,
    ):
        self.model = model  # gpt-5.2, o3, etc.
        self.reasoning_effort = reasoning_effort  # low, medium, high, xhigh
        self.timeout_config = timeout_config or TimeoutConfig()
        self.logger = logger
        self._verify_cli()

    def _verify_cli(self):
        """Verify Codex CLI is installed and authenticated"""
        try:
            result = subprocess.run(
                ['codex', '--version'],
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode != 0:
                raise RuntimeError("Codex CLI not properly installed")
        except FileNotFoundError:
            raise RuntimeError(
                "Codex CLI not found. Install with:\n"
                "  npm install -g @openai/codex\n"
                "Then authenticate with: codex (sign in with ChatGPT account)"
            )

    async def send(
        self,
        message: str,
        workspace: Optional['Workspace'] = None,
        allow_edits: bool = False,
        system_prompt: Optional[str] = None,
        phase: str = "default",  # For timeout lookup
    ) -> AgentResponse:
        """
        Send a message to Codex CLI (non-interactive exec mode).

        Args:
            message: The prompt to send
            workspace: Project workspace for file operations
            allow_edits: Whether Codex can modify files
            system_prompt: Custom system prompt (prepended to message)
            phase: Current phase name for timeout lookup
        """
        cwd = str(workspace.path) if workspace else os.getcwd()

        # Build the full prompt
        full_prompt = ""
        if system_prompt:
            full_prompt = f"{system_prompt}\n\n---\n\n"
        full_prompt += message

        # Create temp file for output capture
        with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as f:
            output_file = f.name

        try:
            # Build command using 'codex exec' for non-interactive mode
            # See: codex exec --help
            cmd = ['codex', 'exec']

            # Set model and reasoning effort
            cmd.extend(['-m', self.model])
            cmd.extend(['-c', f'model_reasoning_effort="{self.reasoning_effort}"'])

            # Set working directory
            cmd.extend(['-C', cwd])

            # Sandbox mode controls file editing permissions
            if not allow_edits:
                cmd.extend(['--sandbox', 'read-only'])
            else:
                # workspace-write allows edits to workspace files
                cmd.extend(['--sandbox', 'workspace-write'])

            # Capture output to file
            cmd.extend(['-o', output_file])

            # Prompt as positional argument (stdin piping hangs)
            cmd.append(full_prompt)

            # Get timeout for this phase
            timeout_s = self.timeout_config.get(phase)

            # Create heartbeat display
            heartbeat = HeartbeatDisplay(
                phase=phase,
                agent=f"Codex ({self.model})",
                logger=self.logger,
            )

            # Run with timeout and heartbeat
            result = await run_with_timeout(
                cmd=cmd,
                cwd=cwd,
                timeout_s=timeout_s,
                heartbeat=heartbeat,
            )

            # Handle timeout
            if result.timed_out:
                return AgentResponse(
                    content=f"Request timed out after {timeout_s}s",
                    tokens=0,
                    cost=0.0,
                    raw_response={
                        "error_type": "timeout",
                        "elapsed_s": result.elapsed_s,
                        "timeout_s": timeout_s,
                        "phase": phase,
                    }
                )

            # Read the captured output (Codex writes to file)
            try:
                with open(output_file, 'r') as f:
                    content = f.read()
            except FileNotFoundError:
                content = result.stdout

            # Handle errors
            if result.status == ProcessStatus.ERROR:
                if result.error_type == "nonzero_exit":
                    content = f"CLI Error (exit {result.rc}): {result.stderr}\n\nPartial output:\n{content}"
                else:
                    content = f"Error: {result.stderr}"

                return AgentResponse(
                    content=content,
                    tokens=0,
                    cost=0.0,
                    raw_response={
                        "error_type": result.error_type,
                        "rc": result.rc,
                        "stderr": result.stderr[-500:] if result.stderr else "",
                        "elapsed_s": result.elapsed_s,
                    }
                )

            # Success
            estimated_tokens = len(message.split()) + len(content.split())

            return AgentResponse(
                content=content,
                tokens=estimated_tokens,
                cost=0.0,  # Subscription-based, no per-token cost
                raw_response={
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "rc": result.rc,
                    "elapsed_s": result.elapsed_s,
                }
            )

        finally:
            try:
                os.unlink(output_file)
            except FileNotFoundError:
                pass

    def reset_conversation(self):
        """Clear conversation state"""
        pass


# Aliases for clarity in orchestrator
GPTAgent = CodexAgent  # GPT-5.2 Pro via Codex CLI


class AgentPair:
    """
    The developer/reviewer pair using CLI tools.
    
    Both use subscriptions - no API costs:
    - Claude (Developer): Claude Code CLI via Claude subscription
    - GPT-5.2 Pro (Senior): Codex CLI via ChatGPT Pro subscription
    """
    
    def __init__(self):
        self.developer = ClaudeAgent()
        self.senior = CodexAgent()
    
    async def develop(self, task: str, workspace: 'Workspace') -> AgentResponse:
        """Have Claude implement something"""
        return await self.developer.send(
            task,
            workspace=workspace,
            allow_edits=True
        )
    
    async def review(self, code_summary: str, diff: str) -> AgentResponse:
        """Have GPT-5.2 Pro review code"""
        prompt = f"""Review this code change:

Summary from developer:
{code_summary}

Diff:
```
{diff}
```

Provide feedback on correctness, bugs, security, and code quality.
End with APPROVED if ready, or NEEDS_REVISION: followed by issues to fix.
"""
        return await self.senior.send(prompt, allow_edits=False)
    
    async def plan(self, task: str, context: str) -> AgentResponse:
        """Have GPT-5.2 Pro create an implementation plan"""
        prompt = f"""Create an implementation plan for this task:

Task: {task}

Project Context:
{context}

Provide:
1. Files to create/modify
2. Step-by-step approach
3. Edge cases to handle
4. Tests to write

End with PLAN_READY when complete, or NEEDS_HUMAN_INPUT: if clarification needed.
"""
        return await self.senior.send(prompt, allow_edits=False)
