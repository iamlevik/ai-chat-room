"""Quota-free end-to-end test of serve mode over real HTTP (mocked agents)."""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import debate_room as dr

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


tmp = Path(tempfile.mkdtemp(prefix="serve-test-"))
os.chdir(tmp)  # default_output_path writes into cwd

AGENT_DELAY = 0.25


def fake_run_agent(agent, prompt, work_dir, options):
    time.sleep(AGENT_DELAY)
    score = 7 if agent == "codex" else 5
    return f"hello from {agent}\nAgreement: {score}/10"


dr.run_agent = fake_run_agent
dr.ensure_commands_exist = lambda *a, **k: None
dr.ensure_no_usage_based_environment = lambda: None
dr.verify_codex_subscription_auth = lambda: "Logged in using ChatGPT"
dr.verify_claude_subscription_auth = lambda: {"loggedIn": True}

room = dr.ChatRoom()
handler = type("BoundHandler", (dr.ChatRoomHandler,), {"room": room})
httpd = dr.ThreadingHTTPServer(("127.0.0.1", 0), handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"


def get(path):
    with urllib.request.urlopen(base + path, timeout=5) as r:
        return r.status, r.read().decode()


def post(path, payload):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def wait_status(target, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = json.loads(get("/api/state")[1])
        if state["status"] in target:
            return state
        time.sleep(0.1)
    return json.loads(get("/api/state")[1])


# Page and validation
status, html = get("/")
check("page served", status == 200 and "Chat Room" in html)
check("rounds cap rejected", post("/api/start", {
    "task": "T", "starter": "codex", "responder": "claude", "rounds": 99})[0] == 400)
check("same-agent pair rejected", post("/api/start", {
    "task": "T", "starter": "codex", "responder": "codex", "rounds": 1})[0] == 400)
check("empty task rejected", post("/api/start", {
    "task": "", "starter": "codex", "responder": "claude", "rounds": 1})[0] == 400)
check("bad word cap rejected", post("/api/start", {
    "task": "T", "starter": "codex", "responder": "claude", "rounds": 1,
    "maxWords": 20})[0] == 400)
check("note without conversation rejected",
      post("/api/note", {"text": "hi"})[0] == 409)

# A full 1-round conversation with a mid-run note.
status, body = post("/api/start", {
    "task": "Should QA own e2e?", "starter": "codex", "responder": "claude",
    "rounds": 1, "maxWords": 120})
check("start accepted", status == 200 and body.get("ok") is True, str(body))
check("double start rejected", post("/api/start", {
    "task": "T", "starter": "codex", "responder": "claude", "rounds": 1})[0] == 409)
check("note accepted while running",
      post("/api/note", {"text": "keep it practical"})[0] == 200)

state = wait_status(("done", "error"))
check("conversation finishes", state["status"] == "done", state.get("error") or "")
turns = [m for m in state["transcript"] if m["kind"] == "turn"]
notes = [m for m in state["transcript"] if m["kind"] == "note"]
check("two turns in transcript", len(turns) == 2 and turns[0]["speaker"] == "codex")
check("note consumed into transcript",
      len(notes) == 1 and notes[0]["text"] == "keep it practical", str(notes))
check("agreement parsed", state["agreement"] == {"codex": 7, "claude": 5},
      str(state["agreement"]))
report = Path(state["output"])
check("markdown report written", report.is_file() and "Turn 2 —" in report.read_text())
check("note in markdown report", "Human Note after Turn" in report.read_text())

# Stop mid-conversation.
status, body = post("/api/start", {
    "task": "Long one", "starter": "claude", "responder": "codex", "rounds": 12})
check("second conversation starts after reset", status == 200, str(body))
time.sleep(AGENT_DELAY / 2)
post("/api/stop", {})
state = wait_status(("stopped", "done", "error"))
check("stop ends conversation early",
      state["status"] == "stopped"
      and len([m for m in state["transcript"] if m["kind"] == "turn"]) < 24,
      state["status"])

# Real debate mode over HTTP: three stage cards, agreement from critique.
def real_fake(agent, prompt, work_dir, options):
    time.sleep(0.05)
    if "critical reviewer" in prompt:
        return ("## Verdict\nSolid.\n\n## Agreement Score\n6/10 — mostly "
                "right.\n\n## Required Changes\nFew.")
    if "final decision" in prompt:
        return "## Final Decision\nShip it."
    return "## Recommendation\nDo the thing."

dr.run_agent = real_fake
status, body = post("/api/start", {"task": "Migrate?", "mode": "real",
    "starter": "codex", "responder": "claude"})
check("real mode starts", status == 200, str(body))
state = wait_status(("done", "error"))
stages = [m for m in state["transcript"] if m["kind"] == "stage"]
check("real mode finishes with 3 stages",
      state["status"] == "done" and len(stages) == 3,
      f"{state['status']}, {len(stages)}: {state.get('error')}")
check("stage titles ordered", [s["title"] for s in stages] ==
      ["Initial Proposal", "Critical Review", "Final Decision"],
      str([s.get("title") for s in stages]))
check("critique agreement parsed", state["agreement"] == {"claude": 6},
      str(state["agreement"]))
rs = dr.load_resume_state(Path(state["output"]))
check("real report resumable by CLI", rs[1] == "codex" and rs[2] == "claude"
      and len(rs[3]) == 3, str(rs[1:3]))

# Simulated mode over HTTP: single stage card, no responder needed.
dr.run_agent = lambda agent, prompt, work_dir, options: "## Final Decision\nYes."
status, body = post("/api/start", {"task": "Quick check", "mode": "simulate",
    "starter": "claude"})
check("simulate mode starts", status == 200, str(body))
state = wait_status(("done", "error"))
stages = [m for m in state["transcript"] if m["kind"] == "stage"]
check("simulate returns one stage",
      state["status"] == "done" and len(stages) == 1
      and stages[0]["title"] == "Simulated Debate"
      and stages[0]["speaker"] == "claude", str(stages))
check("unknown mode rejected", post("/api/start", {"task": "T",
    "mode": "bogus", "starter": "codex"})[0] == 400)

# PASS convention over HTTP: double pass ends the conversation early.
def pass_fake(agent, prompt, work_dir, options):
    pass_fake.n += 1
    if pass_fake.n == 1:
        return "opening\nAgreement: 6/10"
    return "PASS"
pass_fake.n = 0
dr.run_agent = pass_fake
status, body = post("/api/start", {
    "task": "Anything left?", "starter": "codex", "responder": "claude",
    "rounds": 3})
check("pass conversation starts", status == 200, str(body))
state = wait_status(("done", "error"))
turns = [m for m in state["transcript"] if m["kind"] == "turn"]
check("double pass ends serve conversation early",
      state["status"] == "done" and len(turns) == 3, f"{state['status']}, {len(turns)}")
check("pass flags on passed turns",
      turns[-1].get("pass") is True and turns[-2].get("pass") is True
      and turns[0].get("pass") is False, str(turns))
check("pass early end in report",
      "both agents passed" in Path(state["output"]).read_text())

httpd.shutdown()
print()
print("FAILED: " + ", ".join(failures) if failures else "All serve tests passed.")
sys.exit(1 if failures else 0)
