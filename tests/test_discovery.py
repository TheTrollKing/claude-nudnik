"""Is a session found when it was started fresh, and only while it is actually running?

A session the editor opens as a new chat has no --resume flag on its command line, so the
process probes cannot see it. Claude Code's own record can, but that record outlives its
process and its pid is recycled, so it must only count while the start time still matches.

Uses a real child process with no --resume flag, standing in for a fresh session.

    python tests/test_discovery.py
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *relpath))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def record(folder, sid, pid, proc_start, started_at=1):
    with open(os.path.join(folder, "%d.json" % pid), "w", encoding="utf-8") as fh:
        json.dump({"pid": pid, "sessionId": sid, "procStart": proc_start,
                   "startedAt": started_at, "name": "fresh-1"}, fh)


def main():
    core = load("nudnik_core", ("src", "claude_nudnik", "core.py"))
    if core._proc_start(os.getpid()) is None:
        print("skipped: start times are only read on Linux and Windows")
        return 0
    tmp = tempfile.mkdtemp(prefix="nudnik-disc-")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    checks = 0
    try:
        core.CC_SESSIONS = tmp
        fresh, stale = "11111111-2222-3333-4444-555555555555", "99999999-8888-7777-6666-555555555555"
        started = core._proc_start(child.pid)
        assert started and started.isdigit(), started
        checks += 1

        # 1. THE ONE THAT MATTERS. Running, no --resume anywhere on its command line, and found.
        record(tmp, fresh, child.pid, started)
        assert core._sessions_records() == {fresh: child.pid}, core._sessions_records()
        assert core.live_sessions().get(fresh) == child.pid, core.live_sessions()
        checks += 1

        # 2. A record whose pid is alive but was recycled: the start time differs, so it is not
        #    this session. Trusting it would hand out an address belonging to nobody.
        os.remove(os.path.join(tmp, "%d.json" % child.pid))
        record(tmp, stale, child.pid, str(int(started) - 1))
        assert core._sessions_records() == {}, core._sessions_records()
        checks += 1

        # 3. A record left behind by a process that has exited is not a live session. On Windows
        #    this child is still openable here, because the Popen object holds a handle to it, and
        #    it keeps its pid and creation time. That is the case "it opened" must not mistake
        #    for "it is running".
        child.kill()
        child.wait()
        record(tmp, fresh, child.pid, started)
        assert core._sessions_records() == {}, core._sessions_records()
        checks += 1

        # 4. A record that cannot be checked (no procStart, junk pid, unreadable) is skipped,
        #    never guessed at, and never stops the rest from being read.
        me = os.getpid()
        with open(os.path.join(tmp, "junk.json"), "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        with open(os.path.join(tmp, "nostart.json"), "w", encoding="utf-8") as fh:
            json.dump({"pid": me, "sessionId": stale}, fh)
        record(tmp, fresh, me, core._proc_start(me))
        assert core._sessions_records() == {fresh: me}, core._sessions_records()
        checks += 1

        print("%d checks passed" % checks)
        return 0
    finally:
        if child.poll() is None:
            child.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
