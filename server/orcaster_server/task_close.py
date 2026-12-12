"""Shared rollup from execution statuses to the task status."""

from sqlalchemy import text

from orcaster_server.models import (
    TERMINAL_EXECUTION_STATUSES,
    TERMINAL_NON_EXPIRED_EXECUTION_STATUSES,
    sql_status_set,
)

# Task close: for target_mode='count', success requires EXACTLY target_count
# (nominal fan-out) 'completed' executions. Failure is decided against
# `attempt_budget` (attempt budget; born = target_count and each retry bumps
# it +1): if the budget is exhausted in real terminals (`completed`/`failed`/
# `cancelled`, the SAME non-expired set as the claim predicate) without
# reaching target_count successes -> 'failed'. A later retry reopens the task
# (reset to queued + budget bump), so a successful retry-after-failure DOES
# close 'completed' (completed reaches the nominal even with earlier failed
# ones in the history).
# `expired` does NOT count for the close (full claim/close symmetry): a crash
# returns its slot and the task stays open for the recovery re-claim instead
# of closing prematurely with N-1 successes.
# If terminal_non_expired >= attempt_budget then active = 0 (because of the
# claim cap: non_expired <= attempt_budget), so the close never leaves an
# orphan in-flight execution. For 'all_available' the task closes when all the
# executions of the CURRENT snapshot are terminal (including `expired`: the
# snapshot is fixed and there is no re-claim to wait for); success only if the
# WHOLE snapshot ended 'completed', analogous to the exact success of
# count-mode and consistent with the sticky conversion, which already required
# the complete snapshot. The current snapshot is the executions with
# `snapshot_epoch = tasks.snapshot_epoch` (migration 0033): the admin retry
# re-snapshots while keeping the terminal history (migration 0014), so without
# the epoch scope `completed = total` would be unreachable after a retry. The
# `total_epoch > 0` guard avoids a spurious 'completed' close if the close runs
# with the current epoch still without executions (e.g. a late complete from an
# old epoch after a retry whose re-snapshot came out empty).
#
# `completed` includes closes with an outcome
# (closes_as='completed'): for count-mode and all_available a success with a
# nuance IS a success. `tasks.outcome` on close:
#   - completed: NULL if at least one completed execution has NO outcome
#     (a plain success wins); if every successful execution has an outcome,
#     the most recent one (current epoch in all_available).
#   - failed: the outcome of the last failed attempt (NULL if it declared none).
# The rest of the semantics (budget, epoch, expired) is unchanged.
#
# Counting window of the count-mode close: the NATIVE count is cumulative over
# the whole history, but a task CONVERTED by the sticky auto-retry
# (`converted_from='all_available'`) keeps the epoch scope of its origin mode.
# Without that, the `completed` of already closed epochs would reach
# `target_count` and close `completed` a task whose worker kept failing in the
# current epoch. The window choice lives in the `scoped` CTE (`*_scoped`
# columns), which is the ONLY source of that decision for the three count
# branches (status, outcome, completed_at); misaligning them would leave, e.g.,
# a `completed_at` set on a task that is not closed.
_SQL_MAYBE_CLOSE_TASK = text(
    f"""
    WITH agg AS (
        SELECT t.id, t.target_mode, t.target_count, t.attempt_budget,
               t.converted_from,
               count(*) FILTER (WHERE e.status IN
                   {sql_status_set(TERMINAL_NON_EXPIRED_EXECUTION_STATUSES)})
                   AS terminal_non_expired,
               count(*) FILTER (WHERE e.status = 'completed') AS completed,
               count(*) FILTER (WHERE e.status = 'completed' AND e.outcome IS NULL)
                   AS completed_plain,
               count(*) FILTER (WHERE e.snapshot_epoch = t.snapshot_epoch
                                  AND e.status IN
                   {sql_status_set(TERMINAL_EXECUTION_STATUSES)})
                   AS terminal_epoch,
               count(*) FILTER (WHERE e.snapshot_epoch = t.snapshot_epoch
                                  AND e.status = 'completed')
                   AS completed_epoch,
               count(*) FILTER (WHERE e.snapshot_epoch = t.snapshot_epoch
                                  AND e.status = 'completed' AND e.outcome IS NULL)
                   AS completed_plain_epoch,
               count(*) FILTER (WHERE e.snapshot_epoch = t.snapshot_epoch)
                   AS total_epoch
          FROM tasks t
          LEFT JOIN task_executions e ON e.task_id = t.id
         WHERE t.id = :task_id
         GROUP BY t.id
    ),
    scoped AS (
        -- Counting window of the count-mode close. With a provenance mark
        -- (`all_available`) it counts the current epoch; without a mark
        -- (native count, including everything created before migration 0050)
        -- it accumulates the whole history.
        SELECT a.*,
               CASE WHEN a.converted_from = 'all_available'
                    THEN a.completed_epoch ELSE a.completed END AS completed_scoped,
               CASE WHEN a.converted_from = 'all_available'
                    THEN a.completed_plain_epoch
                    ELSE a.completed_plain END AS completed_plain_scoped
          FROM agg a
    )
    UPDATE tasks t
       SET status = CASE
              WHEN a.target_mode = 'count' AND a.completed_scoped >= a.target_count
                   THEN 'completed'::task_status
              WHEN a.target_mode = 'count'
                   AND a.terminal_non_expired >= a.attempt_budget
                   THEN 'failed'::task_status
              WHEN a.target_mode = 'all_available' AND a.total_epoch > 0
                   AND a.terminal_epoch = a.total_epoch
                   AND a.completed_epoch = a.total_epoch
                   THEN 'completed'::task_status
              WHEN a.target_mode = 'all_available' AND a.total_epoch > 0
                   AND a.terminal_epoch = a.total_epoch
                   AND a.completed_epoch < a.total_epoch
                   THEN 'failed'::task_status
              ELSE t.status
           END,
           outcome = CASE
              -- plain success present: outcome NULL (preferred)
              WHEN (a.target_mode = 'count' AND a.completed_scoped >= a.target_count
                    AND a.completed_plain_scoped > 0)
                OR (a.target_mode = 'all_available' AND a.total_epoch > 0
                    AND a.terminal_epoch = a.total_epoch
                    AND a.completed_epoch = a.total_epoch
                    AND a.completed_plain_epoch > 0)
                   THEN NULL
              -- completed close with outcomes only: the most recent
              -- execution's. Same window as the count: in a converted task
              -- the outcome comes from the current epoch, like the
              -- all_available branch below; without a mark, full history.
              WHEN a.target_mode = 'count' AND a.completed_scoped >= a.target_count
                   THEN (SELECT e2.outcome FROM task_executions e2
                          WHERE e2.task_id = t.id AND e2.status = 'completed'
                            AND e2.outcome IS NOT NULL
                            AND (a.converted_from IS DISTINCT FROM 'all_available'
                                 OR e2.snapshot_epoch = t.snapshot_epoch)
                          ORDER BY e2.finished_at DESC NULLS LAST LIMIT 1)
              WHEN a.target_mode = 'all_available' AND a.total_epoch > 0
                   AND a.terminal_epoch = a.total_epoch
                   AND a.completed_epoch = a.total_epoch
                   THEN (SELECT e2.outcome FROM task_executions e2
                          WHERE e2.task_id = t.id
                            AND e2.snapshot_epoch = t.snapshot_epoch
                            AND e2.status = 'completed' AND e2.outcome IS NOT NULL
                          ORDER BY e2.finished_at DESC NULLS LAST LIMIT 1)
              -- failed close: the outcome of the last failed attempt. Scoped
              -- to the current epoch (t.snapshot_epoch) like the successful
              -- close above: for count-mode the epoch never bumps (always 0),
              -- so the scope changes nothing; for all_available it keeps a
              -- failed execution of an ALREADY CLOSED/re-snapshotted epoch
              -- from overwriting the outcome of the current epoch.
              WHEN (a.target_mode = 'count'
                    AND a.terminal_non_expired >= a.attempt_budget)
                OR (a.target_mode = 'all_available' AND a.total_epoch > 0
                    AND a.terminal_epoch = a.total_epoch
                    AND a.completed_epoch < a.total_epoch)
                   THEN (SELECT e3.outcome FROM task_executions e3
                          WHERE e3.task_id = t.id
                            AND e3.snapshot_epoch = t.snapshot_epoch
                            AND e3.status = 'failed'
                          ORDER BY e3.finished_at DESC NULLS LAST LIMIT 1)
              ELSE t.outcome
           END,
           completed_at = CASE
              WHEN t.status NOT IN ('completed','failed','cancelled')
               AND ((a.target_mode = 'count'
                     AND (a.completed_scoped >= a.target_count
                          OR a.terminal_non_expired >= a.attempt_budget))
                 OR (a.target_mode = 'all_available' AND a.total_epoch > 0
                     AND a.terminal_epoch = a.total_epoch))
              THEN now()
              ELSE t.completed_at
           END
      FROM scoped a
     WHERE t.id = a.id
       AND t.workspace_id = :workspace_id
       AND t.status NOT IN ('completed','failed','cancelled')
    RETURNING t.status
    """
)
