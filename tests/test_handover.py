"""Is the right handover file found for an agent, wherever its project keeps it, and cheaply?

The wake message names the file an agent should read back, and the agent treats what it reads
as authoritative over its own summary. So a wrong file is worse than none. The lookup also runs
for every session on every pass, so it must not crawl a working directory.

    python tests/test_handover.py
"""

import importlib.util
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "nudnik_core", os.path.join(ROOT, "src", "claude_nudnik", "core.py"))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

SID = "12121212-3434-5656-7878-909090909090"


def touch(path, mtime=1_000_000):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("notes\n")
    os.utime(path, (mtime, mtime))
    return path


def same(a, b):
    if a is None or b is None:
        return a is b
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


class Folders(object):
    """A fresh, empty folder per check, so no check sees another's files."""

    def __init__(self, tmp):
        self.tmp, self.n = tmp, 0

    def __call__(self):
        self.n += 1
        path = os.path.join(self.tmp, "case%02d" % self.n)
        os.makedirs(path)
        return path


def main():
    tmp = tempfile.mkdtemp(prefix="nudnik-handover-")
    new = Folders(tmp)
    checks = 0
    saved_env = os.environ.pop("CLAUDE_NUDNIK_HANDOVER_DIRS", None)
    try:
        # Sandboxed, so a check never reads or writes real state.
        core.STATE = os.path.join(tmp, "state.json")
        core.MAPPING = os.path.join(tmp, "addresses.json")
        core.REG_DIR = os.path.join(tmp, "registry")
        core.CC_SESSIONS = os.path.join(tmp, "sessions")
        core.CLAUDE_JSON = os.path.join(tmp, "claude.json")

        # 1. The plainest case: HANDOVER.md at the top of the agent's working directory.
        cwd = new()
        top = touch(os.path.join(cwd, "HANDOVER.md"))
        assert same(core.find_handover("planner", [], cwd), top)
        checks += 1

        # 2. One and two folders down, as projects that keep notes under docs/ do.
        cwd = new()
        one = touch(os.path.join(cwd, "docs", "x-handover.md"))
        assert same(core.find_handover("planner", [], cwd), one)
        cwd = new()
        two = touch(os.path.join(cwd, "docs", "notes", "x-handover.md"))
        assert same(core.find_handover("planner", [], cwd), two)
        checks += 1

        # 3. Three folders down is out of reach, so a large tree is never walked.
        cwd = new()
        touch(os.path.join(cwd, "a", "b", "c", "handover.md"))
        assert core.find_handover("planner", [], cwd) is None
        checks += 1

        # 4. Matched without regard to case on EVERY OS. glob is case-sensitive on Linux and
        #    macOS, so a Notes-HANDOVER.MD would be found on Windows and missed everywhere else.
        cwd = new()
        upper = touch(os.path.join(cwd, "docs", "Notes-HANDOVER.MD"))
        assert same(core.find_handover("planner", [], cwd), upper)
        checks += 1

        # 5. THE AGENT'S OWN FILE WINS. Several agents can share a working directory, and a newer
        #    generic file must not beat the one carrying this agent's name, in its file name or in
        #    its folder's. With no file of its own, an agent gets the newest match.
        cwd = new()
        generic = touch(os.path.join(cwd, "HANDOVER.md"), mtime=2_000_000)
        planner = touch(os.path.join(cwd, "docs", "planner-handover.md"), mtime=1_000_000)
        reviewer = touch(os.path.join(cwd, "docs", "reviewer", "handover.md"), mtime=500_000)
        assert same(core.find_handover("planner", [], cwd), planner)
        assert same(core.find_handover("planner-2", [], cwd), planner), "matched on first word"
        assert same(core.find_handover("reviewer", [], cwd), reviewer), "matched on its folder"
        assert same(core.find_handover("tester", [], cwd), generic), "newest when none is named"
        newer = touch(os.path.join(cwd, "notes", "planner-handover.md"), mtime=3_000_000)
        assert same(core.find_handover("planner", [], cwd), newer), "newest among named"
        checks += 1

        # 6. Resume files are not handovers. The old patterns matched *resume*.md, which picks
        #    up a CV or a "resume work here" note that is nobody's handover.
        cwd = new()
        touch(os.path.join(cwd, "RESUME.md"))
        touch(os.path.join(cwd, "planner-resume.md"))
        touch(os.path.join(cwd, "docs", "resume-notes.md"))
        assert core.find_handover("planner", [], cwd) is None
        checks += 1

        # 7. Dependencies, virtual environments, build output and hidden folders are never
        #    searched: node_modules alone can hold more folders than the rest of a repository.
        cwd = new()
        for skip in ("node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build",
                     ".hidden"):
            touch(os.path.join(cwd, skip, "handover.md"))
            touch(os.path.join(cwd, skip, "pkg", "planner-handover.md"))
            touch(os.path.join(cwd, "docs", skip, "handover.md"))
        assert core.find_handover("planner", [], cwd) is None
        checks += 1

        # 8. Configured folders are shared between agents, so there a file counts only when it
        #    carries the agent's name. A named file anywhere beats a generic one in the agent's
        #    own directory, and among named files the newest wins.
        shared, cwd = new(), new()
        mine = touch(os.path.join(shared, "planner-handover.md"), mtime=1_000_000)
        touch(os.path.join(shared, "reviewer-handover.md"), mtime=3_000_000)
        touch(os.path.join(shared, "handover.md"), mtime=4_000_000)
        assert same(core.find_handover("planner", [shared]), mine)
        assert core.find_handover("tester", [shared]) is None, "took another agent's file"
        touch(os.path.join(cwd, "HANDOVER.md"), mtime=5_000_000)
        assert same(core.find_handover("planner", [shared], cwd), mine)
        sub = touch(os.path.join(shared, "planner", "handover.md"), mtime=2_000_000)
        assert same(core.find_handover("planner", [shared], cwd), sub), "one level down, named"
        own = touch(os.path.join(cwd, "docs", "planner-handover.md"), mtime=6_000_000)
        assert same(core.find_handover("planner", [shared], cwd), own)
        checks += 1

        # 9. Nothing to search, or something that cannot be searched, is None and never raises.
        #    An agent with no name still has a working directory, so a file there is found.
        cwd = new()
        assert core.find_handover("planner", [], None) is None
        assert core.find_handover("planner", [os.path.join(tmp, "gone")],
                                  os.path.join(tmp, "gone")) is None
        afile = touch(os.path.join(cwd, "not-a-folder.txt"))
        assert core.find_handover("planner", [afile], afile) is None
        top = touch(os.path.join(cwd, "HANDOVER.md"))
        assert same(core.find_handover(None, ["ignored"], cwd), top)
        assert same(core.find_handover("?", [], cwd), top)
        checks += 1

        # 10. CHEAP. Agents often share a working directory, and within one pass each folder is
        #     listed once, not once per agent.
        cwd = new()
        for d in ("docs", "src", "tests"):
            touch(os.path.join(cwd, d, "deeper", "readme.md"))
        calls = []
        real = os.scandir

        def counting(path):
            calls.append(path)
            return real(path)
        os.scandir = counting
        try:
            cache = {}
            core.find_handover("planner", [], cwd, cache=cache)
            first = len(calls)
            core.find_handover("reviewer", [], cwd, cache=cache)
            core.find_handover("tester", [], cwd, cache=cache)
        finally:
            os.scandir = real
        assert first == 7, "expected cwd, 3 folders and 3 below them, listed %d" % first
        assert len(calls) == first, "listed the same folders again in one pass"
        checks += 1

        # 11. And bounded. Under a working directory with a huge tree (a home directory, a drive
        #     root), at most HANDOVER_BUDGET folders are listed, the top level first.
        cwd = new()
        top = touch(os.path.join(cwd, "HANDOVER.md"))
        for i in range(12):
            touch(os.path.join(cwd, "d%02d" % i, "e", "x.md"))
        calls[:] = []
        saved_budget, core.HANDOVER_BUDGET = core.HANDOVER_BUDGET, 5
        os.scandir = counting
        try:
            got = core.find_handover("planner", [], cwd)
        finally:
            os.scandir = real
            core.HANDOVER_BUDGET = saved_budget
        assert same(got, top)
        assert len(calls) <= 5, "listed %d folders on a budget of 5" % len(calls)
        checks += 1

        # 12. The working directory comes from Claude Code's own session record. Junk there is
        #     no directory at all, never a guess.
        os.makedirs(core.CC_SESSIONS)
        recs = {"a": {"pid": 101, "sessionId": "sid-a", "name": "myproject-1a", "cwd": cwd},
                "b": {"pid": 102, "sessionId": "sid-b", "name": "myproject-2b", "cwd": 42},
                "c": {"pid": 103, "sessionId": "sid-c", "name": "myproject-3c"}}
        for rec in recs.values():
            core.save(os.path.join(core.CC_SESSIONS, "%d.json" % rec["pid"]), rec)
        known = core.claude_sessions()
        assert same(known["sid-a"]["cwd"], cwd), known
        assert known["sid-b"]["cwd"] is None and known["sid-c"]["cwd"] is None, known
        for rec in recs.values():
            os.remove(os.path.join(core.CC_SESSIONS, "%d.json" % rec["pid"]))
        checks += 1

        # 13. Extra folders come only from the environment now. With none set there are none:
        #     the agent's own directory is searched anyway.
        assert core.default_handover_dirs() == []
        os.environ["CLAUDE_NUDNIK_HANDOVER_DIRS"] = os.pathsep.join(["one", "", "two"])
        assert core.default_handover_dirs() == ["one", "two"]
        del os.environ["CLAUDE_NUDNIK_HANDOVER_DIRS"]
        checks += 1

        # 14. End to end: a compacted agent's wake names the handover in ITS OWN working
        #     directory, found through its session record.
        proj = new()
        doc = touch(os.path.join(proj, "docs", "planner-handover.md"))
        touch(os.path.join(proj, "HANDOVER.md"), mtime=9_000_000)
        core.save(os.path.join(core.CC_SESSIONS, "111.json"),
                  {"pid": 111, "sessionId": SID, "name": "myproject-1a", "cwd": proj})
        core.live_sessions = lambda: {SID: 111}
        core.measure = lambda sid, entrypoint=None: {
            "tokens": 970_000, "window": 1_000_000, "pct": None, "name": "planner",
            "model": "claude-opus-5", "idle_min": 0.0, "stale": True}
        core.save(core.STATE, {})
        rows, _, alerts, _ = core.scan(90.0, 40.0, [])
        assert same(rows[0]["handover"], doc), rows[0]["handover"]
        wake = [a for a in alerts if a["event"] == "WAKE"]
        assert wake and ("handover file back before your next action (%s)" % rows[0]["handover"]
                         in wake[0]["message"]), wake
        checks += 1

        # 15. ANOTHER AGENT'S FILE IS NEVER HANDED OVER. In a shared working directory, a file
        #     named for another running agent is that agent's, not a generic one for whoever has
        #     no file of its own. A plain HANDOVER.md still is, even when the other file is newer.
        cwd = new()
        builder = touch(os.path.join(cwd, "docs", "builder-handover.md"), mtime=2_000_000)
        running = {"builder", "reviewer"}
        assert core.find_handover("reviewer", [], cwd, others=running) is None
        assert core.find_handover(None, [], cwd, others=running) is None
        assert same(core.find_handover("builder", [], cwd, others=running), builder)
        generic = touch(os.path.join(cwd, "HANDOVER.md"), mtime=1_000_000)
        assert same(core.find_handover("reviewer", [], cwd, others=running), generic)
        assert same(core.find_handover("builder", [], cwd, others=running), builder)
        checks += 1

        # 16. A NAME IS MATCHED AS A WHOLE WORD. As a substring, "ui" claimed builder-handover.md
        #     over the agent's own newer generic file, "end" claimed frontend-handover.md in a
        #     shared folder, and "hand" or "over" claimed every file there is.
        cwd = new()
        generic = touch(os.path.join(cwd, "HANDOVER.md"), mtime=5_000_000)
        touch(os.path.join(cwd, "docs", "builder-handover.md"), mtime=1_000_000)
        assert same(core.find_handover("ui", [], cwd), generic)
        shared = new()
        touch(os.path.join(shared, "frontend-handover.md"))
        for name in ("end", "front", "hand", "over", "handover", "md", "handover-bot"):
            assert core.find_handover(name, [shared]) is None, name
        assert same(core.find_handover("frontend-2", [shared]),
                    os.path.join(shared, "frontend-handover.md"))
        assert core.seat_stem("planner.v2") == "planner" and core.seat_stem("?") is None
        checks += 1

        # 17. The working directory's OWN name says which project it is, not which agent. A
        #     project folder that happens to share a running agent's name does not make every
        #     file at its top that agent's.
        cwd = os.path.join(new(), "builder")
        top = touch(os.path.join(cwd, "HANDOVER.md"))
        assert same(core.find_handover("reviewer", [], cwd, others=running), top)
        assert same(core.find_handover("builder", [], cwd, others=running), top)
        checks += 1

        # 18. End to end: two agents share a working directory and only one has written its
        #     handover. Each pass measures every agent first, so the other is not sent it.
        proj = new()
        doc = touch(os.path.join(proj, "docs", "builder-handover.md"))
        sid2 = "34343434-5656-7878-9090-121212121212"
        core.save(os.path.join(core.CC_SESSIONS, "111.json"),
                  {"pid": 111, "sessionId": SID, "name": "myproject-1a", "cwd": proj})
        core.save(os.path.join(core.CC_SESSIONS, "112.json"),
                  {"pid": 112, "sessionId": sid2, "name": "myproject-2b", "cwd": proj})
        core.live_sessions = lambda: {SID: 111, sid2: 112}
        names = {SID: "builder", sid2: "reviewer"}
        core.measure = lambda sid, entrypoint=None: {
            "tokens": 970_000, "window": 1_000_000, "pct": None, "name": names[sid],
            "model": "claude-opus-5", "idle_min": 0.0, "stale": True}
        core.save(core.STATE, {})
        rows, _, alerts, _ = core.scan(90.0, 40.0, [])
        got = dict((r["name"], r["handover"]) for r in rows)
        assert same(got["builder"], doc) and got["reviewer"] is None, got
        wake = dict((a["seat"], a["message"]) for a in alerts if a["event"] == "WAKE")
        assert "builder-handover" not in wake["reviewer"], wake["reviewer"]
        assert "before your next action. Treat it" in wake["reviewer"], wake["reviewer"]
        checks += 1

        print("%d checks passed" % checks)
        return 0
    finally:
        if saved_env is not None:
            os.environ["CLAUDE_NUDNIK_HANDOVER_DIRS"] = saved_env
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
