"""Install claude-nudnik's session-registration hook into the user's own Claude settings.

WHY THE APP INSTALLS ITS OWN HOOKS
  Sending a message into a session requires that session's messaging token. Claude Code's own
  session records carry the address but no token, so the token has to come from somewhere, and
  the only thing that can see it is a hook running inside that session.

  That hook exists solely so this app can send. It therefore belongs with this app, in the
  user's own settings, rather than in a shared project repository where every machine that
  pulled would start writing a credential file to serve a tool it might not run.

WHY TWO EVENTS
  SessionStart covers startup, resume, clear and compact, so an entry repairs itself after the
  events that invalidate it. On its own that is not enough: a session that has never registered
  stays unreachable until its NEXT lifecycle event, and for a long running agent that event is
  its own compaction, which is precisely the moment a warning needed to arrive before.

  So the same script also runs on Stop, at the end of every turn. An agent becomes reachable
  within one turn of installing rather than at its next compaction, and a stale entry repairs
  itself the same way. The script prints nothing and exits 0 whatever happens, so it cannot
  hold up a turn.

WHY IT ALSO INSTALLS A LAUNCHER, ON LINUX
  GNOME's dock does not use the icon a window supplies. It shows an app's icon only when the
  window can be matched to a .desktop file, by WM_CLASS against StartupWMClass, and draws a
  generic gear for every window it cannot match. So the robot the UI sets on its own window
  never appears there without this. The launcher runs the UI from this checkout, so if the
  checkout moves, run install again.

WHY USER SETTINGS AND NOT A PROJECT
  ~/.claude/settings.json applies to every project this user opens, so one install covers every
  session on the machine, including projects created later. A project-level install would cover
  one repository and silently miss the rest.

  Only claude-nudnik's own entry is touched. Everything else in the file is preserved, and the
  file is written temp-then-rename so a failure cannot truncate settings that are working.

USAGE
  python src/claude_nudnik/install.py            install, or report it is already installed
  python src/claude_nudnik/install.py --check    report only, change nothing
  python src/claude_nudnik/install.py --remove   take it out again
"""

import argparse
import json
import os
import shutil
import sys

HOME = os.path.expanduser("~")
SETTINGS = os.path.join(HOME, ".claude", "settings.json")
HOOK_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "hooks", "register-session.py")
HOOK_DIR = os.path.join(HOME, ".claude-nudnik")
HOOK_DST = os.path.join(HOOK_DIR, "register-session.py")
MARKER = "register-session.py"
EVENTS = ("SessionStart", "Stop")

HERE = os.path.dirname(os.path.abspath(__file__))
IS_LINUX = sys.platform.startswith("linux")
APP_ID = "claude-nudnik"                 # must equal the className gui.py gives its window
DESKTOP = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"),
                       "applications", APP_ID + ".desktop")
ICON_PNG = os.path.join(HOOK_DIR, APP_ID + ".png")


def desktop_entry():
    """Absolute paths throughout: a launcher starts with no working directory worth relying on,
    and Exec runs the script through Python so it does not need the executable bit, which a
    checkout copied from another filesystem may have lost."""
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=claude-nudnik",
        "Comment=Watch Claude Code sessions and nag the ones about to lose their context",
        'Exec="%s" "%s"' % (sys.executable, os.path.join(HERE, "gui.py")),
        "Icon=%s" % ICON_PNG,
        "Terminal=false",
        "Categories=Development;",
        # The match the dock makes. Without it the window is an unknown app with a gear icon.
        "StartupWMClass=%s" % APP_ID,
        "",
    ])


def install_launcher():
    """Write the icon and the .desktop file. Linux only; returns what it wrote, or None."""
    if not IS_LINUX:
        return None
    import base64
    import importlib.util
    spec = importlib.util.spec_from_file_location("nudnik_icon", os.path.join(HERE, "icon.py"))
    icon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(icon)
    os.makedirs(HOOK_DIR, exist_ok=True)
    with open(ICON_PNG, "wb") as fh:
        fh.write(base64.b64decode(icon.PNGS[max(icon.PNGS)]))
    os.makedirs(os.path.dirname(DESKTOP), exist_ok=True)
    tmp = DESKTOP + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(desktop_entry())
    os.replace(tmp, DESKTOP)
    return DESKTOP


def remove_launcher():
    removed = False
    for path in (DESKTOP, ICON_PNG):
        try:
            os.remove(path)
            removed = True
        except OSError:
            pass
    return removed


def hook_command():
    """Absolute paths: a hook runs with the session's working directory, not ours."""
    return '"%s" "%s"' % (sys.executable.replace("\\", "/"), HOOK_DST.replace("\\", "/"))


def load_settings():
    if not os.path.exists(SETTINGS):
        return {}, False
    try:
        with open(SETTINGS, encoding="utf-8") as fh:
            return json.load(fh), True
    except Exception as exc:
        raise SystemExit("Refusing to touch %s: it does not parse as JSON (%s).\n"
                         "A malformed settings file silently disables every setting in it, so "
                         "fix it by hand first." % (SETTINGS, exc))


def entries(cfg, event):
    return cfg.setdefault("hooks", {}).setdefault(event, [])


def installed_on(cfg, event):
    return any(MARKER in h.get("command", "")
               for e in cfg.get("hooks", {}).get(event, []) for h in e.get("hooks", []))


def missing(cfg):
    """Which events still need the hook. Reported per event, because a half install is the
    state that produces a roster with holes in it and no error anywhere."""
    return [e for e in EVENTS if not installed_on(cfg, e)]


def save(cfg):
    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())        # the rename is only atomic once the bytes are on disk
    os.replace(tmp, SETTINGS)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="report only, change nothing")
    ap.add_argument("--remove", action="store_true", help="take the hook out again")
    args = ap.parse_args()

    cfg, existed = load_settings()
    absent = missing(cfg)

    if args.check:
        print("settings file : %s%s" % (SETTINGS, "" if existed else "  (does not exist yet)"))
        for event in EVENTS:
            print("%-14s: %s" % (event, "installed" if installed_on(cfg, event) else "MISSING"))
        print("hook script   : %s%s" % (HOOK_DST, "" if os.path.exists(HOOK_DST) else "  (missing)"))
        if IS_LINUX:
            print("launcher      : %s%s" % (DESKTOP, "" if os.path.exists(DESKTOP) else "  (missing)"))
        return 0 if not absent else 1

    if args.remove:
        if remove_launcher():
            print("Removed the launcher and its icon.")
        if len(absent) == len(EVENTS):
            print("Hook not installed, nothing to remove.")
            return 0
        for event in EVENTS:
            for e in list(entries(cfg, event)):
                e["hooks"] = [h for h in e.get("hooks", []) if MARKER not in h.get("command", "")]
            cfg["hooks"][event] = [e for e in entries(cfg, event) if e.get("hooks")]
        save(cfg)
        print("Removed. Existing sessions keep their registry entries until they are pruned.")
        return 0

    if not os.path.exists(HOOK_SRC):
        raise SystemExit("Cannot find the hook script at %s" % HOOK_SRC)
    os.makedirs(HOOK_DIR, exist_ok=True)
    # Copied out of the repository so the hook keeps working if the checkout moves or is deleted.
    shutil.copyfile(HOOK_SRC, HOOK_DST)
    # Refreshed on every run, like the hook script, so a moved checkout is repaired by
    # installing again. A launcher that fails to write must not cost the hook, which matters more.
    try:
        launcher = install_launcher()
        if launcher:
            print("Launcher with the robot icon at %s" % launcher)
    except Exception as exc:
        print("Could not install the launcher (%s). The hook is unaffected." % exc)

    if not absent:
        print("Already installed on %s. Hook script refreshed at %s"
              % (" and ".join(EVENTS), HOOK_DST))
        return 0

    # No matcher on either: SessionStart fires for startup, resume, clear and compact, so an
    # entry repairs itself after the events that invalidate it; Stop fires at the end of every
    # turn, so a session that has never registered becomes reachable within one turn rather
    # than at its next compaction.
    for event in absent:
        entries(cfg, event).append({"hooks": [{"type": "command", "command": hook_command()}]})
    save(cfg)
    print("Installed on %s into %s" % (" and ".join(absent), SETTINGS))
    print("Registration is not retroactive: a session registers when it next finishes a turn, "
          "starts, resumes, clears or compacts. An idle session stays unreachable until it does "
          "one of those.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
