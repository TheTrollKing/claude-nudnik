"""Can the app still reach an agent after it restarts, compacts or crashes?

Two things decide that, and both fail quietly if they are wrong. The hook has to be wired to
an event that comes round often enough, and a registry entry has to be checked against Claude
Code's own record before a credential is written into it.

    python tests/test_reachability.py
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *relpath))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def main():
    tmp = tempfile.mkdtemp(prefix="nudnik-reach-")
    checks = 0
    try:
        os.environ["CLAUDE_NUDNIK_HOME"] = tmp
        gui = load("nudnik_gui", ("src", "claude_nudnik", "gui.py"))
        assert gui.core.DATA_DIR == tmp, gui.core.DATA_DIR

        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        os.makedirs(gui.core.REG_DIR, exist_ok=True)

        # 1. No entry at all: refused, and the reason says it is not reachable YET.
        err = gui.deliver(sid, "hello")
        assert err and "cannot be reached yet" in err, err
        checks += 1

        with open(os.path.join(gui.core.REG_DIR, sid + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"session_id": sid, "socket": "/tmp/socket-A", "token": "x" * 32}, fh)

        # 2. THE ONE THAT MATTERS. Claude Code says the session listens somewhere else, so the
        #    entry is stale. A socket path is reused once its owner is gone, so writing the
        #    token there could hand it to another process. Refused, and named as stale.
        err = gui.deliver(sid, "hello", expect_socket="/tmp/socket-B")
        assert err and "stale" in err, err
        checks += 1

        # 3. The guard must not block a good entry. Agreeing sockets get through the check and
        #    fail later, at the connection, which is a different error entirely.
        err = gui.deliver(sid, "hello", expect_socket="/tmp/socket-A")
        assert err and "stale" not in err, "the guard refused a matching entry: %s" % err
        checks += 1

        # 4. No error message may ever carry the token.
        for err in (gui.deliver(sid, "hi", "/tmp/socket-B"), gui.deliver(sid, "hi", "/tmp/socket-A")):
            assert "x" * 32 not in (err or ""), "an error message leaked the token"
        checks += 1

        # 5. The hook is wired to BOTH events. SessionStart alone leaves a long running agent
        #    unreachable until its own compaction, which is the moment the warning was for.
        install = load("nudnik_install", ("src", "claude_nudnik", "install.py"))
        assert install.EVENTS == ("SessionStart", "Stop"), install.EVENTS
        checks += 1

        # 6. A half install is reported as missing, not as installed.
        cfg = {"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "py .../register-session.py"}]}]}}
        assert install.missing(cfg) == ["Stop"], install.missing(cfg)
        assert install.installed_on(cfg, "SessionStart") is True
        checks += 1

        # 7. Install writes both, and removal takes both out again.
        install.SETTINGS = os.path.join(tmp, "settings.json")
        install.save(cfg)
        for event in install.EVENTS:
            install.entries(cfg, event)
            if event in install.missing(cfg):
                install.entries(cfg, event).append(
                    {"hooks": [{"type": "command", "command": install.hook_command()}]})
        assert install.missing(cfg) == [], install.missing(cfg)
        for event in install.EVENTS:
            for e in list(install.entries(cfg, event)):
                e["hooks"] = [h for h in e["hooks"] if install.MARKER not in h["command"]]
            cfg["hooks"][event] = [e for e in install.entries(cfg, event) if e.get("hooks")]
        assert install.missing(cfg) == list(install.EVENTS), install.missing(cfg)
        checks += 1

        # 8. A settings file that does not parse is refused outright. Editing one blindly is how
        #    every setting in it gets disabled with nothing reporting it.
        bad = os.path.join(tmp, "broken.json")
        open(bad, "w", encoding="utf-8").write("{ not json")
        install.SETTINGS = bad
        try:
            install.load_settings()
            raise AssertionError("a broken settings file was accepted")
        except SystemExit as exc:
            assert "does not parse" in str(exc), exc
        checks += 1

        # 9. No console at all. pythonw and windowed builds start with sys.stdout and sys.stderr
        #    set to None, so a module that touches either while it loads stops the app before
        #    its window opens, with nowhere to say why. Loading must not touch them.
        saved, failure = (sys.stdout, sys.stderr), None
        try:
            sys.stdout = sys.stderr = None
            for name, rel in (("nudnik_core_noconsole", ("src", "claude_nudnik", "core.py")),
                              ("nudnik_gui_noconsole", ("src", "claude_nudnik", "gui.py"))):
                try:
                    load(name, rel)
                except Exception as exc:
                    failure = "%s: %s: %s" % (rel[-1], type(exc).__name__, exc)
                    break
        finally:
            sys.stdout, sys.stderr = saved
        assert failure is None, "loading with no console failed: %s" % failure
        checks += 1

        print("%d checks passed" % checks)
        return 0
    finally:
        os.environ.pop("CLAUDE_NUDNIK_HOME", None)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
