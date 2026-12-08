"""Record this session's messaging address and token, so a watcher can reach it.

WHY THIS EXISTS
  A session's addressable name is assigned by the messaging layer and is not visible to the
  session itself. `/rename` does not survive a process restart, so a name recorded today is
  wrong tomorrow with no event anyone can observe. But a hook CAN see its own session id and
  its own messaging socket, so it can register the one address that never needs a name.

WHEN IT RUNS, AND WHY TWICE
  On every SessionStart source (startup, resume, clear, compact), so the entry repairs itself
  after the exact events that break it.

  AND on Stop, which fires at the end of every turn. SessionStart alone is not enough: a session
  that has never registered stays unreachable until its next lifecycle event, and for a long
  running agent that event is its own compaction, which is the one moment a warning needed to
  arrive BEFORE. Registering per turn makes an agent reachable within one turn instead, and any
  entry that goes stale repairs itself the same way.

  The messaging socket and token are ordinary environment variables of the Claude process, so a
  hook of any type inherits them. Nothing about this is specific to SessionStart.

ONE FILE PER SESSION, deliberately. A shared registry written by twenty concurrent sessions
loses updates; a directory of per-session files cannot. Pruning is then just deleting files.

CONTAINS A CREDENTIAL. The messaging token is what authorises delivery into this session. It
is local-only, useless from another machine, and dies with the session, but it is still a
credential: on Linux and macOS the file is created 0600 inside a 0700 directory, on Windows it
relies on the user profile's ACL, it is never echoed, and it must never be committed to a
repository.

PRINTS NOTHING. SessionStart stdout is injected into the model's context, so anything this
wrote would cost every session context on every start. Silence is the contract.

Installed by `python src/claude_nudnik/install.py`, which wires both events into the user's
own ~/.claude/settings.json for you. To wire it by hand, see Manual setup in the README.
"""

import json
import os
import sys
import time

HOME = os.path.expanduser("~")
DATA_DIR = os.environ.get("CLAUDE_NUDNIK_HOME") or os.path.join(HOME, ".claude-nudnik")
REG_DIR = os.path.join(DATA_DIR, "registry")


def private_dir(path):
    """0700 on Linux and macOS. On Windows the user profile's ACL already keeps other users out.

    The mode goes to makedirs, so a new directory is never open to others, not even for the
    moment before the chmod. The chmod stays, for a directory that already existed.

    Not on Windows: there, from Python 3.13 (and security releases that backported it), exactly
    0o700 becomes a protected ACL of SYSTEM, Administrators and the owner, which can lock a
    non-elevated app out of a directory that an elevated session created.
    """
    if os.name == "nt":
        os.makedirs(path, exist_ok=True)
        return
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}

    session_id = payload.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    socket = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")

    # No session id, or messaging not enabled here: nothing useful to record. Leave silently.
    if not session_id or not socket or not token:
        return

    private_dir(DATA_DIR)
    private_dir(REG_DIR)

    entry = {
        "session_id": session_id,
        "socket": socket,
        "token": token,
        "pid": os.getppid(),
        "cwd": payload.get("cwd") or os.getcwd(),
        "transcript": payload.get("transcript_path"),
        # SessionStart carries a source (startup / resume / clear / compact); Stop does not,
        # so fall back to the event name. This is the only record of how an entry got here.
        "source": payload.get("source") or payload.get("hook_event_name"),
        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    path = os.path.join(REG_DIR, session_id + ".json")
    tmp = path + ".tmp"
    # Created 0600, so the token is never readable by others, not even before a chmod. Windows
    # reads only the write bit from the mode (set here: clear, it would make the file read-only).
    # O_BINARY exists only on Windows, and stops the descriptor translating newlines.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        # The mode above only applies to a NEW file. A temp file left behind by a run that died
        # keeps whatever mode it had, so tighten it before the token goes in.
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        json.dump(entry, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())          # the rename is only atomic once the bytes are on disk
    os.replace(tmp, path)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass                            # fail open: never stop a session from starting
    finally:
        sys.exit(0)
