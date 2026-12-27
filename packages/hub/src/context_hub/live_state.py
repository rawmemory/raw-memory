"""The live context shown to agents and the freshness gauge share one indexed scope."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from .evidence_visibility import raw_scope_sql
from .overview_query import Agenda
from .work_lifecycle import (
    TERMINAL_WORK_LIFECYCLE_STAGES,
    delivery_stage,
    is_terminal_work_lifecycle,
    normalize_work_lifecycle,
)

_DAY = 86_400_000
_FINISHED = (
    "closed",
    "merged",
    "done",
    "completed",
    "cancelled",
    "canceled",
    "declined",
    "decline",
    "removed",
    "released",
    "deployed",
    "deployed_preview",
    "staged",
    "local_tag",
    "tagged",
    "archived",
    "passed",
    "success",
    "skipped",
    "tested",
    "published",
    "ready_for_sale",
    "ready_for_distribution",
    "live",
    "neutral",
    "stale",
)
_DECLINED = ("declined", "decline", "removed")
_TASK_KINDS = ("reminder", "task")
_TERMINAL_LIFECYCLE = tuple(sorted(TERMINAL_WORK_LIFECYCLE_STAGES))
_CHECKOUT_KINDS = ("branch", "worktree")
_WORK_KINDS = (
    "issue",
    "pull_request",
    "pr",
    "discussion",
    "github_issue",
    "github_pr",
    "github_pull_request",
    "github_discussion",
    "work_item",
    "project",
    "milestone",
    "workflow_run",
    "ci_run",
    "release",
    "release_tag",
    "deployment",
    "branch",
    "worktree",
)
_WORK_SOURCE_PREFIXES = ("dev.", "tasks.", "work.")
_FINISHED_SET = frozenset(_FINISHED)
_DECLINED_SET = frozenset(_DECLINED)
_TERMINAL_LIFECYCLE_SET = frozenset(_TERMINAL_LIFECYCLE)
_DELIVERY_KINDS = frozenset({"deployment", "release"})
_DELIVERY_OVERRIDE_STATES = frozenset({"blocked", "submitted_review", "canceled"})
_SQLITE_INT_PREFIX_RE = re.compile(r"^\s*([+-]?\d+)")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {token}")


def _sqlite_cast_int(val: Any) -> int | None:
    """Match SQLite `CAST(json_extract(...) AS INTEGER)` semantics."""
    if val is None:
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str):
        m = _SQLITE_INT_PREFIX_RE.match(val)
        return int(m.group(1)) if m else 0
    return 0


def _json_str_lower(val: Any) -> str:
    """Match SQLite `LOWER(TRIM(COALESCE(json_extract(...), '')))` semantics."""
    if val is None or isinstance(val, (dict, list)):
        return ""
    if isinstance(val, bool):
        return "1" if val else "0"
    return str(val).strip().lower()


def _has_valid_until_col(conn: sqlite3.Connection) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM pragma_table_info('raw_events') WHERE name='valid_until' LIMIT 1"
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return any(col[1] == "valid_until" for col in conn.execute("PRAGMA table_info(raw_events)"))


def _is_calendar_source(src: str) -> bool:
    return str(src or "").startswith("calendar.")


def _is_task_source(src: str) -> bool:
    return str(src or "").startswith("tasks.")


def invitation_state(ctx: dict[str, Any]) -> str:
    """A calendar's confirmed event never overrides the owner's own RSVP."""
    values = {
        str(ctx.get(k) or "").strip().casefold()
        for k in ("state", "status", "rsvp_status", "self_rsvp_status")
    }
    if values.intersection((*_DECLINED, "cancelled", "canceled", "deleted")) or any(
        ctx.get(k) for k in ("cancelled", "canceled", "deleted")
    ):
        return "cancelled"
    if ctx.get("completed") or values.intersection(("completed", "done")):
        return "completed"
    if values.intersection(("tentative", "unconfirmed", "needsaction", "needs-action", "needs_action", "pending")):
        return "tentative"
    return ""


def _state(ctx: dict[str, Any]) -> str:
    state_val = str(ctx.get("state") or "").strip().lower()
    if state_val in _FINISHED:
        return state_val
    status_val = str(ctx.get("status") or "").strip().lower()
    if status_val in _FINISHED:
        return status_val
    rsvp = (
        str(ctx.get("rsvp_status") or "").strip()
        or str(ctx.get("self_rsvp_status") or "").strip()
    ).lower()
    if rsvp in _DECLINED:
        return rsvp
    return state_val or status_val


def _lifecycle(ctx: dict[str, Any]) -> str:
    return str(ctx.get("work_lifecycle") or "").strip().lower()


def _is_work_source(src: str, kind: str) -> bool:
    return str(src or "").startswith(_WORK_SOURCE_PREFIXES) and str(kind or "") in _WORK_KINDS


def _is_finished(ctx: dict[str, Any]) -> bool:
    return _state(ctx) in _FINISHED or is_terminal_work_lifecycle(_lifecycle(ctx))


@dataclass(frozen=True)
class Transition:
    stale: bool = False
    changed: bool = False
    membership_change: bool = False
    observed: bool = False


def transition(
    row: sqlite3.Row,
    old_ctx: dict[str, Any],
    event: dict[str, Any],
    until: int | None,
) -> Transition:
    """The SDK hashes content independently of the renewable observation deadline."""
    src = row["source"]
    ctx = event.get("context") or {}
    is_work = _is_work_source(src, row["kind"])
    if (
        not _is_calendar_source(src)
        and not _is_task_source(src)
        and not is_work
        and until is None
        and row["valid_until"] is None
        and ctx.get("consumption_mode") != "live_state"
        and old_ctx.get("consumption_mode") != "live_state"
    ):
        return Transition()
    before, after = _state(old_ctx), _state(ctx)
    before_lc, after_lc = _lifecycle(old_ctx), _lifecycle(ctx)
    # Work trackers use updatedAt. Calendar start times and local git checkouts can
    # legitimately move backwards or become dirty again without advancing HEAD commit time.
    is_checkout = str(row["kind"] or "") in _CHECKOUT_KINDS
    previous_observation = row["t_observed"]
    if (previous_observation is not None and event["t_observed"] < previous_observation) or (
        is_work
        and not is_checkout
        and (
            event["t_start"] < row["t_start"]
            or (
                event["t_start"] == row["t_start"]
                and _is_finished(old_ctx)
                and not _is_finished(ctx)
            )
        )
    ):
        return Transition(stale=True)
    changed = (
        before != after
        or before_lc != after_lc
        or any(row[k] != event[k] for k in ("kind", "t_start", "t_end"))
    )
    prior = row["valid_until"]
    # Adding a TTL or shortening one is a durable restriction. A lease extension
    # can never undo a terminal state, even if a provider reuses a text digest.
    return Transition(
        changed=changed,
        membership_change=until is not None and (prior is None or until < prior),
        observed=(
            previous_observation is None or event["t_observed"] > previous_observation
            or (until is not None and until != prior)
        ),
    )


def advance_observation(
    conn: sqlite3.Connection,
    existing: sqlite3.Row,
    payload: dict[str, Any],
    observed: int,
    until: int | None,
) -> sqlite3.Row:
    """An unchanged poll is not a new edition of the source or its episode.

    This is transient state, like a sync checkpoint. Replaying the append-only
    evidence log must not extend a lease until its producer confirms it again.
    """
    deadline = existing["valid_until"]
    payload["t_observed"] = observed
    if (
        deadline is not None
        and until is not None
        and until > deadline
        and not _is_finished(payload.get("context") or {})
    ):
        deadline = until
        payload["valid_until"] = until
        payload.setdefault("context", {})["valid_until"] = until
    conn.execute(
        "UPDATE raw_events SET t_observed=?,valid_until=?,event_json=? WHERE id=?",
        (
            observed,
            deadline,
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            existing["id"],
        ),
    )
    return conn.execute("SELECT * FROM raw_events WHERE id=?", (existing["id"],)).fetchone()


def delivery_label(kind: str, payload: str | None) -> str:
    """Resolve legacy delivery contradictions before SQL limits or terminal filters."""
    try:
        event = json.loads(payload or "{}")
    except (ValueError, TypeError, RecursionError):
        return ""
    ctx = event.get("context") if isinstance(event, dict) else None
    return (delivery_stage(kind, ctx) or "") if isinstance(ctx, dict) else ""


def _scope(
    conn: sqlite3.Connection,
    now: int,
    *,
    days: int = 14,
    project: str | None = None,
    agent: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Disjoint, bounded index ranges. A legacy read-only database may lack the TTL column."""
    args = {
        "now": now,
        "horizon": now + max(1, int(days)) * _DAY,
        "soon": now + 2 * _DAY,
        "calendar_start": now - 30 * _DAY,
        "gh_start": now - 30 * _DAY,
        "project": project,
    }
    has_ttl = _has_valid_until_col(conn)
    base_allowed = (
        raw_scope_sql() if agent else "source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%'"
    )
    legacy = "valid_until IS NULL AND " if has_ttl else ""
    cal_range = "(source >= 'calendar.' AND source < 'calendar/')"
    mtg_idx_pred = (
        "((source >= 'calendar.' AND source < 'calendar/') "
        "OR (source >= 'meetings.' AND source < 'meetings/'))"
    )
    work_idx_pred = (
        "((source >= 'dev.' AND source < 'dev/') "
        "OR (source >= 'tasks.' AND source < 'tasks/') "
        "OR (source >= 'work.' AND source < 'work/'))"
    )

    # Pull only the ranking fields. The snippet, title and locator are read for
    # the final page only. Neither health nor ranking needs unbounded bodies.
    def rows(condition: str, expiry: str, *, project_filter: str = "") -> str:
        allowed_sql = base_allowed + project_filter
        return f"""
            SELECT id,source,kind,t_start,updated_at,{expiry} AS deadline,
                CASE
                    WHEN kind IN ('deployment','release')
                         AND rm_delivery_label(kind,event_json) IN ('blocked','submitted_review','canceled')
                        THEN rm_delivery_label(kind,event_json)
                    WHEN LOWER(TRIM(COALESCE(json_extract(event_json,'$.context.state'),''))) IN {_FINISHED}
                        THEN LOWER(TRIM(json_extract(event_json,'$.context.state')))
                    WHEN LOWER(TRIM(COALESCE(json_extract(event_json,'$.context.status'),''))) IN {_FINISHED}
                        THEN LOWER(TRIM(json_extract(event_json,'$.context.status')))
                    WHEN LOWER(COALESCE(
                        NULLIF(TRIM(COALESCE(json_extract(event_json,'$.context.rsvp_status'),'')),''),
                        TRIM(COALESCE(json_extract(event_json,'$.context.self_rsvp_status'),''))
                    )) IN {_DECLINED}
                        THEN LOWER(COALESCE(
                            NULLIF(TRIM(COALESCE(json_extract(event_json,'$.context.rsvp_status'),'')),''),
                            TRIM(COALESCE(json_extract(event_json,'$.context.self_rsvp_status'),''))
                        ))
                    ELSE LOWER(COALESCE(NULLIF(TRIM(json_extract(event_json,'$.context.state')),''),
                                        TRIM(json_extract(event_json,'$.context.status')),''))
                END AS state,
                CASE WHEN kind IN ('deployment','release') THEN rm_delivery_label(kind,event_json)
                    ELSE LOWER(COALESCE(TRIM(json_extract(event_json,'$.context.work_lifecycle')),''))
                END AS work_lifecycle
            FROM raw_events
            WHERE deleted=0 AND {condition} AND {allowed_sql}
              AND (NOT {cal_range} OR kind IN {_TASK_KINDS} OR t_start<=:horizon)
              AND (source!='dev.github' OR kind IN {_WORK_KINDS})
              AND (event_json IS NULL OR json_valid(event_json))
        """

    fallback = """CAST(COALESCE(json_extract(event_json,'$.valid_until'),
                       json_extract(event_json,'$.context.valid_until')) AS INTEGER)"""
    # Use `+project=:project` on globally tiny partial-index branches (`idx_raw_valid_until`,
    # `idx_raw_meeting_time`) so SQLite never scans a 70k-row project index, while keeping
    # unmodified `project=:project AND project IS NOT NULL` on the work-lifecycle branch so
    # SQLite seeks `idx_raw_work_lifecycle_proj_time` directly.
    post_project = " AND +project=:project" if project else ""
    work_project = " AND project=:project AND project IS NOT NULL" if project else ""
    gh_cond = (
        f"{legacy}{work_idx_pred} AND source='dev.github' AND t_start>=:gh_start"
        if project
        else f"{legacy}source='dev.github' AND t_start>=:gh_start"
    )
    ranges = [
        rows(
            legacy
            + f"{mtg_idx_pred} AND {cal_range} AND kind NOT IN {_TASK_KINDS}"
            + " AND t_start BETWEEN :calendar_start AND :horizon AND t_end>:now",
            fallback,
            project_filter=post_project,
        ),
        rows(gh_cond, fallback, project_filter=work_project),
    ]
    if has_ttl:
        ranges.insert(
            0,
            rows(
                "valid_until IS NOT NULL AND valid_until>:now",
                "valid_until",
                project_filter=post_project,
            ),
        )
    mat = "MATERIALIZED " if sqlite3.sqlite_version_info >= (3, 35, 0) else ""
    return (
        f"""WITH candidates AS {mat}({" UNION ALL ".join(ranges)}),
        active AS (
            SELECT * FROM candidates
            WHERE (deadline IS NULL OR deadline>:now)
              AND state NOT IN {_FINISHED}
              AND work_lifecycle NOT IN {_TERMINAL_LIFECYCLE}
        )""",
        args,
    )


_EXCLUDED_FLAGS = " OR ".join(
    f"COALESCE(json_extract(r.event_json,'$.context.{key}'),0)!=0"
    for key in ("deleted", "completed", "cancelled", "canceled", "merged", "is_draft", "needs_review")
)
_DECLINED_RSVP = " OR ".join(
    f"LOWER(TRIM(COALESCE(json_extract(r.event_json,'$.context.{key}'),''))) IN {_FINISHED}"
    for key in ("rsvp_status", "self_rsvp_status")
)
_EXPLICIT_START = "COALESCE(json_extract(r.event_json,'$.context.start_inferred'),0)=0"
_APPOINTMENT = """LOWER(COALESCE(json_extract(r.event_json,'$.context.calendar_type'),'')) NOT IN ('holiday','birthday')
    AND LOWER(COALESCE(json_extract(r.event_json,'$.context.calendar_kind'),'')) NOT IN ('holiday','birthday')"""


def brief_rows(
    conn: sqlite3.Connection, now: int, *, project: str | None, shareable_only: bool,
    query: str = "",
) -> tuple[str, dict[str, Any]]:
    """Use the same validity and project rules as recall. Keep deadlines separate from TTL."""
    sql, args = _scope(conn, now, days=1, project=project, agent=True)
    # Keep unary `+` so SQLite retains `idx_raw_valid_until` / `idx_raw_meeting_time`
    # instead of pushing `privacy_tier='shareable'` into `candidates` and scanning
    # `idx_raw_active_source_health`.
    shareable = "AND +r.privacy_tier='shareable'" if shareable_only else ""
    match = ""
    if query:
        args["query"] = query
        match = """AND rm_brief_match(:query, r.title,
            CASE WHEN COALESCE(json_extract(r.event_json,'$.context.project_inferred'),0)=0
                 THEN r.project END)"""
    work = """(((a.source >= 'work.' AND a.source < 'work/')
        OR (a.source >= 'dev.' AND a.source < 'dev/')
        OR (a.source >= 'tasks.' AND a.source < 'tasks/'))
        AND a.t_start<=:now AND (
            (a.kind IN ('workflow_run','ci_run')
                AND LOWER(json_extract(r.event_json,'$.context.conclusion'))
                    IN ('failure','timed_out','startup_failure','action_required'))
            OR (a.kind IN ('issue','pull_request','pr','work_item','deployment','release','milestone','task') AND
                 (a.work_lifecycle IN ('blocked','submitted_review')
                  OR a.state IN ('blocked','failed','submitted_review')))
        ))"""
    # Reject known non-actionable states before the per-bucket limit. A
    # blocked task belongs with recent work, even when it also has a due time.
    # Keep independent read limits so a full day of informational entries
    # cannot displace a real appointment or a deadline before ranking.
    free = " OR ".join(
        f"LOWER(TRIM(COALESCE(json_extract(r.event_json,'$.context.{key}'),''))) "
        "IN ('transparent','free','available')"
        for key in ("transparency", "availability", "show_as")
    )
    sql += f""", ranked AS (
        SELECT a.id,r.t_end, CASE WHEN {work} THEN 'work'
                          WHEN a.kind IN ('reminder','task') THEN 'due'
                          WHEN json_extract(r.event_json,'$.context.all_day')=1 THEN 'day'
                          WHEN r.t_end IS NULL OR r.t_end<=a.t_start OR ({free}) THEN 'info'
                          ELSE 'busy' END AS bucket,
               CASE WHEN {work} THEN -a.t_start
                    WHEN a.kind IN ('reminder','task') THEN COALESCE(
                        rm_brief_day_rank(json_extract(r.event_json,'$.context.due_local_date'),
                            json_extract(r.event_json,'$.context.due'),
                            json_extract(r.event_json,'$.context.due_date'),
                            json_extract(r.event_json,'$.context.deadline'),
                            json_extract(r.event_json,'$.context.timezone')),
                        r.t_end,a.t_start)
                    ELSE a.t_start END AS due
        FROM candidates a CROSS JOIN raw_events r ON r.id=a.id
        WHERE (a.deadline IS NULL OR a.deadline>:now) {shareable}
          AND (:project IS NULL OR COALESCE(json_extract(r.event_json,'$.context.project_inferred'),0)=0)
          AND json_type(r.event_json)='object' AND json_type(r.event_json,'$.context')='object'
          AND NOT ({_EXCLUDED_FLAGS}) AND NOT ({_DECLINED_RSVP})
          AND a.work_lifecycle NOT IN {_TERMINAL_LIFECYCLE}
          AND (a.state NOT IN {_FINISHED}
               OR (a.kind IN ('workflow_run','ci_run') AND a.state='completed'))
          AND (
            ((a.source >= 'calendar.' AND a.source < 'calendar/') AND a.kind='calendar_event' AND a.t_start<:horizon
                AND {_APPOINTMENT} AND {_EXPLICIT_START}
                AND (a.t_start>:now OR r.t_end>:now))
            OR (a.kind IN ('reminder','task') AND ((a.source >= 'calendar.' AND a.source < 'calendar/') OR (a.source >= 'tasks.' AND a.source < 'tasks/'))
                AND COALESCE(json_extract(r.event_json,'$.context.has_due_date'),-1)!=0
                AND (json_extract(r.event_json,'$.context.has_due_date')=1
                    OR (r.t_end IS NOT NULL AND (
                        TRIM(json_extract(r.event_json,'$.context.due'))!=''
                        OR TRIM(json_extract(r.event_json,'$.context.due_date'))!=''
                        OR TRIM(json_extract(r.event_json,'$.context.deadline'))!='')))
                AND ((COALESCE(r.t_end,a.t_start)>=:now AND COALESCE(r.t_end,a.t_start)<:horizon)
                    OR (COALESCE(r.t_end,a.t_start) BETWEEN :now-172800000 AND :horizon+86400000
                        AND (json_extract(r.event_json,'$.context.due_all_day')=1
                            OR json_extract(r.event_json,'$.context.due_local_date') IS NOT NULL
                            OR json_extract(r.event_json,'$.context.due_date') GLOB '????-??-??'
                            OR json_extract(r.event_json,'$.context.due') GLOB '????-??-??'
                            OR json_extract(r.event_json,'$.context.deadline') GLOB '????-??-??'))))
            OR {work}
          )
          {match}
    ), ordered AS (
        SELECT *,row_number() OVER sequence AS ordinal,lag(t_end) OVER sequence AS previous_end
        FROM ranked WINDOW sequence AS (PARTITION BY bucket ORDER BY due,id)
    ), collision AS (
        SELECT min(ordinal) AS second FROM ordered WHERE bucket='busy' AND previous_end>due
    ), selected AS (
        SELECT id,bucket,due,row_number() OVER(
            PARTITION BY bucket ORDER BY
                CASE WHEN bucket='busy' AND ordinal IN (second-1,second) THEN 0 ELSE 1 END,
                ordinal
        ) AS position FROM ordered CROSS JOIN collision
    )
    SELECT r.*,s.bucket AS brief_bucket,s.due AS brief_due FROM selected s CROSS JOIN raw_events r ON r.id=s.id
    WHERE s.position<=48 ORDER BY s.due,s.id"""
    return sql, args


def active_counts(conn: sqlite3.Connection, now: int) -> dict[str, int]:
    """Count active live-state items per source using the exact `_scope` index branches.

    Fetches only `(source, kind, col_deadline, event_json)` from the 3 disjoint bounded index
    ranges and parses each candidate's JSON once in Python, avoiding SQLite `MATERIALIZE` +
    `TEMP B-TREE FOR GROUP BY` + repeated `json_extract`/`rm_delivery_label` UDF overhead.
    """
    has_ttl = _has_valid_until_col(conn)
    base_allowed = raw_scope_sql()
    legacy = "valid_until IS NULL AND " if has_ttl else ""
    cal_range = "(source >= 'calendar.' AND source < 'calendar/')"
    mtg_idx_pred = (
        "((source >= 'calendar.' AND source < 'calendar/') "
        "OR (source >= 'meetings.' AND source < 'meetings/'))"
    )
    args = {
        "now": now,
        "horizon": now + 14 * _DAY,
        "calendar_start": now - 30 * _DAY,
        "gh_start": now - 30 * _DAY,
    }
    queries = [
        (
            f"SELECT source, kind, NULL AS col_deadline, event_json FROM raw_events "
            f"WHERE deleted=0 AND {legacy}{mtg_idx_pred} AND {cal_range} "
            f"AND kind NOT IN {_TASK_KINDS} AND t_start BETWEEN :calendar_start AND :horizon "
            f"AND t_end>:now AND {base_allowed}"
        ),
        (
            f"SELECT source, kind, NULL AS col_deadline, event_json FROM raw_events "
            f"WHERE deleted=0 AND {legacy}source='dev.github' AND t_start>=:gh_start "
            f"AND kind IN {_WORK_KINDS} AND {base_allowed}"
        ),
    ]
    if has_ttl:
        queries.insert(
            0,
            (
                f"SELECT source, kind, valid_until AS col_deadline, event_json FROM raw_events "
                f"WHERE deleted=0 AND valid_until IS NOT NULL AND valid_until>:now AND {base_allowed} "
                f"AND (NOT {cal_range} OR kind IN {_TASK_KINDS} OR t_start<=:horizon) "
                f"AND (source!='dev.github' OR kind IN {_WORK_KINDS})"
            ),
        )

    counts: dict[str, int] = {}
    for q in queries:
        for src, kind, col_deadline, ev_raw in conn.execute(q, args):
            if ev_raw is None:
                ev: Any = None
                ctx: dict[str, Any] | None = None
            else:
                try:
                    ev = json.loads(ev_raw, parse_constant=_reject_json_constant)
                except (ValueError, TypeError, RecursionError):
                    continue
                raw_ctx = ev.get("context") if isinstance(ev, dict) else None
                ctx = raw_ctx if isinstance(raw_ctx, dict) else None

            if col_deadline is not None:
                deadline: int | None = int(col_deadline)
            else:
                raw_dl = None
                if isinstance(ev, dict):
                    raw_dl = ev.get("valid_until")
                    if raw_dl is None and ctx is not None:
                        raw_dl = ctx.get("valid_until")
                deadline = _sqlite_cast_int(raw_dl)
            if deadline is not None and deadline <= now:
                continue

            is_delivery = kind in _DELIVERY_KINDS
            d_label = (delivery_stage(kind, ctx) or "") if (is_delivery and ctx is not None) else ""
            if is_delivery and d_label in _DELIVERY_OVERRIDE_STATES:
                state = d_label
            else:
                st_s = _json_str_lower(ctx.get("state")) if ctx is not None else ""
                if st_s in _FINISHED_SET:
                    state = st_s
                else:
                    stu_s = _json_str_lower(ctx.get("status")) if ctx is not None else ""
                    if stu_s in _FINISHED_SET:
                        state = stu_s
                    else:
                        rsvp_s = _json_str_lower(ctx.get("rsvp_status")) if ctx is not None else ""
                        if not rsvp_s and ctx is not None:
                            rsvp_s = _json_str_lower(ctx.get("self_rsvp_status"))
                        state = rsvp_s if rsvp_s in _DECLINED_SET else st_s or stu_s
            if state in _FINISHED_SET:
                continue

            wl = d_label if is_delivery else (_json_str_lower(ctx.get("work_lifecycle")) if ctx is not None else "")
            if wl in _TERMINAL_LIFECYCLE_SET:
                continue

            counts[src] = counts.get(src, 0) + 1
    return counts


def active_page(
    conn: sqlite3.Connection,
    now: int,
    *,
    days: int,
    project: str | None,
    limit: int,
    agent: bool,
    agenda: Agenda | None = None,
) -> list[dict[str, Any]]:
    sql, args = _scope(conn, now, days=days, project=project, agent=agent)
    args["limit"] = min(50, max(1, int(limit)))
    # Keep the same active, authorized set. Filter before ranking and LIMIT so
    # earlier meetings and unrelated work cannot crowd out a requested window.
    if agenda is not None:
        lower, upper = agenda.window
        args["lower"] = lower
        where = "a.source >= 'calendar.' AND a.source < 'calendar/'"
        if agenda.meetings_only:
            where += f" AND a.kind='calendar_event' AND {_APPOINTMENT}"
        if upper is None:
            where += " AND a.t_start>=:lower"
        else:
            args["upper"] = upper
            where += " AND a.t_start<:upper AND (a.t_start>=:lower OR r.t_end>:lower)"
        sql += f""", page AS (
            SELECT a.*, 0 AS priority, a.t_start AS ordering
            FROM active a CROSS JOIN raw_events r ON r.id=a.id
            WHERE {where} AND {_EXPLICIT_START}
              AND NOT ({_EXCLUDED_FLAGS}) AND NOT ({_DECLINED_RSVP})
            ORDER BY a.t_start,a.id LIMIT :limit
        )"""
    else:
        sql += f""", ranked AS (
        SELECT *, CASE
            WHEN (source >= 'calendar.' AND source < 'calendar/') AND kind NOT IN {_TASK_KINDS} AND t_start<=:soon THEN 0
            WHEN deadline<=:soon THEN 1
            WHEN (source >= 'calendar.' AND source < 'calendar/') AND kind NOT IN {_TASK_KINDS} THEN 2
            WHEN deadline IS NOT NULL THEN 3
            ELSE 4 END AS priority
        FROM active
    ), page AS (
        SELECT *, CASE WHEN priority IN (0,2) THEN t_start
                       WHEN priority IN (1,3) THEN deadline ELSE -MAX(updated_at,t_start) END AS ordering
        FROM ranked ORDER BY priority,ordering,id LIMIT :limit
    )"""
    sql += f"""
    SELECT r.id,r.source,r.kind,r.project,r.title,substr(r.body_text,1,240) AS snippet,
           r.t_start,r.t_end,p.deadline AS valid_until,r.locator,r.privacy_tier,
           COALESCE(NULLIF(p.state,''), CASE WHEN (p.source >= 'calendar.' AND p.source < 'calendar/') AND p.kind NOT IN {_TASK_KINDS}
                                            THEN 'upcoming' ELSE 'open' END) AS state,
           NULLIF(p.work_lifecycle,'') AS work_lifecycle
    FROM page p CROSS JOIN raw_events r ON r.id=p.id
    ORDER BY p.priority,p.ordering,p.id"""
    items: list[dict[str, Any]] = []
    for row in conn.execute(sql, args):
        item = dict(row)
        if not item.get("work_lifecycle") and str(item.get("source") or "").startswith(
            _WORK_SOURCE_PREFIXES
        ):
            item["work_lifecycle"] = normalize_work_lifecycle(
                state=item.get("state"),
                kind=item.get("kind"),
            )
        items.append(item)
    return items


def sync_time(last_run: dict[str, Any] | None, now: int, field: str = "at_ms") -> int | None:
    """Ignore corrupt/future timestamps. A failed attempt is never evidence of freshness."""
    try:
        ts = int((last_run or {}).get(field) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return ts if 0 < ts <= now else None
