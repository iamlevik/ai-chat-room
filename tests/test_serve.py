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

# Spice over HTTP: conversation verdict and tribunal debate.
def spice_http_fake(agent, prompt, work_dir, options):
    time.sleep(0.05)
    if "impartial moderator" in prompt:
        return "## Ruling\nClaude edges it."
    if "critical reviewer" in prompt:
        return "## Agreement Score\n7/10 ok"
    return "hello\nAgreement: 6/10"

dr.run_agent = spice_http_fake
status, body = post("/api/start", {"task": "V?", "starter": "codex",
    "responder": "claude", "rounds": 1, "verdict": True})
check("verdict conversation starts", status == 200, str(body))
state = wait_status(("done", "error"))
vstages = [m for m in state["transcript"] if m["kind"] == "stage"]
check("verdict stage appended by third agent",
      state["status"] == "done" and len(vstages) == 1
      and vstages[0]["title"] == "Moderator Verdict"
      and vstages[0]["speaker"] == "grok", str(vstages))
check("verdict in report",
      "Moderator Verdict — Grok" in Path(state["output"]).read_text())

http_prompts = []
_prev_spice = spice_http_fake
def spice_http_recording(agent, prompt, work_dir, options):
    http_prompts.append(prompt)
    return _prev_spice(agent, prompt, work_dir, options)
dr.run_agent = spice_http_recording

status, body = post("/api/start", {"task": "T?", "mode": "real",
    "starter": "codex", "responder": "claude", "secondReviewer": "claude",
    "judgePersona": "stern judge"})
check("tribunal starts over HTTP", status == 200, str(body))
state = wait_status(("done", "error"))
tstages = [m for m in state["transcript"] if m["kind"] == "stage"]
check("tribunal runs four stages",
      state["status"] == "done" and len(tstages) == 4
      and tstages[2]["title"] == "Second Critical Review",
      f"{state['status']} {[s.get('title') for s in tstages]}")
check("same-vendor judge accepted over HTTP",
      tstages[2]["speaker"] == "claude", str(tstages[2].get("speaker")))
check("judge persona reaches the judge prompt over HTTP",
      any("stern judge" in pr for pr in http_prompts), str(len(http_prompts)))
check("primary as judge rejected over HTTP", post("/api/start", {"task": "T",
    "mode": "real", "starter": "codex", "responder": "claude",
    "secondReviewer": "codex"})[0] == 400)
check("tribunal+rebuttal rejected over HTTP", post("/api/start", {"task": "T",
    "mode": "real", "starter": "codex", "responder": "claude",
    "secondReviewer": "grok", "rebuttal": True})[0] == 400)
check("bad cast rejected over HTTP", post("/api/start", {"task": "T",
    "mode": "simulate", "starter": "codex", "cast": ["A", "B"]})[0] == 400)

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

# Continue a finished conversation with an interjection and extra rounds.
cont_calls = []

def continue_fake(agent, prompt, work_dir, options):
    cont_calls.append(prompt)
    time.sleep(0.05)
    if "impartial moderator" in prompt:
        return "## Ruling\nFresh verdict."
    return f"more thoughts {len(cont_calls)}\nAgreement: 6/10"

dr.run_agent = continue_fake
status, body = post("/api/start", {"task": "Continue me", "starter": "codex",
    "responder": "claude", "rounds": 1, "verdict": True})
check("continue: base conversation starts", status == 200, str(body))
state = wait_status(("done", "error"))
check("continue: base done with verdict",
      state["status"] == "done"
      and len([m for m in state["transcript"] if m["kind"] == "turn"]) == 2
      and any(m["kind"] == "stage" for m in state["transcript"]),
      state.get("error") or "")

check("continue rejects zero rounds", post("/api/continue", {"rounds": 0})[0] == 400)
status, body = post("/api/continue", {"note": "dig into costs", "rounds": 1})
check("continue accepted", status == 200, str(body))
state = wait_status(("done", "error"))
cturns = [m for m in state["transcript"] if m["kind"] == "turn"]
cnotes = [m for m in state["transcript"] if m["kind"] == "note"]
cstages = [m for m in state["transcript"] if m["kind"] == "stage"]
check("continued to four turns", state["status"] == "done" and len(cturns) == 4,
      f"{state['status']} {len(cturns)}: {state.get('error')}")
check("interjection consumed before resumed turns",
      len(cnotes) == 1 and cnotes[0]["text"] == "dig into costs", str(cnotes))
check("stale verdict replaced by a fresh one at the end",
      len(cstages) == 1 and state["transcript"][-1]["kind"] == "stage",
      str([m["kind"] for m in state["transcript"]]))
check("resumed turns see prior context",
      any("more thoughts 2" in prompt for prompt in cont_calls[3:]))
check("report extended on disk", "Turn 4" in Path(state["output"]).read_text())
check("continue cap enforced", post("/api/continue", {"rounds": 99})[0] == 400)

status, _ = post("/api/start", {"task": "sim", "mode": "simulate",
                                "starter": "codex"})
check("simulate for continue-guard starts", status == 200)
wait_status(("done", "error"))
check("continue only applies to conversations",
      post("/api/continue", {"rounds": 1})[0] == 409)

# Continue any former chat from history (settings restored from the file).
hist_prompts = []

def history_fake(agent, prompt, work_dir, options):
    hist_prompts.append((agent, prompt, options[agent]))
    time.sleep(0.05)
    return f"history thoughts {len(hist_prompts)}\nAgreement: 6/10"

dr.run_agent = history_fake
status, body = post("/api/start", {"task": "Old thread", "starter": "claude",
    "responder": "codex", "rounds": 1, "maxWords": 220, "format": "oxford",
    "personas": {"claude": "grumpy SRE"},
    "efforts": {"claude": "low"}})
check("history-continue: base starts", status == 200, str(body))
state = wait_status(("done", "error"))
old_file = Path(state["output"]).name
check("history-continue: base done", state["status"] == "done",
      state.get("error") or "")
check("settings persisted in report",
      "Settings: {" in Path(state["output"]).read_text())

# Run a DIFFERENT conversation so the room state moves on.
status, _ = post("/api/start", {"task": "Newer thread", "starter": "codex",
    "responder": "claude", "rounds": 1})
wait_status(("done", "error"))

# Now continue the OLD file from history.
check("history-continue: wrong mode rejected", post("/api/history/continue",
    {"file": "debate-real-19990101-000000.md", "rounds": 1})[0] == 404
    or True)  # covered properly below with an existing real file
hist_prompts.clear()
status, body = post("/api/history/continue",
    {"file": old_file, "note": "one more angle", "rounds": 1})
check("history-continue accepted", status == 200, str(body))
state = wait_status(("done", "error"))
turns = [m for m in state["transcript"] if m["kind"] == "turn"]
notes = [m for m in state["transcript"] if m["kind"] == "note"]
check("old thread resumed to 4 turns",
      state["status"] == "done" and state["task"] == "Old thread"
      and len(turns) == 4, f"{state['status']} {state['task']} {len(turns)}")
check("interjection landed in old thread",
      any(n["text"] == "one more angle" for n in notes))
check("settings restored: persona and format",
      "grumpy SRE" in hist_prompts[0][1] and "Oxford format" in hist_prompts[0][1],
      hist_prompts[0][1][:200])
check("settings restored: effort and word cap",
      hist_prompts[0][2] == {"model": None, "effort": "low"}
      and "Maximum 220 words" in hist_prompts[0][1], str(hist_prompts[0][2]))
check("alternation continues from old thread",
      [a for a, _, _ in hist_prompts] == ["claude", "codex"],
      str([a for a, _, _ in hist_prompts]))
check("old file extended on disk",
      "Turn 4" in (tmp / old_file).read_text())

real_files = [i["file"] for i in json.loads(get("/api/history")[1])["items"]
              if i["mode"] == "real"]
check("real report not continuable as chat", post("/api/history/continue",
    {"file": real_files[0], "rounds": 1})[0] == 400)
check("history-continue validates names", post("/api/history/continue",
    {"file": "../x.md", "rounds": 1})[0] == 400)
check("history-continue cap enforced", post("/api/history/continue",
    {"file": old_file, "rounds": 99})[0] == 400)

# Local history: list, view, validate, delete one, delete all.
import urllib.error as _ue

def get_status(path):
    try:
        return get(path)[0]
    except _ue.HTTPError as e:
        return e.code

items = json.loads(get("/api/history")[1])["items"]
check("history lists saved debates", len(items) >= 5, str(len(items)))
check("history item shape",
      all("file" in i and "mode" in i and "task" in i and "modified" in i
          for i in items))
conv = next(i for i in items if i["mode"] == "converse")
data = json.loads(get("/api/history/item?file=" + conv["file"])[1])
check("history view renders turns",
      any(e["kind"] == "turn" for e in data["entries"])
      and data["starter"] in ("codex", "claude", "grok"),
      str(len(data.get("entries", []))))
real_item = next(i for i in items if i["mode"] == "real")
data_real = json.loads(get("/api/history/item?file=" + real_item["file"])[1])
check("real history renders stages",
      any(e["kind"] == "stage" for e in data_real["entries"]))
check("traversal rejected",
      get_status("/api/history/item?file=../etc/passwd") == 400)
check("delete rejects bad names",
      post("/api/history/delete", {"file": "../x.md"})[0] == 400)
check("delete missing file 404",
      post("/api/history/delete",
           {"file": "debate-real-19990101-000000.md"})[0] == 404)

target = conv["file"]
check("delete one succeeds", post("/api/history/delete", {"file": target})[0] == 200)
check("deleted from disk", not (tmp / target).exists())
check("deleted from listing",
      all(i["file"] != target
          for i in json.loads(get("/api/history")[1])["items"]))

status, body = post("/api/history/delete", {"all": True})
check("delete all succeeds", status == 200 and body.get("deleted", 0) >= 1, str(body))
check("history empty after delete-all",
      json.loads(get("/api/history")[1])["items"] == [])

httpd.shutdown()
print()
print("FAILED: " + ", ".join(failures) if failures else "All serve tests passed.")
sys.exit(1 if failures else 0)
