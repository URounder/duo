#!/usr/bin/env python3
"""
Duo CLI - Command line interface for the Duo agent orchestrator

Usage:
    duo start                      Start the debate orchestrator
    duo add "task title"           Add a task to the queue
    duo list                       List all tasks
    duo status                     Show current status
    duo respond <id> --message     Respond to an escalation
    duo logs                       Show recent logs
    duo config                     Show/edit configuration
    duo debate <id>                Watch live debate for a task
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .debate_orchestrator import DebateOrchestrator, Phase
from .task_queue import TaskQueue, Task, TaskBuilder, TaskPriority, TaskStatus
from .human_input import HumanInputHandler
from .logger import DuoLogger, Colors


def _check_no_api_keys():
    """
    Fail-fast guardrail: if DUO_NO_API=1 is set, ensure no API keys are present.

    Duo is CLI-only by design. If API keys are in the environment, it's a
    configuration error that could lead to accidental paid API calls.
    """
    if os.environ.get("DUO_NO_API") != "1":
        return  # Safety check not enabled

    forbidden_keys = ["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]
    found = [k for k in forbidden_keys if os.environ.get(k)]

    if found:
        print(f"\n{Colors.RED}{Colors.BOLD}ERROR: API keys detected with DUO_NO_API=1{Colors.RESET}")
        print(f"{Colors.RED}Found: {', '.join(found)}{Colors.RESET}")
        print(f"\nDuo is CLI-only and must not use paid API calls.")
        print(f"Either:")
        print(f"  1. Unset the API keys: unset {' '.join(found)}")
        print(f"  2. Use bin/duo_safe which clears keys automatically")
        print(f"  3. Unset DUO_NO_API if you really want API access (not recommended)\n")
        sys.exit(1)


def cmd_start(args):
    """Start the debate orchestrator"""
    config_path = Path(args.config) if args.config else None
    verbose = getattr(args, 'verbose', False)
    dry_run = getattr(args, 'dry_run', False)
    base_branch = getattr(args, 'base_branch', 'origin/main')
    codex_model = getattr(args, 'codex_model', 'gpt-5.2-codex')

    if dry_run:
        print(f"{Colors.YELLOW}DRY RUN MODE - No model calls will be made{Colors.RESET}\n")
    else:
        print(f"""
{Colors.CYAN}{Colors.BOLD}
    ____
   / __ \\__  ______
  / / / / / / / __ \\
 / /_/ / /_/ / /_/ /
/_____/\\__,_/\\____/
{Colors.RESET}
{Colors.DIM}Claude + GPT-5.2 Pro Debate Team{Colors.RESET}
{Colors.DIM}(CLI-based, no API costs){Colors.RESET}
""")

    orchestrator = DebateOrchestrator(
        config_path=config_path,
        max_concurrent=args.concurrent,
        verbose=verbose,
        dry_run=dry_run,
        codex_model=codex_model,
        base_branch=base_branch,
    )

    print(f"Starting debate orchestrator...")
    print(f"  Max concurrent tasks: {args.concurrent}")
    print(f"  Max debate rounds: {orchestrator.config.get('max_debate_rounds', 5)}")
    print(f"  Model routing: Sonnet (planning/debate) -> Opus (consensus)")
    print(f"  Codex model: {codex_model}")
    print(f"  Base branch: {base_branch}")
    print(f"  Verbose: {'ON' if verbose else 'OFF'}")
    print(f"  Dry run: {'ON' if dry_run else 'OFF'}")
    print(f"\nWorkflow: Context -> Plan -> Debate -> Implement -> Review")
    print(f"\nPress Ctrl+C to stop\n")

    try:
        asyncio.run(orchestrator.start())
    except KeyboardInterrupt:
        print("\nShutting down...")
        orchestrator.stop()


def cmd_add(args):
    """Add a task to the queue"""
    queue = TaskQueue()
    
    # Determine project path
    project_path = Path(args.project).resolve() if args.project else Path.cwd()
    
    # Get description interactively if not provided
    if args.description:
        description = args.description
    elif not sys.stdin.isatty():
        # Reading from pipe
        description = sys.stdin.read()
    else:
        print("Enter task description (Ctrl+D when done):")
        lines = []
        try:
            while True:
                line = input()
                lines.append(line)
        except EOFError:
            pass
        description = "\n".join(lines)
    
    # Build the task
    builder = TaskBuilder(args.title).description(description).project(project_path)
    
    if args.priority:
        builder.priority(args.priority)
    
    if args.tags:
        builder.tag(*args.tags.split(","))
    
    if args.depends:
        builder.depends_on(*args.depends.split(","))
    
    task = builder.build()
    task_id = queue.add(task)
    
    print(f"{Colors.GREEN}Task added:{Colors.RESET} {task_id}")
    print(f"  Title: {task.title}")
    print(f"  Project: {task.project_path}")
    print(f"  Priority: {task.priority.name}")


def cmd_list(args):
    """List tasks"""
    queue = TaskQueue()
    
    if args.status:
        status = TaskStatus(args.status)
        tasks = queue.list_by_status(status)
    elif args.project:
        tasks = queue.list_by_project(Path(args.project))
    else:
        tasks = queue.list_all()
    
    if not tasks:
        print("No tasks found")
        return
    
    # Group by status
    by_status = {}
    for task in tasks:
        status = task.status.value
        if status not in by_status:
            by_status[status] = []
        by_status[status].append(task)
    
    status_colors = {
        "pending": Colors.YELLOW,
        "in_progress": Colors.CYAN,
        "awaiting_human": Colors.MAGENTA,
        "complete": Colors.GREEN,
        "failed": Colors.RED
    }
    
    for status, status_tasks in by_status.items():
        color = status_colors.get(status, Colors.WHITE)
        print(f"\n{color}{Colors.BOLD}{status.upper()}{Colors.RESET} ({len(status_tasks)})")
        print("-" * 40)
        
        for task in status_tasks:
            priority_marker = "!" if task.priority == TaskPriority.URGENT else ""
            priority_marker = "!!" if task.priority == TaskPriority.HIGH else priority_marker
            
            print(f"  [{task.id}] {priority_marker}{task.title}")
            print(f"         {Colors.DIM}{task.project_path.name}{Colors.RESET}")


def cmd_status(args):
    """Show current status"""
    queue = TaskQueue()
    handler = HumanInputHandler()
    
    stats = queue.stats()
    pending_escalations = handler.list_pending()
    
    print(f"\n{Colors.BOLD}DUO STATUS{Colors.RESET}")
    print("=" * 40)
    
    print(f"\n{Colors.CYAN}Tasks:{Colors.RESET}")
    for status, count in stats["by_status"].items():
        print(f"  {status}: {count}")
    
    print(f"\n{Colors.CYAN}Projects:{Colors.RESET}")
    for project, count in stats["by_project"].items():
        print(f"  {Path(project).name}: {count}")
    
    if pending_escalations:
        print(f"\n{Colors.YELLOW}Pending Escalations:{Colors.RESET}")
        for esc in pending_escalations:
            print(f"  [{esc.id}] {esc.escalation_type.value}")
            print(f"         {esc.message[:60]}...")
    
    print()


def cmd_respond(args):
    """Respond to an escalation"""
    handler = HumanInputHandler()
    
    # Find the escalation
    pending = handler.list_pending()
    escalation = next((e for e in pending if e.id == args.id), None)
    
    if not escalation:
        print(f"{Colors.RED}Escalation {args.id} not found{Colors.RESET}")
        print("\nPending escalations:")
        for e in pending:
            print(f"  [{e.id}] {e.escalation_type.value}")
        return
    
    # Get message interactively if not provided
    if args.message:
        message = args.message
    elif args.action == "abort":
        message = "Aborted by user"
    else:
        print(f"\nEscalation: {escalation.message}")
        print("\nEnter your response:")
        message = input("> ")
    
    handler.respond_to(args.id, message, args.action)
    
    print(f"{Colors.GREEN}Response recorded for {args.id}{Colors.RESET}")
    print(f"  Action: {args.action}")
    print(f"  Message: {message[:50]}...")


def cmd_logs(args):
    """Show recent logs"""
    log_dir = Path.home() / ".duo" / "logs"
    
    if not log_dir.exists():
        print("No logs found")
        return
    
    # Find most recent log file
    log_files = sorted(log_dir.glob("duo_*.log"), reverse=True)
    
    if not log_files:
        print("No logs found")
        return
    
    log_file = log_files[0]
    
    # Read and display last N lines
    lines = args.lines
    
    with open(log_file) as f:
        all_lines = f.readlines()
    
    for line in all_lines[-lines:]:
        try:
            entry = json.loads(line)
            timestamp = entry["timestamp"].split("T")[1][:8]
            level = entry["level"]
            message = entry["message"]
            
            # Color by level
            if level == "ERROR":
                color = Colors.RED
            elif level == "WARNING":
                color = Colors.YELLOW
            elif level == "CONVERSATION":
                agent = entry.get("agent", "")
                if agent == "claude":
                    color = Colors.CYAN
                elif agent == "gpt":
                    color = Colors.MAGENTA
                else:
                    color = Colors.WHITE
            else:
                color = Colors.WHITE
            
            print(f"{Colors.DIM}[{timestamp}]{Colors.RESET} {color}{message[:100]}{Colors.RESET}")
        except json.JSONDecodeError:
            print(line.strip())


def cmd_config(args):
    """Show or edit configuration"""
    config_path = Path.home() / ".duo" / "config.json"
    
    default_config = {
        "gpt_model": "gpt-5.2-pro",
        "claude_model": "claude-sonnet-4-20250514",
        "max_planning_turns": 4,
        "max_review_iterations": 5,
        "auto_commit": True,
        "require_tests": True,
        "cost_limit_per_task": 5.0,
        "cost_limit_daily": 50.0,
        "escalation_triggers": [
            "security",
            "breaking_change",
            "architecture_decision",
            "unclear_requirements"
        ]
    }
    
    if args.edit:
        # Open in editor
        if not config_path.exists():
            config_path.parent.mkdir(parents=True, exist_ok=True)
            with open(config_path, "w") as f:
                json.dump(default_config, f, indent=2)
        
        editor = os.environ.get("EDITOR", "nano")
        os.system(f"{editor} {config_path}")
    else:
        # Show current config
        if config_path.exists():
            with open(config_path) as f:
                config = json.load(f)
        else:
            config = default_config
        
        print(f"\n{Colors.BOLD}Configuration{Colors.RESET}")
        print(f"Path: {config_path}")
        print("-" * 40)
        print(json.dumps(config, indent=2))


def cmd_clear(args):
    """Clear completed tasks"""
    queue = TaskQueue()
    
    if args.all:
        # Clear all tasks
        for task in queue.list_all():
            queue.remove(task.id)
        print("All tasks cleared")
    else:
        # Clear only completed
        queue.clear_completed()
        print("Completed tasks cleared")


def main():
    # Fail-fast if API keys are present with DUO_NO_API=1
    _check_no_api_keys()

    parser = argparse.ArgumentParser(
        description="Duo - Claude + GPT-5.2 Pro Agent Team",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    subparsers = parser.add_subparsers(dest="command", help="Commands")
    
    # start command
    start_parser = subparsers.add_parser("start", help="Start the debate orchestrator")
    start_parser.add_argument("--config", "-c", help="Config file path")
    start_parser.add_argument("--concurrent", "-n", type=int, default=1, help="Max concurrent tasks")
    start_parser.add_argument("--debate-rounds", "-d", type=int, default=5, help="Max debate rounds per task")
    start_parser.add_argument("--verbose", "-v", action="store_true", help="Show full agent conversations")
    start_parser.add_argument("--dry-run", action="store_true", help="Show context without calling models")
    start_parser.add_argument("--base-branch", default="origin/main", help="Base branch for diff (default: origin/main)")
    start_parser.add_argument("--codex-model", default="gpt-5.2-codex", help="Codex model (default: gpt-5.2-codex)")
    
    # add command
    add_parser = subparsers.add_parser("add", help="Add a task")
    add_parser.add_argument("title", help="Task title")
    add_parser.add_argument("--description", "-d", help="Task description")
    add_parser.add_argument("--project", "-p", help="Project path (default: current directory)")
    add_parser.add_argument("--priority", choices=["low", "normal", "high", "urgent"])
    add_parser.add_argument("--tags", help="Comma-separated tags")
    add_parser.add_argument("--depends", help="Comma-separated task IDs this depends on")
    
    # list command
    list_parser = subparsers.add_parser("list", help="List tasks")
    list_parser.add_argument("--status", "-s", help="Filter by status")
    list_parser.add_argument("--project", "-p", help="Filter by project")
    
    # status command
    subparsers.add_parser("status", help="Show current status")
    
    # respond command
    respond_parser = subparsers.add_parser("respond", help="Respond to an escalation")
    respond_parser.add_argument("id", help="Escalation ID")
    respond_parser.add_argument("--message", "-m", help="Response message")
    respond_parser.add_argument("--action", "-a", choices=["continue", "abort", "modify"], default="continue")
    
    # logs command
    logs_parser = subparsers.add_parser("logs", help="Show recent logs")
    logs_parser.add_argument("--lines", "-n", type=int, default=50, help="Number of lines")
    
    # config command
    config_parser = subparsers.add_parser("config", help="Show/edit configuration")
    config_parser.add_argument("--edit", "-e", action="store_true", help="Edit config in $EDITOR")
    
    # clear command
    clear_parser = subparsers.add_parser("clear", help="Clear tasks")
    clear_parser.add_argument("--all", action="store_true", help="Clear all tasks (not just completed)")
    
    args = parser.parse_args()
    
    if args.command is None:
        parser.print_help()
        return
    
    commands = {
        "start": cmd_start,
        "add": cmd_add,
        "list": cmd_list,
        "status": cmd_status,
        "respond": cmd_respond,
        "logs": cmd_logs,
        "config": cmd_config,
        "clear": cmd_clear
    }
    
    commands[args.command](args)


if __name__ == "__main__":
    main()
