"""claude-nudnik desktop UI.

Three panes: every live agent with its context fill, the message history for whichever agent
is selected, and a box to send that agent a message.

Tkinter, from the standard library, so there is nothing to install.

THE TOKEN IS NEVER RENDERED. It is used only to deliver a message. Everywhere else the app only
checks that a session's registry entry is there (sendable), and the token goes nowhere: not into
a widget, not into the message log, not into an error string.
"""

import importlib.util
import json
import os
import platform
import queue
import socket
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, messagebox

# Discovery, measurement, settings and state all live in core.py. It is loaded by its file path
# so this file runs as a plain script, with no package to install. Importing it runs nothing: it
# only defines constants and functions.
_spec = importlib.util.spec_from_file_location(
    "nudnik_core", os.path.join(os.path.dirname(os.path.abspath(__file__)), "core.py"))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


def set_icon(root):
    """The robot, on the title bar, taskbar and task switcher. Never stops the app starting.

    Every size is handed over, and the window manager picks the one it draws at. Tk would
    otherwise scale a single image with nearest neighbour, and a shrunk robot is a smudge.
    """
    try:
        spec = importlib.util.spec_from_file_location(
            "nudnik_icon", os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.py"))
        icon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(icon)
        # Kept on the root: a PhotoImage with no Python reference left is garbage collected,
        # and the icon silently goes blank.
        root._icons = [tk.PhotoImage(master=root, data=icon.PNGS[s], format="png")
                       for s in sorted(icon.PNGS, reverse=True)]
        root.iconphoto(True, *root._icons)
    except Exception:
        pass


MESSAGES = os.path.join(core.DATA_DIR, "messages.json")
HISTORY_CAP = 200          # per agent, so the log cannot grow without limit
REFRESH_MS = 60_000
CHECK_ON = "☑"        # a ticked box
CHECK_OFF = "☐"       # an empty box
# The message itself is editable in Settings, so the tip describes the column, not the words.
INSTR_TIP = "Send this agent the instructions message (Settings > Instructions message)"
CUSTOM_TIP = "Send the agent custom messages"
# Each standing message's settings key, and its name on the Settings menu.
MESSAGE_NAMES = {"handover_message": "Handover message", "wake_message": "Wake message",
                 "instructions_message": "Instructions message"}

# The agent table. Widths are NOT pixels: each column is as wide as the larger of its heading
# and a representative value, measured in the font this machine actually renders with. Fixed
# pixel widths were tuned on Windows, where the UI font is 9pt Segoe; a Linux desktop renders
# 10pt Noto Sans at a higher scaling, and every heading and row came out clipped.
#          id         heading         widest typical value     anchor  stretch
COLUMNS = (("instr",   "Instructions", CHECK_ON,                "center", False),
           ("custom",  "Custom",       CHECK_ON + "!",          "center", False),
           ("seat",    "Agent",        "myproject-api-9f",      "w",      True),
           ("context", "Context",      "1,000,000",             "e",      False),
           ("pct",     "% full",       "compacted",             "e",      False),
           ("active",  "Active",       "23.5h",                 "center", False),
           ("address", "Address",      "myproject-api-9f",      "w",      True),
           ("model",   "Model",        "opus-4-8",              "w",      False),
           ("events",  "Events",       "NEAR_FULL,COMPACTED",   "w",      True))


def mono_font():
    """The history pane's font. Menlo exists only on macOS; asked for anywhere else, Tk quietly
    substitutes whatever it finds, so each platform names a face it actually ships."""
    system = platform.system()
    if system == "Windows":
        return ("Consolas", 9)
    if system == "Darwin":
        return ("Menlo", 11)
    fixed = tkfont.nametofont("TkFixedFont").actual()
    return (fixed["family"], fixed["size"])


def _num(value):
    """90.0 renders as 90, 92.5 as 92.5. A trailing .0 in an entry box is noise."""
    return "" if value is None else ("%g" % float(value))


class HeadingTips(object):
    """Tooltips for Treeview headings. Tk ships none, so this is the whole of it.

    ONE instance covers every heading that has a tip. Two instances would each bind their own
    <Motion> and fight over the same window. Bound with add="+" so it composes with the tree's
    existing bindings rather than replacing them, and it checks the REGION: a hover over a CELL
    is not a hover over the heading, and treating the two alike drags the tip down the column.
    """

    def __init__(self, tree, tips):
        self.tree, self.tips, self.win, self.shown = tree, tips, None, None
        tree.bind("<Motion>", self._motion, add="+")
        tree.bind("<Leave>", lambda _e: self._hide(), add="+")

    def _motion(self, evt):
        col = self.tree.identify_column(evt.x)
        if self.tree.identify_region(evt.x, evt.y) == "heading" and col in self.tips:
            if self.shown != col:
                self._hide()
                self._show(evt, col)
        else:
            self._hide()

    def _show(self, evt, col):
        self.win = tk.Toplevel(self.tree)
        self.win.wm_overrideredirect(True)
        self.win.wm_geometry("+%d+%d" % (evt.x_root + 12, evt.y_root + 20))
        tk.Label(self.win, text=self.tips[col], justify="left", background="#ffffe0",
                 relief="solid", borderwidth=1, padx=6, pady=3).pack()
        self.shown = col

    def _hide(self):
        if self.win:
            self.win.destroy()
            self.win = None
        self.shown = None


# ---------------------------------------------------------------- transport

def session_address(session_id):
    """(socket, token) for a session, straight from the registry. Callers must not keep either."""
    path = os.path.join(core.REG_DIR, session_id + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            entry = json.load(fh)
        return entry.get("socket"), entry.get("token")
    except Exception:
        return None, None


def sendable(session_id):
    """True when the registry holds what a delivery needs. Returns nothing else, so deciding
    whether Send is enabled never leaves the token with the caller."""
    sock, token = session_address(session_id)
    return bool(sock and token)


def deliver(session_id, text, expect_socket=None):
    """Write one message into a session's inbox. Returns None on success, else a reason.

    Two newline-terminated JSON lines, auth first. No error message may contain the token.

    expect_socket is Claude Code's own record of where this session listens, and the registry
    entry is REFUSED if it disagrees. A wrong token is dropped in silence, so a send that looks
    successful proves nothing, and the path itself is reused once its owner is gone. Writing
    into a stale entry can therefore hand a live token to whatever holds that path now.
    """
    sock, token = session_address(session_id)
    if not sock or not token:
        return "no registry entry for this session, so it cannot be reached yet"
    if expect_socket and expect_socket != sock:
        return ("its registry entry is stale: this session has moved since it registered. "
                "It re-registers at the end of its next turn.")
    payload = (json.dumps({"type": "auth", "token": token}) + "\n" +
               json.dumps({"type": "user",
                           "message": {"role": "user", "content": text}}) + "\n").encode("utf-8")
    try:
        if platform.system() == "Windows":
            with open(sock, "r+b", buffering=0) as pipe:
                pipe.write(payload)
        else:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect(sock)
            s.sendall(payload)
            s.close()
        return None
    except Exception as exc:
        return "%s: %s" % (type(exc).__name__, exc)      # never includes the token


# ---------------------------------------------------------------- message log

def load_messages():
    try:
        with open(MESSAGES, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def append_message(session_id, direction, text):
    log = load_messages()
    entries = log.setdefault(session_id, [])
    entries.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "dir": direction, "text": text})
    del entries[:-HISTORY_CAP]
    core.save(MESSAGES, log)


def harvest_incoming(session_id, tail_kb=3000):
    """Every message this agent RECEIVED, from its own transcript.

    A log of only what this app sent is a log of one sender. An agent is messaged by other
    agents, by a monitor, and by whoever else is on the box, and none of that passes through
    here. The transcript records all of it, so the agent's own file is the honest source.

    Peer messages are the lines carrying origin.kind == "peer": origin.name is the sender and
    origin.body is what they wrote, before the harness wraps it.

    Bounded to the tail of the transcript, so a very long conversation shows recent history
    rather than everything. That is stated in the UI rather than hidden.
    """
    path = core.transcript_for(session_id)
    if not path:
        return [], False
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            truncated = size > tail_kb * 1024
            if truncated:
                fh.seek(size - tail_kb * 1024)
                fh.readline()
            chunk = fh.read().decode("utf-8", errors="replace")
    except Exception:
        return [], False

    out = []
    for line in chunk.splitlines():
        if '"peer"' not in line or '"origin"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        org = obj.get("origin") or {}
        if org.get("kind") != "peer":
            continue
        body = org.get("body")
        if not body:
            continue
        ts = (obj.get("timestamp") or "").replace("T", " ")[:19]
        out.append({"ts": ts, "dir": "recv", "who": org.get("name") or "another session",
                    "text": body, "id": org.get("msg_id")})
    # A message can appear more than once if the transcript replays it; keep one per id.
    seen, unique = set(), []
    for m in out:
        key = m.get("id") or (m["ts"], m["text"][:80])
        if key in seen:
            continue
        seen.add(key)
        unique.append(m)
    return unique[-HISTORY_CAP:], truncated


# ---------------------------------------------------------------- UI

class App(tk.Tk):
    def __init__(self, threshold, handover_dirs):
        # className sets the X11 WM_CLASS, which Linux docks group and label windows by.
        # Without it every Tk app on the machine reports itself as "Tk".
        super().__init__(className="claude-nudnik")
        self.title("claude-nudnik")
        set_icon(self)
        self._measure()
        # The settings FILE is the authority. --threshold overrides it for this run only, and is
        # kept OUT of self.settings, because every save writes the whole of self.settings: a flag
        # typed once must not silently become the stored setting. Saving the Thresholds dialog
        # ends the override, because that is the user choosing a value.
        self.settings = core.load_settings()
        self.threshold_override = threshold
        # A message in the file that does not format is replaced by the default at every send.
        # The dialogs refuse to save one, so it came from a hand-edited or older file, and the
        # status bar says so until it is fixed.
        self.template_warnings = core.template_problems(self.settings)
        self.dirs = handover_dirs
        self.rows = []
        self.selected = None
        self._custom_for = None      # which seat the reminder editor currently holds
        self._busy = False
        self._status_bits = None     # the last pass's status line, before any warnings
        self._timer = None           # the pending minute refresh, so there is only ever one
        self.q = queue.Queue()

        self._build()
        self._pump()          # start the collector before the first scan
        self.refresh()

    # ---- layout

    def _measure(self):
        """Size everything from the font this machine renders with, never from fixed pixels.

        Treeview rows do not grow with their font: the row height is a style setting, 20 pixels
        unless told otherwise, so on a desktop with larger text every row was cut through the
        middle. Same for ttk's check indicator, which stays a speck at any scaling.
        """
        body = tkfont.nametofont("TkDefaultFont")
        self.em = body.measure("0")
        self.line = body.metrics("linespace")
        style = ttk.Style(self)
        style.configure("Treeview", rowheight=self.line + max(4, self.line // 4))
        style.configure("TCheckbutton", indicatordiameter=max(10, self.line // 2))
        heading = tkfont.Font(font=style.lookup("Treeview.Heading", "font") or "TkHeadingFont")
        pad = 2 * self.em
        self.col_widths = {c: max(heading.measure(title), body.measure(sample)) + pad
                           for c, title, sample, _a, _s in COLUMNS}

    def _place(self, panes):
        """Initial window size and divider, from what the table needs to show without clipping.

        Not a fraction of the screen: on a multi-monitor desktop the "screen" Tk reports spans
        every monitor, and 90% of it is wider than any one of them.
        """
        table = sum(self.col_widths.values()) + 3 * self.em       # plus the scrollbar
        side = 48 * self.em                                         # history and send box
        width = min(table + side + 4 * self.em, self.winfo_screenwidth() - 4 * self.em)
        height = min(34 * self.line, self.winfo_screenheight() - 6 * self.line)
        self.geometry("%dx%d" % (width, height))
        self.minsize(min(width, 70 * self.em), min(height, 22 * self.line))
        placed = []

        def fit(_evt=None):
            # NOTHING TOUCHES THE DIVIDER UNTIL THE PANES HAVE THEIR REAL WIDTH. ttk clamps a
            # sash to the widget's current width, and on Windows the window is not laid out
            # until the event loop runs, so while __init__ is still going the panes are 1 pixel
            # wide and any sash lands at 0. That cannot be undone by the resize that follows:
            # a pane pushed to 0 also stops counting for its weight, so every pixel of the real
            # window went to the right pane and the table was never seen. update_idletasks()
            # hid this on Linux, where it lays the window out early; on Windows it does not.
            w = panes.winfo_width()
            if w <= side:
                return
            if not placed:
                # The divider goes where the table ends, but never so far that the send box is
                # squeezed out.
                placed.append(True)
                panes.sashpos(0, max(30 * self.em, min(table, w - side)))
                return
            # Re-checked on every resize and every drag of the divider. The table scrolls
            # sideways and loses nothing by narrowing; the send box has no scrollbar, and its
            # buttons fall off the right edge instead.
            if panes.sashpos(0) > w - side:
                panes.sashpos(0, max(20 * self.em, w - side))
        panes.bind("<Configure>", fit, add="+")
        panes.bind("<ButtonRelease-1>", fit, add="+")

    def _build(self):
        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")
        self.status = ttk.Label(bar, text="starting...")
        self.status.pack(side="left")
        ttk.Button(bar, text="Refresh now", command=self.refresh).pack(side="right")

        menu = tk.Menu(self)
        settings_menu = tk.Menu(menu, tearoff=0)
        settings_menu.add_command(label="Thresholds...", command=self.open_settings)
        settings_menu.add_separator()
        settings_menu.add_command(label="Handover message...",
                                  command=self.open_handover_message)
        settings_menu.add_command(label="Wake message...", command=self.open_wake_message)
        settings_menu.add_command(label="Instructions message...",
                                  command=self.open_instructions)
        menu.add_cascade(label="Settings", menu=settings_menu)
        self.config(menu=menu)

        panes = ttk.PanedWindow(self, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        left = ttk.Frame(panes)
        self.tree = ttk.Treeview(left, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="browse")
        for c, title, _sample, anchor, stretch in COLUMNS:
            self.tree.heading(c, text=title)
            # minwidth too, or dragging the divider squeezes a heading back into "Instru".
            self.tree.column(c, width=self.col_widths[c], minwidth=self.col_widths[c],
                             stretch=stretch, anchor=anchor)
        HeadingTips(self.tree, {"#1": INSTR_TIP, "#2": CUSTOM_TIP})
        self.tree.tag_configure("over", foreground="#c0392b")
        self.tree.tag_configure("near", foreground="#b9770e")
        self.tree.tag_configure("idle", foreground="#7f8c8d")
        self.tree.tag_configure("noaddr", foreground="#95a5a6")
        self.tree.tag_configure("waiting", foreground="#1e6fb8")
        # A horizontal scrollbar as well: with the divider dragged left, the columns scroll
        # rather than silently disappear off the right edge.
        yscroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        xscroll = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Button-1>", self.on_click, add="+")
        panes.add(left, weight=1)       # a resized window grows or shrinks the table

        right = ttk.Frame(panes, padding=(8, 0, 0, 0))
        mono = mono_font()
        # PACKED BOTTOM-UP ON PURPOSE. When the window is shorter than everything wants, pack
        # takes the space away from whatever was packed LAST. The history used to be packed
        # before the reminder and send boxes, so it kept its height and they were cut off the
        # bottom of the window; packed after them, it is the one that shrinks.
        row = ttk.Frame(right)
        row.pack(side="bottom", fill="x", pady=(6, 0))
        self.why = ttk.Label(row, text="", foreground="#c0392b", wraplength=36 * self.em)
        self.why.pack(side="left")
        self.send_btn = ttk.Button(row, text="Send", command=self.on_send, state="disabled")
        self.send_btn.pack(side="right")

        box = ttk.Frame(right)
        box.pack(side="bottom", fill="x", pady=(8, 0))
        self.entry = tk.Text(box, height=3, wrap="word", font=mono)
        self.entry.pack(fill="x")

        # Per-agent reminder. It sits with the agent it belongs to rather than in the settings
        # dialog, because the message is about THIS agent and is written while looking at it.
        self.custom_box = ttk.LabelFrame(right, text="Custom reminder", padding=8)
        self.custom_box.pack(side="bottom", fill="x", pady=(8, 0))
        self.custom_box.columnconfigure(2, weight=1)
        self.custom_on = tk.BooleanVar(value=False)
        ttk.Checkbutton(self.custom_box, text="Send this agent its own reminder",
                        variable=self.custom_on, command=self.save_custom).grid(
                            row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(self.custom_box, text="at").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.custom_pcts = tk.StringVar(value="")
        ttk.Entry(self.custom_box, textvariable=self.custom_pcts, width=14).grid(
            row=1, column=1, sticky="w", padx=4, pady=(4, 0))
        ttk.Label(self.custom_box, text="% full, comma separated").grid(
            row=1, column=2, sticky="w", pady=(4, 0))
        self.custom_text = tk.Text(self.custom_box, height=3, wrap="word", font=mono)
        self.custom_text.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        crow = ttk.Frame(self.custom_box)
        crow.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.custom_note = ttk.Label(crow, text="", foreground="#7f8c8d",
                                     wraplength=30 * self.em)
        self.custom_note.pack(side="left")
        ttk.Button(crow, text="Save reminder", command=self.save_custom).pack(side="right")

        # Packed last, so it is the part that gives up height.
        self.who = ttk.Label(right, text="Select an agent", font="TkHeadingFont")
        self.who.pack(side="top", anchor="w", pady=(0, 4))
        self.history = tk.Text(right, wrap="word", height=6, state="disabled", font=mono)
        self.history.pack(side="top", fill="both", expand=True)
        self.history.tag_configure("meta", foreground="#1e90ff",
                                   font=mono + ("bold",), spacing1=6, spacing3=2)
        self.history.tag_configure("note", foreground="#7f8c8d")
        panes.add(right, weight=0)
        self._place(panes)

    # ---- data

    def refresh(self):
        if self._busy:
            return
        self._busy = True
        self.status.config(text="scanning...")
        # Everything the worker needs is COPIED here, on the main thread. Tk variables and
        # widgets may only be touched from the thread running the event loop; reading one
        # inside the worker raises "main thread is not in main loop" and kills the scan.
        s = self.settings
        threshold = (self.threshold_override if self.threshold_override is not None
                     else s["compaction_pct"])
        threading.Thread(target=self._scan,
                         args=(threshold, list(s["instruction_pcts"]),
                               list(s["instructions"]), dict(s["custom"]),
                               s["instructions_message"], s["handover_message"],
                               s["wake_message"]),
                         daemon=True).start()

    def _scan(self, thr, instr_pcts, instr_opt_in, custom, instr_message, handover_message,
              wake_message):
        """Runs off the UI thread and makes NO Tk call at all, not even self.after().

        after() reaches into the interpreter the same way a widget does, so calling it from a
        worker raises "main thread is not in main loop". The result goes on a queue instead and
        the main thread collects it in _pump.
        """
        try:
            rows, new_state, alerts, pruned = core.scan(
                thr, 40.0, self.dirs, instr_pcts, instr_opt_in, custom, instr_message,
                handover_message=handover_message, wake_message=wake_message)
            core.save(core.STATE, new_state)
            self.q.put((rows, alerts, pruned, thr, None))
        except Exception as exc:
            self.q.put(([], [], 0, thr, "%s: %s" % (type(exc).__name__, exc)))

    def _pump(self):
        """Main thread. Drains whatever the worker finished and reschedules itself."""
        try:
            while True:
                self._apply(*self.q.get_nowait())
        except queue.Empty:
            pass
        self.after(200, self._pump)

    def _apply(self, rows, alerts, pruned, thr, err):
        self._busy = False
        self.rows = rows
        keep = self.selected
        self.tree.delete(*self.tree.get_children())
        for r in rows:
            # A compacted seat that has not spoken has no current size, so it gets a WORD and
            # not a number. Printing its last one is the defect this replaced: it kept showing
            # 97% through a refresh, for a context that no longer existed.
            pct = "compacted" if r["stale"] else ("n/a" if r["pct"] is None else "%.1f%%" % r["pct"])
            tag = "waiting" if r["stale"] else ""
            if r["pct"] is not None:
                if r["pct"] >= thr:
                    tag = "over"
                elif r["pct"] >= thr - 15:
                    tag = "near"
                elif r["idle_min"] > 120:
                    tag = "idle"
            # Address answers one question: can this agent be reached? A named seat and a
            # registered pipe are both reachable; "unknown" is the only one that is not, and
            # it is why Send is greyed out for that row.
            addr = r["address"] or "unknown"
            if addr == "pipe":
                addr = "pipe (direct)"
            self.tree.insert("", "end", iid=r["session"], tags=(tag,), values=(
                CHECK_ON if r["instr_on"] else CHECK_OFF, self._custom_glyph(r),
                r["name"], "-" if r["stale"] else "{:,}".format(r["tokens"]), pct,
                core.fmt_idle(r["idle_min"]),
                addr, r["model"].replace("claude-", ""), ",".join(r["events"]) or ""))
        if keep and self.tree.exists(keep):
            self.tree.selection_set(keep)
        bits = ["%d agents" % len(rows), time.strftime("%H:%M:%S")]
        # Counted from the rows, the same test that colours a row red. The NEAR_FULL alerts are
        # only the agents not yet sent the handover message, so counting those dropped an agent
        # from the count the moment it was told, while it was still over.
        over = sum(1 for r in rows if r["pct"] is not None and r["pct"] >= thr)
        if over:
            bits.append("%d over %s%%" % (over, _num(thr)))
        waiting = [r for r in rows if r["stale"]]
        if waiting:
            bits.append("%d compacted, not spoken since" % len(waiting))
        if pruned:
            bits.append("pruned %d dead" % pruned)
        if err:
            bits.append("scan error: " + err)
        self.failed = []
        sent = self.dispatch(alerts)
        if sent:
            bits.append("nudged %s" % ", ".join(sent))
        if self.failed:
            bits.append("COULD NOT NUDGE %s" % "; ".join(self.failed))
        self._status_bits = bits
        self._show_status()
        self.render_history()     # keep the timeline current, not only on select or send
        self.render_custom()      # a no-op unless the selected agent changed
        # Main thread, safe. ONE pending refresh at a time: every pass ends here, including the
        # ones started by Refresh now or a saved threshold, and each scheduling another without
        # cancelling the last would add a timer chain per click and scan ever more often.
        if self._timer is not None:
            self.after_cancel(self._timer)
        self._timer = self.after(REFRESH_MS, self.refresh)

    def _show_status(self):
        """The last pass's status line, plus a warning for each stored message that is not used."""
        if self._status_bits is None:
            return
        bits = list(self._status_bits)
        for key in sorted(self.template_warnings):
            name = MESSAGE_NAMES.get(key, key)
            bits.append("%s does not format, so the default is sent (Settings > %s)"
                        % (name.lower(), name))
        self.status.config(text="   ".join(bits))

    def dispatch(self, alerts):
        """Send the near-full nudge. Detecting a seat and telling nobody was the whole defect.

        A seat is marked as warned ONLY once delivery succeeded, so a failure is retried on the
        next pass rather than silently suppressing every future alert for that seat.
        """
        marks = {"NEAR_FULL": lambda sid, a: core.mark_delivered(sid),
                 "WAKE": lambda sid, a: core.mark_woken(sid),
                 "INSTRUCTIONS": lambda sid, a: core.mark_instructions(sid, a.get("pcts") or []),
                 "CUSTOM": lambda sid, a: core.mark_custom(sid, a.get("pcts") or [])}
        labels = {"NEAR_FULL": "", "WAKE": " (woken)",
                  "INSTRUCTIONS": " (instructions)", "CUSTOM": " (custom)"}
        sent, failed = [], []
        for a in alerts:
            event = a.get("event")
            if event not in marks:
                continue
            sid = a["session"]
            row = next((r for r in self.rows if r["session"] == sid), None)
            err = deliver(sid, a["message"], (row or {}).get("socket"))
            if err is not None:
                # Say so. A nudge that could not be delivered used to be skipped in silence,
                # which looks exactly like a seat that did not need one.
                failed.append("%s (%s)" % (a.get("seat") or sid[:8], err))
                continue                      # unrecorded, so the next pass retries
            append_message(sid, "sent", a["message"])
            marks[event](sid, a)
            sent.append((a.get("seat") or sid[:8]) + labels[event])
        self.failed = failed
        return sent

    # ---- interaction

    @staticmethod
    def _custom_glyph(row):
        """A plain tick means it will actually send.

        Switched on with no message or no percentage sends nothing, and a plain tick would say
        the opposite. It is marked instead, and the editor says what is missing.
        """
        if not row.get("custom_on"):
            return CHECK_OFF
        return CHECK_ON if row.get("custom_ready") else CHECK_ON + "!"

    @staticmethod
    def _custom_note(cfg):
        if not cfg.get("on"):
            return "Off. Nothing is sent to this agent."
        missing = []
        if not (cfg.get("message") or "").strip():
            missing.append("a message")
        if not cfg.get("pcts"):
            missing.append("at least one percentage")
        if missing:
            return "On, but nothing can be sent: needs " + " and ".join(missing) + "."
        return ("Sends at %s%% full, once each, and again after the agent compacts."
                % ", ".join(_num(p) for p in cfg["pcts"]))

    def on_click(self, evt):
        """Toggle a tick when the click lands in one of the two checkbox columns.

        Consumes nothing, so the click still selects the row as it always did.
        """
        if self.tree.identify_region(evt.x, evt.y) != "cell":
            return
        col = self.tree.identify_column(evt.x)
        if col not in ("#1", "#2"):
            return
        iid = self.tree.identify_row(evt.y)
        row = next((r for r in self.rows if r["session"] == iid), None)
        if not row:
            return
        if col == "#1":
            opted = list(self.settings["instructions"])
            if row["key"] in opted:
                opted.remove(row["key"])
            else:
                opted.append(row["key"])
            self.settings["instructions"] = sorted(opted)
            row["instr_on"] = row["key"] in self.settings["instructions"]
            self.tree.set(iid, "instr", CHECK_ON if row["instr_on"] else CHECK_OFF)
        else:
            cfg = self.settings["custom"].setdefault(
                row["key"], {"on": False, "pcts": [], "message": ""})
            cfg["on"] = not cfg.get("on")
            row["custom_on"] = cfg["on"]
            row["custom_ready"] = bool(
                cfg["on"] and (cfg.get("message") or "").strip() and cfg.get("pcts"))
            self.tree.set(iid, "custom", self._custom_glyph(row))
            if self.selected == iid:
                # Mirror the tick into the editor WITHOUT reloading the message box, which may
                # be holding something half typed.
                self.custom_on.set(cfg["on"])
                self.custom_note.config(text=self._custom_note(cfg), foreground="#7f8c8d")
        core.save_settings(self.settings)

    def render_custom(self):
        """Load the selected agent's reminder into the editor.

        Reloads only when the SELECTED AGENT CHANGES. A refresh runs every minute, and rewriting
        the boxes on a timer would wipe a message the user was in the middle of typing.
        """
        row = next((r for r in self.rows if r["session"] == self.selected), None)
        key = row["key"] if row else None
        if key == self._custom_for:
            return
        self._custom_for = key
        cfg = (self.settings["custom"].get(key) or {}) if key else {}
        self.custom_on.set(bool(cfg.get("on")))
        self.custom_pcts.set(", ".join(_num(p) for p in cfg.get("pcts") or []))
        self.custom_text.delete("1.0", "end")
        self.custom_text.insert("1.0", cfg.get("message") or "")
        state = "normal" if key else "disabled"
        for child in self.custom_box.winfo_children():
            try:
                child.configure(state=state)
            except tk.TclError:
                pass                  # frames and labels have no state, and need none
        self.custom_note.config(
            text=self._custom_note(cfg) if key else "Select an agent to give it a reminder.",
            foreground="#7f8c8d")

    def save_custom(self):
        row = next((r for r in self.rows if r["session"] == self.selected), None)
        if not row:
            return
        pcts, bad = [], []
        for part in [p.strip() for p in self.custom_pcts.get().replace(";", ",").split(",")
                     if p.strip()]:
            try:
                value = round(float(part), 1)
            except ValueError:
                bad.append(part)
                continue
            if not 1.0 <= value <= 99.0:
                bad.append(part)
            elif value not in pcts:
                pcts.append(value)
        if bad:
            # Name what was rejected. Dropping it quietly leaves a reminder that never arrives,
            # and from out here that is indistinguishable from one that was never due.
            self.custom_note.config(
                text="Not saved: %s is not a percentage between 1 and 99." % ", ".join(bad),
                foreground="#c0392b")
            return
        cfg = self.settings["custom"].setdefault(
            row["key"], {"on": False, "pcts": [], "message": ""})
        cfg["on"] = bool(self.custom_on.get())
        cfg["pcts"] = sorted(pcts)
        cfg["message"] = self.custom_text.get("1.0", "end").strip()
        core.save_settings(self.settings)
        row["custom_on"] = cfg["on"]
        row["custom_ready"] = bool(cfg["on"] and cfg["message"] and cfg["pcts"])
        if self.tree.exists(row["session"]):
            self.tree.set(row["session"], "custom", self._custom_glyph(row))
        self.custom_note.config(text=self._custom_note(cfg), foreground="#7f8c8d")

    def open_settings(self):
        """The percentages that apply to everyone. Per-agent reminders live beside their agent."""
        dlg = tk.Toplevel(self)
        dlg.title("Thresholds")
        dlg.transient(self)
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        pcts = list(self.settings["instruction_pcts"]) + [None, None]
        fields = {"compaction": tk.StringVar(value=_num(self.settings["compaction_pct"])),
                  "first": tk.StringVar(value=_num(pcts[0])),
                  "second": tk.StringVar(value=_num(pcts[1]))}
        rows = (("Write a handover at", "compaction",
                 "Sent to every agent, before it compacts and loses what it holds."),
                ("Refresh instructions at", "first",
                 "Sent only to agents ticked in the Instructions column."),
                ("and again at", "second", "Leave blank for a single reminder."))
        for i, (label, name, note) in enumerate(rows):
            ttk.Label(frm, text=label).grid(row=i * 2, column=0, sticky="w")
            ttk.Entry(frm, textvariable=fields[name], width=6).grid(
                row=i * 2, column=1, sticky="w", padx=6)
            ttk.Label(frm, text="%").grid(row=i * 2, column=2, sticky="w")
            ttk.Label(frm, text=note, foreground="#7f8c8d").grid(
                row=i * 2 + 1, column=0, columnspan=3, sticky="w", pady=(0, 10))
        if self.threshold_override is not None:
            # The box shows the STORED value. Say what this run uses instead, and that saving
            # here replaces it.
            ttk.Label(frm, text="This run uses %s%% from --threshold until you save here."
                      % _num(self.threshold_override), foreground="#b9770e",
                      wraplength=340).grid(row=89, column=0, columnspan=3, sticky="w",
                                           pady=(0, 10))
        err = ttk.Label(frm, text="", foreground="#c0392b", wraplength=340)
        err.grid(row=90, column=0, columnspan=3, sticky="w")

        def valid(text):
            try:
                value = round(float(text), 1)
            except ValueError:
                return None
            return value if 1.0 <= value <= 99.0 else None

        def commit():
            compaction = valid(fields["compaction"].get().strip())
            if compaction is None:
                err.config(text="The handover percentage must be a number between 1 and 99.")
                return
            wanted = []
            for name in ("first", "second"):
                raw = fields[name].get().strip()
                if not raw:
                    continue
                value = valid(raw)
                if value is None:
                    err.config(text="An instruction percentage must be a number between 1 "
                                    "and 99, or blank.")
                    return
                if value not in wanted:
                    wanted.append(value)
            self.settings["compaction_pct"] = compaction
            self.settings["instruction_pcts"] = sorted(wanted)
            core.save_settings(self.settings)
            self.threshold_override = None    # a value chosen here outranks the flag
            dlg.destroy()
            self.refresh()

        buttons = ttk.Frame(frm)
        buttons.grid(row=91, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="Save", command=commit).pack(side="right")
        dlg.grab_set()

    # The three standing messages. Each is one text for every agent it goes to, so it lives in
    # Settings rather than beside an agent, and it is saved to the settings file, so it
    # outlives the app.

    def open_handover_message(self):
        return self._open_message(
            "Handover message",
            "Sent to every agent when it reaches the handover percentage (Settings > Thresholds), "
            "before it auto-compacts.\n\n"
            "Placeholders: {pct} how full its context is, as the % full column shows it (it "
            "auto-compacts at 100); {tokens} the tokens in its context; {window} the size of its "
            "context window. A format spec may follow a colon, for example {pct:.1f} or "
            "{tokens:,}. Write {{ or }} for a literal brace.",
            "handover_message", core.MSG_FULL,
            lambda message: core.template_error("handover_message", message))

    def open_wake_message(self):
        return self._open_message(
            "Wake message",
            "Sent to an agent that has auto-compacted and not spoken since. It gives the agent a "
            "turn in which to read its handover file back.\n\n"
            "Placeholders: {event} what happened to it (\"compacted\"); {where} the handover file "
            "found for it, written as \" (path)\", or nothing when none was found. Write {{ or }} "
            "for a literal brace.",
            "wake_message", core.MSG_BACK,
            lambda message: core.template_error("wake_message", message))

    def open_instructions(self):
        return self._open_message(
            "Instructions message",
            "Sent to agents ticked in the Instructions column, when they pass an instruction "
            "percentage. It has no placeholders and is sent exactly as written.",
            "instructions_message", core.MSG_INSTRUCTIONS,
            lambda message: core.template_error("instructions_message", message))

    def _open_message(self, title, explanation, key, default, validator):
        """Edit one standing message, held in self.settings[key]. Returns the dialog.

        Restore default only refills the box, Cancel discards, and Save writes the settings file.
        Save refuses an empty message, and a template the validator rejects, and says why: a
        template that cannot be formatted would be swapped for the default at every send, so
        saving it would look right here and change nothing an agent receives.
        """
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.transient(self)
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(1, weight=1)

        ttk.Label(frm, text=explanation, wraplength=50 * self.em, justify="left").grid(
            row=0, column=0, sticky="w", pady=(0, 8))
        text = tk.Text(frm, width=64, height=10, wrap="word", font=mono_font(), undo=True)
        text.grid(row=1, column=0, sticky="nsew")
        text.insert("1.0", self.settings[key])
        # Inserting leaves the cursor, and so the view, at the END. A long message would open
        # scrolled to its last lines.
        text.mark_set("insert", "1.0")
        text.see("1.0")
        text.focus_set()
        err = ttk.Label(frm, text="", foreground="#c0392b", wraplength=50 * self.em,
                        justify="left")
        err.grid(row=2, column=0, sticky="w", pady=(6, 0))
        if key in self.template_warnings:
            # What the file holds is shown as it is, so it can be fixed rather than retyped.
            err.config(text="The saved message does not format, so the default is sent in its "
                            "place. " + self.template_warnings[key])

        def restore():
            # Fills the box only. Nothing is written until Save, so Cancel still undoes it.
            text.delete("1.0", "end")
            text.insert("1.0", default)
            text.mark_set("insert", "1.0")
            text.see("1.0")
            err.config(text="")

        def commit():
            message = text.get("1.0", "end").strip()
            if not message:
                # Refused rather than saved. An empty message would reach agents as a blank turn,
                # and the file loader would quietly swap the default back in anyway.
                err.config(text="The message cannot be empty. Use Restore default instead.")
                return
            reason = validator(message)
            if reason:
                err.config(text="Not saved. " + reason)
                return
            self.settings[key] = message
            core.save_settings(self.settings)
            if self.template_warnings.pop(key, None):
                self._show_status()
            dlg.destroy()

        buttons = ttk.Frame(frm)
        buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(buttons, text="Restore default", command=restore).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="Save", command=commit).pack(side="right")
        dlg.grab_set()
        return dlg

    def on_select(self, _evt=None):
        sel = self.tree.selection()
        self.selected = sel[0] if sel else None
        self.render_history()
        self.render_custom()

    def render_history(self):
        sid = self.selected
        self.history.config(state="normal")
        self.history.delete("1.0", "end")
        if not sid:
            self.who.config(text="Select an agent")
            self.send_btn.config(state="disabled")
            self.why.config(text="")
            self.history.config(state="disabled")
            return
        row = next((r for r in self.rows if r["session"] == sid), None)
        name = row["name"] if row else sid[:8]
        self.who.config(text="%s   (session %s)" % (name, sid[:8]))

        # EVERY message this agent received, not only the ones this app sent. Sends come from
        # our own log; everything else is harvested from the agent's own transcript, so a
        # message from another agent, a monitor, or a previous run of this app all appear.
        sent = [dict(m, who="you") for m in load_messages().get(sid, [])]
        recv, truncated = harvest_incoming(sid)
        timeline = sorted(sent + recv, key=lambda m: m.get("ts") or "")

        if truncated:
            self.history.insert("end", "Showing recent history: this agent's transcript is "
                                       "longer than the window scanned.\n\n", "meta")
        if not timeline:
            self.history.insert("end", "No messages to or from this agent yet.\n", "meta")
        for m in timeline:
            if m["dir"] == "sent":
                head = "%s   -> sent from this app" % m["ts"]
            else:
                head = "%s   <- from %s" % (m["ts"], m.get("who") or "another session")
            self.history.insert("end", head + "\n", "meta")
            self.history.insert("end", str(m["text"]).rstrip() + "\n\n")
        self.history.see("end")
        self.history.config(state="disabled")

        if sendable(sid):
            self.send_btn.config(state="normal")
            self.why.config(text="")
        else:
            self.send_btn.config(state="disabled")
            row = next((r for r in self.rows if r["session"] == sid), None)
            addr = (row or {}).get("address")
            if addr and addr != "unknown":
                self.why.config(text="Known at %s, but not sendable yet: no token. It "
                                     "registers when it next finishes a turn." % addr)
            else:
                self.why.config(text="No address yet. It registers when it next finishes a "
                                     "turn.")

    def on_send(self):
        sid = self.selected
        text = self.entry.get("1.0", "end").strip()
        if not sid or not text:
            return
        self.send_btn.config(state="disabled")
        row = next((r for r in self.rows if r["session"] == sid), None)
        err = deliver(sid, text, (row or {}).get("socket"))
        if err:
            messagebox.showerror("Not delivered", err)
            self.send_btn.config(state="normal")
            return
        append_message(sid, "sent", text)
        self.entry.delete("1.0", "end")
        self.render_history()


def main():
    import argparse
    ap = argparse.ArgumentParser(
        description="Watch every Claude Code session's context and remind agents before and "
                    "after they auto-compact.")
    ap.add_argument("--threshold", type=float, default=None,
                    help="send the handover message at this percentage for this run only. It is "
                         "not saved, and saving Settings > Thresholds replaces it.")
    ap.add_argument("--handover-dir", action="append", default=None,
                    help="extra folder where agents keep handover files (repeatable). Each "
                         "agent's own working directory is always searched. Also settable with "
                         "CLAUDE_NUDNIK_HANDOVER_DIRS (separated by the platform path "
                         "separator).")
    args = ap.parse_args()
    App(args.threshold, args.handover_dir or core.default_handover_dirs()).mainloop()


if __name__ == "__main__":
    main()
