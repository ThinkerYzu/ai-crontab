"""The status command, and the health the CLI and the web share."""

from datetime import timedelta

from ai_crontab import cli, config, core


def status(cfg, capsys):
    assert cli.main(["--root", str(cfg.root), "status"]) == 0
    return capsys.readouterr().out


def test_a_fresh_installation_says_so(cfg, capsys):
    out = status(cfg, capsys)
    assert "tasks        0 (0 scheduled, 0 disabled, 0 retired)" in out
    assert "active runs  0" in out
    assert "unread       0" in out
    assert "scheduler    no tick recorded yet" in out
    assert "next run" not in out


def test_tasks_are_counted_by_what_they_will_do(cfg, store, make_task, capsys):
    now = config.utcnow()
    make_task("quiet", name="on")
    make_task("quiet", name="off")
    core.modify_task(store, cfg, "off", enabled=False)
    make_task("quiet", name="done", schedule=(now - timedelta(hours=2)).isoformat())
    out = status(cfg, capsys)
    assert "tasks        3 (1 scheduled, 1 disabled, 1 retired)" in out


def test_the_next_run_is_the_soonest_scheduled_task(cfg, make_task, capsys):
    now = config.utcnow()
    make_task("quiet", name="later", schedule=(now + timedelta(hours=2)).isoformat())
    make_task("quiet", name="sooner", schedule=(now + timedelta(minutes=2)).isoformat())
    assert "next run     sooner" in status(cfg, capsys)


def test_a_disabled_task_is_not_the_next_run(cfg, store, make_task, capsys):
    now = config.utcnow()
    make_task("quiet", name="paused", schedule=(now + timedelta(minutes=1)).isoformat())
    core.modify_task(store, cfg, "paused", enabled=False)
    make_task("quiet", name="armed", schedule=(now + timedelta(hours=1)).isoformat())
    assert "next run     armed" in status(cfg, capsys)


def test_active_runs_are_counted(cfg, store, make_task, capsys):
    task = make_task("quiet")
    store.claim_run(task.id, config.utcnow() - timedelta(seconds=30))
    assert "active runs  1" in status(cfg, capsys)


def test_unread_notifications_are_counted(cfg, store, make_task, capsys):
    task = make_task("quiet")
    core.notify(store, task.id, None, "something needs you")
    assert "unread       1" in status(cfg, capsys)


def test_a_recent_tick_is_ok(cfg, store, capsys):
    store.set_meta("last_tick", (config.utcnow() - timedelta(seconds=42)).isoformat())
    out = status(cfg, capsys)
    assert "scheduler    ok" in out
    assert "last tick 42s ago" in out
    assert f"cron every {cfg.tick_interval_sec}s" in out


def test_a_stale_tick_is_late(cfg, store, capsys):
    late = config.utcnow() - timedelta(seconds=cfg.tick_interval_sec * 3)
    store.set_meta("last_tick", late.isoformat())
    assert "scheduler    late" in status(cfg, capsys)


def test_health_is_ok_until_two_intervals_have_passed(cfg, store):
    """The edge the web header's light was calibrated to, now shared."""
    now = config.utcnow()
    edge = now - timedelta(seconds=cfg.tick_interval_sec * core.LATE_AFTER_INTERVALS)
    store.set_meta("last_tick", edge.isoformat())
    assert core.health(store, cfg, now=now)["state"] == "ok"
    store.set_meta("last_tick", (edge - timedelta(seconds=1)).isoformat())
    assert core.health(store, cfg, now=now)["state"] == "late"


def test_history_refuses_a_limit_below_one(cfg, store, make_task, capsys):
    """`-n 0` printed "no runs yet" and `-n -1` became SQLite LIMIT -1, which
    returns every run ever recorded rather than the last minus one."""
    task = make_task("quiet")
    now = config.utcnow()
    for days in range(3):
        run_id = store.claim_run(task.id, now - timedelta(days=days))
        store.finish_run(run_id, "ok", now - timedelta(days=days))

    for bad in ("0", "-1"):
        try:
            cli.main(["--root", str(cfg.root), "history", task.name, "-n", bad])
        except SystemExit as exited:
            assert exited.code == 2
        else:
            raise AssertionError(f"-n {bad} must be refused")
        assert "must be at least 1" in capsys.readouterr().err


def test_history_honours_a_positive_limit(cfg, store, make_task, capsys):
    task = make_task("quiet")
    now = config.utcnow()
    for days in range(3):
        run_id = store.claim_run(task.id, now - timedelta(days=days))
        store.finish_run(run_id, "ok", now - timedelta(days=days))
    assert cli.main(["--root", str(cfg.root), "history", task.name, "-n", "2"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 2


def test_the_store_refuses_a_limit_below_one(store, make_task):
    task = make_task("quiet")
    for bad in (0, -1):
        try:
            store.run_history(task.id, bad)
        except ValueError as exc:
            assert "at least 1" in str(exc)
        else:
            raise AssertionError(f"limit {bad} must be refused")
