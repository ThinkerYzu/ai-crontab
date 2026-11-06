"""Script protocol, real process lifecycle, migration, and all four front ends."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError

from ai_crontab import core, mcp_server, model, script, supervisor
from ai_crontab.config import utcnow
from ai_crontab.store import SCHEMA, Store
from ai_crontab.web.app import make_app
from test_mcp_server import call
from test_supervisor import start
from test_web import SAME_SITE


def decision(action="finish", **extra):
    return {"version": 1, "action": action, "reason": "Watched condition changed", **extra}


def emit(value):
    return "printf '%s' " + shlex.quote(json.dumps(value))


def task(cfg, store, source=":", kind="script", prompt="", **kw):
    return core.add_task(store, cfg, f"script-{len(store.list_tasks())}", prompt,
                         "*/5 * * * *", kind=kind, script=source,
                         working_dir=cfg.root, **kw)


@pytest.mark.parametrize("raw", [b"", b" \n\t", b"\r\n"])
def test_empty_output_is_quiet_finish(raw):
    assert script.parse_output(raw, "script")["action"] == "finish"


@pytest.mark.parametrize("value", [
    decision(), decision("disable"),
    decision(notification={"title": "Build passed"}),
    decision(notification={"title": "Done", "body": "Details", "priority": "high"}),
    decision("run_agent", data={"file": "results.json"}),
    decision("run_agent", data=None),
])
def test_valid_decisions(value):
    assert script.parse_output(json.dumps(value).encode(), "script_agent") == value


@pytest.mark.parametrize("raw", [
    b"not JSON", b"[]", b"null", b"{}", b"\xff", b"{} {}",
    b'{"version":1,"action":"finish","reason":"\\ud800"}',
    b'{"version":1,"version":1,"action":"finish","reason":"x"}',
    json.dumps(decision(version=True)).encode(),
    json.dumps(decision(version=2)).encode(),
    json.dumps(decision(reason=" ")).encode(),
    json.dumps(decision(action="unknown")).encode(),
    json.dumps(decision(instructions="do something")).encode(),
    json.dumps(decision(data={})).encode(),
    json.dumps(decision(notification=None)).encode(),
    json.dumps(decision(notification={"title": ""})).encode(),
    json.dumps(decision(notification={"title": "x", "body": 1})).encode(),
    json.dumps(decision(notification={"title": "x", "priority": "urgent"})).encode(),
    json.dumps(decision(notification={"title": "x", "extra": True})).encode(),
    json.dumps(decision("run_agent")).encode(),
    json.dumps(decision("run_agent", data={}, notification={"title": "x"})).encode(),
    json.dumps(decision("run_agent", data=float("nan"))).encode(),
    b'{"version":1,"action":"run_agent","reason":"x","data":1e999}',
])
def test_rejects_invalid_or_contradictory_results(raw):
    with pytest.raises(ValueError):
        script.parse_output(raw, "script_agent")


def test_stdout_limit_counts_bytes_and_includes_whitespace():
    raw = json.dumps(decision()).encode()
    raw += b" " * (script.OUTPUT_LIMIT - len(raw))
    assert script.parse_output(raw, "script")["action"] == "finish"
    with pytest.raises(ValueError, match="16 KiB"):
        script.parse_output(raw + b" ", "script")
    with pytest.raises(ValueError, match="16 KiB"):
        script.parse_output(("é" * (script.OUTPUT_LIMIT // 2 + 1)).encode(), "script")


def test_script_only_cannot_request_an_agent():
    with pytest.raises(ValueError, match="script_agent"):
        script.parse_output(json.dumps(decision("run_agent", data={})).encode(), "script")


@pytest.mark.parametrize("kind", ["script", "script_agent"])
@pytest.mark.parametrize("action", ["empty", "finish", "disable"])
def test_terminal_decisions_never_launch_agent(cfg, store, kind, action):
    source = ":" if action == "empty" else emit(decision(action))
    t = task(cfg, store, source, kind, "crash" if kind == "script_agent" else "")
    run = start(cfg, store, t)
    assert run.state == model.OK
    assert run.script_result["decision"]["action"] == ("finish" if action == "empty" else action)
    assert run.agent_started_at is None
    assert not cfg.transcript_path(t.id, run.id).exists()
    assert store.unread_count() == 0
    current = store.get_task(t.id)
    assert current.enabled == (action != "disable")
    assert (current.next_run is not None) == current.enabled


@pytest.mark.parametrize("action", ["finish", "disable"])
def test_script_notification_matches_inbox_and_is_linked_to_run(cfg, store, action):
    t = task(cfg, store, emit(decision(action, notification={
        "title": "Build passed", "body": "The body", "priority": "high"})))
    run = start(cfg, store, t)
    note, = store.list_notifications()
    assert run.state == model.OK
    assert (note.title, note.body, note.priority) == ("Build passed", "The body", "high")
    assert (note.task_id, note.run_id) == (t.id, run.id)


@pytest.mark.parametrize("source", [
    "printf bad", "printf '\\377'", "exit 7",
    emit(decision("disable", notification={"title": "", "body": "bad"})),
    emit(decision("run_agent", data={}, notification={"title": "forbidden"})),
    "head -c 16385 /dev/zero", "while :; do printf 'too much output'; done",
])
def test_failed_script_notifies_once_and_has_no_decision_effects(cfg, store, source):
    t = task(cfg, store, source, "script_agent", "notify")
    run = start(cfg, store, t)
    assert run.state == model.FAILED
    assert run.agent_started_at is None
    assert run.script_result["error"]
    assert len(run.script_result["stdout"].encode()) <= 3 * script.OUTPUT_LIMIT
    note, = store.list_notifications()
    assert "Script failed" in note.title
    assert note.run_id == run.id
    assert store.get_task(t.id).enabled
    assert store.get_task(t.id).next_run is not None


def test_nonzero_exit_ignores_otherwise_valid_disable_and_notification(cfg, store):
    t = task(cfg, store, emit(decision("disable", notification={"title": "Do not file"})) + "; exit 3")
    run = start(cfg, store, t)
    assert run.exit_code == 3 and run.state == model.FAILED
    note, = store.list_notifications()
    assert note.title != "Do not file"
    assert store.get_task(t.id).enabled


def test_bash_environment_working_directory_and_closed_stdin(cfg, store, monkeypatch):
    monkeypatch.setenv("BASH_ENV", str(cfg.root / "must-not-read"))
    source = '''[[ "$AI_CRONTAB_TASK_ID" == t_* ]] || exit 1
[[ "$AI_CRONTAB_RUN_ID" == r_* ]] || exit 2
[[ "$PWD" == "$AI_CRONTAB_ROOT" ]] || exit 3
read -r line && exit 4
printf 'diagnostic log' >&2
'''
    t = task(cfg, store, source)
    run = start(cfg, store, t)
    assert run.state == model.OK
    assert run.script_result["stderr"] == "diagnostic log"


def test_stderr_is_bounded_without_failing_a_valid_result(cfg, store):
    t = task(cfg, store, "head -c 20000 /dev/zero >&2\n" + emit(decision()))
    run = start(cfg, store, t)
    assert run.state == model.OK
    assert len(run.script_result["stderr"]) == script.OUTPUT_LIMIT
    assert run.script_result["stderr_truncated"]


def test_conditional_agent_gets_data_previous_handoff_and_fresh_budget(cfg, store):
    data_file = cfg.root / "large.json"
    data_file.write_text("FILE CONTENT MUST NOT BE EXPANDED")
    t = task(cfg, store,
             "sleep 0.3\n" + emit(decision("run_agent", data={"file": str(data_file), "changed": 2})),
             "script_agent", "echo", time_limit_sec=3)
    core.write_handoff(cfg, t.id, "previous agent notes")
    run = start(cfg, store, t)
    assert run.state == model.OK
    assert "Current-run script data" in run.summary
    assert str(data_file) in run.summary
    assert "previous agent notes" in run.summary
    assert "FILE CONTENT MUST NOT BE EXPANDED" not in run.summary
    assert (run.agent_deadline - run.agent_started_at).total_seconds() == 3
    assert run.agent_started_at > run.started_at + timedelta(seconds=0.2)
    assert core.read_handoff(cfg, t.id) == "previous agent notes"
    assert store.unread_count() == 0
    # This run's script output is not persisted into the next agent-only run.
    core.modify_task(store, cfg, t.id, kind="agent")
    following = start(cfg, store, store.get_task(t.id))
    assert "Current-run script data" not in following.summary


def test_conditional_agent_can_be_unlimited_and_failure_remains_silent(cfg, store):
    t = task(cfg, store, emit(decision("run_agent", data=None)),
             "script_agent", "crash", time_limit_sec=0)
    run = start(cfg, store, t)
    assert run.state == model.FAILED
    assert run.script_result["state"] == model.OK
    assert run.agent_started_at is not None and run.agent_deadline is None
    assert store.unread_count() == 0


def _running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.parametrize("wait", [True, False])
def test_descendants_are_cleaned_on_timeout_and_normal_completion(cfg, store, monkeypatch, wait):
    monkeypatch.setattr(script, "SCRIPT_TIME_LIMIT_SEC", 0.3)
    marker = cfg.root / "child.pid"
    source = f"(trap '' TERM; sleep 120) &\nprintf '%s' $! > {shlex.quote(str(marker))}\n"
    if wait:
        source += "wait\n"
    t = task(cfg, store, source, "script_agent", "notify")
    rid = store.claim_run(t.id, utcnow())
    before = time.monotonic()
    supervisor.supervise(cfg, store, rid)
    run = store.get_run(rid)
    assert time.monotonic() - before < 4
    assert run.state == (model.TIMEOUT if wait else model.OK)
    assert run.agent_started_at is None
    pid = int(marker.read_text())
    until = time.monotonic() + 2
    while _running(pid) and time.monotonic() < until:
        time.sleep(0.02)
    assert not _running(pid)
    assert store.unread_count() == (1 if wait else 0)


def test_script_launch_failure_notifies(cfg, store):
    t = task(cfg, store)
    core.modify_task(store, cfg, t.id, working_dir=str(cfg.root / "missing"))
    run = start(cfg, store, store.get_task(t.id))
    assert run.state == model.FAILED
    assert "FileNotFoundError" in run.error
    assert store.unread_count() == 1


def test_stage_and_terminal_effects_rollback_together(cfg, store, monkeypatch):
    t = task(cfg, store, emit(decision("disable", notification={"title": "x"})))
    rid = store.claim_run(t.id, utcnow())
    def fail(*a, **kw):
        raise RuntimeError("simulated write failure")
    monkeypatch.setattr(store, "finish_run", fail)
    with pytest.raises(RuntimeError, match="simulated"):
        supervisor.supervise(cfg, store, rid)
    assert store.get_task(t.id).enabled
    assert store.unread_count() == 0
    assert store.get_run(rid).script_result["decision"]["action"] == "disable"


def test_schema_v1_migrates_existing_task_run_and_notification_atomically(tmp_path):
    db = tmp_path / "legacy.db"
    now = utcnow().isoformat()
    with sqlite3.connect(db) as conn:
        conn.executescript(SCHEMA)
        assert "kind" not in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
        conn.execute("INSERT INTO meta VALUES('schema_version','1')")
        conn.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("t_old", "legacy", "quiet", "cron", "0 9 * * *", str(tmp_path),
                      0, 1, now, "user", now, now))
        conn.execute("INSERT INTO runs(id,task_id,state,started_at) VALUES(?,?,?,?)",
                     ("r_old", "t_old", "ok", now))
        conn.execute("INSERT INTO notifications(task_id,title,created_at) VALUES(?,?,?)",
                     ("t_old", "Keep me", now))
    def check(_):
        with Store(db) as s:
            assert s.get_task("t_old").kind == "agent"
            assert s.get_task("t_old").script == ""
            assert s.get_task("t_old").time_limit_sec == 0
            assert s.get_run("r_old").script_result is None
            assert s.list_notifications()[0].title == "Keep me"
            assert s.get_meta("schema_version") == "2"
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(check, range(6)))


def test_newer_schema_version_is_rejected_without_overwriting_it(cfg, store):
    store.set_meta("schema_version", "99")
    with pytest.raises(ValueError, match="unsupported"):
        Store(cfg.db_path)
    assert store.get_meta("schema_version") == "99"


@pytest.mark.parametrize("kind,prompt,source", [
    ("bogus", "quiet", ":"),
    ("script", "", ""), ("script_agent", "", ":"),
])
def test_core_rejects_invalid_configuration_without_writes(cfg, store, kind, prompt, source):
    with pytest.raises(ValueError):
        task(cfg, store, source, kind, prompt)
    assert store.list_tasks() == []


def test_mcp_can_create_modify_and_list_script_tasks(cfg, store):
    parent = task(cfg, store)
    rid = store.claim_run(parent.id, utcnow())
    server = mcp_server.build_server(cfg, parent.id, rid)
    created = call(server, "ai_crontab_add_task", name="from-mcp", prompt="", schedule="@daily",
                   kind="script", script=":")["task"]
    assert created["kind"] == "script" and created["script"] == ":"
    changed = call(server, "ai_crontab_modify_task", task=created["id"],
                   kind="script_agent", prompt="quiet", script=emit(decision()))["task"]
    assert changed["kind"] == "script_agent"
    listed = call(server, "ai_crontab_list_tasks")["tasks"]
    assert any(t["id"] == changed["id"] and t["script"] == changed["script"] for t in listed)
    with pytest.raises(ToolError):
        call(server, "ai_crontab_modify_task", task=created["id"], script="")
    assert store.get_task(created["id"]).script == changed["script"]


def test_mcp_uses_agent_deadline_instead_of_whole_run_age(cfg, store):
    t = task(cfg, store, kind="script_agent", prompt="quiet")
    rid = store.claim_run(t.id, utcnow() - timedelta(minutes=8))
    now = utcnow()
    store.start_agent(rid, now, now + timedelta(seconds=100))
    server = mcp_server.build_server(cfg, t.id, rid)
    assert 95 <= call(server, "ai_crontab_time_left")["time_left_sec"] <= 100


def test_cli_can_create_edit_show_and_read_stage_history(cfg, store):
    def cli(*args):
        return subprocess.run([sys.executable, "-m", "ai_crontab", "--root", str(cfg.root), *args],
                              capture_output=True, text=True, timeout=10)
    assert cli("add", "--name", "cli-script", "--schedule", "@daily",
               "--kind", "script", "--script", ":").returncode == 0
    created = store.find_task("cli-script")
    assert created.kind == "script" and created.prompt == ""
    assert "script limit 600s" in cli("show", created.id).stdout
    assert cli("modify", created.id, "--script", emit(decision())).returncode == 0
    run = start(cfg, store, store.get_task(created.id))
    history = cli("history", created.id).stdout
    assert "action=finish" in history and "agent=skipped" in history
    assert "Watched condition changed" in history and run.id in history
    assert cli("modify", created.id, "--script", "").returncode == 1


def test_web_forms_create_edit_and_render_script_evidence(cfg, store):
    with TestClient(make_app(root=cfg.root), base_url="http://127.0.0.1:8474") as client:
        assert 'name="script"' in client.get("/").text
        assert client.get("/script-contract").status_code == 200
        created = client.post("/tasks/new", headers=SAME_SITE, data={
            "name": "web-script", "schedule": "@daily", "kind": "script", "script": ":"})
        assert created.status_code == 200
        t = store.find_task("web-script")
        changed = client.post(f"/tasks/{t.id}", headers=SAME_SITE, data={
            "kind": "script_agent", "prompt": "echo", "script": emit(decision())})
        assert changed.status_code == 200
        run = start(cfg, store, store.get_task(t.id))
        page = client.get(f"/runs/{run.id}")
        assert page.status_code == 200
        assert "Script stage" in page.text and "Agent skipped" in page.text
        assert "Watched condition changed" in page.text
        assert "agent was killed" not in page.text.lower()
        invalid = client.post(f"/tasks/{t.id}", headers=SAME_SITE, data={"script": ""})
        assert invalid.status_code == 400
        assert store.get_task(t.id).script
        escaped = client.post(f"/tasks/{t.id}", headers=SAME_SITE,
                              data={"script": "# <script>bad()</script>"})
        assert escaped.status_code == 200
        assert "&lt;script&gt;" in client.get(f"/tasks/{t.id}").text


def test_original_python_positional_signature_and_modify_still_work(cfg, store):
    now = utcnow()
    # Every original argument, including created_by and now, stays in place.
    created = core.add_task(store, cfg, "legacy-call", "quiet", "@daily",
                            str(cfg.root), 12, "user", now)
    assert created.kind == "agent" and created.script == ""
    assert created.time_limit_sec == 12 and created.created_at == now
    changed = core.modify_task(store, cfg, created.id, now, prompt="echo")
    assert changed.prompt == "echo" and changed.kind == "agent"
    run = start(cfg, store, changed)
    assert run.state == model.OK and run.script_result is None


def test_original_python_api_accepts_existing_empty_prompt_tasks(cfg, store):
    # Empty prompts were accepted by the old Python API. They must remain
    # editable and disableable after migration even if new front ends require one.
    created = core.add_task(store, cfg, "legacy-empty", "", "@daily")
    core.modify_task(store, cfg, created.id, enabled=False)
    assert not store.get_task(created.id).enabled


def test_original_mcp_argument_schema_still_accepts_old_calls(cfg, store):
    parent = core.add_task(store, cfg, "legacy-parent", "quiet", "@daily")
    rid = store.claim_run(parent.id, utcnow())
    server = mcp_server.build_server(cfg, parent.id, rid)
    created = call(server, "ai_crontab_add_task", name="old-mcp", prompt="quiet",
                   schedule="@daily", working_dir=str(cfg.root), time_limit_sec=12)["task"]
    assert created["kind"] == "agent" and created["script"] == ""
    changed = call(server, "ai_crontab_modify_task", task=created["id"], prompt="echo")["task"]
    assert changed["prompt"] == "echo" and changed["kind"] == "agent"


def test_original_cli_arguments_still_create_an_agent_task(cfg, store):
    result = subprocess.run(
        [sys.executable, "-m", "ai_crontab", "--root", str(cfg.root), "add",
         "--name", "old-cli", "--prompt", "quiet", "--schedule", "@daily",
         "--dir", str(cfg.root), "--time-limit", "12"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    created = store.find_task("old-cli")
    assert created.kind == "agent" and created.script == "" and created.time_limit_sec == 12


def test_migration_tolerates_version_marker_rewritten_by_old_front_end(cfg, store):
    t = task(cfg, store)
    store.set_meta("schema_version", "1")
    with Store(cfg.db_path) as reopened:
        assert reopened.get_meta("schema_version") == "2"
        assert reopened.get_task(t.id).kind == "script"
        assert reopened.get_task(t.id).script == ":"


def test_tick_dispatches_script_and_uses_existing_overlap_and_schedule_rules(cfg, store):
    from ai_crontab import tick
    t = task(cfg, store, "sleep 0.2\n" + emit(decision()))
    t.next_run = utcnow() - timedelta(seconds=1)
    store.update_task(t)
    ids = tick.tick(cfg, store)
    assert len(ids) == 1
    assert tick.tick(cfg, store) == []
    deadline = time.monotonic() + 10
    while store.get_run(ids[0]).state == model.ACTIVE and time.monotonic() < deadline:
        time.sleep(0.05)
    finished = store.get_run(ids[0])
    assert finished.state == model.OK
    assert finished.script_result["decision"]["action"] == "finish"
    assert finished.agent_started_at is None
    assert len(store.run_history(t.id)) == 1
    assert store.get_task(t.id).next_run > utcnow()


def test_one_time_script_retires_with_existing_semantics(cfg, store, soon):
    t = core.add_task(store, cfg, "once-script", "", soon, kind="script", script=":")
    run = start(cfg, store, t)
    assert run.state == model.OK
    assert store.get_task(t.id).next_run is None
    assert store.get_task(t.id).enabled
