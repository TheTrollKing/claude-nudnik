"""What can silently go wrong in the reminder logic, and does not.

Every failure this guards against is SILENT: the app looks healthy, the table looks right, and
a reminder simply never arrives. That is indistinguishable from one that was not due, which is
why these are worth a test and the drawing code is not.

    python tests/test_thresholds.py
"""

import importlib.util
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "nudnik_core", os.path.join(ROOT, "src", "claude_nudnik", "core.py"))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

SID = "11111111-2222-3333-4444-555555555555"


def sandbox(tmp):
    """Point every path at a scratch directory, so a test never reads or writes real state."""
    core.STATE = os.path.join(tmp, "state.json")
    core.SETTINGS = os.path.join(tmp, "settings.json")
    core.MAPPING = os.path.join(tmp, "addresses.json")
    core.REG_DIR = os.path.join(tmp, "registry")
    core.CC_SESSIONS = os.path.join(tmp, "sessions")
    core.live_sessions = lambda: {SID: 111}
    core.find_handover = lambda *args, **kwargs: None


def at(tokens, name="planner", window=1_000_000):
    core.measure = lambda sid, entrypoint=None: {"tokens": tokens, "window": window,
                                "pct": 100.0 * tokens / window, "name": name,
                                "model": "claude-opus-5", "idle_min": 0.0}


def run(**kw):
    rows, new_state, alerts, _ = core.scan(
        kw.get("threshold", 90.0), 40.0, [],
        kw.get("instr_pcts", [30.0, 60.0]), kw.get("opt_in", []), kw.get("custom", {}),
        kw.get("instr_message"), handover_message=kw.get("handover_message"),
        wake_message=kw.get("wake_message"))
    core.save(core.STATE, new_state)
    return rows, alerts


def events(alerts, kind):
    return [a for a in alerts if a["event"] == kind]


def main():
    tmp = tempfile.mkdtemp(prefix="nudnik-test-")
    try:
        sandbox(tmp)
        checks = 0

        # 1. Not opted in: nothing is sent, however full the agent is.
        at(700_000)
        _, alerts = run()
        assert not events(alerts, "INSTRUCTIONS"), "sent to a seat that was never ticked"
        checks += 1

        # 2. Opted in at 70%: ONE message, recording BOTH thresholds it has passed. Two
        #    identical messages for 30 and 60 would be noise.
        at(700_000)
        _, alerts = run(opt_in=["planner"])
        got = events(alerts, "INSTRUCTIONS")
        assert len(got) == 1, "expected one message, got %d" % len(got)
        assert got[0]["pcts"] == [30.0, 60.0], got[0]["pcts"]
        assert got[0]["message"] == core.MSG_INSTRUCTIONS
        checks += 1

        # 3. THE REGRESSION THAT ALREADY SHIPPED ONCE: scanning must not count as telling.
        #    A send that failed has to be retried, so a second scan still offers it.
        _, alerts = run(opt_in=["planner"])
        assert events(alerts, "INSTRUCTIONS"), "a scan suppressed a reminder nobody delivered"
        checks += 1

        # 4. Once actually delivered, it stops.
        core.mark_instructions(SID, [30.0, 60.0])
        _, alerts = run(opt_in=["planner"])
        assert not events(alerts, "INSTRUCTIONS"), "told twice for the same fill"
        checks += 1

        # 5. A compaction clears the record, because that is when the agent lost the
        #    instructions it was reminded of. Climbing past 30% again is a new occasion.
        at(200_000)
        run(opt_in=["planner"])                   # the drop is seen as COMPACTED
        at(350_000)
        _, alerts = run(opt_in=["planner"])
        got = events(alerts, "INSTRUCTIONS")
        assert got and got[0]["pcts"] == [30.0], got
        checks += 1

        # 6. A custom reminder switched on with nothing to say sends nothing, and the row says
        #    so rather than looking armed.
        core.save(core.STATE, {})
        at(500_000)
        rows, alerts = run(custom={"planner": {"on": True, "pcts": [], "message": ""}})
        assert not events(alerts, "CUSTOM")
        assert rows[0]["custom_on"] and not rows[0]["custom_ready"]
        checks += 1

        # 7. A configured one sends its own words, at its own percentage.
        cfg = {"planner": {"on": True, "pcts": [45.0], "message": "read the notes"}}
        rows, alerts = run(custom=cfg)
        got = events(alerts, "CUSTOM")
        assert len(got) == 1 and got[0]["message"] == "read the notes", got
        assert rows[0]["custom_ready"]
        checks += 1

        # 8. Below its percentage, nothing.
        core.save(core.STATE, {})
        at(200_000)
        _, alerts = run(custom=cfg)
        assert not events(alerts, "CUSTOM"), "fired below its own threshold"
        checks += 1

        # 9. A settings file that is nonsense must not stop the app, and must not arm a
        #    threshold that can never fire.
        core.save(core.SETTINGS, {"compaction_pct": "ninety", "instruction_pcts": [0, 400, "x"],
                                  "instructions": "planner", "custom": []})
        s = core.load_settings()
        assert s["compaction_pct"] == 90.0, s
        assert s["instruction_pcts"] == [30.0, 60.0], s
        assert s["instructions"] == [] and s["custom"] == {}, s
        assert s["instructions_message"] == core.MSG_INSTRUCTIONS, s
        checks += 1

        # 10. A real round trip survives.
        core.save_settings({"compaction_pct": 85.0, "instruction_pcts": [25.0],
                            "instructions": ["reviewer"],
                            "custom": {"reviewer": {"on": True, "pcts": [40.0], "message": "hi"}}})
        s = core.load_settings()
        assert s["compaction_pct"] == 85.0 and s["instruction_pcts"] == [25.0]
        assert s["instructions"] == ["reviewer"]
        assert s["custom"]["reviewer"] == {"on": True, "pcts": [40.0], "message": "hi"}
        #     A message still at its shipped default is not written out, so a later release's
        #     better default reaches this user. One they changed is written, and both read back.
        s["wake_message"] = "You {event}. Read the notes{where}."
        core.save_settings(s)
        stored = core.load(core.SETTINGS, {})
        for key in ("handover_message", "instructions_message"):
            assert key not in stored, (key, stored)
        assert stored["wake_message"] == "You {event}. Read the notes{where}.", stored
        assert stored["compaction_pct"] == 85.0, stored
        back = core.load_settings()
        assert back["handover_message"] == core.MSG_FULL, back
        assert back["instructions_message"] == core.MSG_INSTRUCTIONS, back
        assert back["wake_message"] == "You {event}. Read the notes{where}.", back
        assert s["handover_message"] == core.MSG_FULL, "saving changed the caller's settings"
        checks += 1

        # 11. An edited instructions message is saved, read back, and is what gets SENT. Saving
        #     it and then sending the built-in text anyway would look right in the dialog and be
        #     wrong in every agent.
        s["instructions_message"] = "Re-read AGENTS.md before continuing"
        core.save_settings(s)
        s = core.load_settings()
        assert s["instructions_message"] == "Re-read AGENTS.md before continuing", s
        core.save(core.STATE, {})
        at(700_000)
        _, alerts = run(opt_in=["planner"], instr_message=s["instructions_message"])
        got = events(alerts, "INSTRUCTIONS")
        assert got and got[0]["message"] == "Re-read AGENTS.md before continuing", got
        checks += 1

        # 12. A blank or non-text message is not a setting. It would deliver an empty turn to
        #     every ticked seat, so the default stands, whether it came from the file or a caller.
        for junk in ("", "   \n  ", 42, None):
            core.save(core.SETTINGS, {"instructions_message": junk})
            assert core.load_settings()["instructions_message"] == core.MSG_INSTRUCTIONS, junk
            core.save(core.STATE, {})
            _, alerts = run(opt_in=["planner"], instr_message=junk)
            assert events(alerts, "INSTRUCTIONS")[0]["message"] == core.MSG_INSTRUCTIONS, junk
        checks += 1

        # 13. The handover and wake messages are settings too, under these exact key names. A
        #     real wording round-trips; missing, blank or non-text falls back to the default.
        core.save(core.SETTINGS, {"handover_message": "  Write it down at {pct:.0f}%.  ",
                                  "wake_message": "You {event}. Read the notes{where}."})
        s = core.load_settings()
        assert s["handover_message"] == "Write it down at {pct:.0f}%.", s
        assert s["wake_message"] == "You {event}. Read the notes{where}.", s
        for junk in ({}, {"handover_message": "", "wake_message": "  \n "},
                     {"handover_message": 42, "wake_message": None},
                     {"handover_message": ["x"], "wake_message": {"x": 1}}):
            core.save(core.SETTINGS, junk)
            s = core.load_settings()
            assert s["handover_message"] == core.MSG_FULL, (junk, s)
            assert s["wake_message"] == core.MSG_BACK, (junk, s)
        assert core.DEFAULT_SETTINGS["handover_message"] == core.MSG_FULL
        assert core.DEFAULT_SETTINGS["wake_message"] == core.MSG_BACK
        checks += 1

        # 14. With no wording of its own, the near-full warning is the default, filled in.
        core.save(core.STATE, {})
        at(950_000)
        _, alerts = run()
        got = events(alerts, "NEAR_FULL")
        assert got and got[0]["message"] == core.MSG_FULL.format(
            pct=95.0, tokens=950_000, window=1_000_000), got
        assert ("95.0% of the way to auto-compact (950,000 tokens in a 1,000,000-token window)"
                in got[0]["message"]), got[0]["message"]
        checks += 1

        # 15. THE USER'S HANDOVER TEMPLATE IS WHAT GETS SENT, format specs and all.
        core.save(core.STATE, {})
        _, alerts = run(handover_message="At {pct:.1f}% ({tokens:,} of {window:,}): write it "
                                         "down. {{literal}}")
        got = events(alerts, "NEAR_FULL")
        assert got and got[0]["message"] == ("At 95.0% (950,000 of 1,000,000): write it down. "
                                             "{literal}"), got
        checks += 1

        # 16. A template that cannot be formatted is refused by the validator the UI uses, and if
        #     one reaches a send anyway (a hand-edited file), the DEFAULT is sent instead. An
        #     exception there would cost the agent its warning at the one moment it matters.
        default = core.MSG_FULL.format(pct=95.0, tokens=950_000, window=1_000_000)
        for broken in ("{percent}", "at {pct:d}%", "a stray } brace", "{", "{}", "{0}",
                       "{tokens[0]}", "{event}"):
            reason = core.template_error("handover_message", broken)
            assert isinstance(reason, str) and reason, broken
            core.save(core.STATE, {})
            _, alerts = run(handover_message=broken)
            got = events(alerts, "NEAR_FULL")
            assert got and got[0]["message"] == default, (broken, got)
        assert "{percent}" in core.template_error("handover_message", "{percent}")
        for good in ("{pct:.1f} {tokens:,} {window:,}", "no placeholders at all", "{{x}}",
                     core.MSG_FULL):
            assert core.template_error("handover_message", good) is None, good
        assert core.template_error("handover_message", "   ") is not None
        checks += 1

        # 17. The instructions message is NOT a template. It goes exactly as written, so a brace
        #     in it is just a brace, and the validator does not refuse one.
        core.save(core.STATE, {})
        at(700_000)
        _, alerts = run(opt_in=["planner"], instr_message="Re-read {AGENTS.md} first")
        assert events(alerts, "INSTRUCTIONS")[0]["message"] == "Re-read {AGENTS.md} first"
        assert core.template_error("instructions_message", "Re-read {AGENTS.md} first") is None
        assert core.template_error("instructions_message", core.MSG_INSTRUCTIONS) is None
        assert core.template_error("wake_message", core.MSG_BACK) is None
        checks += 1

        # 18. A broken template already IN THE FILE cannot be refused at Save, so it is reported
        #     instead, by key, for the UI to show until it is fixed. Good ones report nothing, and
        #     the instructions message is not a template at all.
        core.save(core.SETTINGS, {"handover_message": "Write it at {percent}%",
                                  "wake_message": "You {event}{where}.",
                                  "instructions_message": "Re-read {AGENTS.md}"})
        problems = core.template_problems(core.load_settings())
        assert list(problems) == ["handover_message"], problems
        assert "{percent}" in problems["handover_message"], problems
        core.save(core.SETTINGS, {})
        assert core.template_problems(core.load_settings()) == {}
        checks += 1

        print("%d checks passed" % checks)
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
