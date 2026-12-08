"""claude-nudnik core: find every Claude Code session on this machine, measure how full its
context is, and decide which ones are due a message.

The desktop UI (gui.py) loads this module by its file path, and does the drawing and the
sending itself. Importing it runs nothing: it defines constants and functions, and reads or
writes no file until one of them is called.

An agent cannot see how full its own context is. That number is drawn in the human's
terminal and never enters the model's context. Turning on the built-in gauge is not a
fix: it attaches to every tool result, and on a real 950,000-token session that was
9,015 injections, roughly 15% of the window spent watching the window.

So the watch lives out here. It costs a session nothing until that session is in
trouble, and then it costs one message.

WHAT IT WATCHES
  NEAR_FULL   at or past the threshold, about to compact. Due: write your handover now.
  COMPACTED   it has compacted. Read straight off the transcript, from a record flagged
              isCompactSummary, so an idle agent is seen the moment it happens rather than
              when it next speaks.
  WAKE        it has compacted and not spoken since. Due: read your handover back.
              A hook cannot do this. Measured on a live agent: it compacted at 21:12:16, the
              hook's text was on disk at 21:12:17, and it sat SILENT for 79 seconds. A
              message arrived at 21:13:35 and it read its handover 13 seconds later. A hook
              injects context into a turn; it does not create one.
  RESTARTED   a known session is running under a new pid. Shown, never sent: a resumed
              session replays its transcript and has lost nothing. It is worth seeing
              because that session's messaging address was reassigned.
  Plus the reminders the user sets up: INSTRUCTIONS for agents ticked in the UI, and CUSTOM
  for an agent with its own message and percentages.
  The words of the handover, wake and instructions messages are settings, edited in the UI.
  MSG_FULL, MSG_BACK and MSG_INSTRUCTIONS below are only the defaults.

HOW IT KNOWS, all from ordinary data. No API calls, no agent polling, no cost to any session:
  session id   Claude Code's own record at ~/.claude/sessions/<pid>.json, trusted only when its
               procStart matches the running pid, plus the --resume=<uuid> flag on each claude
               process command line. The flag alone misses every session started fresh.
  context      the last usage record in that session's transcript JSONL
  agent name   the agentName field in the same transcript
  address      the name in Claude Code's own session record, matched to the running pid. The
               token comes from the per-session registry the hook in hooks/ writes, keyed on
               SESSION ID. Never on the messaging ref or an agent name: both change on a restart
               with no event anyone can observe.

WHAT THE CALLER DOES
  scan() returns the rows to show, the state to save, and the messages that are due. It sends
  nothing and records nothing as told. The caller delivers each message and calls the matching
  mark_*() only once delivery succeeded, so a send that failed is offered again next pass.

THE REGISTRY IS PRUNED EVERY PASS. An entry whose session is no longer running is deleted,
so the directory cannot grow without limit and no dead session's token is kept.

PORTABILITY
  Runs on Windows, Linux and macOS. Process discovery prefers psutil when installed and
  falls back to the platform's own tool, so there are no required dependencies. All state
  lives in ~/.claude-nudnik, or wherever CLAUDE_NUDNIK_HOME points, never beside the code.
"""

import fnmatch
import glob
import json
import os
import platform
import re
import subprocess
import time

IS_WINDOWS = platform.system() == "Windows"
HOME = os.path.expanduser("~")
DATA_DIR = os.environ.get("CLAUDE_NUDNIK_HOME") or os.path.join(HOME, ".claude-nudnik")
PROJECTS = os.path.join(HOME, ".claude", "projects")
MAPPING = os.path.join(DATA_DIR, "addresses.json")
STATE = os.path.join(DATA_DIR, "state.json")
SETTINGS = os.path.join(DATA_DIR, "settings.json")
REG_DIR = os.path.join(DATA_DIR, "registry")
CC_SESSIONS = os.path.join(HOME, ".claude", "sessions")
# Claude Code's own config, where the client data that can change a model's output limit is cached.
CLAUDE_JSON = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or HOME, ".claude.json")

WINDOWS_BY_MODEL = {
    "claude-opus-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-haiku-4-5-20251001": 200_000,
}
DEFAULT_WINDOW = 1_000_000

# WHY A READING IS NOT JUST tokens/window.
# The app shows what the editor's context gauge shows, because that is the number a developer
# watches. It uses the same formula as the VS Code extension's context gauge, rather than one
# fitted to readings:
#
#     used% = tokens / (contextWindow - maxOutputTokens - 13,000)
#
# tokens is the same sum measure() takes. maxOutputTokens is the model's DEFAULT output limit, as
# Claude Code reports it in its result's modelUsage: its compiled per-model default, unless the
# per-client output-limit override Claude Code caches in ~/.claude.json changes it, clamped to
# the model's upper limit.
#
# That override is why one constant could not work. A flat +64,000 tokens was fitted on a machine
# with no override, where claude-opus-5 reserves 64,000 and the divisor is 923,000; it agreed with
# the editor within 0.2 points in the 74-83% band it was fitted in. A machine whose override
# raises the reserve to 128,000 divides by 859,000 instead, and there an agent at 548,065 tokens
# read 61.2% against the editor's 63.8% ("36% remaining"). Both are reproduced exactly by the
# formula.
AUTOCOMPACT_BUFFER = 13_000
# Claude Code's compiled (default, upper) output limits, used when no client data overrides them.
MAX_OUTPUT_BY_MODEL = {
    "claude-opus-5": (64_000, 128_000),
    "claude-opus-4-8": (64_000, 128_000),
    "claude-sonnet-5": (64_000, 128_000),
    "claude-fable-5": (64_000, 128_000),
    "claude-haiku-4-5-20251001": (32_000, 64_000),
}
DEFAULT_MAX_OUTPUT = (32_000, 128_000)     # Claude Code's own fallback for a model it does not know
RESUME_RE = re.compile(r"--resume[= ]([0-9a-fA-F-]{36})")


# ---------------------------------------------------------------- discovery

def _sessions_psutil():
    """Preferred when available: one code path for every platform."""
    import psutil
    found = {}
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (p.info.get("name") or "").lower()
            if "claude" not in name:
                continue
            hit = RESUME_RE.search(" ".join(p.info.get("cmdline") or []))
            if hit:
                found[hit.group(1)] = p.info["pid"]
        except Exception:
            continue
    return found


def _sessions_windows():
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | "
          "Where-Object { $_.CommandLine -match '--resume=' } | "
          "ForEach-Object { if ($_.CommandLine -match '--resume=([0-9a-f-]{36})') "
          "{ '{0}|{1}' -f $Matches[1], $_.ProcessId } }")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         capture_output=True, text=True, timeout=90).stdout
    found = {}
    for line in out.splitlines():
        bits = line.strip().split("|")
        if len(bits) == 2 and bits[1].isdigit():
            found[bits[0]] = int(bits[1])
    return found


def _sessions_posix():
    """Linux and macOS. `ps -eo pid=,args=` is present on both."""
    out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True,
                         timeout=90).stdout
    found = {}
    for line in out.splitlines():
        line = line.strip()
        if "claude" not in line:
            continue
        head, _, rest = line.partition(" ")
        if not head.isdigit():
            continue
        hit = RESUME_RE.search(rest)
        if hit:
            found[hit.group(1)] = int(head)
    return found


def _proc_start_windows(pid):
    """The process creation time as a FILETIME integer string, or None if it is not running.

    That is what Claude Code writes as procStart on Windows: 100ns ticks since 1601, checked
    equal on live sessions. A process that has exited can still be opened while anything holds a
    handle to it, and keeps its creation time, so it must also be confirmed still running.
    """
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = w.HANDLE
    k.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    k.GetProcessTimes.restype = w.BOOL
    k.GetProcessTimes.argtypes = (w.HANDLE,) + (ctypes.POINTER(w.FILETIME),) * 4
    k.GetExitCodeProcess.restype = w.BOOL
    k.GetExitCodeProcess.argtypes = (w.HANDLE, ctypes.POINTER(w.DWORD))
    k.CloseHandle.argtypes = (w.HANDLE,)
    PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE = 0x1000, 259
    h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        code = w.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != STILL_ACTIVE:
            return None
        made, ended, kern, user = w.FILETIME(), w.FILETIME(), w.FILETIME(), w.FILETIME()
        if not k.GetProcessTimes(h, ctypes.byref(made), ctypes.byref(ended),
                                 ctypes.byref(kern), ctypes.byref(user)):
            return None
        return str((made.dwHighDateTime << 32) | made.dwLowDateTime)
    finally:
        k.CloseHandle(h)


def _proc_start(pid):
    """When a pid started, in the units Claude Code writes as procStart. None if unknowable.

    On Linux both are field 22 of /proc/<pid>/stat, clock ticks since boot. On Windows both are
    the process creation time as a FILETIME. Each was checked equal on live sessions. macOS has
    not been checked, so there it is None and only a resumed session is found.
    """
    if pid <= 0:
        return None
    if IS_WINDOWS:
        try:
            return _proc_start_windows(pid)
        except Exception:
            return None
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii", errors="replace") as fh:
            # The command name is field 2 and may itself contain spaces or ")", so split after
            # the LAST ")" rather than on whitespace from the start.
            return fh.read().rpartition(")")[2].split()[19]
    except (OSError, IndexError, ValueError):
        return None


def _sessions_records():
    """session id -> pid, from Claude Code's own records in ~/.claude/sessions/<pid>.json.

    The --resume flag only exists on a session that was RESUMED. A session started fresh, which
    is every new chat the editor opens, carries no session id on its command line at all, so
    the process probes cannot see it. Its record names it from the moment it starts.

    A record is left behind by every process that ever ran, and pids are recycled, so "the pid
    is alive" proves nothing: some unrelated process may hold it now. The record's procStart has
    to match the running process's own start time. Where that cannot be read (macOS, so far)
    the record is not trusted and the process probes stand alone.
    """
    found, started = {}, {}
    for f in glob.glob(os.path.join(CC_SESSIONS, "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                rec = json.load(fh)
            sid, pid = rec.get("sessionId"), int(rec.get("pid"))
        except Exception:
            continue
        if not sid or rec.get("procStart") is None:
            continue
        if _proc_start(pid) != str(rec["procStart"]):
            continue                   # dead, or its pid now belongs to something else
        # Two live records for one session should not happen. If it does, the newer start wins.
        if sid not in found or (rec.get("startedAt") or 0) > started[sid]:
            found[sid], started[sid] = pid, rec.get("startedAt") or 0
    return found


def live_sessions():
    """session id -> pid, for every running Claude Code session on this machine."""
    found = {}
    for probe in (_sessions_psutil, _sessions_windows if IS_WINDOWS else _sessions_posix):
        try:
            found = probe()
            if found:
                break
        except Exception:
            continue
    # Claude Code's record wins where both know a session: it is the same record the address is
    # matched against in claude_sessions(), so the two can never disagree about the pid.
    try:
        found.update(_sessions_records())
    except Exception:
        pass
    return found


# ---------------------------------------------------------------- measurement

_client_data = {"key": None, "slots": []}


def _client_slots():
    """[(fetched_at, entrypoint, overrides)] from ~/.claude.json, newest first. [] if unreadable.

    overrides is that slot's per-model output-limit map, or None if it carries none. Claude Code
    caches its client data in one slot per surface (claude-vscode, claude-desktop, ...), and
    they differ: on the machine this was checked on, the editor's slots raised claude-opus-5's
    output limit to 128,000 and the desktop app's slot did not. Re-read only when the file
    changes, since it is read for every session on every pass.
    """
    try:
        st = os.stat(CLAUDE_JSON)
        # Size as well as time: a coarse filesystem clock can give two writes the same mtime.
        key = (CLAUDE_JSON, st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if _client_data["key"] != key:
        raw = load(CLAUDE_JSON, {})
        slots = raw.get("clientDataCacheSlots") if isinstance(raw, dict) else None
        out = []
        for slot in (slots.values() if isinstance(slots, dict) else ()):
            if not isinstance(slot, dict):
                continue
            data = slot.get("data") if isinstance(slot.get("data"), dict) else {}
            at = slot.get("at") if isinstance(slot.get("at"), (int, float)) else 0
            out.append((at, slot.get("entrypoint"), data.get("heather_vale")))
        out.sort(key=lambda t: -t[0])
        _client_data["key"], _client_data["slots"] = key, out
    return _client_data["slots"]


def max_output_tokens(model, entrypoint=None):
    """The output limit Claude Code reserves for this model, exactly as its gauge uses it.

    The slot for the session's own surface when it is known, otherwise the newest. A slot that
    exists but carries no override means the compiled default: another surface's value is not
    this session's.
    """
    default, upper = MAX_OUTPUT_BY_MODEL.get(model, DEFAULT_MAX_OUTPUT)
    slots = _client_slots()
    mine = [t for t in slots if t[1] == entrypoint] if entrypoint else slots
    if not mine:
        return default
    table = mine[0][2]
    if not isinstance(table, dict):
        return default
    value = table.get(model, table.get("%s[1m]" % model))
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return min(value, upper)
    return default

def transcript_for(sid):
    hits = glob.glob(os.path.join(PROJECTS, "*", sid + ".jsonl"))
    return hits[0] if hits else None


def read_tail(path, kb=400):
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > kb * 1024:
            fh.seek(size - kb * 1024)
            fh.readline()
        return fh.read().decode("utf-8", errors="replace").splitlines()


def measure(sid, entrypoint=None):
    path = transcript_for(sid)
    if not path:
        return None
    # A token count comes from a "usage" record, and only an assistant REPLY carries one. So a
    # session that has compacted and not spoken since has no record of its new size, and the
    # newest one on disk still describes the context it just threw away. Reading that number and
    # printing it is how a compacted agent goes on showing 97% through a refresh.
    #
    # The compaction itself IS on disk, as a record flagged isCompactSummary. Matched on that
    # field and never on the English sentence beside it: prose is not a contract.
    usage = model = None
    stale = False
    try:
        for line in read_tail(path):
            if '"usage"' not in line and '"isCompactSummary"' not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("isCompactSummary"):
                stale = True             # everything measured before this describes a dead context
                continue
            msg = obj.get("message") or {}
            got = msg.get("usage")
            if isinstance(got, dict) and ("cache_read_input_tokens" in got or "input_tokens" in got):
                usage, model = got, (msg.get("model") or model)
                stale = False            # it has spoken since, so the number is its own again
    except Exception:
        return None
    if not usage:
        return None
    tokens = (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
              + usage.get("cache_creation_input_tokens", 0) + usage.get("output_tokens", 0))
    name = None
    try:
        for line in reversed(read_tail(path, kb=1200)):
            hit = re.search(r'"(?:agentName|customTitle)":"([^"]+)"', line)
            if hit:
                name = hit.group(1)
                break
    except Exception:
        pass
    window = WINDOWS_BY_MODEL.get(model, DEFAULT_WINDOW)
    # Raw tokens past the window means the WINDOW is wrong, not that the session is overfull.
    # Report it as unknown rather than raise a false alarm on a bad denominator. Checked against
    # the whole window, never the usable part, or an ordinary full session would trip it.
    if tokens > window:
        window = None
    usable = None
    if window:
        usable = window - max_output_tokens(model, entrypoint) - AUTOCOMPACT_BUFFER
    pct = None
    if usable and usable > 0 and not stale:
        # Clamped, as the editor clamps it: past this point the question is not how far over it
        # is. It is full.
        pct = min(100.0, tokens * 100.0 / usable)
    return {"tokens": tokens, "model": model or "?", "window": window, "usable": usable,
            "name": name, "stale": stale, "pct": pct,
            "idle_min": (time.time() - os.path.getmtime(path)) / 60.0}


# ---------------------------------------------------------------- handover files

HANDOVER_PATTERN = "*handover*.md"       # matched against the LOWERCASED file name
# Folders never searched: version control, dependencies, virtual environments and build output.
# None is where an agent writes notes, and node_modules alone can hold more folders than the rest
# of a repository put together. Any other folder whose name starts with a dot is skipped too.
HANDOVER_SKIP = frozenset((".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"))
# At most this many folders are listed under one root. The lookup runs for every session on every
# pass, and an agent started in a home directory or a drive root must not turn it into a crawl.
HANDOVER_BUDGET = 300


def _hidden(entry):
    """A dot folder anywhere, or a folder Windows marks hidden (AppData, for one)."""
    if entry.name.startswith("."):
        return True
    if IS_WINDOWS:
        try:
            # Free on Windows: os.scandir already holds the attributes, so this is no system call.
            return bool(entry.stat(follow_symlinks=False).st_file_attributes & 0x2)
        except (OSError, AttributeError):
            return False
    return False


def _handover_files(root, depth, cache=None):
    """[(path, mtime)] for every *handover*.md in root and up to `depth` folders below it.

    Listed with os.scandir and matched on the lowercased name, so HANDOVER.md, handover.md and
    Notes-Handover.MD are all found on every OS. glob cannot do that: it is case-sensitive on
    Linux and macOS. Breadth first under a budget, so the shallow levels are always covered.

    cache is a dict that lives for one pass. Agents often share a working directory, and each
    folder is then listed once per pass rather than once per agent.
    """
    key = (root, depth)
    if cache is not None and key in cache:
        return cache[key]
    found, level, listed = [], [root], 0
    for d in range(depth + 1):
        below = []
        for folder in level:
            if listed >= HANDOVER_BUDGET:
                break
            listed += 1
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir():
                                if (d < depth and entry.name.lower() not in HANDOVER_SKIP
                                        and not _hidden(entry)):
                                    below.append(entry.path)
                            elif (fnmatch.fnmatchcase(entry.name.lower(), HANDOVER_PATTERN)
                                  and entry.is_file()):
                                found.append((entry.path, entry.stat().st_mtime))
                        except OSError:
                            continue
            except OSError:
                continue                   # gone, unreadable, or not a folder at all
        level = below
    if cache is not None:
        cache[key] = found
    return found


def _words(text):
    """The words in a file, folder or agent name, lowercased, split at anything that is not a
    letter or a digit: "builder-handover.md" is builder, handover and md.

    Names are matched as WHOLE WORDS, never as substrings. As a substring an agent called "ui"
    claims builder-handover.md, "end" claims frontend-handover.md, and "over" claims every file.
    """
    return set(w for w in re.split(r"[\W_]+", text.lower()) if w)


def seat_stem(seat):
    """The word an agent's handover files are matched on: the first word of its name, or None.

    So "planner-2" matches planner-handover.md. "handover" and "md" are in every file's name, so
    an agent whose name starts with one of them has no word to match on.
    """
    if not seat or seat == "?":
        return None
    words = re.split(r"[\W_]+", seat.lower())
    stem = next((w for w in words if w), None)
    return None if stem in ("handover", "md") else stem


def _carried(path, root=None):
    """The words a handover file carries: its own name's, and its folder's unless that folder is
    root. A working directory's own name says which project it is, not which agent."""
    words = _words(os.path.basename(path))
    folder = os.path.dirname(path)
    if root is None or os.path.normcase(os.path.normpath(folder)) != os.path.normcase(
            os.path.normpath(root)):
        words |= _words(os.path.basename(folder))
    return words


def find_handover(seat, dirs, cwd=None, cache=None, others=()):
    """The handover file an agent should read back after it compacts, or None.

    Two places are searched:
      dirs  the folders set with --handover-dir or CLAUDE_NUDNIK_HANDOVER_DIRS, and one level
            below each. They are shared between agents, so a file there counts only when its
            name or its folder carries the agent's name.
      cwd   the agent's own working directory, from its Claude Code session record, and two
            levels below it: cwd/HANDOVER.md, cwd/docs/handover.md, cwd/docs/notes/x-handover.md.

    A file whose name or folder carries the agent's name wins over one that does not, and the
    newest wins among equals. The name is matched on its first word, as a whole word, so
    "planner-2" matches planner-handover.md and "ui" does not match builder-handover.md.

    others are the first words of the other agents running now (see seat_stem). A file in the
    working directory that carries one of them belongs to that agent and is never handed to this
    one. The agent treats what it reads back as authoritative over its own summary, so another
    agent's handover is worse than none.
    """
    stem = seat_stem(seat)
    others = set(others) - set([stem, None])
    mine, generic = [], []
    if stem:
        for d in dirs or ():
            mine.extend(t for t in _handover_files(d, 1, cache) if stem in _carried(t[0]))
    if cwd:
        for t in _handover_files(cwd, 2, cache):
            words = _carried(t[0], cwd)
            if stem and stem in words:
                mine.append(t)
            elif not (words & others):
                generic.append(t)
    pool = mine or generic
    return max(pool, key=lambda t: t[1])[0] if pool else None


# ---------------------------------------------------------------- state

def load(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save(path, obj):
    """Temp file plus rename. A write that dies must never truncate the real file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())      # the rename is only atomic once the bytes are on disk
    os.replace(tmp, path)


# ---------------------------------------------------------------- settings

# THE THREE STANDING MESSAGES. These are the shipped defaults. Each one is a setting the user
# can reword from the Settings menu, and these stand only while the settings file holds nothing
# usable for it.
#
# Sent to every agent at the compaction percentage. A template: {pct}, {tokens} and {window} are
# filled in when it is sent, and a format spec may follow each, as below. {pct} is the % full
# column's reading, which reaches 100 at auto-compact, NOT tokens over window; the wording keeps
# the two apart so the numbers in one sentence never disagree.
#
# The fallback file carries the agent's name. Agents often share a working directory, and one
# HANDOVER.md there would be overwritten by each in turn and read back by all of them.
MSG_FULL = (
    "Write your handover now, before your next piece of work.\n"
    "You are {pct:.1f}% of the way to auto-compact ({tokens:,} tokens in a {window:,}-token "
    "window). You cannot see this number: it is shown to the human, not to you. When you "
    "compact, anything you have not written down will be replaced by a summary you do not "
    "control.\n"
    "Write or refresh your handover file, where your project's instructions say handovers go, "
    "or otherwise as <your-name>-handover.md in your working directory, so that agents sharing "
    "a folder do not overwrite each other's. Put in it what a summary loses: the exact next "
    "action, decisions already settled that you would otherwise re-argue, measurements that are "
    "expensive to retake, and the ticket, pull request and branch you are working on. Write it "
    "to a temporary file and then rename it. Do not reply first."
)
# Sent to an agent that compacted and has not spoken since. A template: {event} is what happened
# to it and {where} is " (path)" for the handover file found for it, or empty when none was.
MSG_BACK = (
    "You just {event}, so what you are holding is a summary and not your own notes. Read your "
    "handover file back before your next action{where}. Treat it as authoritative over the "
    "summary where the two disagree, then say in one line which file you read, or that you "
    "found none."
)
# Sent only to seats ticked in the Instructions column. NOT a template: it goes exactly as
# written, so a brace in it is just a brace.
MSG_INSTRUCTIONS = (
    "Re-read your project's instructions (CLAUDE.md and any file it points to) before "
    "continuing."
)
# Each standing message's settings key and shipped default.
MESSAGE_DEFAULTS = {
    "handover_message": MSG_FULL,
    "wake_message": MSG_BACK,
    "instructions_message": MSG_INSTRUCTIONS,
}

# The placeholders each template message can use, with the sample values the UI formats it with
# before saving. A message not listed here is sent exactly as written.
PLACEHOLDERS = {
    "handover_message": {"pct": 91.5, "tokens": 845_000, "window": 1_000_000},
    "wake_message": {"event": "compacted", "where": " (HANDOVER.md)"},
}


# What the user can change from the UI, and what stands when the file is absent.
DEFAULT_SETTINGS = {
    "compaction_pct": 90.0,              # stop and write your handover
    "instruction_pcts": [30.0, 60.0],    # re-read the project's instructions
    "instructions": [],                  # seats opted in, by seat name
    "instructions_message": MSG_INSTRUCTIONS,   # what those seats are sent
    "handover_message": MSG_FULL,        # what every agent is sent at compaction_pct
    "wake_message": MSG_BACK,            # what an agent is sent once it has compacted
    "custom": {},                        # seat name -> {"on", "pcts", "message"}
}


def _pcts(value, fallback):
    """Percentages a human typed or hand-edited, coerced into ones that can actually fire.

    A threshold of 0, of 400, or of "sixty" is not a setting. It is a reminder that never
    arrives, and silence out here is indistinguishable from nothing needing to be sent. So
    anything unusable is dropped and the fallback stands.
    """
    out = []
    for v in (value if isinstance(value, (list, tuple)) else [value]):
        try:
            f = round(float(v), 1)
        except (TypeError, ValueError):
            continue
        if 1.0 <= f <= 99.0 and f not in out:
            out.append(f)
    return sorted(out) or list(fallback)


def load_settings():
    """Never raises. A settings file that cannot be read must not stop the app from watching."""
    raw = load(SETTINGS, {})
    if not isinstance(raw, dict):
        raw = {}
    seats = raw.get("instructions")
    return {
        "compaction_pct": _pcts(raw.get("compaction_pct"),
                                [DEFAULT_SETTINGS["compaction_pct"]])[0],
        "instruction_pcts": _pcts(raw.get("instruction_pcts"),
                                  DEFAULT_SETTINGS["instruction_pcts"]),
        "instructions": sorted(s for s in seats if isinstance(s, str)) if isinstance(seats, list) else [],
        "instructions_message": _message(raw.get("instructions_message"), MSG_INSTRUCTIONS),
        "handover_message": _message(raw.get("handover_message"), MSG_FULL),
        "wake_message": _message(raw.get("wake_message"), MSG_BACK),
        "custom": _custom(raw.get("custom")),
    }


def _message(value, fallback):
    """A message a human typed or hand-edited. Blank is not a setting: sending it would deliver an
    empty turn to every ticked seat, so the default stands instead."""
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def render(template, default, **values):
    """A template message formatted for sending, or the DEFAULT formatted instead if it cannot be.

    The template comes from a human or a hand-edited file. A stray brace, a misspelt placeholder
    or a bad format spec raises, and an exception here would cost an agent its warning at the one
    moment it matters. The default always formats, so that is what is sent instead.
    """
    text = _message(template, default)
    try:
        return text.format(**values)
    except Exception:
        return default.format(**values)


def template_error(key, text):
    """Why text cannot be saved as the message for settings key, as a sentence, or None if it can.

    Formats it with sample values, the same way a send does. A template that fails here would fail
    at every send and quietly be replaced by the default, so the UI refuses it and shows why.
    """
    if not isinstance(text, str) or not text.strip():
        return "The message cannot be empty."
    sample = PLACEHOLDERS.get(key)
    if sample is None:
        return None                      # sent exactly as written: braces in it mean nothing
    allowed = " ".join("{%s}" % name for name in sample)
    try:
        text.format(**sample)
    except KeyError as exc:
        return ("{%s} is not a placeholder this message can use. It can use %s. Write {{ or }} "
                "for a literal brace." % (exc.args[0] if exc.args else "", allowed))
    except IndexError:
        return ("{} and numbered braces such as {0} are not placeholders. This message can use "
                "%s. Write {{ or }} for a literal brace." % allowed)
    except ValueError as exc:
        return ("It does not format (%s). Write {{ or }} for a literal brace, and check any "
                "format spec after a colon." % exc)
    except Exception as exc:
        return "The message does not format (%s: %s). It can use %s." % (
            type(exc).__name__, exc, allowed)
    return None


def template_problems(settings):
    """{settings key: reason} for each template message in settings that does not format.

    load_settings() keeps any text that is not blank, so a hand-edited or older settings file can
    hold a template that fails at every send and is replaced by the default each time. The UI
    cannot refuse what is already in the file, so it shows these instead, until they are fixed.
    """
    out = {}
    for key in sorted(PLACEHOLDERS):
        reason = template_error(key, settings.get(key))
        if reason:
            out[key] = reason
    return out


def _custom(raw):
    """Per-seat custom reminders, coerced. Anything unrecognisable is dropped, not guessed at."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for seat, cfg in raw.items():
        if not isinstance(seat, str) or not isinstance(cfg, dict):
            continue
        message = cfg.get("message")
        out[seat] = {"on": bool(cfg.get("on")),
                     "pcts": _pcts(cfg.get("pcts"), []),
                     "message": message if isinstance(message, str) else ""}
    return out


def save_settings(settings):
    """Write the settings file, leaving out any message that is still its shipped default.

    load_settings() puts the default back for a missing message, so nothing is lost. Writing the
    default out would pin today's wording in the file: a later release that improves it would
    never reach this user, and a message someone chose could no longer be told from one they
    never touched.
    """
    out = dict(settings)
    for key, default in MESSAGE_DEFAULTS.items():
        if out.get(key) == default:
            out.pop(key, None)
    save(SETTINGS, out)


def claude_sessions(live_pids=None):
    """session id -> {address, socket, pid, entrypoint, cwd}, from Claude Code's session records.

    ~/.claude/sessions/<pid>.json carries the session id, its messaging name (the same name
    ListAgents shows and SendMessage takes) and its socket. It is the authority for the
    address, it needs no hook of ours, and it is correct the moment a session starts.

    It carries no auth token, which delivery requires, so our own registry still exists for
    that one field and nothing else.
    """
    out = {}
    for f in glob.glob(os.path.join(CC_SESSIONS, "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                rec = json.load(fh)
        except Exception:
            continue
        sid, pid = rec.get("sessionId"), rec.get("pid")
        if not sid or not rec.get("name"):
            continue
        # A session leaves ONE RECORD PER RESTART, named by pid, and the old ones are never
        # removed, so one session can exist as both "builder" and "myproject-1a". Taking whichever
        # the glob returns first hands out a dead name that may since belong to someone else,
        # so match the pid that is actually running for this session.
        if live_pids is not None and pid != live_pids.get(sid):
            continue
        cwd = rec.get("cwd")
        out[sid] = {"address": rec["name"], "socket": rec.get("messagingSocketPath"), "pid": pid,
                    # Which client runs it. Decides whose cached client data sets its output limit.
                    "entrypoint": rec.get("entrypoint"),
                    # Where it works. Its handover file is looked for here.
                    "cwd": cwd if isinstance(cwd, str) and cwd else None}
    return out


def read_registry(live_ids):
    """Session entries written by the registration hook (SessionStart and Stop), pruned to live
    sessions only.

    Returns {session_id: {"socket": ...}} - the TOKEN IS NEVER RETURNED to callers that only
    need to display. Delivery re-reads the file itself, so the credential has one reader.

    Pruning matters: every restart of every session leaves an entry behind, and the directory
    would otherwise grow without limit. A file whose session is no longer running is dead and
    its token is useless, so it is deleted rather than kept.
    """
    out, pruned = {}, 0
    if not os.path.isdir(REG_DIR):
        return out, 0
    # AN EMPTY SESSION LIST MEANS THE PROBE FAILED, NEVER THAT NOTHING IS RUNNING. This process
    # is itself watching sessions, so zero is not a real answer. Pruning on it deletes every
    # entry and every token, and the registry only refills as each session next starts, which
    # is hours. A failed scan must cost nothing. Seen for real when the box ran out of memory
    # to fork with and the process probe started returning nothing.
    if not live_ids:
        for f in glob.glob(os.path.join(REG_DIR, "*.json")):
            sid = os.path.splitext(os.path.basename(f))[0]
            try:
                with open(f, encoding="utf-8") as fh:
                    out[sid] = {"socket": json.load(fh).get("socket")}
            except Exception:
                pass
        return out, 0
    for f in glob.glob(os.path.join(REG_DIR, "*.json")):
        sid = os.path.splitext(os.path.basename(f))[0]
        if sid in live_ids:
            try:
                with open(f, encoding="utf-8") as fh:
                    out[sid] = {"socket": json.load(fh).get("socket")}
            except Exception:
                pass
            continue
        try:
            os.remove(f)               # dead session: the entry and its token are worthless
            pruned += 1
        except OSError:
            pass
    return out, pruned


def mark_delivered(session_id):
    """Record that a seat was actually told, so it is not told twice for the same fill."""
    st = load(STATE, {})
    st.setdefault(session_id, {})["warned"] = True
    save(STATE, st)


def mark_instructions(session_id, pcts):
    """Record which instruction thresholds a seat was ACTUALLY told about.

    Written only after a send succeeded, for the same reason "warned" is: recording it on
    display suppresses every later reminder for a seat that nobody ever told.
    """
    st = load(STATE, {})
    entry = st.setdefault(session_id, {})
    entry["instr"] = sorted(set(entry.get("instr") or []) | set(pcts))
    save(STATE, st)


def mark_woken(session_id):
    """Record that a compacted seat was actually sent its wake, so it is not sent twice."""
    st = load(STATE, {})
    st.setdefault(session_id, {})["woken"] = True
    save(STATE, st)


def mark_custom(session_id, pcts):
    """The same record for a seat's own custom reminder. Written only after a send succeeded."""
    st = load(STATE, {})
    entry = st.setdefault(session_id, {})
    entry["custom"] = sorted(set(entry.get("custom") or []) | set(pcts))
    save(STATE, st)


def scan(threshold, drop, handover_dirs, instr_pcts=(), instr_opt_in=(), custom=None,
         instr_message=None, handover_message=None, wake_message=None):
    """One pass over every live session.

    Four things can be emitted. NEAR_FULL for anything at the compaction threshold; WAKE for a
    seat that has compacted and not spoken since; INSTRUCTIONS for an opted-in seat that has just
    passed an instruction-reminder threshold; and CUSTOM for a seat with its own message and its
    own percentages.

    instr_message, handover_message and wake_message are the user's wording from the settings.
    None or blank means the default; a template that does not format sends the default too.
    """
    addresses, state = load(MAPPING, {}), load(STATE, {})
    opt_in = set(instr_opt_in or ())
    custom = custom or {}
    sessions = live_sessions()
    registry, pruned = read_registry(set(sessions))
    known = claude_sessions(sessions)
    rows, new_state, alerts = [], {}, []
    listed = {}                          # handover folders listed this pass, shared by every seat
    measured = []
    for sid, pid in sessions.items():
        m = measure(sid, entrypoint=(known.get(sid) or {}).get("entrypoint"))
        if m:
            measured.append((sid, pid, m))
    # Every running agent's first word, measured up front so that a handover file named for one
    # agent is never handed to another that shares its working directory.
    stems = set(seat_stem(m["name"]) for _sid, _pid, m in measured) - set([None])
    for sid, pid, m in measured:
        prev = state.get(sid) or {}
        events = []
        # Two ways to know a seat compacted, and the first is the reliable one. The transcript
        # says so outright. The token drop can only be seen once the seat SPEAKS again, which
        # for an idle seat may be never, so on its own it misses exactly the case that matters.
        if m.get("stale") or (prev.get("tokens")
                              and m["tokens"] < prev["tokens"] * (1.0 - drop / 100.0)):
            events.append("COMPACTED")
        if prev.get("pid") and prev["pid"] != pid:
            events.append("RESTARTED")
        over = m["pct"] is not None and m["pct"] >= threshold
        if over and not prev.get("warned"):
            events.append("NEAR_FULL")

        # The opt-in is keyed by SEAT NAME, not session id. A session id changes when a seat
        # restarts, so keying on it would silently drop every tick the first time an agent came
        # back. The name comes from the transcript and survives restarts and compactions. A row
        # with no name falls back to its session id, the only identity it has.
        key = m["name"] if m["name"] else sid
        told = [t for t in (prev.get("instr") or []) if isinstance(t, (int, float))]
        due = []
        if key in opt_in and m["pct"] is not None:
            due = [t for t in instr_pcts if m["pct"] >= t and t not in told]
        if due:
            events.append("INSTRUCTIONS")

        # A custom reminder needs all three: switched on, something to say, and somewhere to say
        # it. Any one missing and there is nothing to send, which the UI states rather than
        # leaving as silence that looks like "nothing was due".
        # A compaction ENDS the turn, and a hook cannot start one. Measured on a live seat: it
        # compacted at 21:12:16, the hook's text was on disk at 21:12:17, and it then sat
        # SILENT for 79 seconds and did nothing with it. A message arrived at 21:13:35 and it
        # read its handover 13 seconds later. So a message from here is not a duplicate of the
        # hook, it is the turn the hook has no way to create.
        wake = bool(m.get("stale")) and not prev.get("woken")

        cfg = custom.get(key) or {}
        cmsg = (cfg.get("message") or "").strip()
        cpcts = cfg.get("pcts") or []
        told_c = [x for x in (prev.get("custom") or []) if isinstance(x, (int, float))]
        due_c = []
        if cfg.get("on") and cmsg and cpcts and m["pct"] is not None:
            due_c = [x for x in cpcts if m["pct"] >= x and x not in told_c]
        if due_c:
            events.append("CUSTOM")

        doc = find_handover(m["name"], handover_dirs, (known.get(sid) or {}).get("cwd"),
                            cache=listed, others=stems)
        # Display only. A session nobody named has no seat name in its transcript, and "?" says
        # nothing; Claude Code's own name for it at least matches what ListAgents shows. The KEY
        # above stays the session id, because that name is derived and changes on a restart.
        label = m["name"] or (known.get(sid) or {}).get("address") or "?"
        rows.append({"session": sid, "pid": pid, "name": label,
                     "address": (known.get(sid) or {}).get("address") or addresses.get(sid),
                     "sendable": sid in registry,
                     # Claude Code's OWN record of where this session listens. Checked against
                     # the registry before anything is written there: a socket path is reused
                     # once its owner is gone, so a stale entry does not merely fail to deliver,
                     # it can hand this session's token to whatever holds that path now.
                     "socket": (known.get(sid) or {}).get("socket"),
                     "model": m["model"], "tokens": m["tokens"],
                     "window": m["window"], "pct": None if m["pct"] is None else round(m["pct"], 1),
                     # Compacted, and silent since. Its percentage is unknown rather than high:
                     # nothing is due, and it is waiting for something to give it a turn.
                     "stale": bool(m.get("stale")),
                     "idle_min": round(m["idle_min"], 1), "events": events, "handover": doc,
                     "key": key, "instr_on": key in opt_in,
                     "custom_on": bool(cfg.get("on")),
                     "custom_ready": bool(cfg.get("on") and cmsg and cpcts)})
        # "warned" means DELIVERED, never "an alert was displayed". Setting it on display
        # suppressed every future alert for a seat nobody had actually told, so a seat went
        # over the threshold and silently never heard about it. Only mark_delivered() sets it.
        #
        # SUPPRESSION LASTS UNTIL THE SEAT COMPACTS, and no longer. A compaction is the event
        # the warning existed to get ahead of, so once it has happened the next approach to the
        # threshold is a new occasion and deserves a new nudge. Dropping under the threshold
        # counts too: that is what a compaction looks like from out here.
        compacted = "COMPACTED" in events
        # Instruction thresholds follow the same rule, for the same reason: a compaction is
        # exactly when a seat loses the instructions it was reminded of, so the next climb past
        # 30% is a new occasion. A fall back below a threshold clears that one too.
        new_state[sid] = {"tokens": m["tokens"], "pid": pid,
                          "warned": bool(prev.get("warned")) and over and not compacted,
                          "instr": [] if compacted else
                                   [x for x in told if m["pct"] is not None and m["pct"] >= x],
                          "custom": [] if compacted else
                                    [x for x in told_c if m["pct"] is not None and m["pct"] >= x],
                          # Cleared the moment the seat SPEAKS, because speaking is the proof it
                          # woke. So a seat is woken once per compaction, and a send that failed
                          # is retried on the next pass rather than lost.
                          "woken": bool(prev.get("woken")) and bool(m.get("stale")),
                          "seen": int(time.time())}
        # NEAR_FULL and WAKE are both sent: the before half and the after half.
        #   RESTARTED  a resumed session replays its transcript and has lost nothing, so a
        #              recovery message would be a false alarm. It stays in the table because it
        #              means the messaging address was reassigned and any mapping is now stale.
        #
        # The after half used to be left to the SessionStart hook, on the reasoning that a hook
        # with matcher "compact" fires on the event and reaches the fresh context. THAT WAS
        # WRONG, and the measurement is in the wake block above: the hook fires and its text
        # lands on disk, but a hook cannot create a TURN, so an idle seat never reads it.
        if "NEAR_FULL" in events:
            alerts.append({"event": "NEAR_FULL", "seat": rows[-1]["name"],
                           "address": rows[-1]["address"], "session": sid,
                           "pct": rows[-1]["pct"], "handover": doc,
                           "message": render(handover_message, MSG_FULL, pct=m["pct"],
                                             tokens=m["tokens"], window=m["window"])})
        # One message per pass, marking EVERY threshold it crossed. A seat already at 70% when
        # its box is ticked has passed both 30 and 60, and two identical messages are noise.
        if due:
            alerts.append({"event": "INSTRUCTIONS", "seat": rows[-1]["name"],
                           "address": rows[-1]["address"], "session": sid,
                           "pct": rows[-1]["pct"], "pcts": due, "handover": doc,
                           "message": _message(instr_message, MSG_INSTRUCTIONS)})
        if wake:
            alerts.append({"event": "WAKE", "seat": rows[-1]["name"],
                           "address": rows[-1]["address"], "session": sid,
                           "pct": None, "handover": doc,
                           "message": render(wake_message, MSG_BACK, event="compacted",
                                             where=(" (%s)" % doc) if doc else "")})
        if due_c:
            alerts.append({"event": "CUSTOM", "seat": rows[-1]["name"],
                           "address": rows[-1]["address"], "session": sid,
                           "pct": rows[-1]["pct"], "pcts": due_c, "handover": doc,
                           "message": cmsg})
    rows.sort(key=lambda r: -(r["pct"] if r["pct"] is not None else 0))
    return rows, new_state, alerts, pruned


def fmt_idle(mins):
    if mins < 1:
        return "now"
    if mins < 60:
        return "%dm" % int(mins)
    if mins < 60 * 24:
        return "%.1fh" % (mins / 60.0)
    return "%.1fd" % (mins / 1440.0)


def default_handover_dirs():
    """Extra handover folders from CLAUDE_NUDNIK_HANDOVER_DIRS, or none.

    Each agent's own working directory is searched whatever this returns, so these are only for
    handovers kept somewhere else.
    """
    env = os.environ.get("CLAUDE_NUDNIK_HANDOVER_DIRS")
    return [p for p in env.split(os.pathsep) if p] if env else []
