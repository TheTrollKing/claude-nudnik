# claude-nudnik

A desktop app that watches every Claude Code session on your machine, shows how full each one's
context is, and messages an agent before and after it auto-compacts.

Unofficial. Not affiliated with or endorsed by Anthropic. Claude and Claude Code are trademarks of Anthropic, PBC.

It relies on undocumented Claude Code internals (session files, transcripts, the messaging
channel), which can change without notice and break it.

![claude-nudnik](docs/screenshot.png)

## Why

An agent cannot see how full its own context is. That number is shown to you, in the terminal or
the VS Code extension, and never enters the model's context. So an agent works right up to the
limit, auto-compacts, and carries on from a summary, having lost everything it had not written
down. claude-nudnik watches from outside, where it costs a session nothing, and tells the agent to
write its handover while it still can, then tells it to read that handover back after it compacts.

## What it sends, and when

**While the app is open, it sends messages to your agents on its own.** Each one arrives in the
session as a user prompt, as if you had typed it there. When the app is closed nothing is sent.

| Message | Sent to | When |
|---|---|---|
| **Handover message** | every agent | it reaches the handover percentage (default 90%) |
| **Wake message** | every agent that has compacted and not spoken since | once, after the compaction |
| **Instructions message** | only agents ticked in the **Instructions** column | it passes an instruction percentage (default 30% and 60%) |
| **Custom reminder** | only agents ticked in the **Custom** column | it passes a percentage you set for that agent |

Both tick columns start empty, so nothing beyond the handover and wake messages reaches an agent
until you choose it.

Each message is sent once per fill, and again after the agent compacts, because a compaction is
when an agent actually loses what it was holding. The wake message is sent once per compaction.
A message counts as sent only once delivery succeeded: one that fails is named in the status bar
and tried again on the next pass. An agent that has passed several instruction percentages at
once, or several of its own custom ones, gets one message, not one per percentage.

The words of the first three are settings, edited under **Settings** in the app, and **Restore
default** puts the shipped text back. These are the defaults.

**Handover message.** Placeholders: `{pct}` how full the context is, as the **% full** column
shows it (the agent auto-compacts at 100); `{tokens}` the tokens in it; `{window}` the model's
context window. `{pct}` is not `{tokens}` over `{window}`, for the reason in
[docs/how-it-works.md](docs/how-it-works.md#why-a-reading-is-not-simply-tokens-over-window). A
format spec may follow a colon, such as `{pct:.1f}` or `{tokens:,}`.

> Write your handover now, before your next piece of work.
>
> You are {pct:.1f}% of the way to auto-compact ({tokens:,} tokens in a {window:,}-token window).
> You cannot see this number: it is shown to the human, not to you. When you compact, anything you
> have not written down will be replaced by a summary you do not control.
>
> Write or refresh your handover file, where your project's instructions say handovers go, or
> otherwise as \<your-name>-handover.md in your working directory, so that agents sharing a folder
> do not overwrite each other's. Put in it what a summary loses: the exact next action, decisions
> already settled that you would otherwise re-argue, measurements that are expensive to retake, and
> the ticket, pull request and branch you are working on. Write it to a temporary file and then
> rename it. Do not reply first.

**Wake message.** Placeholders: `{event}` what happened to the agent (`compacted`); `{where}` the
handover file found for it, written as ` (path)`, or nothing when none was found (see
[Handover files](#handover-files)).

> You just {event}, so what you are holding is a summary and not your own notes. Read your handover
> file back before your next action{where}. Treat it as authoritative over the summary where the
> two disagree, then say in one line which file you read, or that you found none.

**Instructions message.** No placeholders: it is sent exactly as written.

> Re-read your project's instructions (CLAUDE.md and any file it points to) before continuing.

In the two templates, write `{{` or `}}` for a literal brace. The app refuses to save an empty
message or a template that does not format, and says why. If a hand-edited settings file holds
one anyway, the default is sent in its place, and the status bar says so until you fix it in
Settings.

## Requirements

- **Claude Code**, with session messaging available in your sessions: the feature behind the
  `ListAgents` and `SendMessage` tools. Sending uses each session's messaging channel. Without it
  the app still shows every session and its fill, but cannot send.
- **Python 3.8 or newer, with Tkinter.**
  - Windows and macOS: the python.org installers include Tkinter.
  - Debian and Ubuntu: `sudo apt install python3-tk`
  - Fedora: `sudo dnf install python3-tkinter`
  - Arch: `sudo pacman -S tk`
  - Homebrew: `brew install python-tk`
- **psutil**, optional: `pip install psutil`. Used to find Claude Code processes when present.
  Without it the app uses PowerShell on Windows and `ps` on Linux and macOS.

There is nothing else to install. The app uses only the Python standard library.

## Install

```bash
git clone https://github.com/TheTrollKing/claude-nudnik.git
cd claude-nudnik
python src/claude_nudnik/install.py
```

Use `python3` instead of `python` on Linux and macOS.

What `install.py` changes:

- It adds two hook entries, `SessionStart` and `Stop`, to **your own** `~/.claude/settings.json`.
  Everything else in that file is kept. It refuses to touch the file if it does not parse as JSON.
- It copies `hooks/register-session.py` to `~/.claude-nudnik/register-session.py`, so the hook
  keeps working if you move or delete this checkout.
- On Linux only, it writes `~/.claude-nudnik/claude-nudnik.png` and a launcher at
  `~/.local/share/applications/claude-nudnik.desktop` (under `$XDG_DATA_HOME` if set), so the app
  appears in the app grid and shows its icon in the dock.

Running it again is safe: it refreshes the copied script and the launcher, and never adds a second
entry. The next section explains the hooks in full.

## Setting up the hooks

The app can see every session without any hook: the table, the percentages and the addresses all
come from Claude Code's own files. **Sending is different.** Delivering a message into a session
needs that session's messaging token, and Claude Code keeps the token only in the session's own
environment. The only thing that can see it is a hook running inside the session. So
claude-nudnik ships one small hook, `register-session.py`, which writes the session's messaging
socket and token to `~/.claude-nudnik/registry/<session-id>.json`, one file per session.

It runs on two events. `SessionStart` (startup, resume, clear and compact) repairs a session's
entry right after the events that invalidate it. `Stop` (the end of every turn) makes a session
reachable within one turn of installing, rather than at its next compaction.

### Automatic setup

```bash
python src/claude_nudnik/install.py            # install, or report that it is already installed
python src/claude_nudnik/install.py --check    # report only, change nothing
python src/claude_nudnik/install.py --remove   # take it out again
```

`--check` prints the state of each event, the hook script and (on Linux) the launcher, and exits
0 when both events are installed, 1 when either is missing.

### What it writes

`install.py` appends one entry to each event's list under `"hooks"` in `~/.claude/settings.json`.
Neither entry has a matcher, so `SessionStart` fires for all four of its sources:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"<path-to-python>\" \"<home>/.claude-nudnik/register-session.py\""
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"<path-to-python>\" \"<home>/.claude-nudnik/register-session.py\""
          }
        ]
      }
    ]
  }
}
```

`<path-to-python>` is the Python you ran `install.py` with, and both paths are absolute, because a
hook runs in the session's working directory. On Windows the paths are written with forward
slashes, for example:

```json
"command": "\"C:/Users/you/AppData/Local/Programs/Python/Python313/python.exe\" \"C:/Users/you/.claude-nudnik/register-session.py\""
```

If either event already has entries, they are kept and this one is added after them.

Besides the settings entries, `install.py` copies the hook script to `~/.claude-nudnik/`, and on
Linux installs the `.desktop` launcher and its icon (see [Install](#install)).

### Manual setup

If you prefer to edit your settings yourself:

1. Copy `hooks/register-session.py` to `~/.claude-nudnik/register-session.py`.
2. In `~/.claude/settings.json`, add the two entries shown above, one under `"SessionStart"` and
   one under `"Stop"`, with your own absolute paths. Keep any hooks already there: add to each
   event's list rather than replacing it.

`install.py --check` and `--remove` recognise a hand-written entry as long as its command
contains `register-session.py`.

### When it takes effect

No restart is needed. A session that is already running registers, and becomes sendable, the next
time it finishes a turn, or starts, resumes, clears or compacts. An idle session stays unreachable
until it does one of those.

### How to verify

- `python src/claude_nudnik/install.py --check` reports both events as `installed`.
- After a session finishes a turn, a file named after its session id appears in
  `~/.claude-nudnik/registry/`.
- In the app, select that agent: the **Send** button is enabled. When it is not, the reason is
  shown beside it.

### Remove

`python src/claude_nudnik/install.py --remove` takes out every hook entry whose command contains
`register-session.py`, from both events, and leaves the rest of the file alone. On Linux it also
deletes the launcher and its icon. See [Uninstall](#uninstall) for the rest.

### What the hook does in a session

It reads the event details Claude Code passes it, writes one small file, prints nothing and always
exits 0, even when something goes wrong. It prints nothing because `SessionStart` output is added
to the model's context. It cannot block or fail a turn. In a session without messaging it writes
nothing at all.

## Run

```
claude-nudnik-ui.bat        Windows
./claude-nudnik-ui          Linux and macOS
```

Or run `python src/claude_nudnik/gui.py` directly. On Windows a console window opens beside the
app. That is intentional: it is where an error would show. Closing it closes the app. On Linux,
after `install.py`, you can also start claude-nudnik from the app grid.

| Flag | |
|---|---|
| `--threshold N` | send the handover message at N% for this run only. It is not saved, and saving **Settings > Thresholds** replaces it |
| `--handover-dir DIR` | an extra folder to look for handover files in. Repeatable. When given, it replaces `CLAUDE_NUDNIK_HANDOVER_DIRS` for this run |

## Using the app

The window has three parts: the agent table on the left, and on the right the selected agent's
message history, its custom reminder, and a box to send it a message. The table refreshes every
minute, or when you press **Refresh now**, and lists the fullest agents first.

| Column | Shows |
|---|---|
| **Instructions** | ☑ when this agent gets the instructions message. Click to toggle. |
| **Custom** | ☑ when this agent has its own reminder switched on. ☑! means it is on but has no message or no percentage, so nothing can be sent. Click to toggle. |
| **Agent** | the agent's name from its transcript. An unnamed session shows its address instead. |
| **Context** | the tokens in its context, from its latest reply. `-` when it has compacted. |
| **% full** | how full its context is, computed the way the VS Code extension's context gauge computes it. `compacted` (see below), or `n/a` when it cannot be known. |
| **Active** | time since its transcript last changed: `now`, `12m`, `3.5h`, `1.2d`. |
| **Address** | its messaging address, for example `myproject-1a`: the name `ListAgents` shows and `SendMessage` takes. `unknown` when Claude Code has no live record of one. |
| **Model** | the model, without the `claude-` prefix. |
| **Events** | what this pass saw: `NEAR_FULL`, `COMPACTED`, `RESTARTED`, `INSTRUCTIONS`, `CUSTOM`. |

Ticks belong to the agent's name, so they survive the agent restarting. An unnamed agent's ticks
belong to its session id.

Row colours: **red** at or over the handover percentage, **amber** within 15 points below it,
**blue** compacted, **grey** below those and idle for more than two hours.

**`compacted`** means the agent has auto-compacted and not spoken since. Its new size is unknown
until it replies, so the app shows a word rather than a stale number. Nothing is due for it except
the wake message, and the status bar counts agents in this state. Once it speaks, its percentage
comes back.

The **status bar** shows how many agents there are, how many are at or over the handover
percentage, how many have compacted and not spoken, which agents were just messaged ("nudged"), and
in capitals any message that could not be delivered, with the reason. An agent that is due a
message but has not registered through the hook is listed there on every pass until it does. It
also says when a message in the settings file does not format, so its default is being sent.

**History.** Select an agent to see every message it received, not only this app's: what this app
sent (from its own log) and what other sessions sent it (read from the agent's transcript), on one
timeline. For a very long transcript only the most recent part is read, and the pane says so.

**Send.** Type a message and press **Send**. It goes to the selected agent at once. Send is
disabled until that agent's session has registered through the hook, and the reason is shown
beside the button. A failed delivery opens a dialog with the reason.

**Custom reminder.** The pane under the history holds the selected agent's own reminder: a switch,
the percentages to send it at (comma separated, between 1 and 99), and the message. **Save
reminder** writes it to the settings file. A percentage that is not a number between 1 and 99 is
refused and named, never dropped quietly. The pane reloads only when you select a different agent,
so the minute refresh never wipes something you are typing.

**Settings menu.**

- **Thresholds...**: the handover percentage ("Write a handover at", default 90) and up to two
  instruction percentages ("Refresh instructions at", default 30, "and again at", default 60).
  Leave the second blank for a single reminder. When the app was started with `--threshold`, the
  dialog shows the stored value and says which one this run uses; saving replaces the flag's.
- **Handover message...**, **Wake message...**, **Instructions message...**: the words of each,
  with their placeholders described in the dialog, and **Restore default**.

Everything is saved to the settings file as soon as you save it, and read back the next time the
app starts.

## Handover files

The wake message can name the file an agent should read back. The app looks for it in:

- **The agent's own working directory**, the `cwd` in its Claude Code session record, and up to
  two folders below it. Any `.md` file with `handover` in its name counts, in any case, on every OS:
  `HANDOVER.md`, `docs/handover.md` and `docs/notes/planner-handover.md` are all found.
  Version control, dependency, virtual environment, build and hidden folders are skipped, and at
  most 300 folders are listed, so an agent started in a home directory does not cause a crawl.
- **Extra folders** set with `--handover-dir` or `CLAUDE_NUDNIK_HANDOVER_DIRS`, and one level
  below each. These are shared between agents, so a file there counts only when its name or its
  folder contains the agent's name.

A file whose name or folder contains the agent's name wins over one that does not, and the newest
wins among equals. The name is matched on its first word, as a whole word, so an agent called
`planner-2` matches `planner-handover.md`, and one called `ui` does not match
`builder-handover.md`. The working directory's own name does not count: it names the project, not
an agent.

Agents that share a working directory each get their own file, when they have one. A file there
that carries another running agent's name is that agent's, and is never given to an agent with no
file of its own; such an agent gets the newest file that names nobody, such as `HANDOVER.md`, or
none. That is why the
default handover message asks for `<your-name>-handover.md` rather than one shared `HANDOVER.md`.

When nothing is found, `{where}` is empty and the agent is still told to read its handover back.

## Settings

Everything the app remembers about your choices is in `~/.claude-nudnik/settings.json`. The app
writes the whole file whenever you save a setting, tick a box or save a reminder. A message that
is still its shipped default is left out of the file, so an improved default in a later release
reaches you; one you have changed is kept. An example:

```json
{
  "compaction_pct": 90.0,
  "instruction_pcts": [30.0, 60.0],
  "instructions": ["planner", "reviewer"],
  "instructions_message": "Re-read CLAUDE.md and the notes in docs/ before continuing.",
  "handover_message": "You are {pct:.0f}% of the way to auto-compact. Update your handover file now, then carry on.",
  "wake_message": "You just {event}. Read your handover back{where} before your next action.",
  "custom": {
    "builder": {"on": true, "pcts": [45.0, 75.0], "message": "Commit your work and read the notes before continuing."},
    "tester": {"on": false, "pcts": [], "message": ""}
  }
}
```

| Key | Meaning |
|---|---|
| `compaction_pct` | the handover percentage. Default 90 |
| `instruction_pcts` | the instruction percentages. Default `[30, 60]` |
| `instructions` | agents ticked in the Instructions column, by name |
| `instructions_message` | the instructions message |
| `handover_message` | the handover message (a template) |
| `wake_message` | the wake message (a template) |
| `custom` | each agent's own reminder, by name: switched `on`, its `pcts`, its `message` |

It is safe to hand-edit and safe to delete. A missing or blank key uses the default. A percentage
outside 1 to 99, or not a number, is dropped rather than arming a reminder that could never fire,
and when none is left the default stands. A file that cannot be read leaves the app running on
defaults.

### Environment variables

| Variable | |
|---|---|
| `CLAUDE_NUDNIK_HOME` | moves the data folder (settings, state, message log and registry) from `~/.claude-nudnik`. **Set it in the environment Claude Code runs in as well**, because the hook reads it there. Otherwise the hook keeps writing to `~/.claude-nudnik/registry`, the app looks somewhere else, and Send stays disabled. `install.py` still puts the hook script in `~/.claude-nudnik`. Point it only at a private, local folder: the registry holds credentials. |
| `CLAUDE_NUDNIK_HANDOVER_DIRS` | extra handover folders, separated by `;` on Windows and `:` elsewhere. |

## Files it writes

`<data>` is `~/.claude-nudnik`, or `CLAUDE_NUDNIK_HOME` when set.

| File | Written by | Holds |
|---|---|---|
| `~/.claude/settings.json` | `install.py` | the two hook entries, beside your own settings |
| `~/.claude-nudnik/register-session.py` | `install.py` | the copy of the hook that Claude Code runs |
| `~/.claude-nudnik/claude-nudnik.png` | `install.py`, Linux only | the launcher icon |
| `~/.local/share/applications/claude-nudnik.desktop` | `install.py`, Linux only | the app-grid launcher |
| `<data>/registry/<session-id>.json` | the hook | one session's messaging socket and **token**. Private to your user. Deleted once its session stops running |
| `<data>/settings.json` | the app | your thresholds, ticks, reminders and message texts |
| `<data>/state.json` | the app | the last reading of each live session, and which messages it has been sent |
| `<data>/messages.json` | the app | the messages this app sent, the last 200 per session, in plain text |

The app also reads `<data>/addresses.json` if you create one (session id to address), as a
fallback for the Address column. It never writes it.

## Uninstall

```bash
python src/claude_nudnik/install.py --remove
```

Then delete `~/.claude-nudnik` (and your `CLAUDE_NUDNIK_HOME` folder, if you set one), and the
checkout. `--remove` takes out the hook entries and, on Linux, the launcher and icon. It leaves the
copied hook script and the data folder for you to delete.

## Security

- The registry holds each session's messaging token. Anyone who can read it can send prompts into
  that session, which then acts with its own permissions. On Linux and macOS the files are
  readable only by you; on Windows they rely on your user profile's permissions.
- A token works only on this machine and only while its session runs. The app uses it only to
  deliver a message; otherwise it only checks that a session's registry entry is there. It never
  keeps, displays or logs the token, and deletes the entries of sessions that have stopped.
- The app makes no network connections. Messages go over each session's local channel: a named
  pipe on Windows, a unix domain socket on Linux and macOS.
- Messages are prompts, and the message log is plain text. Do not put secrets in them.

See [SECURITY.md](SECURITY.md) for the full threat model and how to report a vulnerability.

## Platform support and known limits

- **Windows and Linux (GNOME) are tested. macOS is untested.** On macOS a session started fresh is
  found only after it has been resumed: the app cannot yet check a macOS process's start time, so
  it does not trust Claude Code's session records there and finds only processes started with
  `--resume`.
- **It relies on undocumented Claude Code internals**: the session records in
  `~/.claude/sessions/<pid>.json`, the transcript JSONL files in `~/.claude/projects/`, the
  messaging socket and token environment variables, the format of a message on that socket, and the
  client data cached in `~/.claude.json`. Any of these can change in a Claude Code update.
- **The model table is built in.** It knows claude-opus-5, claude-opus-4-8, claude-sonnet-5,
  claude-fable-5 and claude-haiku-4-5-20251001. Any other model is assumed to have a 1M-token
  window, so for a smaller model the percentage reads low and the handover message comes late. A
  session with more tokens than the assumed window shows `n/a`.
- **A session is sendable only after one turn** (or a start, resume, clear or compact) once the
  hook is installed. Until then it is shown, but Send is disabled.
- **It looks for Claude Code in `~/.claude`.** Sessions, transcripts and the settings `install.py`
  edits are all expected there.
- **Messages are sent only while the app is open.** The hook only registers sessions; it sends
  nothing.
- **The wake message also wakes an agent you had finished with.** From outside, an agent that
  compacted at the end of its work looks the same as one that compacted in the middle.

## Development

The tests are plain scripts with no dependencies. Run each from the repository root:

```bash
python tests/test_compaction.py
python tests/test_discovery.py
python tests/test_handover.py
python tests/test_hook.py
python tests/test_reachability.py
python tests/test_thresholds.py
```

Each one sandboxes its state in a temporary folder and never reads your real `~/.claude` or
`~/.claude-nudnik`. CI runs them on Windows, Linux and macOS, on Python 3.8 and 3.13 (3.13 only on
macOS).

The code is in `src/claude_nudnik/`: `core.py` finds sessions, measures them and decides what is
due; `gui.py` is the app, and does the sending; `install.py` installs the hook. The app icon is
embedded in `icon.py`, generated by `tools/make-icon.py`, which needs Pillow (`pip install pillow`).
The app itself does not.

## How it works

- Running sessions are found from Claude Code's own records in `~/.claude/sessions/`, each checked
  against the process that holds its pid, plus the `--resume` flag on Claude Code's command lines.
- Each session's size comes from the newest usage record in its transcript, and its percentage is
  computed the way the VS Code extension's context gauge computes it.
- A compaction is read straight off the transcript, so an idle agent is seen the moment it compacts.
- The hook records each session's messaging token; the app checks it against Claude Code's own
  record of the session's socket before sending.
- Everything runs locally, on files already on your disk. No API calls, and no cost to any session
  until a message is due.

The full story, with the measurements behind each decision, is in
[docs/how-it-works.md](docs/how-it-works.md).

## Questions, ideas and bugs

- **Questions, ideas, or a setup you want to show:** start a thread in
  [Discussions](https://github.com/TheTrollKing/claude-nudnik/discussions).
- **Bugs:** open an [issue](https://github.com/TheTrollKing/claude-nudnik/issues). Say which
  operating system, Python version and Claude Code version you use, and what the app shows: the
  status bar, or the reason beside a disabled Send button.
- **Security problems:** report them privately, not in an issue. See [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE).
