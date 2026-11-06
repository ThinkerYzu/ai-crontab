"""The pages, the one JSON route the dashboard polls, and the routes that write.

Every handler opens the store for its own request and closes it again. None of
them decides anything: what a task is, when it next runs, what a run cost and
what adding one means are all answered by `core`, `tick` and `store`, the way
the CLI answers them.

The writing half is guarded before it is routed, in `app.guard`. Read that
before adding a route here.
"""

import hashlib

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import config as config_module
from .. import core
from .. import tick as tick_module
from ..core import TaskNotFound
from ..model import ACTIVE, OK, ONCE, from_iso, to_iso
from . import transcript as transcript_module

router = APIRouter()

# How far past its expected interval a tick may be before the dashboard calls
# the scheduler late. Two intervals rather than one: a tick that lands a few
# seconds after the cron minute is normal, and a health light that cries wolf
# every other page load teaches you to ignore it.
LATE_AFTER_INTERVALS = 2


@router.get("/script-contract", response_class=HTMLResponse)
def script_contract(request: Request):
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        return _render(request, "script-contract.html", cfg,
                       {"unread": store.unread_count()})


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        state = _schedule_state(
            store, cfg,
            show_inactive=(request.query_params.get("inactive") == "1"
                           or request.query_params.get("completed") == "1"))
        return _render(request, "dashboard.html", cfg,
                       {**state, "signature": _signature(state)})


@router.get("/tasks/{ref}", response_class=HTMLResponse)
def task_page(request: Request, ref: str):
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        task = _resolve(store, ref)
        return _render(request, "task.html", cfg, {
            "task": task,
            "view": _task_view(store, cfg, task),
            "handoff": core.read_handoff(cfg, task.id),
            "runs": [_run_view(cfg, r) for r in store.run_history(task.id, 25)],
            "unread": store.unread_count(),
        })


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(request: Request, run_id: str):
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"no run {run_id}")
        task = store.get_task(run.task_id)
        parsed = transcript_module.read(cfg.transcript_path(run.task_id, run.id))
        return _render(request, "run.html", cfg, {
            "run": run,
            "view": _run_view(cfg, run),
            "task": task,
            "transcript": parsed,
            "live": run.state == ACTIVE,
            "stage_signature": _stage_signature(run),
            "unread": store.unread_count(),
        })


@router.get("/inbox", response_class=HTMLResponse)
def inbox(request: Request):
    cfg = load_config(request)
    show_all = request.query_params.get("all") is not None
    with core.open_store(cfg) as store:
        notes = store.list_notifications(unread_only=not show_all, limit=200)
        return _render(request, "inbox.html", cfg, {
            "notes": [_note_view(store, cfg, n) for n in notes],
            "show_all": show_all,
            "unread": store.unread_count(),
        })


@router.get("/api/inbox-state")
def inbox_state(request: Request):
    """The tab indicator keeps polling even when the page itself is idle."""
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        unread = store.unread_count()
    return JSONResponse({"unread": unread}, headers={"Cache-Control": "no-store"})


@router.get("/api/state")
def api_state(request: Request):
    """The schedule page as JSON, for the poll that keeps it current.

    Deliberately the same numbers the page renders and nothing more: this is a
    refresh channel, not an API for programs. A program has the library.

    `signature` is what the poll actually reads. Everything beside it is here
    so that a person can see what the page is comparing.
    """
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        state = _schedule_state(
            store, cfg,
            show_inactive=(request.query_params.get("inactive") == "1"
                           or request.query_params.get("completed") == "1"))
        return JSONResponse({
            "signature": _signature(state),
            "unread": state["unread"],
            "active": [
                {
                    "run": r.id,
                    "task": r.task_id,
                    "started": _iso_local(cfg, r.started_at),
                }
                for r in state["active"]
            ],
            "tasks": [
                {
                    "id": v["task"].id,
                    "name": v["task"].name,
                    "enabled": v["task"].enabled,
                    "next_run": _iso_local(cfg, v["task"].next_run),
                }
                for v in state["tasks"]
            ],
            "health": {
                "state": state["health"]["state"],
                "last_tick": _iso_local(cfg, state["health"]["last_tick"]),
            },
        })


@router.get("/runs/{run_id}/rows")
def run_rows(request: Request, run_id: str, start: int = 0):
    """The turns of a run past the ones the caller already has, rendered.

    The tail a run's page polls while the agent is still working. `start` is
    how many rows that page is showing; the reply carries the ones after it as
    the same HTML the page would have been served with, because a browser that
    built its own rows would be a second description of what a turn looks like
    ([D26](SPEC.md#resolved-decisions)).

    Paging by row index is sound only because rows are append-only, and they
    are for the reason the reader was written: a line it cannot parse yields no
    row at all. The half-written last line of a file being appended to right
    now becomes a row when the rest of it lands, and never rewrites one already
    sent.

    `active` is read from the run's row rather than from the transcript,
    because a run killed at its limit never writes the `result` event that
    would otherwise mark the end.
    """
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"no run {run_id}")
        parsed = transcript_module.read(cfg.transcript_path(run.task_id, run.id))
    rows = parsed.rows[max(start, 0):]
    template = request.app.state.templates.env.get_template("_rows.html")
    return JSONResponse({
        "html": template.render(rows=rows) if rows else "",
        "count": len(parsed.rows),
        "state": run.state,
        "active": run.state == ACTIVE,
        "stage_signature": _stage_signature(run),
    })


def _stage_signature(run):
    stage = run.script_result or {}
    return "|".join([stage.get("started_at") or "", stage.get("ended_at") or "",
                     to_iso(run.agent_started_at) or ""])


def _schedule_state(store, cfg, show_inactive=False):
    """Everything the schedule page shows, gathered once.

    The page is rendered from this and `/api/state` serialises it, so the poll
    that decides the page is out of date is comparing against the numbers the
    page was built from. Two queries meant to agree, with nothing making them,
    is how a live view starts contradicting the page under it.
    """
    tasks = [_task_view(store, cfg, t) for t in store.list_tasks()]
    if not show_inactive:
        tasks = [v for v in tasks if v["task"].enabled and not (
            v["task"].schedule_kind == ONCE
            and v["task"].next_run is None
            and v["last_run"] is not None
            and v["last_run"]["run"].state == OK
        )]
    return {
        "show_inactive": show_inactive,
        "tasks": tasks,
        "active": store.active_runs(),
        "unread": store.unread_count(),
        "health": _health(store, cfg),
    }


def _signature(state):
    """A short string that changes when anything on the schedule page changes.

    The page carries the signature it was rendered with and the poll refreshes
    it when the server answers with a different one. That is cheaper than
    diffing the page, and it means a column added below is covered by adding
    its field here rather than by writing a second comparison of its own.

    Elapsed time is deliberately not part of it. A run in flight would then
    change the signature every second and refresh the page out from under
    whoever was reading it; the clock beside a running run is drawn by the
    browser instead.
    """
    parts = [state["health"]["state"], to_iso(state["health"]["last_tick"]),
             str(state["unread"])]
    parts += [run.id for run in state["active"]]
    for view in state["tasks"]:
        task, last = view["task"], view["last_run"]
        parts += [task.id, task.name, task.schedule, str(task.enabled),
                  to_iso(task.next_run),
                  last["run"].id + last["run"].state if last else "-"]
    joined = "\x1f".join(part or "" for part in parts)
    return hashlib.sha1(joined.encode()).hexdigest()[:16]


def load_config(request):
    """The current config, re-read from disk for this one request.

    Per request, not per process: a tick exits in milliseconds but this server
    may be up for a week, and an edit to config.toml that did nothing until a
    restart would be a puzzle rather than a setting.
    """
    return config_module.load(request.app.state.config_root)


def _render(request, template, cfg, context):
    context = {"request": request, "cfg": cfg, **context}
    return request.app.state.templates.TemplateResponse(request, template, context)


def _resolve(store, ref):
    """The task a URL names, as a 404 rather than an exception page."""
    try:
        return core.resolve(store, ref)
    except TaskNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _health(store, cfg):
    """Whether the scheduler itself is alive, and when it last proved it.

    The tick records `last_tick` in the store, so this reads what the scheduler
    wrote rather than the `last-tick` file the cron line maintains: one source,
    and it cannot disagree with itself.

    Lateness is a guess, and says so. ai-crontab does not know how often cron
    runs it, because the user owns that line, so it compares against the
    configured `tick_interval_sec`. "unknown" is the honest answer before the
    first tick of a new install, and is not a fault.
    """
    raw = store.get_meta("last_tick")
    last = from_iso(raw) if raw else None
    if last is None:
        return {"state": "unknown", "last_tick": None, "ago_sec": None}
    ago = (config_module.utcnow() - last).total_seconds()
    late = cfg.tick_interval_sec * LATE_AFTER_INTERVALS
    return {
        "state": "late" if ago > late else "ok",
        "last_tick": last,
        "ago_sec": int(ago),
    }


def _task_view(store, cfg, task):
    """The parts of a task a page shows that are not fields on the task."""
    runs = store.run_history(task.id, 1)
    return {
        "task": task,
        "next_run": _local(cfg, task.next_run),
        "last_run": _run_view(cfg, runs[0]) if runs else None,
        "state": "disabled" if not task.enabled else "on schedule",
    }


def _run_view(cfg, run):
    """One run as a row: when it started, how long it took, how it ended."""
    took = None
    if run.ended_at:
        took = int((run.ended_at - run.started_at).total_seconds())
    return {
        "run": run,
        "started": _local(cfg, run.started_at),
        "took_sec": took,
        "cost": run.cost_usd,
    }


def _note_view(store, cfg, note):
    task = store.get_task(note.task_id)
    return {
        "note": note,
        "task_name": task.name if task else note.task_id,
        "created": _local(cfg, note.created_at),
    }


def _local(cfg, when):
    """A stored UTC time in the zone the user reads schedules in."""
    return when.astimezone(cfg.tz) if when else None


def _iso_local(cfg, when):
    """The same instant as text, for the JSON route, which cannot take a datetime."""
    local = _local(cfg, when)
    return local.isoformat() if local else None


# -- the routes that write ----------------------------------------------
#
# Every one of these is a call into `core` or `tick` with the form decoded in
# front of it, so what the browser can do to a task is exactly what the CLI can
# do to it. None of them decides anything the other doors do not.
#
# They answer with JSON rather than a redirect because the guard requires a
# header an HTML form cannot set, so the page posts with `fetch` and follows
# the `redirect` itself. See `static/app.js`.


@router.post("/tasks/new")
async def create_task(request: Request):
    cfg = load_config(request)
    form = await request.form()
    with core.open_store(cfg) as store:
        task = core.add_task(
            store, cfg,
            name=_required(form, "name"),
            prompt=((_field(form, "prompt") or "") if _field(form, "kind") == "script"
                    else _required(form, "prompt")),
            schedule_text=_required(form, "schedule"),
            working_dir=_field(form, "working_dir"),
            time_limit_sec=_int_field(form, "time_limit_sec"),
            kind=_field(form, "kind") or "agent",
            script=form.get("script", ""),
        )
    return _answer(f"/tasks/{task.id}", f"added {task.name}")


@router.post("/tasks/{ref}")
async def edit_task(request: Request, ref: str):
    """Change whatever fields the form carried, and nothing else.

    A form that submits only `enabled` is the enable and disable buttons; one
    that submits the whole task is the edit form. `core.modify_task` touches
    only the keys it is given, so both are the same route.

    A field left blank is left alone rather than written as blank. There is no
    task worth having with no prompt, and a form that cleared one by being
    submitted half-filled would be a bad way to find that out.
    """
    cfg = load_config(request)
    form = await request.form()
    changes = {name: _field(form, name)
               for name in ("name", "prompt", "schedule", "working_dir", "kind")
               if _field(form, name) is not None}
    if _field(form, "time_limit_sec") is not None:
        changes["time_limit_sec"] = _int_field(form, "time_limit_sec")
    if "enabled" in form:
        changes["enabled"] = _field(form, "enabled") == "true"
    if "script" in form:
        changes["script"] = form["script"]
    if "prompt" in form and _field(form, "kind") == "script":
        changes["prompt"] = form["prompt"]

    with core.open_store(cfg) as store:
        task = core.modify_task(store, cfg, _resolve(store, ref).id, **changes)
    return _answer(f"/tasks/{task.id}", "saved")


@router.post("/tasks/{ref}/delete")
async def delete_task(request: Request, ref: str):
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        task = core.remove_task(store, cfg, _resolve(store, ref).id)
    return _answer("/", f"removed {task.name}")


@router.post("/tasks/{ref}/run")
async def run_task_now(request: Request, ref: str):
    """Start a run this instant, by the same path the tick uses.

    `tick.run_now` builds the child's environment from the config rather than
    passing on this server's own, which is what makes this the run cron would
    have started ([Decision 11](DESIGN.md)). A `None` means the task already
    has a run in flight, which is the overlap rule doing its job rather than an
    error worth a stack trace.
    """
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        task = _resolve(store, ref)
        run_id = tick_module.run_now(cfg, store, task.id)
    if run_id is None:
        raise HTTPException(status_code=409, detail="already running")
    return _answer(f"/runs/{run_id}", f"started {run_id}")


@router.post("/inbox")
async def mark_whole_inbox_read(request: Request):
    cfg = load_config(request)
    with core.open_store(cfg) as store:
        marked = store.mark_all_read(config_module.utcnow())
    return _answer("/inbox", f"{marked} marked read")


@router.post("/inbox/{note_id}")
async def change_notification(request: Request, note_id: int):
    """Mark one notification read, or delete it.

    Nothing here writes a notification: only a run does that, through the MCP
    tools. The inbox is yours to clear, not to fill.

    Marking an already-read notification read is a success, not a 404. Two
    tabs open on the same inbox is an ordinary way to arrive here twice, and
    the second arrival has nothing to complain about.
    """
    cfg = load_config(request)
    form = await request.form()
    action = _field(form, "action") or "read"
    if action not in ("read", "delete"):
        raise HTTPException(status_code=400, detail=f"no such action {action!r}")
    with core.open_store(cfg) as store:
        if store.get_notification(note_id) is None:
            raise HTTPException(status_code=404,
                                detail=f"no notification {note_id}")
        if action == "delete":
            store.delete_notification(note_id)
        else:
            store.mark_read(note_id, config_module.utcnow())
    return _answer("/inbox", "deleted" if action == "delete" else "marked read")


def _answer(where, message):
    """The reply to a write: where the page should go next, and what to say."""
    return JSONResponse({"redirect": where, "message": message})


def _field(form, name):
    """One form field, with blank treated as absent.

    A text input the user left alone arrives as an empty string, and passing
    that on would blank the stored value rather than leave it alone.
    """
    value = form.get(name)
    value = value.strip() if isinstance(value, str) else value
    return value or None


def _required(form, name):
    value = _field(form, name)
    if value is None:
        raise HTTPException(status_code=400, detail=f"{name} is required")
    return value


def _int_field(form, name):
    value = _field(form, name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        raise HTTPException(status_code=400,
                            detail=f"{name} must be a number") from None
