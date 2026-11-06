"""Bounded Bash execution and the versioned script decision contract."""

import json
import os
import selectors
import signal
import subprocess
import time

from . import model
from .config import utcnow

OUTPUT_LIMIT = 16 * 1024
SCRIPT_TIME_LIMIT_SEC = 600


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def parse_output(raw, kind):
    """Validate the entire decision before callers apply any side effects."""
    if len(raw) > OUTPUT_LIMIT:
        raise ValueError("script stdout exceeds 16 KiB")
    text = raw.decode("utf-8")
    if not text.strip():
        return {"version": 1, "action": "finish", "reason": "Empty script output"}
    value = json.loads(text, object_pairs_hook=_object, parse_constant=_constant)
    if not isinstance(value, dict):
        raise ValueError("script output must be a JSON object")
    if set(value) - {"version", "action", "reason", "notification", "data"}:
        raise ValueError("unknown script result field")
    if type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError("script result requires version 1")
    action = value.get("action")
    if action not in ("finish", "disable", "run_agent"):
        raise ValueError("action must be finish, disable or run_agent")
    if not isinstance(value.get("reason"), str) or not value["reason"].strip():
        raise ValueError("script result requires a nonempty reason")
    if action == "run_agent":
        if kind != "script_agent":
            raise ValueError("run_agent requires a script_agent task")
        if "notification" in value or "data" not in value:
            raise ValueError("run_agent requires data and forbids notification")
    elif "data" in value:
        raise ValueError("data is only allowed with run_agent")
    if "notification" in value:
        note = value["notification"]
        if not isinstance(note, dict) or set(note) - {"title", "body", "priority"}:
            raise ValueError("invalid notification object")
        if not isinstance(note.get("title"), str) or not note["title"].strip():
            raise ValueError("notification requires a nonempty title")
        if not isinstance(note.get("body", ""), str):
            raise ValueError("notification body must be a string")
        if note.get("priority", "normal") not in model.PRIORITIES:
            raise ValueError("invalid notification priority")
    # Reject numeric overflow too (json.loads otherwise accepts 1e999 as infinity).
    json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
    return value


def kill_group(proc, grace_sec):
    """Clean up descendants even when the process-group leader already exited."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        if sig == signal.SIGTERM:
            try:
                proc.wait(timeout=grace_sec)
            except subprocess.TimeoutExpired:
                pass
    proc.wait()


def execute(task, run_id, cfg, on_start=None):
    """Return bounded stage evidence; never interpret output after an exit failure."""
    from .tick import child_env

    result = {"started_at": utcnow().isoformat(), "ended_at": None, "state": model.ACTIVE,
              "exit_code": None, "stdout": "", "stderr": "",
              "stderr_truncated": False, "decision": None, "error": None}
    stdout, stderr = bytearray(), bytearray()
    proc = None
    if on_start is not None:
        on_start(result)
    result["state"] = model.FAILED
    try:
        env = child_env(cfg)
        env.update(AI_CRONTAB_TASK_ID=task.id, AI_CRONTAB_RUN_ID=run_id)
        # Prevent inherited Bash startup hooks in direct supervisor invocation.
        env.pop("BASH_ENV", None)
        proc = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-c", task.script],
            cwd=task.working_dir, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        deadline = time.monotonic() + SCRIPT_TIME_LIMIT_SEC
        with selectors.DefaultSelector() as selector:
            for stream, label in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, label)
            cleaned = False
            while selector.get_map() or proc.poll() is None:
                if time.monotonic() >= deadline:
                    result["state"] = model.TIMEOUT
                    raise TimeoutError("script exceeded its 600-second time limit")
                if proc.poll() is not None and not cleaned:
                    kill_group(proc, cfg.grace_sec)
                    cleaned = True
                for key, _ in selector.select(timeout=0.05):
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.data == "stdout":
                        stdout.extend(chunk[:OUTPUT_LIMIT + 1 - len(stdout)])
                        if len(stdout) > OUTPUT_LIMIT:
                            raise ValueError("script stdout exceeds 16 KiB")
                    else:
                        room = OUTPUT_LIMIT - len(stderr)
                        stderr.extend(chunk[:room])
                        if len(chunk) > room:
                            result["stderr_truncated"] = True
                if not selector.get_map() and proc.poll() is None:
                    time.sleep(0.05)
        result["exit_code"] = proc.wait()
        if result["exit_code"] != 0:
            raise ValueError(f"script exited with status {result['exit_code']}")
        result["decision"] = parse_output(bytes(stdout), task.kind)
        result["state"] = model.OK
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:4000]
    finally:
        if proc is not None:
            kill_group(proc, cfg.grace_sec)
            result["exit_code"] = proc.returncode
            proc.stdout.close()
            proc.stderr.close()
        result["stdout"] = stdout[:OUTPUT_LIMIT].decode("utf-8", errors="replace")
        result["stderr"] = stderr.decode("utf-8", errors="replace")
        result["ended_at"] = utcnow().isoformat()
    return result
