"""config.toml is checked when it is read, not when a run falls over."""

import pytest

from ai_crontab import cli, config
from ai_crontab.config import ConfigError


def write(root, text):
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.toml").write_text(text)
    return root


def test_defaults_apply_when_the_file_is_absent(tmp_path):
    cfg = config.load(tmp_path / "fresh")
    assert cfg.max_concurrent_runs == 4
    assert cfg.retention_days == 90
    assert cfg.tz is not None


def test_settings_in_the_file_replace_the_defaults(tmp_path):
    cfg = config.load(write(tmp_path, 'max_concurrent_runs = 2\ntimezone = "Europe/Warsaw"\n'))
    assert cfg.max_concurrent_runs == 2
    assert str(cfg.tz) == "Europe/Warsaw"


def test_zero_is_accepted_where_zero_is_meaningful(tmp_path):
    """`prune_every_sec = 0` prunes on every tick and `time_limit_sec = 0` means
    unlimited; both are settings the test fixture and a user rely on."""
    cfg = config.load(write(tmp_path, "prune_every_sec = 0\ntime_limit_sec = 0\n"))
    assert cfg.prune_every_sec == 0
    assert cfg.time_limit_sec == 0


def test_a_misspelled_setting_is_named(tmp_path):
    with pytest.raises(ConfigError) as caught:
        config.load(write(tmp_path, "max_concurrent_run = 9\n"))
    assert "max_concurrent_run" in str(caught.value)
    assert "max_concurrent_runs" in str(caught.value)


def test_root_cannot_be_set_from_the_file(tmp_path):
    with pytest.raises(ConfigError, match="AI_CRONTAB_ROOT"):
        config.load(write(tmp_path, 'root = "/somewhere"\n'))


@pytest.mark.parametrize("text, named", [
    ('max_concurrent_runs = "4"', "integer"),
    ("max_concurrent_runs = true", "integer"),
    ("max_concurrent_runs = 1.5", "integer"),
    ("max_concurrent_runs = 0", "at least 1"),
    ("retention_days = -5", "at least 1"),
    ("time_limit_sec = -1", "at least 0"),
    ("web_port = 70000", "between 1 and 65535"),
    ('claude_bin = ""', "nonempty string"),
    ("claude_bin = 3", "nonempty string"),
    ('timezone = "Mars/Olympus"', "Mars/Olympus"),
])
def test_a_value_that_would_fail_later_is_refused_at_load(tmp_path, text, named):
    """Each of these used to load cleanly: a quoted ceiling died inside the
    tick, a negative retention wiped the history on the next prune, and a
    timezone nothing knows failed at the first schedule lookup."""
    with pytest.raises(ConfigError) as caught:
        config.load(write(tmp_path / "state", text + "\n"))
    assert named in str(caught.value)


def test_the_refusal_names_the_file_and_the_key(tmp_path):
    root = write(tmp_path / "state", "max_concurrent_runs = 0\n")
    with pytest.raises(ConfigError) as caught:
        config.load(root)
    message = str(caught.value)
    assert str(root / "config.toml") in message
    assert "max_concurrent_runs" in message


def test_the_cli_reports_a_bad_config_as_one_line(tmp_path, capsys):
    root = write(tmp_path / "state", "retention_days = -5\n")
    assert cli.main(["--root", str(root), "list"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("ai-crontab: ")
    assert "retention_days" in err
