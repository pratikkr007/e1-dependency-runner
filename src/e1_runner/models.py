from dataclasses import dataclass
from enum import Enum

class TaskStatus(str, Enum):
    BLOCKED="blocked"; READY="ready"; RUNNING="running"
    PR_OPEN="pr_open"; MERGED="merged"; FAILED="failed"; ABANDONED="abandoned"

class CompletionPolicy(str, Enum):
    MERGED="merged"
    PR_GREEN="pr_green"

@dataclass(frozen=True)
class Task:
    id: str
    title: str
    branch: str
    base_branch: str
    status: TaskStatus
    completion_policy: CompletionPolicy
    attempt: int
    lease_owner: str | None
    lease_until: float | None
    last_error: str | None
