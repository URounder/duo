"""
Task Queue - Manages pending, active, and completed tasks across projects
"""
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional
import uuid
import heapq


class TaskStatus(Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    AWAITING_HUMAN = "awaiting_human"
    COMPLETE = "complete"
    FAILED = "failed"


class TaskPriority(Enum):
    LOW = 3
    NORMAL = 2
    HIGH = 1
    URGENT = 0


@dataclass
class Task:
    title: str
    description: str
    project_path: Path
    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    priority: TaskPriority = TaskPriority.NORMAL
    status: TaskStatus = TaskStatus.PENDING
    created_at: datetime = field(default_factory=datetime.now)
    tags: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)  # Task IDs this depends on
    metadata: dict = field(default_factory=dict)
    
    def __lt__(self, other):
        """For priority queue ordering"""
        if self.priority.value != other.priority.value:
            return self.priority.value < other.priority.value
        return self.created_at < other.created_at
    
    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "project_path": str(self.project_path),
            "priority": self.priority.value,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "tags": self.tags,
            "depends_on": self.depends_on,
            "metadata": self.metadata
        }
    
    @classmethod
    def from_dict(cls, data: dict) -> 'Task':
        return cls(
            id=data["id"],
            title=data["title"],
            description=data["description"],
            project_path=Path(data["project_path"]),
            priority=TaskPriority(data["priority"]),
            status=TaskStatus(data["status"]),
            created_at=datetime.fromisoformat(data["created_at"]),
            tags=data.get("tags", []),
            depends_on=data.get("depends_on", []),
            metadata=data.get("metadata", {})
        )


class TaskQueue:
    """
    Priority queue for tasks with persistence and filtering.
    """
    
    def __init__(self, storage_path: Optional[Path] = None):
        self.storage_path = storage_path or Path.home() / ".duo" / "tasks.json"
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        
        self.tasks: dict[str, Task] = {}
        self._priority_queue: list[Task] = []
        
        self._load()
    
    def add(self, task: Task) -> str:
        """Add a task to the queue"""
        self.tasks[task.id] = task
        if task.status == TaskStatus.PENDING:
            heapq.heappush(self._priority_queue, task)
        self._save()
        return task.id
    
    def get_next(self) -> Optional[Task]:
        """Get the next task to work on (respecting dependencies)"""
        # Rebuild queue with only pending tasks
        self._priority_queue = [
            t for t in self.tasks.values() 
            if t.status == TaskStatus.PENDING
        ]
        heapq.heapify(self._priority_queue)
        
        while self._priority_queue:
            task = heapq.heappop(self._priority_queue)
            
            # Check dependencies
            if self._dependencies_met(task):
                return task
            else:
                # Put it back, it's not ready
                heapq.heappush(self._priority_queue, task)
                # But if all remaining tasks have unmet deps, return None
                if all(not self._dependencies_met(t) for t in self._priority_queue):
                    return None
        
        return None
    
    def _dependencies_met(self, task: Task) -> bool:
        """Check if all dependencies are complete"""
        for dep_id in task.depends_on:
            dep_task = self.tasks.get(dep_id)
            if not dep_task or dep_task.status != TaskStatus.COMPLETE:
                return False
        return True
    
    def get(self, task_id: str) -> Optional[Task]:
        """Get a specific task by ID"""
        return self.tasks.get(task_id)
    
    def update(self, task: Task):
        """Update a task"""
        self.tasks[task.id] = task
        self._save()
    
    def remove(self, task_id: str) -> bool:
        """Remove a task"""
        if task_id in self.tasks:
            del self.tasks[task_id]
            self._save()
            return True
        return False
    
    def list_all(self) -> list[Task]:
        """List all tasks"""
        return list(self.tasks.values())
    
    def list_by_status(self, status: TaskStatus) -> list[Task]:
        """List tasks by status"""
        return [t for t in self.tasks.values() if t.status == status]
    
    def list_by_project(self, project_path: Path) -> list[Task]:
        """List tasks for a specific project"""
        return [t for t in self.tasks.values() if t.project_path == project_path]
    
    def list_pending(self) -> list[Task]:
        """List pending tasks in priority order"""
        pending = [t for t in self.tasks.values() if t.status == TaskStatus.PENDING]
        return sorted(pending)
    
    def _save(self):
        """Persist tasks to disk"""
        data = {
            "tasks": [t.to_dict() for t in self.tasks.values()]
        }
        with open(self.storage_path, "w") as f:
            json.dump(data, f, indent=2)
    
    def _load(self):
        """Load tasks from disk"""
        if self.storage_path.exists():
            with open(self.storage_path) as f:
                data = json.load(f)
                for task_data in data.get("tasks", []):
                    task = Task.from_dict(task_data)
                    self.tasks[task.id] = task
                    if task.status == TaskStatus.PENDING:
                        heapq.heappush(self._priority_queue, task)
    
    def clear_completed(self):
        """Remove all completed tasks"""
        self.tasks = {
            id: t for id, t in self.tasks.items()
            if t.status != TaskStatus.COMPLETE
        }
        self._save()
    
    def stats(self) -> dict:
        """Get queue statistics"""
        by_status = {}
        by_project = {}
        
        for task in self.tasks.values():
            by_status[task.status.value] = by_status.get(task.status.value, 0) + 1
            proj = str(task.project_path)
            by_project[proj] = by_project.get(proj, 0) + 1
        
        return {
            "total": len(self.tasks),
            "by_status": by_status,
            "by_project": by_project
        }


class TaskBuilder:
    """Fluent builder for creating tasks"""
    
    def __init__(self, title: str):
        self._title = title
        self._description = ""
        self._project_path = Path.cwd()
        self._priority = TaskPriority.NORMAL
        self._tags = []
        self._depends_on = []
        self._metadata = {}
    
    def description(self, desc: str) -> 'TaskBuilder':
        self._description = desc
        return self
    
    def project(self, path: Path | str) -> 'TaskBuilder':
        self._project_path = Path(path)
        return self
    
    def priority(self, p: TaskPriority | str) -> 'TaskBuilder':
        if isinstance(p, str):
            p = TaskPriority[p.upper()]
        self._priority = p
        return self
    
    def high_priority(self) -> 'TaskBuilder':
        self._priority = TaskPriority.HIGH
        return self
    
    def urgent(self) -> 'TaskBuilder':
        self._priority = TaskPriority.URGENT
        return self
    
    def tag(self, *tags: str) -> 'TaskBuilder':
        self._tags.extend(tags)
        return self
    
    def depends_on(self, *task_ids: str) -> 'TaskBuilder':
        self._depends_on.extend(task_ids)
        return self
    
    def meta(self, key: str, value) -> 'TaskBuilder':
        self._metadata[key] = value
        return self
    
    def build(self) -> Task:
        return Task(
            title=self._title,
            description=self._description,
            project_path=self._project_path,
            priority=self._priority,
            tags=self._tags,
            depends_on=self._depends_on,
            metadata=self._metadata
        )
