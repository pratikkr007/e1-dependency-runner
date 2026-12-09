# E1 — Dependency-aware sequential agent runner

Standalone reference implementation for running coding agents in dependency order, with a strict global one-agent-at-a-time execution lock and real local Git branch preparation.

## Run it

Python 3.10+ and Git are required for the full test suite. No external services are required.

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
python -m e1_runner.demo
```

## Example

```python
store.add_task("A", "Add database column", "feature/add-column")
store.add_task("B", "Add API endpoint", "feature/api-endpoint")
store.add_dependency("B", "A")
runner = Scheduler(store, GitBranchPreparer("/path/to/repo"), run_agent)
runner.run_one("worker-1")
```

The dependency is represented as an edge in a separate `task_dependencies` table. This supports multiple prerequisites, foreign keys, uniqueness and cycle detection. Embedding dependency IDs in JSON is simpler to serialize but weaker for graph queries and referential integrity. Keeping dependencies only in Linear/Jira couples execution to an external provider and its availability; a production connector can sync ticket relationships into this store.

## Completion semantics

Default policy is `merged`: B is not eligible until A is merged. This is safest for schema changes because a green/open PR may still be rejected or changed. `PR_GREEN` is an explicit faster policy; the integration must only set A to `pr_open` after required checks pass. In that case B must branch from A's exact head commit.

## Real local Git branch lineage

`GitBranchPreparer` uses the Git CLI against a local repository. Before an agent is invoked, it resolves the configured base branch to a commit, creates the task branch at that commit if it does not already exist, and switches the checkout to the task branch. Thus, after A has been merged/updated on its branch, B's branch is created from the current commit at A's branch. Existing task branches are reused rather than reset, preserving agent work. It does not push branches to a remote; remote hosting/PR operations belong in a Git-provider adapter.

A task with multiple prerequisites is marked with a special unresolved base and the local preparer refuses to guess a merge order. The integration must first create an explicit integration branch containing all prerequisite commits, then configure the child task to use that branch.

## Strict sequential execution and duplicate prevention

A singleton `agent_execution_lock` row is acquired in the same SQLite transaction as the task claim. This means even independent ready tasks cannot start concurrently: only one worker can hold the global agent slot. The slot is released when the running task transitions to `pr_open` or `failed`. Worker leases allow recovery after a worker disappears; expired running tasks return to `ready`.

This prevents multiple active database claims, not exactly-once external execution. If a worker crashes after launching an external agent but before recording the result, a production adapter must use idempotency keys and reconcile the agent provider's state before retrying. A stale external agent cannot be forcibly stopped by SQLite alone.

## Included behavior

- Dependency graph stored separately from task records.
- Cycle and self-dependency rejection.
- `merged` and `pr_green` completion policies.
- Actual local Git branch creation/switching from the configured base commit.
- Strict global one-agent-at-a-time lock, including independent tasks.
- Failure/abandonment block downstream tasks.
- Atomic task claim, worker lease and retry.
- Unit tests for dependency ordering, Git branch ancestry, global serialization and failure cases.

## Production gaps

This is a runnable orchestration core, not a hosted product. It has no HTTP API, Linear/Jira integration, remote Git hosting/PR integration, UI, or agent vendor integration. For multi-host production use, replace SQLite with PostgreSQL transactions/row locking, persist branch commit SHAs and audit events, and make external Git/agent calls idempotent. The scheduler's `run_agent` callback must run synchronously until that agent attempt is complete (or manage its own completion callback) so the global lock accurately represents active execution.
