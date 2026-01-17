"""
Process wrapper with timeout, heartbeat, and graceful degradation.

Provides reliable subprocess execution with:
- Per-phase timeout configuration
- Heartbeat display to stderr (keeps stdout clean)
- Process group kill on timeout (prevents orphaned children)
- Error classification (timeout vs nonzero_exit vs exception)
"""
import asyncio
import os
import signal
import sys
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional, Callable, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .logger import DuoLogger


class ProcessStatus(Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    TIMEOUT = "timeout"
    ERROR = "error"


@dataclass
class ProcessResult:
    """Result of a subprocess execution with detailed error info."""
    status: ProcessStatus
    stdout: str
    stderr: str
    rc: int  # return code
    elapsed_s: float
    timed_out: bool = False
    killed: bool = False
    error_type: Optional[str] = None  # "timeout" | "nonzero_exit" | "exception"

    @property
    def success(self) -> bool:
        return self.status == ProcessStatus.COMPLETED and self.rc == 0


@dataclass
class TimeoutConfig:
    """Per-phase timeout configuration (seconds)."""
    context_expansion: int = 60   # Fast - just file requests
    planning: int = 180           # 3 min
    debate: int = 240             # 4 min per round (critique can be slow)
    consensus: int = 120          # 2 min
    implementation: int = 300     # 5 min
    review: int = 180             # 3 min (diff review needs time)
    revision: int = 300           # 5 min (fixing issues can take time)
    testing: int = 300            # 5 min (test runs can be slow)
    default: int = 120            # Fallback

    def get(self, phase: str) -> int:
        """Get timeout for a phase name."""
        return getattr(self, phase.lower(), self.default)


class HeartbeatDisplay:
    """
    Displays progress during long-running operations.

    Prints to STDERR to keep stdout clean for structured output.
    Uses async sleep to avoid blocking the event loop.
    """

    def __init__(
        self,
        phase: str,
        agent: str,
        interval_s: int = 10,
        logger: Optional['DuoLogger'] = None
    ):
        self.phase = phase
        self.agent = agent
        self.interval_s = interval_s
        self.logger = logger
        self.start_time = datetime.now()
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self):
        """Start the heartbeat display."""
        self._running = True
        self._task = asyncio.create_task(self._heartbeat_loop())

    async def stop(self):
        """Stop the heartbeat display."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _heartbeat_loop(self):
        """Display progress every N seconds."""
        spinner = ['|', '/', '-', '\\']
        idx = 0
        while self._running:
            await asyncio.sleep(self.interval_s)
            if not self._running:
                break
            elapsed = int((datetime.now() - self.start_time).total_seconds())
            spin = spinner[idx % len(spinner)]
            msg = f"[{self.phase}] {spin} {self.agent} working... ({elapsed}s)"
            # Print to stderr to keep stdout clean
            print(msg, file=sys.stderr, flush=True)
            idx += 1


async def run_with_timeout(
    cmd: list[str],
    cwd: str,
    timeout_s: int,
    heartbeat: Optional[HeartbeatDisplay] = None,
    env: Optional[dict] = None,
) -> ProcessResult:
    """
    Run a subprocess with timeout and optional heartbeat.

    IMPORTANT: Uses process group kill (PGID) to ensure all child processes
    are terminated on timeout, preventing orphaned processes.

    Args:
        cmd: Command to run as list of strings
        cwd: Working directory
        timeout_s: Maximum time to wait in seconds
        heartbeat: Optional heartbeat display for progress
        env: Optional environment variables (merged with current env)

    Returns:
        ProcessResult with status, output, and error classification
    """
    start_time = datetime.now()

    if heartbeat:
        await heartbeat.start()

    # Merge environment if provided
    run_env = os.environ.copy()
    if env:
        run_env.update(env)

    try:
        # Create subprocess in its own process group for clean kill
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=run_env,
            # Start new process group so we can kill all children
            preexec_fn=os.setsid if hasattr(os, 'setsid') else None,
        )

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout_s
            )

            elapsed = (datetime.now() - start_time).total_seconds()
            stdout = stdout_bytes.decode('utf-8', errors='replace')
            stderr = stderr_bytes.decode('utf-8', errors='replace')

            if process.returncode == 0:
                return ProcessResult(
                    status=ProcessStatus.COMPLETED,
                    stdout=stdout,
                    stderr=stderr,
                    rc=process.returncode,
                    elapsed_s=elapsed,
                )
            else:
                return ProcessResult(
                    status=ProcessStatus.ERROR,
                    stdout=stdout,
                    stderr=stderr,
                    rc=process.returncode,
                    elapsed_s=elapsed,
                    error_type="nonzero_exit",
                )

        except asyncio.TimeoutError:
            # Kill the entire process group to prevent orphaned children
            elapsed = (datetime.now() - start_time).total_seconds()
            killed = False

            try:
                # Kill process group (PGID) not just the process
                pgid = os.getpgid(process.pid)
                os.killpg(pgid, signal.SIGKILL)
                killed = True
            except (ProcessLookupError, OSError):
                # Process already dead or permission error
                try:
                    process.kill()
                    killed = True
                except ProcessLookupError:
                    pass

            # Wait for process to actually terminate
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

            return ProcessResult(
                status=ProcessStatus.TIMEOUT,
                stdout="",
                stderr=f"Process timed out after {timeout_s}s",
                rc=-1,
                elapsed_s=elapsed,
                timed_out=True,
                killed=killed,
                error_type="timeout",
            )

    except FileNotFoundError as e:
        elapsed = (datetime.now() - start_time).total_seconds()
        return ProcessResult(
            status=ProcessStatus.ERROR,
            stdout="",
            stderr=f"Command not found: {cmd[0]}\n{str(e)}",
            rc=-1,
            elapsed_s=elapsed,
            error_type="exception",
        )

    except Exception as e:
        elapsed = (datetime.now() - start_time).total_seconds()
        return ProcessResult(
            status=ProcessStatus.ERROR,
            stdout="",
            stderr=f"Exception running command: {str(e)}",
            rc=-1,
            elapsed_s=elapsed,
            error_type="exception",
        )

    finally:
        if heartbeat:
            await heartbeat.stop()


class AgentCallWrapper:
    """
    Wraps agent calls with timeout, heartbeat, and fallback logic.

    Provides:
    - Automatic timeout handling per phase
    - Heartbeat display during long operations
    - Fallback to faster model on timeout
    - Context reduction on repeated timeout
    """

    def __init__(
        self,
        timeout_config: Optional[TimeoutConfig] = None,
        logger: Optional['DuoLogger'] = None,
    ):
        self.timeout_config = timeout_config or TimeoutConfig()
        self.logger = logger

    def get_timeout(self, phase: str) -> int:
        """Get timeout for a specific phase."""
        return self.timeout_config.get(phase)

    def create_heartbeat(self, phase: str, agent: str) -> HeartbeatDisplay:
        """Create a heartbeat display for a phase."""
        return HeartbeatDisplay(
            phase=phase,
            agent=agent,
            logger=self.logger,
        )

    async def call_with_timeout(
        self,
        cmd: list[str],
        cwd: str,
        phase: str,
        agent: str,
        env: Optional[dict] = None,
    ) -> ProcessResult:
        """
        Call a command with phase-appropriate timeout and heartbeat.

        Args:
            cmd: Command to run
            cwd: Working directory
            phase: Current phase name (for timeout lookup)
            agent: Agent name (for heartbeat display)
            env: Optional environment variables

        Returns:
            ProcessResult with full error classification
        """
        timeout = self.get_timeout(phase)
        heartbeat = self.create_heartbeat(phase, agent)

        return await run_with_timeout(
            cmd=cmd,
            cwd=cwd,
            timeout_s=timeout,
            heartbeat=heartbeat,
            env=env,
        )


def reduce_context(prompt: str, max_chars: int = 16000) -> str:
    """
    Reduce prompt size for fallback attempts.

    Strategy:
    - Keep task description intact
    - Truncate large context sections
    - Preserve structure markers

    Args:
        prompt: Original prompt text
        max_chars: Target maximum characters

    Returns:
        Reduced prompt
    """
    if len(prompt) <= max_chars:
        return prompt

    lines = prompt.split('\n')
    result_lines = []
    in_context = False
    context_lines = []
    section_name = ""

    for line in lines:
        # Detect section headers
        if line.startswith('## ') or line.startswith('PROJECT CONTEXT:'):
            # Flush previous context section (truncated)
            if context_lines:
                if len(context_lines) > 30:
                    result_lines.extend(context_lines[:15])
                    result_lines.append("... [truncated for timeout recovery] ...")
                    result_lines.extend(context_lines[-5:])
                else:
                    result_lines.extend(context_lines)

            in_context = True
            result_lines.append(line)
            section_name = line
            context_lines = []

        elif in_context and (line.startswith('## ') or line == '---' or line.startswith('TASK:')):
            # End of context section
            if context_lines:
                if len(context_lines) > 30:
                    result_lines.extend(context_lines[:15])
                    result_lines.append("... [truncated for timeout recovery] ...")
                    result_lines.extend(context_lines[-5:])
                else:
                    result_lines.extend(context_lines)

            in_context = False
            result_lines.append(line)
            context_lines = []

        elif in_context:
            context_lines.append(line)

        else:
            result_lines.append(line)

    # Flush any remaining context
    if context_lines:
        if len(context_lines) > 30:
            result_lines.extend(context_lines[:15])
            result_lines.append("... [truncated for timeout recovery] ...")
            result_lines.extend(context_lines[-5:])
        else:
            result_lines.extend(context_lines)

    result = '\n'.join(result_lines)

    # Final hard truncation if still too long
    if len(result) > max_chars:
        result = result[:max_chars] + "\n\n... [hard truncated due to size limit] ..."

    return result
