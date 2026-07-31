"""Quota-free tests for debate_room resume/checkpoint logic (mocked agents)."""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import debate_room as dr

failures = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


tmp = Path(tempfile.mkdtemp(prefix="debate-test-"))

# 1. Round-trip: save a partial report (stage 1 only), parse it back.
partial = tmp / "partial.md"
proposal_body = (
    "## Recommendation\nUse Playwright.\n\n## Final Decision\n"
    "This heading mimics a report section but must stay inside the body."
)
dr.save_report(
    partial,
    mode="real",
    task="Should we migrate to Playwright?",
    sections=[("Initial Proposal — Codex", proposal_body)],
    auth_summary="Mode: real; status: proposal complete (1/3).",
)
task, primary, reviewer, stages = dr.load_resume_state(partial)
check("task round-trips", task == "Should we migrate to Playwright?", repr(task))
check("primary derived from proposal heading", primary == "codex", repr(primary))
check("proposal stage recovered", dr.STAGE_PROPOSAL in stages, str(stages.keys()))
check("critique/final absent", dr.STAGE_CRITIQUE not in stages and dr.STAGE_FINAL not in stages)
check(
    "model's '## Final Decision' heading stays in body",
    "## Final Decision" in stages[dr.STAGE_PROPOSAL],
    repr(stages.get(dr.STAGE_PROPOSAL)),
)

# 2. Two stages saved; primary derivable from critique section alone too.
two_stage = tmp / "two-stage.md"
dr.save_report(
    two_stage,
    mode="real",
    task="Task text",
    sections=[
        ("Initial Proposal — Claude", "proposal body"),
        ("Critical Review — Codex", "critique body"),
    ],
    auth_summary="status: critique complete (2/3).",
)
task2, primary2, reviewer2, stages2 = dr.load_resume_state(two_stage)
check("primary claude from proposal", primary2 == "claude", repr(primary2))
check("reviewer codex from critique", reviewer2 == "codex", repr(reviewer2))
check("two stages recovered", len(stages2) == 2, str(stages2.keys()))

# 3. Complete report -> resume should be a no-op (exercised via main below).
complete = tmp / "complete.md"
dr.save_report(
    complete,
    mode="real",
    task="Task text",
    sections=[
        ("Initial Proposal — Codex", "p"),
        ("Critical Review — Claude", "c"),
        ("Final Decision — Codex", "f"),
    ],
    auth_summary="status: complete (3/3).",
)
_, _, _, stages3 = dr.load_resume_state(complete)
check("final detected in complete report", dr.STAGE_FINAL in stages3)

# 4. End-to-end main() with mocked agents: fail at stage 2, then resume.
calls = []


def fake_run_agent(agent, prompt, work_dir, options):
    calls.append(agent)
    if fake_run_agent.fail_on_call == len(calls):
        raise dr.DebateError("simulated plan limit")
    return f"body from {agent} (call {len(calls)})"


dr.run_agent = fake_run_agent
dr.ensure_commands_exist = lambda *a, **k: None
dr.ensure_no_usage_based_environment = lambda: None
dr.verify_codex_subscription_auth = lambda: "Logged in using ChatGPT"
dr.verify_claude_subscription_auth = lambda: {
    "loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "team",
}

out = tmp / "debate.md"
fake_run_agent.fail_on_call = 2
sys.argv = ["debate_room.py", "real", "--output", str(out), "Test task"]
rc = dr.main()
check("stage-2 failure exits nonzero", rc == 2, f"rc={rc}")
check("stage-1 output checkpointed to disk", out.is_file() and "call 1" in out.read_text())

fake_run_agent.fail_on_call = None
sys.argv = ["debate_room.py", "real", "--resume-from", str(out)]
rc = dr.main()
check("resume exits 0", rc == 0, f"rc={rc}")
check("resume skipped stage 1 (2 new calls, claude then codex)",
      calls == ["codex", "claude", "claude", "codex"], str(calls))
text = out.read_text()
check("resumed report is complete",
      all(s in text for s in ("Initial Proposal — Codex", "Critical Review — Claude",
                              "Final Decision — Codex")))
check("resumed report keeps stage-1 body", "call 1" in text)
check("status marked complete", "status: complete (3/3)" in text)

sys.argv = ["debate_room.py", "real", "--resume-from", str(out)]
rc = dr.main()
check("resuming a complete report is a no-op", rc == 0 and len(calls) == 4,
      f"rc={rc}, calls={calls}")

sys.argv = ["debate_room.py", "real", "--resume-from", str(out), "extra task"]
rc = dr.main()
check("resume-from plus task text rejected", rc == 2, f"rc={rc}")

# 5. Preflight probe of overridden later-caller models.
def fresh_fake(fail_agents=(), record=None):
    def fake(agent, prompt, work_dir, options):
        record.append((agent, "probe" if "single word OK" in prompt else "stage"))
        if agent in fail_agents:
            raise dr.DebateError(f"model not found for {agent}")
        return f"body from {agent}"
    return fake

# 5a. Reviewer model typo: probe fails first, zero stages run, no file written.
probe_calls = []
dr.run_agent = fresh_fake(fail_agents=("claude",), record=probe_calls)
out5 = tmp / "probe-fail.md"
sys.argv = ["debate_room.py", "real", "--output", str(out5),
            "--claude-model", "claude-typo-9", "Task"]
rc = dr.main()
check("bad reviewer model fails preflight", rc == 2, f"rc={rc}")
check("probe ran before any stage", probe_calls == [("claude", "probe")], str(probe_calls))
check("no report written on preflight failure", not out5.is_file())

# 5b. Valid reviewer override: probe + 3 stages = 4 calls, probe first.
probe_calls = []
dr.run_agent = fresh_fake(record=probe_calls)
out5b = tmp / "probe-ok.md"
sys.argv = ["debate_room.py", "real", "--output", str(out5b),
            "--claude-model", "sonnet", "Task"]
rc = dr.main()
check("valid override completes", rc == 0, f"rc={rc}")
check("probe precedes stages",
      probe_calls == [("claude", "probe"), ("codex", "stage"),
                      ("claude", "stage"), ("codex", "stage")], str(probe_calls))

# 5c. No model overrides: no probe, exactly 3 stage calls.
probe_calls = []
dr.run_agent = fresh_fake(record=probe_calls)
out5c = tmp / "no-probe.md"
sys.argv = ["debate_room.py", "real", "--output", str(out5c), "Task"]
rc = dr.main()
check("no override, no probe",
      probe_calls == [("codex", "stage"), ("claude", "stage"), ("codex", "stage")],
      str(probe_calls))

# 5d. Primary override never probed (primary is the first caller).
probe_calls = []
dr.run_agent = fresh_fake(record=probe_calls)
out5d = tmp / "primary-override.md"
sys.argv = ["debate_room.py", "real", "--output", str(out5d),
            "--codex-model", "some-model", "Task"]
rc = dr.main()
check("primary override skips probe",
      all(kind == "stage" for _, kind in probe_calls) and len(probe_calls) == 3,
      str(probe_calls))

# 5e. Resume with only stage 3 left: primary is first caller, no probe.
resume_src = tmp / "resume-stage3.md"
dr.save_report(
    resume_src, mode="real", task="Task",
    sections=[("Initial Proposal — Codex", "p"), ("Critical Review — Claude", "c")],
    auth_summary="status: critique complete (2/3).",
)
probe_calls = []
dr.run_agent = fresh_fake(record=probe_calls)
sys.argv = ["debate_room.py", "real", "--resume-from", str(resume_src),
            "--codex-model", "some-model"]
rc = dr.main()
check("stage-3-only resume skips probe",
      rc == 0 and probe_calls == [("codex", "stage")], f"rc={rc}, {probe_calls}")


# 6. Extended real debates: tribunal and rebuttal.
def spice_fake(record):
    def fake(agent, prompt, work_dir, options):
        record.append((agent, prompt))
        if "critical reviewer" in prompt and "rebutted" not in prompt:
            return "## Verdict\nOK\n## Agreement Score\n5/10 x"
        return "body"
    return fake

seq = []
dr.run_agent = spice_fake(seq)
out6 = tmp / "tribunal.md"
sys.argv = ["debate_room.py", "real", "--second-reviewer", "grok",
            "--output", str(out6), "Task"]
rc = dr.main()
check("tribunal exits 0", rc == 0, f"rc={rc}")
check("tribunal call order",
      [a for a, _ in seq] == ["codex", "claude", "grok", "codex"],
      str([a for a, _ in seq]))
t6 = out6.read_text()
check("tribunal sections written",
      "Second Critical Review — Grok" in t6 and "Final Decision — Codex" in t6)
check("final prompt reconciles second review",
      "SECOND INDEPENDENT REVIEW" in seq[3][1])

seq.clear()
out6b = tmp / "rebuttal.md"
sys.argv = ["debate_room.py", "real", "--rebuttal", "--output", str(out6b), "Task"]
rc = dr.main()
check("rebuttal exits 0", rc == 0, f"rc={rc}")
check("rebuttal call order",
      [a for a, _ in seq] == ["codex", "claude", "codex", "claude", "codex"],
      str([a for a, _ in seq]))
t6b = out6b.read_text()
check("rebuttal sections written",
      "Rebuttal — Codex" in t6b and "Updated Critical Review — Claude" in t6b)

sys.argv = ["debate_room.py", "real", "--rebuttal", "--second-reviewer", "grok",
            "--output", str(tmp / "x.md"), "Task"]
check("tribunal+rebuttal rejected", dr.main() == 2)
sys.argv = ["debate_room.py", "real", "--rebuttal", "--resume-from", str(out6b)]
check("extended flags with resume rejected", dr.main() == 2)
sys.argv = ["debate_room.py", "real", "--resume-from", str(out6b)]
check("extended report not resumable", dr.main() == 2)

seq.clear()
out6c = tmp / "tribunal-samevendor.md"
sys.argv = ["debate_room.py", "real", "--second-reviewer", "claude",
            "--judge-persona", "stern evidence-first judge",
            "--output", str(out6c), "Task"]
rc = dr.main()
check("same-vendor tribunal judge allowed", rc == 0, f"rc={rc}")
check("judge persona reaches only the second critique",
      "stern evidence-first judge" in seq[2][1]
      and "stern evidence-first" not in seq[1][1])
sys.argv = ["debate_room.py", "real", "--second-reviewer", "codex",
            "--output", str(tmp / "z.md"), "Task"]
check("primary as tribunal judge rejected", dr.main() == 2)

# 7. Simulate: cast preset and second opinion.
seq.clear()
out7s = tmp / "sim-spice.md"
sys.argv = ["debate_room.py", "simulate", "--cast", "product", "--second-opinion",
            "--output", str(out7s), "Task"]
rc = dr.main()
check("simulate spice exits 0", rc == 0, f"rc={rc}")
check("simulate runs codex then claude",
      [a for a, _ in seq] == ["codex", "claude"], str([a for a, _ in seq]))
check("cast roles reach the prompt",
      "Product Manager" in seq[0][1] and "CFO" in seq[0][1])
check("second opinion section written",
      "Second Opinion — Claude" in out7s.read_text())
sys.argv = ["debate_room.py", "simulate", "--cast-roles", "A,B",
            "--output", str(tmp / "y.md"), "Task"]
check("bad cast roles rejected", dr.main() == 2)

print()
print("FAILED: " + ", ".join(failures) if failures else "All tests passed.")
sys.exit(1 if failures else 0)
