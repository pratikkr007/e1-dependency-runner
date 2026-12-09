import sqlite3
import time
from contextlib import closing

from .models import Task, TaskStatus, CompletionPolicy


class TaskStore:
    """SQLite task store with normalized dependency edges and a global agent lock."""

    def __init__(self, database="e1_tasks.sqlite3"):
        self.database = str(database)
        with closing(self.connect()) as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS tasks(
              id TEXT PRIMARY KEY, title TEXT NOT NULL, branch TEXT NOT NULL UNIQUE,
              base_branch TEXT NOT NULL, status TEXT NOT NULL,
              completion_policy TEXT NOT NULL DEFAULT 'merged',
              attempt INTEGER NOT NULL DEFAULT 0, lease_owner TEXT, lease_until REAL,
              last_error TEXT, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS task_dependencies(
              task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
              depends_on TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
              PRIMARY KEY(task_id, depends_on), CHECK(task_id <> depends_on));
            CREATE INDEX IF NOT EXISTS idx_task_status ON tasks(status);
            CREATE TABLE IF NOT EXISTS agent_execution_lock(
              id INTEGER PRIMARY KEY CHECK(id=1), task_id TEXT, owner TEXT, lease_until REAL);
            INSERT OR IGNORE INTO agent_execution_lock(id, task_id, owner, lease_until)
              VALUES(1, NULL, NULL, NULL);
            """)

    def connect(self):
        c = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=15000")
        return c

    def add_task(self, task_id, title, branch, base_branch="main",
                 completion_policy=CompletionPolicy.MERGED):
        with closing(self.connect()) as c:
            c.execute("""INSERT INTO tasks(id,title,branch,base_branch,status,
              completion_policy,created_at) VALUES(?,?,?,?,?,?,?)""",
              (task_id, title, branch, base_branch, TaskStatus.BLOCKED.value,
               completion_policy.value, time.time()))

    def add_dependency(self, task_id, depends_on):
        if task_id == depends_on:
            raise ValueError("Self-dependency is not allowed")
        with closing(self.connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                ids = c.execute("SELECT id FROM tasks WHERE id IN (?,?)",
                                (task_id, depends_on)).fetchall()
                if len(ids) != 2:
                    raise KeyError("Both task IDs must exist")
                cycle = c.execute("""
                  WITH RECURSIVE reach(id) AS (
                    SELECT depends_on FROM task_dependencies WHERE task_id=?
                    UNION SELECT d.depends_on FROM task_dependencies d
                    JOIN reach r ON d.task_id=r.id)
                  SELECT 1 FROM reach WHERE id=? LIMIT 1
                """, (depends_on, task_id)).fetchone()
                if cycle:
                    raise ValueError("Dependency would create a cycle")
                c.execute("INSERT INTO task_dependencies VALUES(?,?)", (task_id, depends_on))
                parent_branch = c.execute(
                    "SELECT branch FROM tasks WHERE id=?", (depends_on,)
                ).fetchone()["branch"]
                dep_count = c.execute(
                    "SELECT COUNT(*) FROM task_dependencies WHERE task_id=?", (task_id,)
                ).fetchone()[0]
                if dep_count == 1:
                    c.execute("UPDATE tasks SET base_branch=? WHERE id=?",
                              (parent_branch, task_id))
                elif dep_count > 1:
                    # A single base branch cannot represent multiple parents safely.
                    c.execute("UPDATE tasks SET base_branch='__MULTIPLE_PARENTS__' WHERE id=?",
                              (task_id,))
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def get_task(self, task_id):
        with closing(self.connect()) as c:
            r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not r:
            raise KeyError(task_id)
        return Task(r["id"], r["title"], r["branch"], r["base_branch"],
                    TaskStatus(r["status"]), CompletionPolicy(r["completion_policy"]),
                    r["attempt"], r["lease_owner"], r["lease_until"], r["last_error"])

    def refresh_ready(self):
        with closing(self.connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                c.execute("""
                UPDATE tasks SET status='ready' WHERE status='blocked'
                AND NOT EXISTS (
                  SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on
                  WHERE d.task_id=tasks.id AND NOT (
                    (tasks.completion_policy='merged' AND p.status='merged') OR
                    (tasks.completion_policy='pr_green' AND p.status IN ('pr_open','merged'))
                  ))
                """)
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def claim_next(self, worker_id, lease_seconds=300):
        """Claim one task only if the global agent-execution lock is available."""
        now = time.time()
        with closing(self.connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                # Expired worker leases are recoverable. The external agent adapter
                # must still reconcile a possibly-running remote agent after a crash.
                expired = c.execute("""SELECT id FROM tasks
                    WHERE status='running' AND lease_until < ?""", (now,)).fetchall()
                for row in expired:
                    c.execute("""UPDATE tasks SET status='ready', lease_owner=NULL,
                        lease_until=NULL WHERE id=? AND status='running'""", (row["id"],))
                c.execute("""UPDATE agent_execution_lock
                    SET task_id=NULL, owner=NULL, lease_until=NULL
                    WHERE id=1 AND lease_until IS NOT NULL AND lease_until < ?""", (now,))
                lock = c.execute("SELECT task_id, owner, lease_until FROM agent_execution_lock WHERE id=1").fetchone()
                if lock["task_id"] is not None:
                    c.execute("COMMIT")
                    return None
                r = c.execute("SELECT id FROM tasks WHERE status='ready' ORDER BY created_at,id LIMIT 1").fetchone()
                if not r:
                    c.execute("COMMIT")
                    return None
                until = now + lease_seconds
                changed = c.execute("""UPDATE tasks SET status='running', attempt=attempt+1,
                    lease_owner=?, lease_until=?, last_error=NULL
                    WHERE id=? AND status='ready'""", (worker_id, until, r["id"]))
                if changed.rowcount != 1:
                    c.execute("ROLLBACK")
                    return None
                c.execute("""UPDATE agent_execution_lock
                    SET task_id=?, owner=?, lease_until=? WHERE id=1 AND task_id IS NULL""",
                    (r["id"], worker_id, until))
                if c.execute("SELECT changes()").fetchone()[0] != 1:
                    c.execute("ROLLBACK")
                    return None
                c.execute("COMMIT")
                return self.get_task(r["id"])
            except Exception:
                c.execute("ROLLBACK")
                raise

    def transition(self, task_id, new_status, worker_id=None, error=None):
        allowed = {
            TaskStatus.RUNNING: {TaskStatus.PR_OPEN, TaskStatus.FAILED},
            TaskStatus.PR_OPEN: {TaskStatus.MERGED, TaskStatus.FAILED, TaskStatus.ABANDONED},
            TaskStatus.FAILED: {TaskStatus.READY, TaskStatus.ABANDONED},
        }
        with closing(self.connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                r = c.execute("SELECT status,lease_owner FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not r:
                    raise KeyError(task_id)
                old = TaskStatus(r["status"])
                if new_status not in allowed.get(old, set()):
                    raise ValueError(f"Invalid transition {old.value} -> {new_status.value}")
                if old == TaskStatus.RUNNING and worker_id and r["lease_owner"] != worker_id:
                    raise PermissionError("Worker does not own this task lease")
                c.execute("""UPDATE tasks SET status=?,lease_owner=NULL,lease_until=NULL,
                    last_error=? WHERE id=?""", (new_status.value, error, task_id))
                if old == TaskStatus.RUNNING:
                    c.execute("""UPDATE agent_execution_lock SET task_id=NULL, owner=NULL,
                        lease_until=NULL WHERE id=1 AND task_id=? AND owner=?""",
                        (task_id, r["lease_owner"]))
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def retry(self, task_id):
        self.transition(task_id, TaskStatus.READY)
