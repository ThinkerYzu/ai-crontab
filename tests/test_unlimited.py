"""Explicitly unlimited tasks keep lifecycle handling without deadline enforcement."""

import subprocess
import sys
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from ai_crontab import core, mcp_server, model, prompt, supervisor
from ai_crontab.config import utcnow
from test_mcp_server import call
from test_supervisor import start


def test_zero_is_preserved_when_adding_and_modifying(cfg, store, make_task):
    unlimited = make_task(time_limit_sec=0)
    assert store.get_task(unlimited.id).time_limit_sec == 0
    limited = make_task()
    assert limited.time_limit_sec == cfg.time_limit_sec
    core.modify_task(store, cfg, limited.id, time_limit_sec=0)
    assert store.get_task(limited.id).time_limit_sec == 0
    core.modify_task(store, cfg, limited.id, time_limit_sec=10)
    assert store.get_task(limited.id).time_limit_sec == 10


def test_negative_limit_is_rejected_without_mutating_task(cfg, store, make_task):
    with pytest.raises(ValueError, match='nonnegative'):
        make_task(time_limit_sec=-1)
    task = make_task()
    with pytest.raises(ValueError, match='nonnegative'):
        core.modify_task(store, cfg, task.id, time_limit_sec=-1)
    assert store.get_task(task.id).time_limit_sec == cfg.time_limit_sec


def test_unlimited_prompt_has_no_deadline_or_warning(cfg, make_task):
    task = make_task(time_limit_sec=0)
    opening = prompt.build(cfg, task, utcnow(), None)
    assert 'no scheduler time limit' in opening
    assert 'will be stopped at' not in opening
    assert 'told to wrap up' not in opening


def test_unlimited_wait_neither_warns_nor_kills_after_elapsed_days(cfg, monkeypatch):
    statuses = iter([None, None, None, 0])
    process = SimpleNamespace(poll=lambda: next(statuses))
    reader = SimpleNamespace(finished=Event())
    now = utcnow()
    times = iter([now, now + timedelta(days=1), now + timedelta(days=5)])
    monkeypatch.setattr(supervisor, 'utcnow', lambda: next(times))
    monkeypatch.setattr(supervisor.time, 'sleep', lambda _: None)
    def unexpected(*args):
        pytest.fail('unlimited task was warned or killed')
    monkeypatch.setattr(supervisor, '_send', unexpected)
    monkeypatch.setattr(supervisor, '_kill', unexpected)
    assert supervisor._wait(cfg, process, reader, None, None) == (model.OK, 0, None)


def test_unlimited_finished_agent_exits_and_records_success(cfg, store, make_task):
    task = make_task('lingerer', time_limit_sec=0)
    run = start(cfg, store, task)
    assert run.state == model.OK
    assert run.ended_at is not None


def test_mcp_reports_no_remaining_deadline_and_can_remove_limit(cfg, store, make_task):
    task = make_task()
    run_id = store.claim_run(task.id, utcnow() - timedelta(days=1))
    server = mcp_server.build_server(cfg, task.id, run_id)
    call(server, 'ai_crontab_modify_task', task=task.id, time_limit_sec=0)
    assert call(server, 'ai_crontab_time_left')['time_left_sec'] is None
    assert store.get_task(task.id).time_limit_sec == 0


def test_cli_sets_and_displays_unlimited(cfg, store, make_task):
    task = make_task()
    changed = subprocess.run(
        [sys.executable, '-m', 'ai_crontab', '--root', str(cfg.root),
         'modify', task.id, '--time-limit', '0'], capture_output=True, text=True,
    )
    assert changed.returncode == 0, changed.stderr
    shown = subprocess.check_output(
        [sys.executable, '-m', 'ai_crontab', '--root', str(cfg.root), 'show', task.id],
        text=True,
    )
    assert 'time limit   unlimited' in shown


def test_web_shows_unlimited_task_and_active_run(cfg, store, make_task):
    from fastapi.testclient import TestClient
    from ai_crontab.web.app import make_app
    task = make_task(time_limit_sec=0)
    run_id = store.claim_run(task.id, utcnow())
    with TestClient(make_app(root=cfg.root), base_url="http://127.0.0.1:8474") as client:
        detail = client.get(f'/tasks/{task.id}')
        assert detail.status_code == 200
        assert 'Unlimited' in detail.text
        running = client.get(f'/runs/{run_id}')
        assert running.status_code == 200
        assert '(unlimited)' in running.text
