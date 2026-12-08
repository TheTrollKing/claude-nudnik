"""A seat that compacted and has not spoken since.

Its last usage record describes the context it just threw away, so reading that number and
printing it shows a compacted agent still sitting at 97% through a refresh. Nothing errors,
which is why this needs a test: the wrong number looks exactly like a right one.

    python tests/test_compaction.py
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "nudnik_core", os.path.join(ROOT, "src", "claude_nudnik", "core.py"))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

SID = "99999999-8888-7777-6666-555555555555"


def usage_line(tokens, ts):
    return json.dumps({"type": "assistant", "timestamp": ts,
                       "message": {"role": "assistant", "model": "claude-opus-5",
                                   "usage": {"input_tokens": tokens, "cache_read_input_tokens": 0,
                                             "cache_creation_input_tokens": 0,
                                             "output_tokens": 0}}})


def compact_line(ts):
    return json.dumps({"type": "user", "timestamp": ts, "isCompactSummary": True,
                       "message": {"role": "user",
                                   "content": "This session is being continued from a previous "
                                              "conversation that ran out of context."}})


def write(tmp, lines):
    p = os.path.join(tmp, "t.jsonl")
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    core.transcript_for = lambda sid: p
    return p


def main():
    tmp = tempfile.mkdtemp(prefix="nudnik-compact-")
    checks = 0
    try:
        core.STATE = os.path.join(tmp, "state.json")
        core.MAPPING = os.path.join(tmp, "addresses.json")
        core.REG_DIR = os.path.join(tmp, "registry")
        core.CC_SESSIONS = os.path.join(tmp, "sessions")
        # No client data unless a check writes some, so every reading starts from Claude Code's
        # compiled defaults and never from whatever the machine running the tests has cached.
        core.CLAUDE_JSON = os.path.join(tmp, "claude.json")
        core.live_sessions = lambda: {SID: 111}
        core.find_handover = lambda *args, **kwargs: None

        # 1. Spoken, then compacted, then silent. THE CASE THAT WAS WRONG.
        write(tmp, [usage_line(970_000, "2026-08-27T20:00:00Z"),
                    compact_line("2026-08-27T20:05:00Z")])
        m = core.measure(SID)
        assert m["stale"] is True, m
        assert m["pct"] is None, "a percentage was reported for a context that no longer exists"
        checks += 1

        # 2. Spoken since the compaction: the number is its own again.
        #    150,000 reads 16.3%, not 15%: the editor divides by the window less the model's
        #    output reserve and a 13,000 buffer, 923,000 for claude-opus-5 on its defaults.
        write(tmp, [usage_line(970_000, "2026-08-27T20:00:00Z"),
                    compact_line("2026-08-27T20:05:00Z"),
                    usage_line(150_000, "2026-08-27T20:06:00Z")])
        m = core.measure(SID)
        assert m["stale"] is False and abs(m["pct"] - 16.25) < 0.01, m
        checks += 1

        # 3. Never compacted: unchanged behaviour.
        write(tmp, [usage_line(300_000, "2026-08-27T20:00:00Z")])
        m = core.measure(SID)
        assert m["stale"] is False and abs(m["pct"] - 32.50) < 0.01, m
        checks += 1

        # 4. A stale seat is reported as COMPACTED, and is NOT warned. Its stale count sits far
        #    above the threshold, so without the fix this is exactly where a pointless "write
        #    your handover" would be sent to a seat that just wrote one.
        write(tmp, [usage_line(970_000, "2026-08-27T20:00:00Z"),
                    compact_line("2026-08-27T20:05:00Z")])
        core.save(core.STATE, {})
        rows, new_state, alerts, _ = core.scan(90.0, 40.0, [], [30.0], [SID])
        assert rows[0]["stale"] is True
        assert "COMPACTED" in rows[0]["events"], rows[0]["events"]
        assert not [a for a in alerts if a["event"] == "NEAR_FULL"], "warned a seat that had compacted"
        assert not [a for a in alerts if a["event"] == "INSTRUCTIONS"], alerts
        checks += 1

        # 5. The token drop alone cannot see this. Nothing spoke, so nothing dropped: the old
        #    detection had no drop to measure and would have called it business as usual.
        prev = {SID: {"tokens": 970_000, "pid": 111}}
        core.save(core.STATE, prev)
        rows, _, _, _ = core.scan(90.0, 40.0, [], [], [])
        assert rows[0]["tokens"] == 970_000, rows[0]["tokens"]
        assert "COMPACTED" in rows[0]["events"], "the drop heuristic had nothing to see, as expected"
        checks += 1

        # 6. Having compacted CLEARS what it was already told, so the next climb warns again.
        core.save(core.STATE, {SID: {"tokens": 970_000, "pid": 111, "warned": True,
                                     "instr": [30.0], "custom": [40.0]}})
        _, new_state, _, _ = core.scan(90.0, 40.0, [], [30.0], [SID])
        assert new_state[SID]["warned"] is False, new_state[SID]
        assert new_state[SID]["instr"] == [] and new_state[SID]["custom"] == [], new_state[SID]
        checks += 1

        # 7. THE WAKE. A compaction ends the turn and a hook cannot start one, so the seat is
        #    sent a message: that message is the turn. Measured on a live seat, which sat silent
        #    for 79 seconds after compacting and read its handover 13 seconds after one arrived.
        core.save(core.STATE, {})
        _, new_state, alerts, _ = core.scan(90.0, 40.0, [])
        wake = [a for a in alerts if a["event"] == "WAKE"]
        assert len(wake) == 1, alerts
        assert "Read your handover file back" in wake[0]["message"], wake[0]["message"]
        assert "say in one line which file you read" in wake[0]["message"]
        checks += 1

        # 8. Sending is what stops it, not seeing it. A scan that did not deliver must offer it
        #    again, or a wake that failed to send is lost for good.
        core.save(core.STATE, new_state)
        _, _, alerts, _ = core.scan(90.0, 40.0, [])
        assert [a for a in alerts if a["event"] == "WAKE"], "a scan suppressed an undelivered wake"
        checks += 1

        # 9. Once delivered, it stops.
        core.mark_woken(SID)
        _, new_state, alerts, _ = core.scan(90.0, 40.0, [])
        assert not [a for a in alerts if a["event"] == "WAKE"], "woken twice for one compaction"
        assert new_state[SID]["woken"] is True
        checks += 1

        # 10. Speaking is the proof it woke, so the record clears and the NEXT compaction wakes
        #     it again. Without this a seat is woken once in its life.
        write(tmp, [usage_line(970_000, "2026-08-27T20:00:00Z"),
                    compact_line("2026-08-27T20:05:00Z"),
                    usage_line(150_000, "2026-08-27T20:06:00Z")])
        _, new_state, _, _ = core.scan(90.0, 40.0, [])
        assert new_state[SID]["woken"] is False, new_state[SID]
        checks += 1

        # 11. THE READING MATCHES THE EDITOR. Reproduces a measured pair, taken on a machine with
        #     no client data override: planner carried 745,838 input tokens and its editor
        #     showed 19% remaining, i.e. 81% used.
        write(tmp, [usage_line(745_838, "2026-08-30T14:00:00Z")])
        m = core.measure(SID)
        assert abs(m["pct"] - 81.0) < 0.5, "reads %.2f%%, the editor showed 81%%" % m["pct"]
        checks += 1

        # 12. And the second measured pair, a different session at a different size.
        write(tmp, [usage_line(825_000, "2026-08-30T14:00:00Z")])
        m = core.measure(SID)
        assert abs(m["pct"] - 89.0) < 0.5, "reads %.2f%%, the editor showed 89%%" % m["pct"]
        checks += 1

        # 13. Clamped at the top, as the editor clamps it, and a full session must never trip the
        #     bad-window guard, which is why that guard compares against the WHOLE window.
        write(tmp, [usage_line(990_000, "2026-08-30T14:00:00Z")])
        m = core.measure(SID)
        assert m["pct"] == 100.0, m["pct"]
        assert m["window"] == 1_000_000, "the reserve tripped the bad-window guard"
        checks += 1

        # 14. THE READING THAT PROVED ONE CONSTANT WRONG. On a machine whose cached client data
        #     raises claude-opus-5's output limit to 128,000, frontend carried 548,065 tokens and its
        #     editor showed 36% remaining. The editor divides by 859,000 there, not 923,000; the
        #     old flat reserve read 61.2%.
        def client_data(*slots):
            core.save(core.CLAUDE_JSON, {"clientDataCacheSlots": {
                "slot%d" % i: {"at": at, "entrypoint": ep, "data": data}
                for i, (at, ep, data) in enumerate(slots)}})
        vscode = {"heather_vale": {"claude-opus-5": 128_000, "claude-opus-5[1m]": 128_000}}
        client_data((2000, "claude-vscode", vscode), (1000, "claude-desktop", {}))
        write(tmp, [usage_line(548_065, "2026-09-17T09:17:08Z")])
        m = core.measure(SID, entrypoint="claude-vscode")
        assert abs(m["pct"] - 64.0) < 0.5, "reads %.2f%%, the editor showed 64%% used" % m["pct"]
        assert m["usable"] == 859_000, m["usable"]
        checks += 1

        # 15. The override belongs to the surface that cached it. The desktop app's slot carries
        #     none, so a desktop session keeps the compiled 64,000 even with the editor's slot
        #     newer on disk. An unknown surface takes the newest slot.
        assert core.measure(SID, entrypoint="claude-desktop")["usable"] == 923_000
        assert core.measure(SID, entrypoint="cli")["usable"] == 923_000
        assert core.measure(SID)["usable"] == 859_000
        checks += 1

        # 16. An override is clamped to the model's upper limit, and junk is not an override. A
        #     client data file that does not parse leaves the defaults standing.
        for junk, want in ((500_000, 859_000), (0, 923_000), ("128000", 923_000), (True, 923_000)):
            client_data((1, "claude-vscode", {"heather_vale": {"claude-opus-5": junk}}))
            got = core.measure(SID, entrypoint="claude-vscode")["usable"]
            assert got == want, (junk, got)
        with open(core.CLAUDE_JSON, "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        assert core.measure(SID, entrypoint="claude-vscode")["usable"] == 923_000
        checks += 1

        # 17. THE USER'S WAKE MESSAGE IS WHAT GETS SENT, with {event} and {where} filled in.
        #     Saving a wording in Settings and then sending the built-in one anyway would look
        #     right in the dialog and be wrong in every agent.
        doc = os.path.join(tmp, "notes", "planner-handover.md")
        core.find_handover = lambda *args, **kwargs: doc
        write(tmp, [usage_line(970_000, "2026-08-27T20:00:00Z"),
                    compact_line("2026-08-27T20:05:00Z")])
        core.save(core.STATE, {})
        _, _, alerts, _ = core.scan(90.0, 40.0, [],
                                    wake_message="You {event}. Read the notes{where} first.")
        wake = [a for a in alerts if a["event"] == "WAKE"]
        want = "You compacted. Read the notes (%s) first." % doc
        assert wake and wake[0]["message"] == want, wake
        checks += 1

        # 18. A wake template that cannot be formatted sends the DEFAULT, never nothing and never
        #     an exception: a compacted agent that is not woken carries on from its summary.
        for broken in ("{pct}", "stray } brace", "{}", "{where:d}"):
            core.save(core.STATE, {})
            _, _, alerts, _ = core.scan(90.0, 40.0, [], wake_message=broken)
            wake = [a for a in alerts if a["event"] == "WAKE"]
            assert wake and wake[0]["message"] == core.MSG_BACK.format(
                event="compacted", where=" (%s)" % doc), (broken, wake)
            assert core.template_error("wake_message", broken), broken
        assert core.template_error("wake_message", "You {event}{where}.") is None
        checks += 1

        print("%d checks passed" % checks)
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
