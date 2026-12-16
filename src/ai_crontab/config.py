"""Where state lives and what the defaults are."""

import os
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    """A config.toml value that would break a run or do damage unnoticed.

    None of these used to be checked here: a quoted number failed later inside
    the tick, a negative retention deleted the history it exists to keep, and a
    misspelled key simply did nothing. Naming the file, the key and the
    accepted values at load time is what keeps them from being silent.
    """


# Integer settings with their allowed range. A maximum of None means no upper
# bound. Every lower bound is the smallest value that still makes sense:
# `max_concurrent_runs = 0` would stop every task from ever running, and
# `retention_days = 0` deletes each run the moment it finishes.
INT_SETTINGS = {
    "time_limit_sec": (0, None),
    "warn_before_sec": (0, None),
    "grace_sec": (0, None),
    "max_concurrent_runs": (1, None),
    "retention_days": (1, None),
    "prune_every_sec": (0, None),
    "startup_grace_sec": (0, None),
    "tick_interval_sec": (1, None),
    "web_port": (1, 65535),
}

# Settings that are text: every one must be a nonempty string. `timezone` is
# checked against the zone database as well.
STRING_SETTINGS = ("claude_bin", "run_path", "model", "timezone")


def utcnow():
    """The current instant, timezone aware.

    Scheduling code takes the current time as an argument rather than calling
    this, so that tests can drive the clock. This is only the default the
    entry points pass in.
    """
    return datetime.now(UTC)


def default_root():
    """The state directory, honouring AI_CRONTAB_ROOT.

    The environment variable is how a test, and the MCP server started for one
    run, reach a store other than the user's own.
    """
    env = os.environ.get("AI_CRONTAB_ROOT")
    return Path(env).expanduser() if env else Path.home() / ".ai-crontab"


@dataclass
class Config:
    """Tunables, read once per process from config.toml.

    Every duration is in seconds. `warn_before_sec` and `grace_sec` are
    subtracted from and added to a run's own time limit, so a task with a
    longer limit still gets the same wrap-up window unless it sets its own.

    `model` is None on purpose: a run then gets whatever `claude` itself
    picks, so the choice tracks the CLI rather than being frozen here. Set it
    only to hold a run to one model deliberately.

    `run_path` is the `PATH` every run gets, whichever door started it. It is
    set here rather than inherited so that a run launched from the web
    interface, which was started from a login shell, resolves the same programs
    as one launched by cron, which has almost no `PATH` at all
    ([Decision 11](DESIGN.md)).

    `tick_interval_sec` is what the cron line does, not what this tool does:
    nothing here can check it, because you own the cron line. It exists so the
    web interface can say the scheduler is overdue rather than only saying when
    it last ran. Getting it wrong makes that one indicator wrong and affects
    nothing else.
    """

    root: Path = field(default_factory=default_root)
    time_limit_sec: int = 600
    warn_before_sec: int = 60
    grace_sec: int = 5
    max_concurrent_runs: int = 4
    retention_days: int = 90
    prune_every_sec: int = 86400
    startup_grace_sec: int = 60
    claude_bin: str = "claude"
    run_path: str = "/usr/local/bin:/usr/bin:/bin"
    model: str | None = None
    timezone: str | None = None
    tick_interval_sec: int = 300
    web_port: int = 8474

    @property
    def db_path(self):
        return self.root / "state.db"

    @property
    def tasks_dir(self):
        return self.root / "tasks"

    @property
    def lock_path(self):
        return self.root / "tick.lock"

    @property
    def tz(self):
        """The zone cron expressions are read in.

        Defaults to the machine's local zone, which is what a person means by
        "08:30" when they write a schedule. A `timezone` that names no zone is
        refused by `load` rather than here, so this cannot fail at the point a
        schedule is being read.
        """
        return ZoneInfo(self.timezone) if self.timezone else datetime.now().astimezone().tzinfo

    def task_dir(self, task_id):
        return self.tasks_dir / task_id

    def handoff_path(self, task_id):
        return self.task_dir(task_id) / "handoff.md"

    def scratch_dir(self, task_id):
        return self.task_dir(task_id) / "scratch"

    def transcript_path(self, task_id, run_id):
        return self.task_dir(task_id) / "runs" / f"{run_id}.jsonl"


def load(root=None):
    """Read config.toml, falling back to the defaults for anything absent.

    Creates the state directory if it is missing, so every entry point can
    assume it exists. A key the file does not name keeps its default; a key it
    does name is checked before it is applied (see `_apply`).
    """
    root = Path(root).expanduser() if root else default_root()
    cfg = Config(root=root)
    path = root / "config.toml"
    if path.exists():
        with open(path, "rb") as f:
            data = tomllib.load(f)
        _apply(cfg, data, path)
    cfg.root.mkdir(parents=True, exist_ok=True)
    cfg.tasks_dir.mkdir(exist_ok=True)
    return cfg


def _apply(cfg, data, path):
    """Apply the file's keys to the defaults, refusing what would fail later.

    An unknown key is an error rather than something to ignore: a misspelled
    `max_concurrent_run` reads as a setting that was applied, and the only way
    its owner finds out is a task that mysteriously keeps running at the
    default ceiling. `root` is not settable here because the state directory
    decides where the file was read from.
    """
    if "root" in data:
        raise ConfigError(
            f"{path}: root cannot be set in the file; "
            "pass --root or set AI_CRONTAB_ROOT"
        )
    known = set(INT_SETTINGS) | set(STRING_SETTINGS)
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(
            f"{path}: unknown setting{'s' if len(unknown) > 1 else ''} "
            f"{', '.join(repr(k) for k in unknown)}; "
            f"known settings are {', '.join(sorted(known))}"
        )
    for key, value in data.items():
        if key in INT_SETTINGS:
            low, high = INT_SETTINGS[key]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(
                    f"{path}: {key} must be an integer, not {value!r}"
                )
            if value < low or (high is not None and value > high):
                allowed = (f"at least {low}" if high is None
                           else f"between {low} and {high}")
                raise ConfigError(f"{path}: {key} must be {allowed}, not {value}")
        elif not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"{path}: {key} must be a nonempty string, not {value!r}"
            )
        setattr(cfg, key, value)
    if cfg.timezone is not None:
        try:
            ZoneInfo(cfg.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError(
                f"{path}: timezone {cfg.timezone!r} is not a zone this machine knows"
            ) from None
