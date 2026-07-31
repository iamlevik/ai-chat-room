"""Quota-free tests for converse mode (mocked agents)."""
import builtins
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import debate_room as dr

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


tmp = Path(tempfile.mkdtemp(prefix="converse-test-"))
calls = []


def fake_run_agent(agent, prompt, work_dir, options):
    calls.append((agent, prompt))
    if fake_run_agent.fail_on_call == len(calls):
        raise dr.DebateError("simulated limit")
    return f"message {len(calls)} from {agent}"


fake_run_agent.fail_on_call = None
dr.run_agent = fake_run_agent
dr.ensure_commands_exist = lambda *a, **k: None
dr.ensure_no_usage_based_environment = lambda: None
dr.verify_codex_subscription_auth = lambda: "Logged in using ChatGPT"
dr.verify_claude_subscription_auth = lambda: {
    "loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "team",
}

# 1. Fresh conversation, default 2 rounds -> 4 alternating turns.
out = tmp / "conv.md"
calls.clear()
sys.argv = ["debate_room.py", "converse", "--output", str(out), "Topic"]
rc = dr.main()
check("fresh run exits 0", rc == 0, f"rc={rc}")
check("4 alternating turns", [a for a, _ in calls] == ["codex", "claude", "codex", "claude"],
      str([a for a, _ in calls]))
check("final-round cue only in last 2 prompts",
      [("final round" in p) for _, p in calls] == [False, False, True, True])
text = out.read_text()
check("turn sections written",
      all(f"Turn {i} —" in text for i in (1, 2, 3, 4)) and "status: complete" in text)

# 2. Starter claude flips order.
calls.clear()
out2 = tmp / "conv2.md"
sys.argv = ["debate_room.py", "converse", "--starter", "claude", "--output", str(out2), "Topic"]
rc = dr.main()
check("claude starts", [a for a, _ in calls] == ["claude", "codex", "claude", "codex"],
      str([a for a, _ in calls]))

# 3. Failure at turn 3 checkpoints 2 turns; resume finishes without redoing them.
calls.clear()
out3 = tmp / "conv3.md"
fake_run_agent.fail_on_call = 3
sys.argv = ["debate_room.py", "converse", "--output", str(out3), "Topic"]
rc = dr.main()
check("mid-conversation failure exits 2", rc == 2, f"rc={rc}")
check("two turns checkpointed", "Turn 2 —" in out3.read_text() and "Turn 3 —" not in out3.read_text())

fake_run_agent.fail_on_call = None
calls.clear()
sys.argv = ["debate_room.py", "converse", "--resume-from", str(out3)]
rc = dr.main()
check("resume exits 0", rc == 0, f"rc={rc}")
check("resume runs only turns 3+4", [a for a, _ in calls] == ["codex", "claude"],
      str([a for a, _ in calls]))
text3 = out3.read_text()
check("resumed file complete", "Turn 4 —" in text3 and "status: complete" in text3)
check("resume kept old turn bodies", "message 1 from codex" in text3)
check("earlier turns fed into resumed prompts", "message 2 from claude" in calls[0][1])

# 4. Extending a finished conversation with a larger --rounds.
calls.clear()
sys.argv = ["debate_room.py", "converse", "--resume-from", str(out3), "--rounds", "3"]
rc = dr.main()
check("extension adds turns 5+6", rc == 0 and [a for a, _ in calls] == ["codex", "claude"],
      str([a for a, _ in calls]))
check("extended file has 6 turns", "Turn 6 —" in out3.read_text())

calls.clear()
sys.argv = ["debate_room.py", "converse", "--resume-from", str(out3)]
rc = dr.main()
check("finished conversation is a no-op", rc == 0 and calls == [], str(calls))

# 5. Interactive notes: note after turn 1, Enter after turns 2 and 3.
calls.clear()
out5 = tmp / "conv5.md"
real_stdin = sys.stdin
sys.stdin = types.SimpleNamespace(isatty=lambda: True)
inputs = iter(["watch the migration budget", "", ""])
real_input = builtins.input
builtins.input = lambda prompt="": next(inputs)
sys.argv = ["debate_room.py", "converse", "--interactive", "--output", str(out5), "Topic"]
rc = dr.main()
builtins.input = real_input
sys.stdin = real_stdin
check("interactive run completes", rc == 0, f"rc={rc}")
check("note saved as section", "Human Note after Turn 1" in out5.read_text())
check("note visible to later speakers", "watch the migration budget" in calls[1][1])

# 6. Interactive 'q' ends early with a checkpoint.
calls.clear()
out6 = tmp / "conv6.md"
sys.stdin = types.SimpleNamespace(isatty=lambda: True)
inputs = iter(["q"])
builtins.input = lambda prompt="": next(inputs)
sys.argv = ["debate_room.py", "converse", "--interactive", "--output", str(out6), "Topic"]
rc = dr.main()
builtins.input = real_input
sys.stdin = real_stdin
check("q ends after one turn", rc == 0 and len(calls) == 1, f"calls={len(calls)}")
check("early end recorded", "ended by user after turn 1" in out6.read_text())

# 7. Responder model override triggers preflight probe first.
calls.clear()
out7 = tmp / "conv7.md"
sys.argv = ["debate_room.py", "converse", "--claude-model", "sonnet",
            "--output", str(out7), "Topic"]
rc = dr.main()
check("probe precedes turns",
      calls[0][0] == "claude" and "single word OK" in calls[0][1] and len(calls) == 5,
      str([(a, "probe" if "OK" in p else "turn") for a, p in calls]))


# 8. Caps and customization knobs.
calls.clear()
sys.argv = ["debate_room.py", "converse", "--rounds", "13", "--output",
            str(tmp / "cap.md"), "Topic"]
check("rounds above cap rejected", dr.main() == 2 and calls == [], str(calls))

calls.clear()
sys.argv = ["debate_room.py", "converse", "--max-words", "20", "--output",
            str(tmp / "words.md"), "Topic"]
check("word cap below range rejected", dr.main() == 2 and calls == [])

calls.clear()
out8 = tmp / "words-ok.md"
sys.argv = ["debate_room.py", "converse", "--max-words", "250", "--rounds", "1",
            "--output", str(out8), "Topic"]
rc = dr.main()
check("custom word cap reaches prompts", rc == 0 and "Maximum 250 words" in calls[0][1])
check("agreement rule in prompts", 'Agreement: N/10' in calls[0][1])

calls.clear()
sys.argv = ["debate_room.py", "converse", "--timeout", "10", "--output",
            str(tmp / "t.md"), "Topic"]
check("timeout below minimum rejected", dr.main() == 2 and calls == [])

# 9. Agreement scores parsed from turns land in the report summary.
def scoring_fake(agent, prompt, work_dir, options):
    calls.append((agent, prompt))
    score = 8 if agent == "codex" else 6
    return f"turn text\nAgreement: {score}/10"

dr.run_agent = scoring_fake
calls.clear()
out9 = tmp / "scored.md"
sys.argv = ["debate_room.py", "converse", "--rounds", "1", "--output", str(out9), "Topic"]
rc = dr.main()
text9 = out9.read_text()
check("agreement recorded in report", rc == 0
      and "Latest agreement — codex 8/10, claude 6/10" in text9, text9[:400])

# 10. Grok as responder: correct alternation and grok never gets an effort flag.
seen_options = []
def grok_fake(agent, prompt, work_dir, options):
    calls.append((agent, prompt))
    seen_options.append(options[agent])
    return f"message from {agent}"

dr.run_agent = grok_fake
calls.clear()
out10 = tmp / "grok.md"
sys.argv = ["debate_room.py", "converse", "--responder", "grok", "--rounds", "1",
            "--grok-model", "grok-build-0.1", "--output", str(out10), "Topic"]
rc = dr.main()
agents10 = [a for a, _ in calls]
check("grok conversation runs", rc == 0, f"rc={rc}")
check("grok probe then codex/grok turns", agents10 == ["grok", "codex", "grok"],
      str(agents10))
check("grok options carry model, never effort",
      all(o == {"model": "grok-build-0.1", "effort": None}
          for a, o in zip(agents10, seen_options) if a == "grok"),
      str(seen_options))
check("grok turn heading written", "Turn 2 — Grok" in out10.read_text())

# Grok turn headings round-trip through the resume parser.
task_g, starter_g, responder_g, transcript_g = dr.load_conversation_state(out10)
check("grok resume parse", starter_g == "codex" and responder_g == "grok"
      and len(transcript_g) == 2, f"{starter_g},{responder_g},{len(transcript_g)}")


# 11. PASS convention: two consecutive passes end the conversation early.
def pass_after_first(agent, prompt, work_dir, options):
    calls.append((agent, prompt))
    if len(calls) == 1:
        return "opening thoughts\nAgreement: 6/10"
    return "PASS."

dr.run_agent = pass_after_first
calls.clear()
outp = tmp / "pass.md"
sys.argv = ["debate_room.py", "converse", "--output", str(outp), "Topic"]
rc = dr.main()
check("double pass ends early", rc == 0 and len(calls) == 3, f"calls={len(calls)}")
textp = outp.read_text()
check("early end recorded in report", "both agents passed" in textp)
check("PASS normalized in report", "PASS." not in textp and "PASS" in textp)
check("PASS rule present in prompts", "reply with exactly one word" in calls[0][1])

# 12. Resume seeds the pass streak from the file's last turn.
seed = tmp / "pass-seed.md"
dr.save_report(
    seed, mode="converse", task="Topic",
    sections=[("Turn 1 — Codex", "text\nAgreement: 5/10"),
              ("Turn 2 — Claude", "PASS")],
    auth_summary="status: turn 2 of 4 complete.",
)

def always_pass(agent, prompt, work_dir, options):
    calls.append((agent, prompt))
    return "PASS"

dr.run_agent = always_pass
calls.clear()
sys.argv = ["debate_room.py", "converse", "--resume-from", str(seed)]
rc = dr.main()
check("resumed pass streak ends after one call", rc == 0 and len(calls) == 1,
      f"calls={len(calls)}")
check("seeded early end recorded", "both agents passed" in seed.read_text())


# 13. Spice: personas, oxford format, and a third-agent verdict.
def spice_fake(agent, prompt, work_dir, options):
    calls.append((agent, prompt))
    return "text\nAgreement: 7/10"

dr.run_agent = spice_fake
calls.clear()
outs = tmp / "spice.md"
sys.argv = ["debate_room.py", "converse", "--rounds", "2", "--format", "oxford",
            "--starter-persona", "grumpy SRE", "--verdict",
            "--output", str(outs), "Topic"]
rc = dr.main()
check("spiced conversation exits 0", rc == 0, f"rc={rc}")
check("verdict adds a fifth call by the third agent",
      [a for a, _ in calls] == ["codex", "claude", "codex", "claude", "grok"],
      str([a for a, _ in calls]))
check("persona reaches only the starter",
      "grumpy SRE" in calls[0][1] and "grumpy SRE" not in calls[1][1])
check("oxford cues by phase",
      "opening statement" in calls[0][1] and "closing statement" in calls[3][1])
check("verdict prompt judges the transcript", "impartial moderator" in calls[4][1])
check("verdict section written", "Moderator Verdict — Grok" in outs.read_text())

calls.clear()
sys.argv = ["debate_room.py", "converse", "--rounds", "2", "--format", "socratic",
            "--output", str(tmp / "soc.md"), "Topic"]
dr.main()
check("socratic responder is questions-only",
      "ONLY ask probing questions" in calls[1][1])

calls.clear()
sys.argv = ["debate_room.py", "converse", "--resume-from", str(outs)]
check("verdict-completed conversation resume is a no-op",
      dr.main() == 0 and calls == [], str(calls))


# 14. Verdict judge may be a participant vendor, with its own persona.
calls.clear()
outv = tmp / "verdict-participant.md"
sys.argv = ["debate_room.py", "converse", "--rounds", "1", "--verdict",
            "--verdict-agent", "claude",
            "--judge-persona", "no-nonsense arbiter",
            "--output", str(outv), "Topic"]
rc = dr.main()
check("participant verdict judge allowed", rc == 0
      and [a for a, _ in calls] == ["codex", "claude", "claude"],
      str([a for a, _ in calls]))
check("judge persona reaches the verdict prompt",
      "no-nonsense arbiter" in calls[2][1]
      and "no-nonsense arbiter" not in calls[1][1])

print()
print("FAILED: " + ", ".join(failures) if failures else "All converse tests passed.")
sys.exit(1 if failures else 0)
