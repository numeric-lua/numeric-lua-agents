#!/usr/bin/env python3
"""Single-worker rotation service for the numeric-lua projects.

One project worker runs at a time.  The rotation gives luar one slot in four
(25% of runs) and each of the other eight projects three slots per 32-run cycle.
The daemon sleeps outside the configured service window:

  weekdays (Mon-Fri)  07:00-22:00 America/Sao_Paulo
  weekends (Sat-Sun)  continuous

Security/safety: one host lock, one child process group, state and logs outside
the repositories, no shell interpolation for prompts.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/home/machine/Códigos/numeric-lua")
TZ = ZoneInfo("America/Sao_Paulo")
OPEN_HOUR = 7
CLOSE_HOUR = 22
STOP_GRACE = 20

PROJECTS = [
    "luatorch",
    "numlua",
    "luaplotlib",
    "lua-polars",
    "lua-notebooks",
    "tensorflow-lua",
    "tensorflow-lua-addons",
    "lua-chem",
]

# luar one slot in four: 8/32 = 25% luar; each other project gets 3 slots
# per 32-run cycle. This leaves LuaJIT as the production default while Luar
# remains a focused experimental track.
ROTATION = []
for index, project in enumerate(PROJECTS * 3):
    if index % 3 == 0:
        ROTATION.append("luar")
    ROTATION.append(project)

WORK_RULES = """
Coordination rules: commit directly to main, and push only after the repository's tests pass.
Do not create tags or GitHub releases, do not bump versions or rockspecs, and do not publish
packages; the coordinator owns releases. Put user-visible changes under a top-level
`## Unreleased` section at the top of CHANGELOG.md (before the first `## [` release section;
create the heading if it is missing). Never edit, append to, or renumber an already-published
`## [x.y.z]` section: it is historical record for a shipped release. Report the tasks, commits,
exact tests run, and risks.
Communication: write your final report to the coordinator in Brazilian Portuguese; keep code,
commands, paths, identifiers and technical documentation in their original language."""


PROMPTS = {
    "luar": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/luar.
Read AGENTS.md, doc/architecture.md, doc/roadmap.md, CHANGELOG and tests.
Define exactly FIVE concrete high-value tasks (JIT/FFI/runtime correctness or performance),
implement and test all five. You may use at most ONE DeepSeek Pro subagent at a time for heavy
JIT analysis or patch generation, but it must be read-only or use a separate worktree/patch:
you own all edits, tests, commits and pushes. Never run two subagents at once.
Follow the repo rules: edit src/ not vendor/, mark core edits /* LUAR */, no new runtime deps.
Run at minimum `make test`; add `make WITH_FFI=1 test`, `make JIT=0 test`, and ASAN when warranted.""",
    "luatorch": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/luatorch.
Define exactly FIVE concrete tasks and implement all five, with tests and docs; prefer a safe
real-valued linalg/API gap. Keep C++ changes minimal. Run ./scripts/test.sh. Do not spawn subagents.""",
    "numlua": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/numlua.
Define exactly FIVE concrete NumPy-parity/IO tasks and implement all five with tests/docs. No new
runtime deps. Run ./scripts/test.sh and NUMLUA_DISABLE_ZLIB=1 ./scripts/test.sh. Do not spawn subagents.""",
    "luaplotlib": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/luaplotlib.
Define exactly FIVE concrete renderer/API tasks and implement all five with tests/docs/visual QA.
Preserve cartesian behavior. Run ./scripts/test.sh, make examples, scripts/visual-qa.sh.
Do not spawn subagents.""",
    "lua-polars": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/lua-polars.
Define exactly FIVE concrete DataFrame/IO tasks and implement all five with tests/docs. Use
CARGO_BUILD_JOBS=1 and scripts/ensure-bridge.sh; avoid cold rebuilds. Run ./scripts/test.sh,
./scripts/smoke.sh, ./scripts/rockspec.sh. Do not spawn subagents.""",
    "lua-notebooks": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/lua-notebooks.
Define exactly FIVE concrete user-facing tasks and implement all five with tests/docs/QA. Preserve
Neovim and visual baselines. Run make test, make test-nvim, make test-webapp, visual baseline and
relevant QA. Do not spawn subagents.""",
    "tensorflow-lua": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/tensorflow-lua.
Read AGENTS.md/docs first. Define exactly FIVE concrete graph/eager/training/ops tasks with tests that
run without Python; check TF_Status and use ffi.gc. Reuse third_party/libtensorflow, never vendor it.
Run `make test`. Do not spawn subagents.""",
    "tensorflow-lua-addons": """You are the sole active project worker. Work only in
/home/machine/Códigos/numeric-lua/tensorflow-lua-addons. Read AGENTS.md and the parity table. Define
exactly FIVE concrete TensorFlow Addons parity tasks and implement all five using only the public
tensorflow API, with graph-mode session tests. Reuse ../tensorflow-lua/third_party/libtensorflow;
never add Python/Node/PyTorch runtime deps. Run
TENSORFLOW_ROOT="../tensorflow-lua/third_party/libtensorflow" ./scripts/test.sh. Do not spawn subagents.""",
    "lua-chem": """You are the sole active project worker. Work only in /home/machine/Códigos/numeric-lua/lua-chem.
Read AGENTS.md and docs/api.md first. Define exactly FIVE concrete chemistry/IO/API tasks and
implement all five with tests and docs; keep LuaJIT-compatible Lua 5.1, no C, no new runtime deps,
no second tensor engine, and 1-based indices. The 1.0 API is frozen for the 1.x line: extend it
without breaking existing signatures. Run ./scripts/test.sh. Do not spawn subagents.""",
}


JANITOR_PROMPT = """You are the numeric-lua CI janitor. Work in /home/machine/Códigos/numeric-lua.
Read numeric-lua-agents/service/ci-autofix.md and follow it exactly. Fix only the latest main
push CI failures that are deterministic test/toolchain-state/lint/docs/build problems, with at
most two fix commits per repository. Never weaken, skip or delete tests; never rewrite tags or
push with force; never create releases or bump versions; never change runtime/ABI/security code.
Reproduce with the CI toolchain (for luar/numlua use /tmp/oldluajit Ubuntu LuaJIT as well as the
local one), run the full relevant suite, commit with the root cause and test evidence, push, and
verify the replacement CI run is green. If the failure is infrastructure/queue/macOS-optional or
outside the policy, report it as blocked and do not touch it. Write your final report to the
coordinator in Brazilian Portuguese."""


def build_janitor_prompt():
    return JANITOR_PROMPT


def ci_autofix_scan(config, timeout=180):
    """Return (available, red_repos) from the CI auto-fixer scanner."""
    configured = config.get("ci_autofix_scan")
    script = (Path(configured) if configured
              else Path(__file__).resolve().parent / "ci-autofix-scan.sh")
    try:
        proc = subprocess.run([str(script)], capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, [], str(exc)
    red = []
    for line in proc.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2 and fields[0] == "RED":
            red.append(fields[1])
    return True, red, ""


def now_local() -> datetime:
    return datetime.now(TZ)


def is_open(dt: datetime) -> bool:
    """Weekends are continuous; weekdays are 07:00 <= t < 22:00."""
    if dt.weekday() >= 5:
        return True
    return OPEN_HOUR <= dt.hour < CLOSE_HOUR


def next_open(dt: datetime) -> datetime:
    if is_open(dt):
        return dt
    # Friday after close: the weekend opens immediately at Saturday 00:00.
    if dt.weekday() == 4 and dt.hour >= CLOSE_HOUR:
        return (dt + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
    candidate = dt.replace(hour=OPEN_HOUR, minute=0, second=0, microsecond=0)
    if candidate <= dt:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def default_paths():
    home = Path(os.environ.get("HOME", str(Path.home())))
    state = Path(os.environ.get(
        "NUMERIC_LUA_SERVICE_STATE",
        home / ".local/state/numeric-lua/service"))
    return {
        "state": state / "state.json",
        "lock": state / "service.lock",
        "log": state / "service.log",
        "child_log_dir": state / "logs",
        "config": Path(os.environ.get(
            "NUMERIC_LUA_SERVICE_CONFIG",
            home / ".config/numeric-lua/service.json")),
        "agents": Path(os.environ.get(
            "NUMERIC_LUA_SERVICE_AGENTS",
            home / ".config/numeric-lua/service-agents.json")),
    }


def load_config(paths):
    config = {
        "dsh": os.environ.get("NUMERIC_LUA_DSH", "dsh"),
        "profile": "headless",
        "projects": {name: str(ROOT / name) for name in ["luar"] + PROJECTS},
        "stop_grace_seconds": STOP_GRACE,
        "max_worker_seconds": 4 * 60 * 60,
        "contribution_guard": True,
        "contribution_min": 100,
        "contribution_mode": "daily",
    }
    try:
        raw = json.loads(paths["config"].read_text())
        if isinstance(raw, dict):
            config.update(raw)
    except FileNotFoundError:
        pass
    except Exception as exc:  # malformed config must not silently run
        raise SystemExit(f"invalid config {paths['config']}: {exc}")
    return config


def load_agents(path):
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise SystemExit(f"invalid agents file {path}: {exc}")


def load_state(path):
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except FileNotFoundError:
        return {"slot": 0, "runs": 0, "counts": {}, "history": []}
    except Exception as exc:
        raise SystemExit(f"invalid state {path}: {exc}")


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = dict(state)
    data["history"] = data.get("history", [])[-50:]
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def append_log(path, message):
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = now_local().strftime("%Y-%m-%d %H:%M:%S%z")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{stamp} {message}\n")


def acquire_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        holder = handle.read().strip()
        handle.close()
        return None, holder
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle, None


def choose(state):
    slot = int(state.get("slot", 0)) % len(ROTATION)
    project = ROTATION[slot]
    state["slot"] = (slot + 1) % len(ROTATION)
    return project, slot


def _pid_is_dsh_worker(pid):
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except Exception:
        return False
    return b"dsh" in cmdline and b"headless" in cmdline


def cleanup_orphan(paths, state, grace):
    """Terminate a worker left behind by a previous scheduler instance."""
    active = state.get("active")
    if not isinstance(active, dict):
        return
    try:
        pid = int(active.get("pid", 0))
    except Exception:
        pid = 0
    if pid > 0 and pid != os.getpid() and _pid_is_dsh_worker(pid):
        append_log(paths["log"], f"terminating orphan worker pid={pid}")
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            for _ in range(max(1, int(grace))):
                time.sleep(1)
                if not Path(f"/proc/{pid}").exists():
                    break
            if Path(f"/proc/{pid}").exists():
                os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    state.pop("active", None)
    save_state(paths["state"], state)


def contribution_status():
    """Return (count, level) for today's GitHub contribution square."""
    query = (
        "query { viewer { contributionsCollection { contributionCalendar { "
        "weeks { contributionDays { date contributionCount contributionLevel "
        "} } } } } }"
    )
    try:
        proc = subprocess.run(
            ["gh", "api", "graphql", "-f", "query=" + query],
            capture_output=True, text=True, timeout=20)
        if proc.returncode != 0:
            return None
        value = json.loads(proc.stdout)
        days = value["data"]["viewer"]["contributionsCollection"][
            "contributionCalendar"]["weeks"]
        today = now_local().date().isoformat()
        for week in days:
            for day in week.get("contributionDays", []):
                if day.get("date") == today:
                    return (int(day.get("contributionCount", 0)),
                            day.get("contributionLevel", ""))
    except Exception:
        return None
    return None


def contribution_reached(config, status=None):
    if not config.get("contribution_guard", True):
        return False
    if status is None:
        status = contribution_status()
    if status is None:
        return False
    count, _level = status
    # The quota is an absolute count.  contributionLevel is a quartile relative
    # to this account's own contribution history, so it can remain
    # SECOND_QUARTILE well past the quota; gating on it lets the daemon run on.
    return count >= int(config.get("contribution_min", 1))


def build_prompt(project):
    return ("Continue as the same persistent project agent, using the context "
            "from your previous cycles. Commit directly to main; do not create "
            "a feature branch. Keep the checkout clean when done.\n\n"
            + PROMPTS[project] + WORK_RULES)


def run_once(paths, config, state, args):
    project, slot = choose(state)
    project_dir = Path(config["projects"].get(project, ROOT / project))
    if not (project_dir / ".git").exists():
        raise SystemExit(f"project checkout missing: {project_dir}")
    agents = load_agents(paths["agents"])
    session_id = agents.get(project)
    if not isinstance(session_id, str) or not session_id.startswith("session-"):
        raise SystemExit(
            f"no persistent agent session for {project}; run "
            "service/bootstrap_agents.py first")
    prompt = build_prompt(project)
    stamp = now_local().strftime("%Y%m%d-%H%M%S")
    log_path = paths["child_log_dir"] / f"{stamp}-{project}.log"
    paths["child_log_dir"].mkdir(parents=True, exist_ok=True)
    dsh = config.get("dsh", "dsh")
    argv = [dsh, "--profile", config.get("profile", "headless"),
            "--session-id", session_id, "-"]
    env = os.environ.copy()
    env.setdefault("DSH_HOME", str(Path.home() / ".dsh"))
    append_log(paths["log"], f"start {project} slot={slot} dir={project_dir}")
    if args.dry_run:
        print(f"dry-run: {project} slot={slot} dir={project_dir}")
        print(prompt)
        return 0
    with log_path.open("w", encoding="utf-8") as log_handle:
        proc = subprocess.Popen(
            argv, cwd=project_dir, env=env, stdin=subprocess.PIPE,
            stdout=log_handle, stderr=subprocess.STDOUT,
            text=True, start_new_session=True)
        try:
            proc.stdin.write(prompt + "\n")
            proc.stdin.close()
        except BrokenPipeError:
            pass
        state.setdefault("counts", {})
        state["counts"][project] = int(state["counts"].get(project, 0)) + 1
        state["runs"] = int(state.get("runs", 0)) + 1
        state["active"] = {"project": project, "pid": proc.pid,
                           "started": now_local().isoformat(),
                           "log": str(log_path)}
        save_state(paths["state"], state)
        started = time.monotonic()
        try:
            max_seconds = int(config.get("max_worker_seconds", 4 * 60 * 60))
            while proc.poll() is None:
                if not args.ignore_window and not is_open(now_local()):
                    append_log(paths["log"], f"stop window closed for {project}")
                    _terminate(proc, config["stop_grace_seconds"])
                    break
                if max_seconds > 0 and time.monotonic() - started > max_seconds:
                    append_log(paths["log"],
                               f"worker timeout after {max_seconds}s for {project}")
                    _terminate(proc, config["stop_grace_seconds"])
                    break
                time.sleep(5)
        except KeyboardInterrupt:
            _terminate(proc, config["stop_grace_seconds"])
            raise
        code = proc.wait()
        duration = int(time.monotonic() - started)
        state.pop("active", None)
        state["history"].append({
            "project": project, "slot": slot, "returncode": code,
            "duration_seconds": duration, "log": str(log_path),
            "finished": now_local().isoformat(),
        })
        save_state(paths["state"], state)
        append_log(paths["log"],
                   f"finish {project} code={code} duration={duration}s log={log_path}")
    return code


def next_quota_reset(now):
    """The next 00:05 boundary, today if it is still ahead, else tomorrow."""
    target = now.replace(hour=0, minute=5, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _sleep_until_tomorrow():
    target = next_quota_reset(now_local())
    while now_local() < target:
        time.sleep(min(60, max(1, int((target - now_local()).total_seconds()))))


def _terminate(proc, grace):
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def sleep_until_open():
    dt = now_local()
    if is_open(dt):
        return
    target = next_open(dt)
    seconds = max(1, int((target - dt).total_seconds()))
    append_log(paths["log"], f"outside window; sleeping {seconds}s until {target.isoformat()}")
    while seconds > 0:
        time.sleep(min(60, seconds))
        seconds -= min(60, seconds)
        if is_open(now_local()):
            return


def run_janitor(paths, config, state, args):
    """Run the dedicated ci-autofix session once.  Returns the exit code."""
    agents = load_agents(paths["agents"])
    session_id = agents.get("ci-autofix")
    prompt = build_janitor_prompt()
    stamp = now_local().strftime("%Y%m%d-%H%M%S")
    log_path = paths["child_log_dir"] / f"{stamp}-ci-autofix.log"
    paths["child_log_dir"].mkdir(parents=True, exist_ok=True)
    dsh = config.get("dsh", "dsh")
    argv = [dsh, "--profile", config.get("profile", "headless")]
    if isinstance(session_id, str) and session_id.startswith("session-"):
        argv += ["--session-id", session_id]
    argv.append("-")
    env = os.environ.copy()
    env.setdefault("DSH_HOME", str(Path.home() / ".dsh"))
    append_log(paths["log"], f"start ci-autofix dir={ROOT}")
    if args.dry_run:
        print("dry-run: ci-autofix")
        print(prompt)
        return 0
    with log_path.open("w", encoding="utf-8") as log_handle:
        proc = subprocess.Popen(
            argv, cwd=ROOT, env=env, stdin=subprocess.PIPE,
            stdout=log_handle, stderr=subprocess.STDOUT,
            text=True, start_new_session=True)
        try:
            proc.stdin.write(prompt + "\n")
            proc.stdin.close()
        except BrokenPipeError:
            pass
        state["janitor_runs"] = int(state.get("janitor_runs", 0)) + 1
        state["runs"] = int(state.get("runs", 0)) + 1
        state["active"] = {"project": "ci-autofix", "pid": proc.pid,
                           "started": now_local().isoformat(),
                           "log": str(log_path)}
        save_state(paths["state"], state)
        started = time.monotonic()
        try:
            max_seconds = int(config.get("max_janitor_seconds", 2 * 60 * 60))
            while proc.poll() is None:
                if not args.ignore_window and not is_open(now_local()):
                    append_log(paths["log"], "stop window closed for ci-autofix")
                    _terminate(proc, config["stop_grace_seconds"])
                    break
                if max_seconds > 0 and time.monotonic() - started > max_seconds:
                    append_log(paths["log"],
                               f"janitor timeout after {max_seconds}s")
                    _terminate(proc, config["stop_grace_seconds"])
                    break
                time.sleep(5)
        except KeyboardInterrupt:
            _terminate(proc, config["stop_grace_seconds"])
            raise
        code = proc.wait()
        duration = int(time.monotonic() - started)
        state.pop("active", None)
        state["history"].append({
            "project": "ci-autofix", "slot": -1, "returncode": code,
            "duration_seconds": duration, "log": str(log_path),
            "finished": now_local().isoformat(),
        })
        save_state(paths["state"], state)
        append_log(paths["log"],
                   f"finish ci-autofix code={code} duration={duration}s log={log_path}")
        return code


def main():
    global paths
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daemon", action="store_true", help="run forever")
    parser.add_argument("--once", action="store_true", help="run one worker")
    parser.add_argument("--dry-run", action="store_true", help="print next worker only")
    parser.add_argument("--status", action="store_true", help="print state")
    parser.add_argument("--plan", action="store_true", help="print 32-slot rotation")
    parser.add_argument("--ignore-window", action="store_true",
                        help="run even outside the service window (tests/manual)")
    parser.add_argument("--janitor-once", action="store_true",
                        help="scan main CI and run the janitor once if red")
    parser.add_argument("--reset-slot", action="store_true", help="reset rotation slot")
    args = parser.parse_args()
    paths = default_paths()
    if args.plan:
        for index, project in enumerate(ROTATION):
            print(f"{index:2d} {project}")
        return 0
    config = load_config(paths)
    state = load_state(paths["state"])
    if args.status:
        contribution = contribution_status()
        print(json.dumps({"now": now_local().isoformat(),
                          "open": is_open(now_local()),
                          "slot": state.get("slot", 0),
                          "next": ROTATION[int(state.get("slot", 0)) % len(ROTATION)],
                          "runs": state.get("runs", 0),
                          "counts": state.get("counts", {}),
                          "active": state.get("active"),
                          "contribution": contribution,
                          "contribution_reached": contribution_reached(
                              config, contribution),
                          "agents": sorted(load_agents(paths["agents"]).keys())},
                         indent=2, sort_keys=True))
        return 0
    if args.reset_slot:
        state["slot"] = 0
        save_state(paths["state"], state)
        print("slot reset")
        return 0
    if args.dry_run:
        project, _ = choose(state)
        print(f"dry-run: next={project}")
        print(build_prompt(project))
        return 0
    if args.janitor_once:
        available, red, error = ci_autofix_scan(config)
        if not available:
            print(f"ci-autofix scan unavailable: {error}")
            return 1
        if not red:
            print("ci-autofix: no red main CI")
            return 0
        print("ci-autofix: red " + ", ".join(red))
        return run_janitor(paths, config, state, args) or 0
    if not (args.once or args.daemon):
        parser.error("choose --daemon, --once, --janitor-once, --dry-run, "
                     "--status, --plan, or --reset-slot")

    lock, holder = acquire_lock(paths["lock"])
    if lock is None:
        print(f"another service is running (holder {holder or 'unknown'})")
        return 0
    try:
        cleanup_orphan(paths, state, config.get("stop_grace_seconds", STOP_GRACE))
        if args.once:
            if contribution_reached(config):
                print("daily contribution target reached")
                return 0
            if not args.ignore_window and not is_open(now_local()):
                print(f"window closed; next open {next_open(now_local()).isoformat()}")
                return 0
            return run_once(paths, config, state, args)
        last_autofix = 0.0
        while True:
            if contribution_reached(config):
                if config.get("contribution_mode", "daily") == "daily":
                    append_log(paths["log"],
                               "daily contribution target reached; sleeping until tomorrow")
                    print("daily contribution target reached; sleeping until tomorrow")
                    _sleep_until_tomorrow()
                    continue
                append_log(paths["log"], "contribution target reached; stopping")
                print("contribution target reached; stopping")
                return 0
            if not args.ignore_window and not is_open(now_local()):
                sleep_until_open()
                continue
            interval = int(config.get("ci_autofix_interval", 600))
            if interval > 0 and time.monotonic() - last_autofix >= interval:
                last_autofix = time.monotonic()
                available, red, error = ci_autofix_scan(config)
                if not available:
                    append_log(paths["log"],
                               f"ci-autofix: scan unavailable: {error}")
                elif red:
                    append_log(paths["log"],
                               "ci-autofix: red main CI in " + ", ".join(red))
                    run_janitor(paths, config, state, args)
                    save_state(paths["state"], state)
            code = run_once(paths, config, state, args)
            if code in (0, None):
                state["consecutive_failures"] = 0
                delay = 2
            else:
                failures = int(state.get("consecutive_failures", 0)) + 1
                state["consecutive_failures"] = failures
                delay = min(300, 5 * (2 ** min(failures - 1, 6)))
                append_log(paths["log"],
                           f"worker {code}; backoff {delay}s (failure {failures})")
            save_state(paths["state"], state)
            time.sleep(delay)
    finally:
        try:
            fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
