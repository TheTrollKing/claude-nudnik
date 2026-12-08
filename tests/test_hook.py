"""Does the registration hook stay silent and harmless on every path, and keep its token private?

The hook runs inside every Claude Code session, at its start and at the end of every turn. Its
SessionStart output is added to the model's context, and a hook that fails can fail the turn, so
it must print nothing and exit 0 whatever it is given. When it does write, the file holds a
credential, so on Linux and macOS it must be readable by its owner only.

Each case runs the real script in a child process, with its data folder in a temporary
directory and the session's messaging variables set explicitly. They are never inherited: run
inside a Claude Code session, the inherited ones would be that session's real token.

    python tests/test_hook.py
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "hooks", "register-session.py")
SID = "56565656-7878-9090-1212-343434343434"
TOKEN = "test-token-not-real"
POSIX = os.name != "nt"


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class Sandbox(object):
    def __init__(self, tmp):
        self.tmp = tmp
        self.home = os.path.join(tmp, "home")
        self.data = os.path.join(tmp, "data")          # not created: the hook makes it
        self.reg = os.path.join(self.data, "registry")
        os.makedirs(self.home)

    def env(self, socket=None, token=None, session=None):
        # Nothing Claude-related is inherited, and every path the hook could use is in tmp.
        env = dict((k, v) for k, v in os.environ.items()
                   if not k.upper().startswith(("CLAUDE", "ANTHROPIC")))
        env["CLAUDE_NUDNIK_HOME"] = self.data
        env["HOME"] = env["USERPROFILE"] = self.home
        for name, value in (("CLAUDE_CODE_MESSAGING_SOCKET", socket),
                            ("CLAUDE_CODE_MESSAGING_TOKEN", token),
                            ("CLAUDE_CODE_SESSION_ID", session)):
            if value is not None:
                env[name] = value
        return env

    def run(self, stdin, **env):
        """(returncode, stdout, stderr). stdin None means the hook gets a closed stdin."""
        kwargs = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin.encode()}
        p = subprocess.run([sys.executable, HOOK], env=self.env(**env), cwd=self.tmp,
                           capture_output=True, timeout=60, **kwargs)
        return p.returncode, p.stdout, p.stderr

    def entry(self):
        with open(os.path.join(self.reg, SID + ".json"), encoding="utf-8") as fh:
            return json.load(fh)


def silent(result, what):
    code, out, err = result
    assert code == 0, "%s: exit %r, stderr %r" % (what, code, err)
    assert out == b"" and err == b"", "%s printed %r %r" % (what, out, err)


def main():
    tmp = tempfile.mkdtemp(prefix="nudnik-hook-")
    checks = 0
    good = json.dumps({"session_id": SID, "cwd": tmp, "hook_event_name": "Stop"})
    try:
        box = Sandbox(tmp)

        # 1. Nothing usable on stdin, or messaging not enabled in the session: it writes nothing,
        #    prints nothing and exits 0. Every one of these is an ordinary session to Claude Code.
        for what, stdin, env in (
                ("empty stdin", "", {"socket": "s", "token": TOKEN}),
                ("closed stdin", None, {"socket": "s", "token": TOKEN}),
                ("invalid JSON", "{ not json", {"socket": "s", "token": TOKEN}),
                ("a JSON list", "[1, 2]", {"socket": "s", "token": TOKEN}),
                ("JSON null", "null", {"socket": "s", "token": TOKEN}),
                ("no messaging socket", good, {"token": TOKEN}),
                ("no messaging token", good, {"socket": "s"}),
                ("no session id anywhere", json.dumps({"cwd": tmp}),
                 {"socket": "s", "token": TOKEN})):
            silent(box.run(stdin, **env), what)
            assert not os.path.exists(os.path.join(box.reg, SID + ".json")), what
        checks += 1

        # 2. A real registration writes one file named after the session, holding the socket and
        #    the token, through a temp file that is renamed away.
        silent(box.run(good, socket="/tmp/socket-A", token=TOKEN), "a good payload")
        entry = box.entry()
        assert entry["session_id"] == SID and entry["socket"] == "/tmp/socket-A", entry
        assert entry["token"] == TOKEN and entry["source"] == "Stop", entry
        assert os.listdir(box.reg) == [SID + ".json"], os.listdir(box.reg)
        checks += 1

        # 3. PRIVATE. On Linux and macOS the file is 0600 and both folders 0700. On Windows the
        #    user profile's ACL is what protects it, and the mode is not checked.
        if POSIX:
            assert mode(os.path.join(box.reg, SID + ".json")) == 0o600
            assert mode(box.reg) == 0o700 and mode(box.data) == 0o700
        checks += 1

        # 4. The session id can come from the environment when the payload has none.
        os.remove(os.path.join(box.reg, SID + ".json"))
        silent(box.run(json.dumps({"cwd": tmp}), socket="s", token=TOKEN, session=SID),
               "a session id from the environment")
        assert box.entry()["token"] == TOKEN
        checks += 1

        # 5. A temp file left behind by a run that died keeps its own mode, so the hook tightens
        #    it before the token goes in.
        tmpfile = os.path.join(box.reg, SID + ".json.tmp")
        with open(tmpfile, "w", encoding="utf-8") as fh:
            fh.write("left over")
        if POSIX:
            os.chmod(tmpfile, 0o644)
        silent(box.run(good, socket="s", token=TOKEN), "a leftover temp file")
        assert not os.path.exists(tmpfile) and box.entry()["token"] == TOKEN
        if POSIX:
            assert mode(os.path.join(box.reg, SID + ".json")) == 0o600
        checks += 1

        # 6. Failures it cannot get past are still silent: a leftover temp file it may not
        #    write, and a registry path that is a file rather than a folder.
        with open(tmpfile, "w", encoding="utf-8") as fh:
            fh.write("left over")
        os.chmod(tmpfile, stat.S_IREAD)
        try:
            silent(box.run(good, socket="s", token=TOKEN), "a read-only temp file")
        finally:
            os.chmod(tmpfile, stat.S_IREAD | stat.S_IWRITE)
        shutil.rmtree(box.reg)
        with open(box.reg, "w", encoding="utf-8") as fh:
            fh.write("not a folder")
        silent(box.run(good, socket="s", token=TOKEN), "a registry path that is a file")
        checks += 1

        print("%d checks passed" % checks)
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
