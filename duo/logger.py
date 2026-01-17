"""
Duo Logger - Structured logging with rich terminal output
"""
import json
import os
import sys
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional


class LogLevel(Enum):
    DEBUG = 0
    INFO = 1
    WARNING = 2
    ERROR = 3
    CONVERSATION = 4  # Special level for agent conversations


class Colors:
    """ANSI color codes"""
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    
    # Foreground
    BLACK = "\033[30m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    
    # Background
    BG_BLACK = "\033[40m"
    BG_RED = "\033[41m"
    BG_GREEN = "\033[42m"
    BG_YELLOW = "\033[43m"
    BG_BLUE = "\033[44m"
    BG_MAGENTA = "\033[45m"
    BG_CYAN = "\033[46m"
    BG_WHITE = "\033[47m"


class DuoLogger:
    """
    Logger for Duo orchestrator with:
    - Colored terminal output
    - File logging
    - Agent conversation formatting
    """
    
    AGENT_COLORS = {
        "claude": Colors.CYAN,
        "gpt": Colors.MAGENTA,
        "human": Colors.GREEN,
        "system": Colors.YELLOW
    }
    
    LEVEL_COLORS = {
        LogLevel.DEBUG: Colors.DIM,
        LogLevel.INFO: Colors.WHITE,
        LogLevel.WARNING: Colors.YELLOW,
        LogLevel.ERROR: Colors.RED,
        LogLevel.CONVERSATION: Colors.WHITE
    }
    
    def __init__(
        self,
        log_dir: Optional[Path] = None,
        level: LogLevel = LogLevel.INFO,
        show_timestamps: bool = True,
        log_to_file: bool = True,
        verbose: bool = False
    ):
        self.log_dir = log_dir or Path.home() / ".duo" / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.level = level
        self.show_timestamps = show_timestamps
        self.log_to_file = log_to_file
        self.verbose = verbose  # Show full agent messages

        # Create log file for this session
        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_file = self.log_dir / f"duo_{self.session_id}.log"

        # Check if terminal supports colors
        self.use_colors = sys.stdout.isatty()
    
    def _colorize(self, text: str, *colors: str) -> str:
        """Apply colors if terminal supports it"""
        if not self.use_colors:
            return text
        return "".join(colors) + text + Colors.RESET
    
    def _format_timestamp(self) -> str:
        """Format current timestamp"""
        return datetime.now().strftime("%H:%M:%S")
    
    def _write_to_file(self, message: str, level: LogLevel, extra: dict = None):
        """Write to log file"""
        if not self.log_to_file:
            return
        
        entry = {
            "timestamp": datetime.now().isoformat(),
            "level": level.name,
            "message": message
        }
        if extra:
            entry.update(extra)
        
        with open(self.log_file, "a") as f:
            f.write(json.dumps(entry) + "\n")
    
    def _log(self, level: LogLevel, message: str, extra: dict = None):
        """Core logging function"""
        if level.value < self.level.value:
            return
        
        # Build prefix
        prefix_parts = []
        
        if self.show_timestamps:
            timestamp = self._colorize(
                f"[{self._format_timestamp()}]",
                Colors.DIM
            )
            prefix_parts.append(timestamp)
        
        level_str = self._colorize(
            f"[{level.name:>8}]",
            self.LEVEL_COLORS.get(level, Colors.WHITE)
        )
        prefix_parts.append(level_str)
        
        prefix = " ".join(prefix_parts)
        
        # Print to terminal
        print(f"{prefix} {message}")
        
        # Write to file
        self._write_to_file(message, level, extra)
    
    def debug(self, message: str):
        """Log debug message"""
        self._log(LogLevel.DEBUG, message)
    
    def info(self, message: str):
        """Log info message"""
        self._log(LogLevel.INFO, message)
    
    def warning(self, message: str):
        """Log warning message"""
        self._log(LogLevel.WARNING, self._colorize(message, Colors.YELLOW))
    
    def error(self, message: str):
        """Log error message"""
        self._log(LogLevel.ERROR, self._colorize(message, Colors.RED, Colors.BOLD))
    
    def conversation(self, agent: str, message: str, truncate: int = 500):
        """Log agent conversation with special formatting"""
        color = self.AGENT_COLORS.get(agent.lower(), Colors.WHITE)

        # Format agent name
        agent_label = self._colorize(
            f"[{agent.upper():>6}]",
            color, Colors.BOLD
        )

        prefix = ""
        if self.show_timestamps:
            prefix = self._colorize(f"[{self._format_timestamp()}]", Colors.DIM) + " "

        # In verbose mode, show full formatted message
        if self.verbose:
            border = self._colorize("─" * 70, color)
            print(f"\n{prefix}{agent_label}")
            print(border)
            print(message)
            print(border + "\n")
        else:
            # Truncate message if needed
            display_msg = message
            if len(display_msg) > truncate:
                display_msg = display_msg[:truncate] + "..."
            # Replace newlines for cleaner output
            display_msg = display_msg.replace("\n", " | ")
            print(f"{prefix}{agent_label} {display_msg}")

        # Always write full message to file
        self._write_to_file(message, LogLevel.CONVERSATION, {"agent": agent})
    
    def phase_change(self, task_id: str, old_phase: str, new_phase: str):
        """Log phase transition"""
        arrow = self._colorize("->", Colors.GREEN)
        message = f"[{task_id}] {old_phase} {arrow} {new_phase}"
        self._log(LogLevel.INFO, message)
    
    def task_start(self, task_id: str, title: str):
        """Log task start"""
        border = self._colorize("=" * 50, Colors.GREEN)
        title_colored = self._colorize(title, Colors.GREEN, Colors.BOLD)
        print(f"\n{border}")
        print(f"STARTING TASK: {title_colored}")
        print(f"ID: {task_id}")
        print(f"{border}\n")
        self._write_to_file(f"Task started: {title}", LogLevel.INFO, {"task_id": task_id})
    
    def task_complete(self, task_id: str, title: str, duration: float, cost: float):
        """Log task completion"""
        border = self._colorize("=" * 50, Colors.GREEN)
        title_colored = self._colorize(title, Colors.GREEN, Colors.BOLD)
        print(f"\n{border}")
        print(f"COMPLETED: {title_colored}")
        print(f"Duration: {duration:.1f} minutes | Cost: ${cost:.2f}")
        print(f"{border}\n")
        self._write_to_file(
            f"Task completed: {title}",
            LogLevel.INFO,
            {"task_id": task_id, "duration": duration, "cost": cost}
        )
    
    def escalation(self, task_id: str, escalation_type: str, message: str):
        """Log escalation"""
        border = self._colorize("!" * 50, Colors.YELLOW)
        print(f"\n{border}")
        print(self._colorize("ESCALATION REQUIRED", Colors.YELLOW, Colors.BOLD))
        print(f"Task: {task_id}")
        print(f"Type: {escalation_type}")
        print(f"Message: {message}")
        print(f"{border}\n")
        self._write_to_file(
            message,
            LogLevel.WARNING,
            {"task_id": task_id, "escalation_type": escalation_type}
        )
    
    def cost_update(self, session_cost: float, daily_cost: float, limit: float):
        """Log cost update"""
        pct = (daily_cost / limit) * 100
        color = Colors.GREEN if pct < 50 else Colors.YELLOW if pct < 80 else Colors.RED
        
        cost_str = self._colorize(
            f"${daily_cost:.2f}/${limit:.2f} ({pct:.0f}%)",
            color
        )
        self.debug(f"Cost: Session ${session_cost:.2f} | Daily {cost_str}")


class LiveStatusDisplay:
    """
    Live updating status display for terminal.
    Shows active tasks, queue status, costs.
    """
    
    def __init__(self, logger: DuoLogger):
        self.logger = logger
        self._last_lines = 0
    
    def _clear_previous(self):
        """Clear previous status lines"""
        if self._last_lines > 0:
            # Move cursor up and clear lines
            sys.stdout.write(f"\033[{self._last_lines}A")
            for _ in range(self._last_lines):
                sys.stdout.write("\033[K\n")
            sys.stdout.write(f"\033[{self._last_lines}A")
    
    def update(
        self,
        active_tasks: list[dict],
        queue_size: int,
        daily_cost: float,
        cost_limit: float
    ):
        """Update the status display"""
        self._clear_previous()
        
        lines = []
        lines.append("─" * 60)
        lines.append(f"ACTIVE: {len(active_tasks)} | QUEUED: {queue_size} | COST: ${daily_cost:.2f}/${cost_limit:.2f}")
        lines.append("─" * 60)
        
        for task in active_tasks[:5]:  # Show max 5
            status = f"[{task['phase'][:10]:>10}]"
            title = task['title'][:35]
            lines.append(f"  {status} {title}")
        
        lines.append("─" * 60)
        
        for line in lines:
            print(line)
        
        self._last_lines = len(lines)
