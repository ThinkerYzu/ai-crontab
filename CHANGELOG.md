# Changelog

Notable changes per release. The version at the top of a section is the one
`ai-crontab --version` reports and the one its tag carries.

## Unreleased

- **Added:** `ai-crontab status` prints the installation in five lines: task
  counts by state (scheduled, disabled, retired), active runs, unread inbox,
  scheduler health with the age of the last tick, and the soonest next run.
  It reads the same helper as the web header (`core.health`), so the two
  cannot disagree about whether the tick is late; `tick_interval_sec` and
  `LATE_AFTER_INTERVALS` are unchanged.

- **Fixed:** `ai-crontab history -n` requires at least 1. `-n 0` printed "no
  runs yet" with runs on disk and `-n -1` reached SQLite as `LIMIT -1`, which
  is every run ever recorded. Both now answer with the usage line and exit 2,
  and `Store.run_history` refuses the same values for any other caller.

- **Fixed:** `config.toml` is now checked when it is read. A key the file
  misspells is an error that names the key and the settings that exist,
  instead of a setting that silently does nothing. A value that cannot work
  is refused at load with the file, the key and the accepted range: a quoted
  number (`max_concurrent_runs = "4"`) used to fail later inside the tick,
  `max_concurrent_runs = 0` silently stopped every task from ever running, a
  negative `retention_days` deleted the run history on the next prune, and an
  unknown `timezone` failed at the first schedule lookup rather than at load.
  `root` is refused with a pointer to `--root`/`AI_CRONTAB_ROOT`. The CLI
  reports all of these as one line with exit 1.

## 0.2.0 - 2026-12-16

- **Added:** `time_limit_sec=0` (CLI `--time-limit 0`) allows an unlimited
  agent stage without a warning or timeout kill. MCP reports no deadline;
  the web interface labels unlimited agents. Script stages retain their fixed
  ten-minute budget.

- **Added:** inline Bash tasks and scripts that conditionally invoke a configured
  agent. Optional kind/source fields preserve existing API calls and agent tasks.
  Versioned JSON decisions support quiet completion, disabling and inbox
  notifications, or current-run data for an agent. Scripts have a separate
  ten-minute budget and a 16 KiB stdout limit. Script failures notify through
  the inbox. CLI, MCP, Python and web share the configuration and run evidence.

- **Added:** a clock-and-sparkle favicon on every web page, with a red dot
  for unread inbox notifications that updates on open and background tabs.

- **Changed:** the Schedule tab hides disabled tasks and completed one-time
  tasks by default. “Show inactive” includes both groups again. Enabled running
  and unsuccessful tasks, and all active runs, remain visible; history and
  notifications are retained.

- **Fixed:** a write in the web interface left the page showing what it showed
  before. Most writes send the browser back to the page the form was on — an
  edit, an enable, anything on the inbox — and a URL that differs only in its
  fragment is a same-document navigation, so the page never reloaded and never
  said "saved". The change landed in the store either way, which is what made
  it look like the save had been ignored.
- **Fixed:** the inbox's per-notification `Delete` and `Mark read` buttons
  answered "Not Found" and did nothing. Their forms carry a field named
  `action`, which in a browser shadows the form's own `action` property, so
  the request went to a path nothing serves. `Mark all read` was unaffected.

## 0.1.0 - 2026-09-04

First release: a scheduler for AI agent tasks, with an inbox you pull from.

- **The tick.** System cron runs `ai-crontab tick`; it launches whatever became
  due since the last one and exits. There is no resident process, and any
  sequence of ticks at any spacing leaves the store consistent, so a task that
  missed five due times over a weekend runs once rather than five times.
- **A run gets ten minutes.** A supervisor process owns each agent, pushes a
  wrap-up message into the running conversation at nine minutes, kills the
  process group at ten, and records how the run ended. Every run has a recorded
  ending, so a broken one is never mistaken for a quiet one.
- **The handoff.** Each task keeps a document its next run starts from, which
  the scheduler puts into the prompt. The time limit becomes a checkpoint
  rather than lost work.
- **The inbox.** A run that finds something worth saying files a notification;
  a run that turns up nothing files nothing. Nothing is pushed at you, and a
  failing task is never disabled, backed off, or notified about.
- **Four front ends over one store:** a CLI of sixteen commands, a Python
  library, an MCP server that lets a task's agent change the schedule
  (including its own), and a local web interface at `ai-crontab web` that
  renders a run's transcript as turns and shows a run while it happens.
- **Schedules** are cron expressions, croniter shorthand such as `@daily`, or
  an ISO timestamp for a one-time task. Cron has no year field, so a specific
  date in a specific year is a timestamp.

Two things to know before scheduling anything, both in
[the README](README.md): a run has every tool granted in advance, so the task
prompt is the security boundary; and `claude_bin` has to be an absolute path,
because a bare `claude` resolves from a login shell and not from cron.
