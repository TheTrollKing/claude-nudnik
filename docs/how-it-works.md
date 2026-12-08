# How claude-nudnik works

This page explains how claude-nudnik finds sessions, measures them and reaches them, and why each
part is built the way it is. The [README](../README.md) covers installing and using it.

Everything here rests on Claude Code internals that are not documented and can change: the session
records, the transcript format, the messaging channel and the client data cache. What follows is
how they behave as observed.

## The problem

**An agent cannot see how full its own context is.** The "% until auto-compact" figure is drawn
for the human, in the terminal or the VS Code extension, and never enters the model's context. So
an agent works right up to the compaction boundary, compacts, and silently loses whatever it was
holding but had not written down.

The one number an agent *can* see is worse than nothing: it counts down from a fixed budget and
re-anchors back to full after every user prompt, so an agent told to watch its own context reads
it, sees plenty left, and is reassured right up to the moment it compacts.

There is a built-in gauge that can be switched on, and it is not the answer. It attaches to every
tool result. Measured on a real session that reached 950,498 tokens: **9,015 injections, roughly
15% of the window spent watching the window.**

So the watch belongs outside the session. It costs a session nothing until that session is in
trouble, and then it costs one message.

## What the app watches

| Event | Meaning | What happens |
|---|---|---|
| `NEAR_FULL` | at or past the handover percentage | the handover message is sent |
| `COMPACTED` | it has compacted | shown, and its reminders are reset |
| `WAKE` | it has compacted and not spoken since | the wake message is sent, once |
| `RESTARTED` | a known session is running under a new pid | shown only, never sent |
| `INSTRUCTIONS` | an agent ticked in the Instructions column passed an instruction percentage | the instructions message is sent |
| `CUSTOM` | an agent with its own reminder passed one of its percentages | its reminder is sent |

`WAKE` is not listed in the Events column: the row already says `compacted`.

A compaction is seen in two ways. The reliable one is the transcript itself, which records the
compaction (see [below](#an-agent-that-has-compacted-and-not-spoken-since)). The other is the
token count falling by more than 40% between two passes. A fall can only be seen once the agent
speaks again, so on its own it would miss exactly the case that matters: the agent that compacted
and stopped.

`RESTARTED` needs no message: a resumed session replays its transcript and has lost nothing, so a
recovery message would be a false alarm. It is still shown, because that session's messaging
address was reassigned.

## How sessions, addresses and sizes are found

All from ordinary data already on disk. No API calls, no polling of agents, no cost to any session.

| | source |
|---|---|
| session id and pid | Claude Code's own record at `~/.claude/sessions/<pid>.json`, plus the `--resume=<uuid>` flag on each Claude Code process command line |
| context size and model | the newest `usage` record in that session's transcript, `~/.claude/projects/<project>/<session-id>.jsonl` |
| agent name | the `agentName` (or `customTitle`) field in the same transcript |
| address, socket, client, working directory | the session record's `name`, `messagingSocketPath`, `entrypoint` and `cwd` |
| messaging token | the registry file the hook writes, `~/.claude-nudnik/registry/<session-id>.json` |

Context is `input_tokens + cache_read_input_tokens + cache_creation_input_tokens + output_tokens`
from the newest usage record.

**Processes.** Claude Code processes are listed with psutil when it is installed, otherwise with
PowerShell's `Get-CimInstance` on Windows and `ps` on Linux and macOS. That finds the session id of
every process started with `--resume`.

**The flag alone misses every session started fresh.** Only a *resumed* session has `--resume` on
its command line; a new chat has no session id there at all. Its record names it from the moment
it starts, so the records are read too. A record outlives its process and pids are recycled, so
one counts only while its `procStart` equals the start time of the process holding that pid now.
On Linux both are clock ticks since boot, from `/proc/<pid>/stat`. On Windows both are the process
creation time, and the process must also still be running, because one that has exited can still
be opened, with its old start time, while anything holds a handle to it. On macOS the start time
has not been checked, so there a fresh session is found only once it has been resumed.

**The address comes from Claude Code, not from the app.** Each running session's record carries
its messaging name (the same one `ListAgents` shows and `SendMessage` takes) and its socket. No
hook is needed to know where an agent is, only to send to it.

**A session leaves one record per restart and the old ones are never removed**, so the same session
can appear on disk under two different names. Only the record whose pid is actually running is
used. Taking the wrong one hands out a dead address, and a dead address may since have been
reassigned, so a message would arrive somewhere real and wrong with no bounce.

## Why a reading is not simply tokens over window

The app shows what the VS Code extension's context gauge shows, because that is the number a
developer watches. It uses the same formula as that gauge, rather than one fitted to readings:

```
used = tokens / (context window - max output tokens - 13,000)
```

`tokens` is the sum above. **max output tokens** is the model's default output limit as Claude
Code reports it: its built-in default for the model (64,000 for claude-opus-5), unless a per-client
override changes it. Claude Code caches that override in `~/.claude.json` (or under
`CLAUDE_CONFIG_DIR`), one slot per client, such as the VS Code extension or the desktop app, and the
slots can differ. So each session is measured with the slot of the client it runs in, taken from
its own session record. A slot with no override means the built-in default, and an override is
capped at the model's upper limit.

**Why one constant was not enough.** The app used to add a flat 64,000 tokens, fitted to four
readings taken on a machine with no override (agents A to D below). With no override the
extension divides by 923,000, and inside that band a flat +64,000 agreed with it within 0.2
points. On a machine whose client data raises claude-opus-5's limit to 128,000, it divides by
859,000 instead. There agent E, at 548,065 tokens, showed **36% remaining** in the extension, while
the flat constant read 61.2%. The formula reproduces all five readings.

| agent | output reserve | tokens / 1M | the VS Code extension | the formula |
|---|---|---|---|---|
| agent A | 64,000 | 74.6% | 81% | 80.8% |
| agent B | 64,000 | 74.6% | 81% | 80.8% |
| agent C | 64,000 | 80.6% | 87% | 87.3% |
| agent D | 64,000 | 82.5% | 89% | 89.4% |
| agent E | 128,000 | 54.8% | 64% (36% remaining) | 63.8% |

**The extension shows its gauge only once less than half remains.** Below that there is nothing on
screen to compare against, but it is the same formula, not an extrapolation.

The percentage is clamped at 100, as the extension clamps it. A model the app does not know is
assumed to have a 1M-token window and a 32,000-token default output limit.

## Waking an agent after compaction

**A compaction ends the turn, and a hook cannot start one.** This was measured on a live agent with
a `SessionStart` hook set to fire on compaction:

```
21:12:16   it compacted
21:12:17   the SessionStart hook's text was written to disk
           79 seconds of silence. It did nothing with it.
21:13:35   a message arrived
21:13:48   "Read my handover: ..."
```

The hook fires, and its text is genuinely there. But a hook injects context into a turn; it does
not create one. An attended agent gets that text on its human's next message, so nothing is lost.
An idle one may never get a turn at all, and then it carries on from a summary while its own notes
sit unread on disk.

So the app sends one message to an agent it sees has compacted and gone quiet. **That message is
not a duplicate of a hook, it is the turn a hook has no way to create.**

It is sent once per compaction. The record is cleared the moment the agent speaks, because speaking
is the proof it woke, so the next compaction wakes it again. A send that failed is offered again on
the next pass rather than lost.

**It will wake an agent you had finished with.** An agent that compacted at the end of its work is
indistinguishable, from outside, from one that compacted in the middle. Waking it makes it read its
handover and carry on.

## An agent that has compacted and not spoken since

The table shows **`compacted`** in the `% full` column, in blue, with no token count.

A context size comes from a `usage` record, and only an assistant reply carries one. So a session
that compacts and then sits idle has written no record of its new size, and the newest one on disk
still describes the context it threw away. Reading that number is how a compacted agent went on
showing 97% through a refresh: nothing errors, and a wrong number looks exactly like a right one.

The compaction itself is on disk, as a transcript record flagged `isCompactSummary`, matched on that
field and never on the English sentence beside it. If the newest compaction is newer than the
newest usage record, the size is unknown rather than high, and the app says so instead of guessing.

Three things follow. Nothing but the wake message is sent to an agent in that state, since a "write
your handover" warning would be going to one that has just been through the thing it warns about.
Its earlier reminders are cleared, so the next climb warns again. And the status bar counts them,
because an agent that compacted and has not spoken is waiting for something to give it a turn.

## Staying reachable after a restart, a compaction or a crash

The token that authorises delivery lives only inside the session, as an environment variable of the
Claude Code process, so only a hook running there can publish it. That is why the hook runs on
**two** events.

| event | when | what it covers |
|---|---|---|
| `SessionStart` | startup, resume, clear, compact | repairs the entry right after the events that invalidate it |
| `Stop` | the end of every turn | makes a session reachable within one turn, and repairs a stale entry the same way |

**SessionStart alone is not enough, and the gap it leaves is the worst-placed one possible.** A
session that has never registered stays unreachable until its next lifecycle event, and for a long
running agent that event is its own compaction: the app would become able to reach it one moment
after the moment the warning was for. Registering at the end of every turn closes that. The
messaging socket and token are ordinary environment variables of the Claude Code process, so a hook
of any kind inherits them; nothing about this is specific to SessionStart.

A registration costs one small file write and prints nothing, so it cannot slow a turn down or
spend an agent's context. It writes one file per session rather than one shared file, because a
shared file written by twenty concurrent sessions loses updates and a folder of per-session files
cannot. Each file is written to a temporary name and renamed, and on Linux and macOS it is created
readable only by its owner.

The registry is pruned on every pass: a file whose session is no longer running is deleted, so the
folder cannot grow without limit and no dead session's token is kept.

**What is still not reachable, and it is only ever one kind of thing:** a session that has not
finished a turn, started, resumed, cleared or compacted since the hook was installed. An idle agent
stays unreachable until it does something. Everything else repairs itself.

## Why the hook lives in user settings

The hook exists solely so this app can send, so it belongs with the app, in each user's own
`~/.claude/settings.json`. Put in a shared project repository, it would make every machine that
pulled start writing a credential file to serve a tool it might not run. User settings also cover
every project on the machine, including ones created later, where a project-level install would
cover one repository and silently miss the rest.

`install.py` copies the script out of the checkout to `~/.claude-nudnik/`, so the hook keeps working
if the checkout moves or is deleted. It touches only its own entries, keeps everything else in the
settings file, and writes it to a temporary file and renames it, so a failure cannot truncate
settings that are working.

## Delivery

**The app sends directly.** It writes into the target session's inbox over the channel that session
listens on: a named pipe on Windows, a unix domain socket on Linux and macOS. Two newline-terminated
JSON lines, auth first:

```
{"type": "auth", "token": "<token>"}
{"type": "user", "message": {"role": "user", "content": "<text>"}}
```

The message arrives as a user prompt. No agent name is involved at any point.

**An entry is checked before anything is written into it.** Claude Code keeps its own record of
where each session listens, and that record needs no hook. If it disagrees with the registry, the
entry is stale and the send is refused with that reason on screen. This is a safety check, not a
tidiness one: a wrong token is dropped in silence, so a send that appears to succeed proves nothing,
and a socket path is reused once its owner is gone, so writing into a stale entry could hand a live
token to whatever holds that path now.

The token is used only to deliver a message. To decide whether **Send** is enabled the app only
checks that a session's registry entry is there, and the token is never kept, and never reaches a
widget, the message log or an error message.

Messages are sent only while the app is open. After each pass the app delivers whatever is due,
records each one only once delivery succeeded, and names any that failed in the status bar. A
failure is tried again on the next pass, a minute later.

## Where a handover file is found

The wake message names the file an agent should read back, through its `{where}` placeholder.

- **The agent's own working directory**, the `cwd` in its Claude Code session record, is searched
  with up to two folders below it.
- **Extra folders** from `--handover-dir` or `CLAUDE_NUDNIK_HANDOVER_DIRS` are searched with one
  folder below each. They are shared between agents, so a file there counts only when its name or
  its folder contains the agent's name.

A file counts when its lowercased name matches `*handover*.md`, so `HANDOVER.md`, `handover.md` and
`Notes-Handover.MD` are all found on every OS. The folders are listed with `os.scandir` and matched
by name, because `glob` is case-sensitive on Linux and macOS.

The search is breadth first, so the shallow levels are always covered, and lists at most 300
folders under one root, because it runs for every session on every pass and an agent started in a
home directory or a drive root must not turn it into a crawl. It skips `.git`, `node_modules`,
`.venv`, `venv`, `__pycache__`, `dist`, `build`, every folder whose name starts with a dot, and
folders Windows marks hidden. Agents often share a working directory, so each folder is listed
once per pass, not once per agent.

A file whose name or folder contains the agent's name wins over one that does not, and the newest
wins among equals. The agent's name is matched on its first word, and as a whole word: names are
split at anything that is not a letter or a digit, so `planner-2` matches `planner-handover.md`.
As a substring, an agent called `ui` would claim `builder-handover.md`, and one called `over` every
file there is. The working directory's own name does not count, because it names the project, not
an agent.

**Another agent's handover is never handed over.** The agent treats what it reads back as
authoritative over its own summary, so a wrong file is worse than none. Every pass measures all the
running agents first, and in a working directory they share, a file carrying another running
agent's name belongs to that agent. An agent with no file of its own gets the newest one that names
nobody, such as `HANDOVER.md`, or none at all. For the same reason the default handover message
asks for `<your-name>-handover.md`: one shared `HANDOVER.md` would be overwritten by each agent in
turn and read back by all of them.

## Behaviours that are deliberate

**More tokens than the window is reported as unknown, not as an alarm.** It means the window size
is wrong for that model, not that the session is overfull, and a wrong denominator must not
manufacture an emergency. The check is against the whole window, never the usable part, or an
ordinary full session would trip it.

**An absent address is `unknown`, never "no such agent".** An agent that restarted seconds ago is
indistinguishable from one that does not exist, and a watcher that confused them would stop warning
exactly the sessions most likely to be in trouble.

**An empty process list never prunes the registry.** The app is itself watching sessions, so zero
running sessions is not a real answer: it means the probe failed. Pruning on it would delete every
entry and every token, and the registry would refill only as each session next registered. This
happened for real when a machine ran out of memory to start the process probe with.

**A message is recorded as sent only once it was delivered.** Recording it when it was merely due
would suppress every later reminder for an agent nobody had actually told.

**Suppression lasts until the agent compacts, and no longer.** A compaction is the event the
handover message exists to get ahead of, so the next approach to the threshold is a new occasion.
Falling back below a percentage clears that one too, since that is what a compaction looks like from
outside. Instruction and custom reminders follow the same rule, for the same reason: a compaction is
exactly when an agent loses the instructions it was reminded of.

**One message per pass, whatever it crossed.** An agent already at 70% when it is ticked has passed
both 30 and 60. It gets one instructions message and both are recorded, because two identical ones
are noise.

**Ticks and reminders are keyed by agent name, not session id.** A session id changes when an agent
restarts, so keying on it would silently drop every tick the first time an agent came back. The
name comes from the transcript and survives restarts and compactions. A session with no name falls
back to its session id, the only identity it has.

**A setting that cannot fire is dropped, not kept.** A percentage of 0, of 400 or of "sixty" is a
reminder that never arrives, and silence is indistinguishable from nothing being due. So anything
outside 1 to 99 is refused, with the reason on screen, when it is typed into the app, and dropped
when it is found in a hand-edited settings file, where the default stands if nothing usable is left.

**A template that does not format sends the default instead.** The handover and wake messages come
from a person or a hand-edited file. A stray brace or a misspelt placeholder would otherwise cost an
agent its warning at the one moment it matters. The Settings dialogs refuse such a template, with the
reason, so this only happens to a file edited by hand, and then the status bar says so and the
dialog shows why until it is fixed.

**A message left at its default is not written to the settings file.** The file would otherwise
pin today's wording, so an improved default in a later release would never arrive, and a message
someone chose could not be told from one they never touched.

**`--threshold` is never saved.** It is kept apart from the settings, because every save writes
the whole file, and a flag typed once must not quietly become the stored value. Saving the
Thresholds dialog ends it.

**A Custom tick never claims more than it does.** A reminder switched on without a message or a
percentage cannot send anything, so its row shows `!` beside the tick and the Custom reminder pane
says what is missing.

**The Custom reminder pane reloads only when another agent is selected.** The table refreshes every
minute, and rewriting the boxes on a timer would wipe a message someone was halfway through typing.

**The scan never touches the window.** It runs on a worker thread that reads no widget and no Tk
variable, and makes no Tk call at all, not even `after()`. Its result crosses back on a queue that
the main thread drains. Breaking either rule produces a scan that dies silently.

## Why addresses go stale

`/rename` does not survive a process restart. When a session is restarted, for example when the VS
Code extension relaunches Claude Code with `--resume=<session-id>`, the conversation continues
intact and the transcript keeps the agent's name, but the messaging layer registers the session
under a fresh automatic name. Nothing announces this, so an address noted an hour ago may be dead,
and a message to it fails silently.

That is why the app keys everything on things that survive a restart: the registry on the session
id, and ticks and reminders on the agent's name. It reads the address fresh on every pass, from the
session record whose pid is actually running.
