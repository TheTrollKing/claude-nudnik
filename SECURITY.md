# Security

claude-nudnik is a local desktop tool. It reads Claude Code's own session files, and it can put
a message into a running session as if you had typed it there. This page sets out what that
rests on, what protects it, and how to report a problem.

## Threat model

### The messaging token is a credential

Installing copies the hook `hooks/register-session.py` to `~/.claude-nudnik/` and wires it into
your own `~/.claude/settings.json`, so it runs in every Claude Code session you start, at session
start and at the end of every turn. It writes that session's messaging socket and messaging
**token** to `~/.claude-nudnik/registry/<session-id>.json`.

Anyone who can read that file can connect to the session and inject prompts into it as the user.
The session then acts on them with its own permissions: it can run commands, edit files, and use
every tool it is allowed to use.

What protects the token:

- On Linux and macOS the data directory and `registry/` are mode `0700` and each entry is `0600`,
  so only your user (and root) can read them.
- On Windows the files live in your user profile and rely on the profile's ACL, which keeps other
  standard users out. Administrators and SYSTEM can still read them, as they can read anything.
- A token works only on this machine, over a local channel, and only while its session runs. The
  app deletes the entries of sessions that are no longer running.
- The app uses a token only to deliver a message. Otherwise it only checks that a session's
  registry entry is there, and it never keeps the token. It refuses to send when the entry's socket
  disagrees with Claude Code's own record of where the session listens, so a stale entry cannot
  hand a live token to whatever process now holds that path.
- The UI never displays the token, the message log never records it, and no error message
  includes it.

Not a boundary: any program running as your own user can read the registry, just as it can read
your Claude Code configuration and transcripts. claude-nudnik does not try to protect you from
software you already run as yourself.

### CLAUDE_NUDNIK_HOME

`CLAUDE_NUDNIK_HOME` moves the data directory, registry included. Point it only at a private,
per-user, local directory: never a shared, network or cloud-synced folder, and never anywhere
inside a repository. The tokens go wherever that folder goes.

### No network

The app makes no network connections. It delivers a message only over the session's own local
channel: a named pipe on Windows, a unix domain socket on Linux and macOS.

### Sent messages are stored in plain text

`messages.json` in the data directory keeps the text of every message the app sent, a capped
history per agent. It is not encrypted. Do not put secrets in a message: anything sent also lands
in that session's transcript.

### Messages are prompts

Every message the app sends, whether the near-full warning, the post-compaction wake-up, the
instructions message or anything you type yourself, arrives in the session as a user prompt.
Write them as you would anything else you type into a session.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's private vulnerability reporting: open
this repository's **Security** tab and choose **Report a vulnerability**. Do not open a public
issue for a security problem.

Say what you found, how to reproduce it, and which OS and Python version you used.

claude-nudnik is an independent project, not affiliated with Anthropic. A vulnerability in Claude
Code itself belongs with Anthropic, not here.

## Supported versions

Only the latest commit on `main` is supported.
