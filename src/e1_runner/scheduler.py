from .models import TaskStatus


class Scheduler:
    """Runs one agent at a time, preparing its real local Git branch first."""

    def __init__(self, store, prepare_branch, run_agent):
        self.store = store
        self.prepare_branch = prepare_branch
        self.run_agent = run_agent

    def run_one(self, worker_id):
        self.store.refresh_ready()
        task = self.store.claim_next(worker_id)
        if task is None:
            return None
        try:
            self.prepare_branch(task)
            self.run_agent(task)
            return task.id
        except Exception as exc:
            self.store.transition(task.id, TaskStatus.FAILED,
                                  worker_id=worker_id, error=str(exc))
            raise
