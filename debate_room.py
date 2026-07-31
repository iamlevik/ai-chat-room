#!/usr/bin/env python3
"""
Low-consumption Codex + Claude debate room.

Modes:
  real      Three calls: primary proposal -> reviewer critique -> primary final.
  simulate  One call: a single agent simulates Advocate, Skeptic, and Moderator.

This script is designed for local, personal use with:
  - Codex CLI authenticated through ChatGPT
  - Claude Code authenticated through a Claude subscription

It refuses to run when common API-key or alternative-provider environment
variables are detected. It cannot detect or disable account-level purchased
credits, so review the billing guardrails in the accompanying Markdown runbook.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Sequence


FORBIDDEN_ENV_VARS = (
    # OpenAI usage-based authentication
    "OPENAI_API_KEY",
    "CODEX_API_KEY",

    # Anthropic API / gateway authentication
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",

    # xAI usage-based authentication (Grok Build)
    "XAI_API_KEY",
    "GROK_CODE_XAI_API_KEY",
)


STAGE_PROPOSAL = "Initial Proposal"
STAGE_CRITIQUE = "Critical Review"
STAGE_FINAL = "Final Decision"

AGENT_NAMES = ("codex", "claude", "grok")

CODEX_EFFORT_LEVELS = ("minimal", "low", "medium", "high")
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_MODEL_ALIASES = ("fable", "opus", "sonnet", "haiku")

# Verified locally (from ~/.codex/config.toml); run /model inside interactive
# `codex` to see everything your ChatGPT plan offers.
CODEX_MODEL_EXAMPLES = ("gpt-5.6-sol",)
# From Grok Build docs as of July 2026; not verified on this machine.
GROK_MODEL_EXAMPLES = ("grok-build-0.1", "grok-4.3")

CONVERSE_DEFAULT_ROUNDS = 2
# Hard cap on automated conversation length: at most 24 model calls per run.
MAX_CONVERSE_ROUNDS = 12
CONVERSE_DEFAULT_MAX_WORDS = 180
CONVERSE_WORD_RANGE = (60, 400)

TURN_HEADING_RE = re.compile(r"^Turn \d+ — (Codex|Claude|Grok)$")
NOTE_HEADING_RE = re.compile(r"^Human Note after Turn \d+$")
AGREEMENT_RE = re.compile(r"Agreement:\s*(\d{1,2})\s*/\s*10")
PASS_RE = re.compile(r"^\s*PASS[.!]?\s*$", re.IGNORECASE)

# Seconds allowed per model call; override with --timeout.
CALL_TIMEOUT = 1800


def default_partner(lead: str) -> str:
    return "claude" if lead != "claude" else "codex"

CLI_PATHS: dict[str, str] = {}


class DebateError(RuntimeError):
    """Raised when setup, authentication, or an agent invocation fails."""


def checked_process(
    command: Sequence[str],
    *,
    input_text: str | None = None,
    cwd: Path | None = None,
    timeout: int = 1800,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            input=input_text,
            text=True,
            capture_output=True,
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DebateError(
            f"Command not found: {command[0]!r}. Install it and ensure it is on PATH."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DebateError(
            f"Command timed out after {timeout} seconds: {' '.join(command)}"
        ) from exc


def ensure_commands_exist(required: tuple[str, ...] = ("codex", "claude")) -> None:
    missing = []
    for name in required:
        # Windows npm/winget shims are .cmd files that CreateProcess cannot
        # launch by bare name, so keep the fully resolved path.
        path = shutil.which(name)
        if path is None:
            missing.append(name)
        else:
            CLI_PATHS[name] = path
    if missing:
        raise DebateError(
            "Missing CLI command(s): "
            + ", ".join(missing)
            + ". Follow the installation section in the Markdown runbook."
        )


def ensure_no_usage_based_environment() -> None:
    present = [name for name in FORBIDDEN_ENV_VARS if os.environ.get(name)]
    if present:
        joined = ", ".join(present)
        raise DebateError(
            "Refusing to run because usage-based authentication/provider "
            f"environment variables are set: {joined}\n"
            "Remove them from this terminal, then run the script again."
        )


def verify_codex_subscription_auth() -> str:
    result = checked_process([CLI_PATHS["codex"], "login", "status"], timeout=60)
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    normalized = output.lower()

    if result.returncode != 0:
        raise DebateError(
            "Codex authentication check failed.\n"
            f"{output or '(no output)'}\n"
            "Run `codex logout`, then `codex login`, and choose ChatGPT sign-in."
        )

    # Current CLI status identifies ChatGPT subscription authentication
    # explicitly; requiring that positive signal also rejects API-key logins
    # without matching on phrases like "API key" that could appear in
    # unrelated status lines.
    if "chatgpt" not in normalized:
        raise DebateError(
            "Codex does not appear to be authenticated through ChatGPT.\n"
            f"Status output:\n{output}\n"
            "Run `codex logout`, then `codex login`, and choose ChatGPT sign-in."
        )

    return output


def verify_claude_subscription_auth() -> dict:
    result = checked_process([CLI_PATHS["claude"], "auth", "status"], timeout=60)
    raw = result.stdout.strip()

    if result.returncode != 0:
        details = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
        raise DebateError(
            "Claude authentication check failed.\n"
            f"{details or '(no output)'}\n"
            "Run `claude auth logout`, then `claude auth login` without `--console`."
        )

    try:
        status = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DebateError(
            "Claude returned an unexpected authentication-status format.\n"
            f"Output:\n{raw}\n"
            "Update Claude Code, then retry."
        ) from exc

    if not status.get("loggedIn"):
        raise DebateError(
            "Claude is not logged in. Run `claude auth login` and choose "
            "your Claude subscription account."
        )

    auth_method = str(status.get("authMethod", "")).lower()
    provider = str(status.get("apiProvider", "")).lower()

    accepted_auth_methods = {"claude.ai", "claude_ai", "oauth", "oauth_token"}
    if auth_method not in accepted_auth_methods:
        raise DebateError(
            "Claude does not appear to be using subscription OAuth.\n"
            f"Authentication status:\n{json.dumps(status, indent=2)}\n"
            "Run `claude auth logout`, then `claude auth login` without `--console`."
        )

    if provider and provider != "firstparty":
        raise DebateError(
            "Claude appears to be using an alternative model provider.\n"
            f"Authentication status:\n{json.dumps(status, indent=2)}"
        )

    return status


def verify_grok_subscription_auth() -> str:
    # Grok Build documents no non-interactive auth-status command, so this is
    # a best-effort check: the API-key env vars are already rejected by
    # ensure_no_usage_based_environment(), and OAuth sign-in must have been
    # completed once by running `grok` interactively.
    return (
        "Grok: binary present; subscription OAuth assumed. Sign in once via "
        "`grok` (SuperGrok / X Premium+) before the first debate."
    )


def safe_child_environment() -> dict[str, str]:
    env = os.environ.copy()
    for name in FORBIDDEN_ENV_VARS:
        env.pop(name, None)

    # Avoid paid fast mode and prevent accidental agent fan-out.
    env["CLAUDE_CODE_DISABLE_FAST_MODE"] = "1"
    env["CLAUDE_CODE_FORK_SUBAGENT"] = "0"
    env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    env["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] = "1"
    return env


def run_codex(
    prompt: str,
    work_dir: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    # --output-last-message captures exactly the agent's final message, so a
    # future CLI adding banners or summaries to stdout cannot corrupt the
    # captured debate text.
    last_message = work_dir / "codex-last-message.txt"
    command = [
        CLI_PATHS["codex"],
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--ignore-user-config",
        "--ignore-rules",
        "--color",
        "never",
        "--output-last-message",
        str(last_message),
    ]
    if model:
        command.extend(["-m", model])
    if effort:
        command.extend(["-c", f'model_reasoning_effort="{effort}"'])
    command.append("-")

    result = checked_process(
        command,
        input_text=prompt,
        cwd=work_dir,
        timeout=CALL_TIMEOUT,
        env=safe_child_environment(),
    )
    if result.returncode != 0:
        details = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
        raise DebateError(f"Codex invocation failed:\n{details or '(no output)'}")

    answer = ""
    if last_message.is_file():
        answer = last_message.read_text(encoding="utf-8").strip()
    if not answer:
        answer = result.stdout.strip()
    if not answer:
        raise DebateError("Codex returned no final answer.")
    return answer


def run_claude(
    prompt: str,
    work_dir: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    command = [
        CLI_PATHS["claude"],
        "-p",
        "--safe-mode",
        "--tools",
        "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--output-format",
        "text",
    ]
    if model:
        command.extend(["--model", model])
    if effort:
        command.extend(["--effort", effort])
    command.append(
        "Treat standard input as the complete debate prompt. "
        "Return only the requested answer."
    )

    result = checked_process(
        command,
        input_text=prompt,
        cwd=work_dir,
        timeout=CALL_TIMEOUT,
        env=safe_child_environment(),
    )
    if result.returncode != 0:
        details = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
        raise DebateError(f"Claude invocation failed:\n{details or '(no output)'}")

    answer = result.stdout.strip()
    if not answer:
        raise DebateError("Claude returned no answer.")
    return answer


def run_grok(
    prompt: str,
    work_dir: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    # Grok Build's documented headless form is `grok -p "<prompt>" [-m model]`.
    # It documents no flags for disabling tools, sandboxing, or skipping
    # config, and no reasoning-effort control; `effort` is accepted for
    # signature compatibility and ignored.
    del effort
    command = [CLI_PATHS["grok"], "-p", prompt]
    if model:
        command.extend(["-m", model])

    result = checked_process(
        command,
        cwd=work_dir,
        timeout=CALL_TIMEOUT,
        env=safe_child_environment(),
    )
    if result.returncode != 0:
        details = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
        raise DebateError(f"Grok invocation failed:\n{details or '(no output)'}")

    answer = result.stdout.strip()
    if not answer:
        raise DebateError("Grok returned no answer.")
    return answer


def agent_options(args: argparse.Namespace) -> dict[str, dict[str, str | None]]:
    return {
        "codex": {"model": args.codex_model, "effort": args.codex_effort},
        "claude": {"model": args.claude_model, "effort": args.claude_effort},
        "grok": {"model": args.grok_model, "effort": None},
    }


def run_agent(
    agent: str,
    prompt: str,
    work_dir: Path,
    options: dict[str, dict[str, str | None]],
) -> str:
    if agent == "codex":
        return run_codex(prompt, work_dir, **options["codex"])
    if agent == "claude":
        return run_claude(prompt, work_dir, **options["claude"])
    if agent == "grok":
        return run_grok(prompt, work_dir, **options["grok"])
    raise DebateError(f"Unsupported agent: {agent}")


def proposal_prompt(task: str) -> str:
    return f"""You are the primary solution architect.

TASK
{task}

Produce a concise initial proposal.

Focus on:
- Recommended solution
- Key assumptions
- Implementation approach
- Main risks and trade-offs
- Evidence that could prove the recommendation wrong

Rules:
- Maximum 350 words.
- Be concrete rather than generic.
- Do not simulate another agent.
- Do not use tools, inspect files, execute commands, or browse.
- Separate facts from assumptions.

Use exactly these headings:

## Recommendation
## Implementation
## Assumptions
## Risks and Trade-offs
## What Could Change the Decision
## Confidence
"""


def critique_prompt(task: str, proposal: str, primary_name: str) -> str:
    return f"""You are the independent critical reviewer in a two-agent debate.

ORIGINAL TASK
{task}

{primary_name.upper()} PROPOSAL
{proposal}

Evaluate the proposal rigorously.

Responsibilities:
- Identify unsupported assumptions.
- Find missing edge cases and operational risks.
- Separate major problems from minor objections.
- Preserve genuinely strong parts.
- Produce an improved or alternative recommendation.
- State exactly what the primary agent should change.

Rules:
- Maximum 400 words.
- Do not merely summarize the proposal.
- Focus on disagreements that could change the decision.
- Do not agree merely to create consensus.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Verdict
## Agreement Score
## Strongest Part
## Critical Problems
## Missing Considerations
## Improved Recommendation
## Required Changes
## Confidence

Under "Agreement Score", give a single line "N/10" (0 = the proposal is wrong,
10 = fully agree) followed by one justifying sentence, so the debate has a
measurable outcome even if it stops before the final decision.
"""


def final_prompt(task: str, original: str, review: str, primary_name: str, reviewer_name: str) -> str:
    return f"""You are {primary_name}, responsible for the final decision after an
independent review by {reviewer_name}.

ORIGINAL TASK
{task}

YOUR ORIGINAL PROPOSAL
{original}

{reviewer_name.upper()} REVIEW
{review}

Produce the final recommendation.

Requirements:
- Address the reviewer's strongest criticism directly.
- State which criticisms you accept and reject.
- Revise the plan where the critique exposed a real weakness.
- Make a clear decision instead of listing endless options.
- Include practical implementation steps and success criteria.

Rules:
- Maximum 500 words.
- Do not reproduce the full debate.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Final Decision
## What Changed
## Accepted Criticisms
## Rejected Criticisms
## Final Implementation Plan
## Risks and Safeguards
## Success Criteria
## Final Confidence
"""


def simulation_prompt(task: str) -> str:
    return f"""Analyze the task as a structured expert debate.

TASK
{task}

Simulate three participants:

1. ADVOCATE
Argues for the strongest practical solution.

2. SKEPTIC
Challenges assumptions, identifies failure scenarios and hidden costs, and
argues for a materially different approach where justified.

3. MODERATOR
Evaluates both positions and makes the final decision.

Rules:
- Maximum 800 words for the entire response.
- Advocate and Skeptic must genuinely disagree on at least two material points.
- Do not create artificial disagreement over trivial details.
- Each side must present the strongest version of its position.
- Separate facts from assumptions.
- State what evidence would change the decision.
- The Moderator must not automatically choose a compromise.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Opening Position — Advocate
## Opening Challenge — Skeptic
## Advocate Response
## Skeptic Rebuttal
## Moderator Evaluation
## Final Decision
## Recommended Plan
## Unresolved Questions
## Confidence
"""


def render_transcript(transcript: list[tuple[str, str | None, str]]) -> str:
    if not transcript:
        return "(No messages yet — you open the conversation.)"
    parts = []
    for kind, speaker, text in transcript:
        label = "Human observer" if kind == "note" else str(speaker).title()
        parts.append(f"{label}:\n{text}")
    return "\n\n".join(parts)


def conversation_prompt(
    task: str,
    transcript: list[tuple[str, str | None, str]],
    speaker: str,
    listener: str,
    turn_no: int,
    total_turns: int,
    final_round: bool,
    max_words: int = CONVERSE_DEFAULT_MAX_WORDS,
) -> str:
    closing = ""
    if final_round:
        closing = (
            "\n- This is the final round: say where you have landed, name what "
            "you both agree on, and be explicit about any remaining "
            "disagreement before closing."
        )
    return f"""You are {speaker.title()}, in a frank working conversation with {listener.title()},
another AI engineer. A human observer may occasionally leave a note you should
take into account.

TOPIC
{task}

CONVERSATION SO FAR
{render_transcript(transcript)}

Write your next message to {listener.title()} (turn {turn_no} of {total_turns}).

Rules:
- Maximum {max_words} words.
- End with a line of exactly this form: "Agreement: N/10" — your current sense
  of how aligned the two of you are (0 = total disagreement, 10 = consensus).
- If you genuinely have nothing new to add, reply with exactly one word:
  PASS (nothing else, no agreement line). If both of you pass in a row, the
  conversation ends. Do not pass merely to be brief.
- Speak like a colleague: first person, plain sentences, no headings, no bullet lists.
- Respond directly to the latest points; agree or push back honestly, and say why.
- Do not restate the discussion; add something new every turn.
- Ask {listener.title()} at most one question, and only if you need the answer.
- Do not agree merely to be polite; keep real disagreements alive until resolved.
- Do not write lines for {listener.title()} or the human observer.
- Do not use tools, inspect files, execute commands, or browse.{closing}
"""


def resolve_task(task_parts: list[str], task_file: str | None) -> str:
    if task_file:
        path = Path(task_file).expanduser()
        if not path.is_file():
            raise DebateError(f"Task file does not exist: {path}")
        task = path.read_text(encoding="utf-8").strip()
    else:
        task = " ".join(task_parts).strip()

    if not task:
        raise DebateError("Provide a task as text or with --task-file.")
    return task


def parse_report_sections(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise DebateError(f"Resume file does not exist: {path}")

    def is_report_heading(title: str) -> bool:
        # Model output legitimately contains "## Final Decision" and similar
        # headings; only the report's own sections carry the " — Agent" suffix
        # or the conversation Turn/Note shapes.
        if title in ("Task", "Execution"):
            return True
        if TURN_HEADING_RE.match(title) or NOTE_HEADING_RE.match(title):
            return True
        return any(
            title.startswith(f"{stage} — ")
            for stage in (STAGE_PROPOSAL, STAGE_CRITIQUE, STAGE_FINAL)
        )

    sections: dict[str, str] = {}
    current: str | None = None
    body: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        title = line[3:].strip() if line.startswith("## ") else None
        if title is not None and is_report_heading(title):
            if current is not None:
                sections[current] = "\n".join(body).strip()
            current = title
            body = []
        elif current is not None:
            body.append(line)
    if current is not None:
        sections[current] = "\n".join(body).strip()
    return sections


def load_resume_state(
    path: Path,
) -> tuple[str, str | None, str | None, dict[str, str]]:
    """Return (task, primary or None, reviewer or None, stage bodies by title)."""
    sections = parse_report_sections(path)
    task = sections.get("Task", "").strip()
    if not task:
        raise DebateError(f"No '## Task' section found in resume file: {path}")

    stages: dict[str, str] = {}
    primary: str | None = None
    reviewer: str | None = None
    for title, body in sections.items():
        for stage in (STAGE_PROPOSAL, STAGE_CRITIQUE, STAGE_FINAL):
            prefix = f"{stage} — "
            if not title.startswith(prefix) or not body:
                continue
            agent = title[len(prefix):].strip().lower()
            if agent not in AGENT_NAMES:
                raise DebateError(
                    f"Unrecognized agent {agent!r} in resume section {title!r}."
                )
            stages[stage] = body
            if stage == STAGE_CRITIQUE:
                if reviewer is not None and reviewer != agent:
                    raise DebateError(
                        f"Conflicting reviewer assignments in resume file: {path}"
                    )
                reviewer = agent
            else:
                if primary is not None and primary != agent:
                    raise DebateError(
                        f"Conflicting agent assignments in resume file: {path}"
                    )
                primary = agent
    return task, primary, reviewer, stages


def load_conversation_state(
    path: Path,
) -> tuple[str, str | None, str | None, list[tuple[str, str | None, str]]]:
    """Return (task, starter, responder, transcript of ('turn'|'note', speaker, text))."""
    sections = parse_report_sections(path)
    task = sections.get("Task", "").strip()
    if not task:
        raise DebateError(f"No '## Task' section found in resume file: {path}")

    transcript: list[tuple[str, str | None, str]] = []
    starter: str | None = None
    responder: str | None = None
    for title, body in sections.items():
        if not body:
            continue
        match = TURN_HEADING_RE.match(title)
        if match:
            agent = match.group(1).lower()
            if starter is None:
                starter = agent
            elif responder is None and agent != starter:
                responder = agent
            transcript.append(("turn", agent, body))
        elif NOTE_HEADING_RE.match(title):
            transcript.append(("note", None, body))
    return task, starter, responder, transcript


def default_output_path(mode: str) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path.cwd() / f"debate-{mode}-{timestamp}.md"


def save_report(
    output: Path,
    *,
    mode: str,
    task: str,
    sections: list[tuple[str, str]],
    auth_summary: str,
) -> None:
    lines = [
        f"# Debate Result — {mode.title()} Mode",
        "",
        f"Generated: {datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        "## Task",
        "",
        task,
        "",
        "## Execution",
        "",
        auth_summary,
        "",
    ]

    for title, body in sections:
        lines.extend([f"## {title}", "", body.strip(), ""])

    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def prompt_choice(
    title: str,
    options: list[tuple[str | None, str]],
    default_index: int = 0,
) -> str | None:
    print(f"\n{title}")
    for index, (_, label) in enumerate(options, start=1):
        suffix = "  (default)" if index - 1 == default_index else ""
        print(f"  [{index}] {label}{suffix}")
    while True:
        raw = input("> ").strip()
        if not raw:
            return options[default_index][0]
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print(f"Enter a number between 1 and {len(options)}, or press Enter for the default.")


def prompt_model(agent: str, role: str) -> str | None:
    options: list[tuple[str | None, str]] = [(None, "CLI default")]
    if agent == "claude":
        options.extend((alias, alias.title()) for alias in CLAUDE_MODEL_ALIASES)
    elif agent == "codex":
        options.extend(
            (name, f"{name}  (example from your local Codex config)")
            for name in CODEX_MODEL_EXAMPLES
        )
    elif agent == "grok":
        options.extend(
            (name, f"{name}  (from Grok Build docs, unverified)")
            for name in GROK_MODEL_EXAMPLES
        )
    options.append(("__custom__", "Other (type a model name)"))

    choice = prompt_choice(f"{agent.title()} ({role}) — model:", options)
    if choice != "__custom__":
        return choice
    if agent == "codex":
        print(
            "Codex model names follow your ChatGPT plan's lineup; run /model "
            "inside interactive `codex` to list what your plan offers."
        )
    while True:
        name = input("Model name: ").strip()
        if name:
            return name
        print("Enter a model name, or Ctrl+C to cancel.")


def prompt_effort(agent: str, role: str) -> str | None:
    if agent == "grok":
        return None  # Grok Build documents no reasoning-effort control.
    levels = CODEX_EFFORT_LEVELS if agent == "codex" else CLAUDE_EFFORT_LEVELS
    options: list[tuple[str | None, str]] = [(None, "CLI default")]
    options.extend((level, level) for level in levels)
    return prompt_choice(
        f"{agent.title()} ({role}) — reasoning effort (lower = less quota):",
        options,
    )


def prompt_agent(title: str, exclude: str | None = None) -> str:
    options = [(name, name.title()) for name in AGENT_NAMES if name != exclude]
    choice = prompt_choice(title, options)
    assert choice is not None
    return choice


def prompt_task() -> list[str]:
    print("\nTask — type the question, or @path/to/task.md to read it from a file:")
    while True:
        raw = input("> ").strip()
        if raw.startswith("@") and len(raw) > 1:
            return ["--task-file", raw[1:]]
        if raw:
            return [raw]
        print("Enter a task, or @ followed by a file path.")


def run_wizard() -> list[str] | None:
    """Interactive setup. Returns CLI arguments to run, or None if declined."""
    print("Codex + Claude Debate Room — interactive setup")
    print("Press Enter to accept a default; Ctrl+C to cancel.")

    mode = prompt_choice(
        "Mode:",
        [
            ("real", "Real debate — 3 calls, two independent models"),
            ("converse", "Conversation — live back-and-forth, 2 calls per round"),
            ("simulate", "Simulated debate — 1 call, one model plays all roles"),
            ("serve", "Browser chat room — pick agents and topic in the page"),
        ],
    )
    if mode == "serve":
        print("\nThe chat room opens in your browser; configure everything there.")
        return ["serve"]

    argv: list[str] = [mode]

    if mode == "real":
        lead = prompt_agent("Primary agent (proposes and finalizes):")
        reviewer = prompt_agent("Reviewer (critiques the proposal):", exclude=lead)
        argv += ["--primary", lead, "--reviewer", reviewer]
        agents = (lead, reviewer)
    elif mode == "converse":
        lead = prompt_agent("Who speaks first:")
        responder = prompt_agent("Who responds:", exclude=lead)
        argv += ["--starter", lead, "--responder", responder]
        while True:
            raw = input(
                f"\nRounds — each agent speaks once per round "
                f"[{CONVERSE_DEFAULT_ROUNDS}]: "
            ).strip()
            if not raw:
                rounds = CONVERSE_DEFAULT_ROUNDS
                break
            if raw.isdigit() and int(raw) >= 1:
                rounds = int(raw)
                break
            print("Enter a whole number of at least 1.")
        if rounds != CONVERSE_DEFAULT_ROUNDS:
            argv += ["--rounds", str(rounds)]
        if prompt_choice(
            "Pause after each turn so you can leave a note?",
            [(None, "No — let them talk"), ("--interactive", "Yes — I may interject")],
        ):
            argv.append("--interactive")
        agents = (lead, responder)
    else:
        lead = prompt_agent("Agent to run the simulation:")
        argv += ["--agent", lead]
        agents = (lead,)

    for agent in agents:
        if mode == "simulate":
            role = "simulation agent"
        elif mode == "converse":
            role = "opens" if agent == lead else "responds"
        else:
            role = "primary" if agent == lead else "reviewer"
        model = prompt_model(agent, role)
        if model:
            argv += [f"--{agent}-model", model]
        effort = prompt_effort(agent, role)
        if effort:
            argv += [f"--{agent}-effort", effort]

    argv += prompt_task()

    command = shlex.join(["python", "debate_room.py", *argv])
    print("\nEquivalent command (runs the same debate without the wizard):")
    print(f"  {command}")
    raw = input("Run it now? [Y/n] ").strip().lower()
    if raw in ("", "y", "yes"):
        return argv
    print("Not running. Copy the command above when you are ready.")
    return None


CHAT_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Debate Room — Live Chat</title>
<style>
  :root {
    --bg:#f6f7f9; --card:#fff; --text:#1a1d21; --muted:#5c6470; --border:#d9dde3;
    --accent:#2f6fed; --accent-text:#fff; --left:#e9edf3; --right:#2f6fed;
    --right-text:#fff; --note:#f3e9c8; --note-text:#5a4a12;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg:#14161a; --card:#1e2126; --text:#e8eaed; --muted:#9aa3ad; --border:#33383f;
      --accent:#5b8def; --accent-text:#10131a; --left:#262b33; --right:#33518f;
      --right-text:#e8eaed; --note:#3a3423; --note-text:#e4d49a;
    }
  }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
    font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
    display:flex; flex-direction:column; height:100vh; }
  header { padding:0.7rem 1.2rem; border-bottom:1px solid var(--border);
    background:var(--card); display:flex; align-items:center; gap:0.7rem; }
  header h1 { font-size:1rem; margin:0; }
  #status { font-size:0.8rem; color:var(--muted); }
  #status.error { color:#c0392b; }
  main { flex:1; overflow-y:auto; padding:1rem; max-width:820px; width:100%;
    margin:0 auto; }
  #setup { background:var(--card); border:1px solid var(--border);
    border-radius:12px; padding:1rem 1.2rem; }
  #setup h2 { font-size:0.95rem; margin:0 0 0.6rem; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:0.8rem; }
  @media (max-width:600px){ .grid { grid-template-columns:1fr; } }
  label { display:block; font-size:0.78rem; color:var(--muted); margin:0.5rem 0 0.15rem; }
  select, input, textarea { width:100%; padding:0.42rem 0.55rem; font:inherit;
    border:1px solid var(--border); border-radius:7px; background:var(--bg);
    color:var(--text); }
  textarea { min-height:3.6rem; resize:vertical; }
  button { border:0; border-radius:8px; background:var(--accent);
    color:var(--accent-text); font:inherit; font-weight:600;
    padding:0.5rem 1.1rem; cursor:pointer; }
  button:disabled { opacity:0.5; cursor:default; }
  button.secondary { background:transparent; color:var(--muted);
    border:1px solid var(--border); }
  .bubble { max-width:78%; padding:0.6rem 0.85rem; border-radius:14px;
    margin:0.45rem 0; white-space:pre-wrap; word-break:break-word; }
  .who { font-size:0.72rem; color:var(--muted); margin:0.6rem 0 -0.2rem; }
  .lft { background:var(--left); border-bottom-left-radius:4px; }
  .rgt { background:var(--right); color:var(--right-text);
    border-bottom-right-radius:4px; margin-left:auto; }
  .row-r { text-align:right; }
  .note { background:var(--note); color:var(--note-text); margin:0.5rem auto;
    text-align:center; font-size:0.85rem; border-radius:10px; max-width:70%;
    padding:0.4rem 0.8rem; }
  .passed { font-style:italic; opacity:0.65; }
  .thinking { display:inline-block; }
  .thinking span { animation:blink 1.2s infinite; }
  .thinking span:nth-child(2){ animation-delay:0.2s; }
  .thinking span:nth-child(3){ animation-delay:0.4s; }
  @keyframes blink { 0%,80%,100%{opacity:0.25;} 40%{opacity:1;} }
  footer { border-top:1px solid var(--border); background:var(--card);
    padding:0.7rem 1rem; }
  .composer { display:flex; gap:0.6rem; max-width:820px; margin:0 auto; }
  .composer input { flex:1; }
  #saved { font-size:0.75rem; color:var(--muted); text-align:center;
    margin-top:0.4rem; }
</style>
</head>
<body>
<header>
  <h1>Codex · Claude · Grok — Chat Room</h1>
  <span id="status">idle</span>
  <span style="flex:1"></span>
  <button id="stop" class="secondary" style="display:none">End conversation</button>
</header>
<main id="main">
  <div id="setup">
    <h2>Start a conversation</h2>
    <label for="task">Topic</label>
    <textarea id="task" placeholder="Should we replace the Selenium suite with Playwright?"></textarea>
    <div class="grid">
      <div>
        <label>Speaks first</label>
        <select id="starter"></select>
        <label>Model</label>
        <select id="starter-model"></select>
        <input id="starter-model-custom" style="display:none;margin-top:0.3rem" placeholder="model name">
        <label>Effort</label>
        <select id="starter-effort"></select>
      </div>
      <div>
        <label>Responds</label>
        <select id="responder"></select>
        <label>Model</label>
        <select id="responder-model"></select>
        <input id="responder-model-custom" style="display:none;margin-top:0.3rem" placeholder="model name">
        <label>Effort</label>
        <select id="responder-effort"></select>
      </div>
    </div>
    <div class="grid">
      <div>
        <label for="rounds">Rounds (each agent speaks once per round, max 12)</label>
        <input id="rounds" type="number" min="1" max="12" value="2" style="width:6rem">
      </div>
      <div>
        <label for="maxwords">Words per turn (60–400)</label>
        <input id="maxwords" type="number" min="60" max="400" value="180" style="width:6rem">
      </div>
    </div>
    <div style="margin-top:0.9rem">
      <button id="start">Start conversation</button>
      <span id="start-error" style="color:#c0392b;font-size:0.82rem;margin-left:0.6rem"></span>
    </div>
  </div>
  <div id="chat"></div>
</main>
<footer>
  <div class="composer">
    <input id="note" placeholder="Say something to both agents… (they see it before the next turn)" disabled>
    <button id="send" disabled>Send</button>
  </div>
  <div id="saved"></div>
</footer>
<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const AGENTS = ["codex", "claude", "grok"];
  const MODELS = {
    codex: ["", "gpt-5.6-sol", "__custom__"],
    claude: ["", "fable", "opus", "sonnet", "haiku", "__custom__"],
    grok: ["", "grok-build-0.1", "grok-4.3", "__custom__"],
  };
  const MODEL_LABELS = { "": "CLI default", "__custom__": "Custom…",
    "gpt-5.6-sol": "gpt-5.6-sol (example from local Codex config)",
    "grok-build-0.1": "grok-build-0.1 (per Grok docs)",
    "grok-4.3": "grok-4.3 (per Grok docs)" };
  const EFFORTS = {
    codex: ["", "minimal", "low", "medium", "high"],
    claude: ["", "low", "medium", "high", "xhigh", "max"],
    grok: [],
  };

  function fillAgentSelect(sel, value) {
    sel.innerHTML = "";
    for (const a of AGENTS) {
      const o = document.createElement("option");
      o.value = a; o.textContent = a[0].toUpperCase() + a.slice(1);
      sel.appendChild(o);
    }
    sel.value = value;
  }
  function fillOptions(sel, values) {
    sel.innerHTML = "";
    for (const v of values) {
      const o = document.createElement("option");
      o.value = v;
      o.textContent = MODEL_LABELS[v] || v || "CLI default";
      sel.appendChild(o);
    }
    sel.disabled = values.length === 0;
    if (values.length === 0) {
      const o = document.createElement("option");
      o.value = ""; o.textContent = "n/a (no effort control)";
      sel.appendChild(o);
    }
  }
  function syncSide(side) {
    const agent = $(side).value;
    fillOptions($(side + "-model"), MODELS[agent]);
    fillOptions($(side + "-effort"), EFFORTS[agent]);
    $(side + "-model-custom").style.display = "none";
  }
  function modelOf(side) {
    const v = $(side + "-model").value;
    return v === "__custom__" ? $(side + "-model-custom").value.trim() : v;
  }

  fillAgentSelect($("starter"), "codex");
  fillAgentSelect($("responder"), "claude");
  syncSide("starter"); syncSide("responder");
  for (const side of ["starter", "responder"]) {
    $(side).addEventListener("change", () => syncSide(side));
    $(side + "-model").addEventListener("change", () => {
      $(side + "-model-custom").style.display =
        $(side + "-model").value === "__custom__" ? "" : "none";
    });
  }

  let lastCount = -1;
  function render(state) {
    const st = $("status");
    st.classList.toggle("error", state.status === "error");
    if (state.status === "running") {
      st.textContent = state.currentSpeaker
        ? state.currentSpeaker + " is thinking… (" +
          state.transcript.filter(m => m.kind === "turn").length + "/" +
          state.totalTurns + " turns)"
        : "running";
    } else if (state.status === "error") {
      st.textContent = "error: " + (state.error || "unknown");
    } else {
      st.textContent = state.status;
    }
    const scores = Object.entries(state.agreement || {});
    if (scores.length && state.status !== "error") {
      st.textContent += " · agreement " +
        scores.map(([k, v]) => k + " " + v + "/10").join(", ");
    }

    const running = state.status === "running";
    $("setup").style.display = running || state.transcript.length ? "none" : "";
    $("stop").style.display = running ? "" : "none";
    $("note").disabled = !running;
    $("send").disabled = !running;
    if (!running && state.transcript.length) {
      $("setup").style.display = "";
    }
    $("saved").textContent = state.output ? "Saved to " + state.output : "";

    const key = state.transcript.length + ":" + (state.currentSpeaker || "") +
      ":" + state.pendingNotes.length + ":" + state.status;
    if (key === render.lastKey) return;
    render.lastKey = key;

    const chat = $("chat");
    chat.innerHTML = "";
    if (state.task) {
      const t = document.createElement("div");
      t.className = "note";
      t.textContent = "Topic: " + state.task;
      chat.appendChild(t);
    }
    for (const msg of state.transcript) {
      if (msg.kind === "note") {
        const d = document.createElement("div");
        d.className = "note";
        d.textContent = "You: " + msg.text;
        chat.appendChild(d);
        continue;
      }
      const isStarter = msg.speaker === state.starter;
      const who = document.createElement("div");
      who.className = "who" + (isStarter ? "" : " row-r");
      who.textContent = msg.speaker[0].toUpperCase() + msg.speaker.slice(1) +
        " · turn " + msg.turn;
      const b = document.createElement("div");
      b.className = "bubble " + (isStarter ? "lft" : "rgt");
      if (msg.pass) {
        b.classList.add("passed");
        b.textContent = "(passed — nothing new to add)";
      } else {
        b.textContent = msg.text;
      }
      chat.appendChild(who); chat.appendChild(b);
    }
    for (const q of state.pendingNotes) {
      const d = document.createElement("div");
      d.className = "note";
      d.textContent = "You (queued): " + q;
      chat.appendChild(d);
    }
    if (state.currentSpeaker) {
      const who = document.createElement("div");
      const isStarter = state.currentSpeaker === state.starter;
      who.className = "who" + (isStarter ? "" : " row-r");
      who.textContent = state.currentSpeaker[0].toUpperCase() +
        state.currentSpeaker.slice(1);
      const b = document.createElement("div");
      b.className = "bubble " + (isStarter ? "lft" : "rgt");
      b.innerHTML = '<span class="thinking"><span>●</span> <span>●</span> <span>●</span></span>';
      chat.appendChild(who); chat.appendChild(b);
    }
    if (state.transcript.length !== lastCount) {
      lastCount = state.transcript.length;
      $("main").scrollTop = $("main").scrollHeight;
    }
  }

  async function poll() {
    try {
      const state = await (await fetch("/api/state")).json();
      render(state);
    } catch (e) { $("status").textContent = "server unreachable"; }
  }
  setInterval(poll, 1200);
  poll();

  $("start").addEventListener("click", async () => {
    $("start-error").textContent = "";
    const payload = {
      task: $("task").value.trim(),
      starter: $("starter").value,
      responder: $("responder").value,
      rounds: parseInt($("rounds").value, 10) || 0,
      maxWords: parseInt($("maxwords").value, 10) || 0,
      models: { [$("starter").value]: modelOf("starter"),
                [$("responder").value]: modelOf("responder") },
      efforts: { [$("starter").value]: $("starter-effort").value,
                 [$("responder").value]: $("responder-effort").value },
    };
    const res = await fetch("/api/start", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload) });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      $("start-error").textContent = err.error || ("HTTP " + res.status);
      return;
    }
    poll();
  });

  async function sendNote() {
    const text = $("note").value.trim();
    if (!text) return;
    const res = await fetch("/api/note", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }) });
    if (res.ok) { $("note").value = ""; poll(); }
  }
  $("send").addEventListener("click", sendNote);
  $("note").addEventListener("keydown", (e) => {
    if (e.key === "Enter") sendNote();
  });
  $("stop").addEventListener("click", async () => {
    await fetch("/api/stop", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: "{}" });
  });
})();
</script>
</body>
</html>
"""


class ChatRoom:
    """Shared state between the HTTP handler and the conversation worker."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self._reset_locked()

    def _reset_locked(self) -> None:
        self.status = "idle"  # idle | running | done | stopped | error
        self.task = ""
        self.starter = ""
        self.responder = ""
        self.total_turns = 0
        self.current_speaker: str | None = None
        self.transcript: list[dict] = []
        self.pending_notes: list[str] = []
        self.stop_requested = False
        self.error: str | None = None
        self.output = ""
        self.agreement: dict[str, int] = {}

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "status": self.status,
                "task": self.task,
                "starter": self.starter,
                "responder": self.responder,
                "totalTurns": self.total_turns,
                "currentSpeaker": self.current_speaker,
                "transcript": list(self.transcript),
                "pendingNotes": list(self.pending_notes),
                "error": self.error,
                "output": self.output,
                "agreement": dict(self.agreement),
            }


def chat_worker(room: ChatRoom, config: dict) -> None:
    task = config["task"]
    starter = config["starter"]
    responder = config["responder"]
    total_turns = config["rounds"] * 2
    options = config["options"]
    output = Path(config["output"])

    transcript_tuples: list[tuple[str, str | None, str]] = []

    def conversation_sections() -> list[tuple[str, str]]:
        sections = []
        turn_no = 0
        for kind, who, text in transcript_tuples:
            if kind == "turn":
                turn_no += 1
                sections.append((f"Turn {turn_no} — {str(who).title()}", text))
            else:
                sections.append((f"Human Note after Turn {turn_no}", text))
        return sections

    def checkpoint(status: str) -> None:
        if transcript_tuples:
            save_report(
                output,
                mode="converse",
                task=task,
                sections=conversation_sections(),
                auth_summary=(
                    f"Mode: chat room; starter: {starter}; responder: {responder}; "
                    f"status: {status}. Both agents run without tools in an "
                    "isolated temporary directory."
                ),
            )

    try:
        participants = (starter, responder)
        ensure_commands_exist(participants)
        ensure_no_usage_based_environment()
        if "codex" in participants:
            verify_codex_subscription_auth()
        if "claude" in participants:
            verify_claude_subscription_auth()

        stopped = False
        both_passed = False
        prev_pass = False
        with tempfile.TemporaryDirectory(prefix="debate-room-") as tmp:
            work_dir = Path(tmp)
            for turn_no in range(1, total_turns + 1):
                with room.lock:
                    if room.stop_requested:
                        stopped = True
                        break
                    notes = list(room.pending_notes)
                    room.pending_notes.clear()
                for note in notes:
                    transcript_tuples.append(("note", None, note))
                    with room.lock:
                        room.transcript.append(
                            {"kind": "note", "speaker": "you", "text": note}
                        )

                speaker = starter if turn_no % 2 == 1 else responder
                listener = responder if speaker == starter else starter
                with room.lock:
                    room.current_speaker = speaker
                message = run_agent(
                    speaker,
                    conversation_prompt(
                        task, transcript_tuples, speaker, listener,
                        turn_no, total_turns, turn_no > total_turns - 2,
                        max_words=config["max_words"],
                    ),
                    work_dir,
                    options,
                )
                is_pass = bool(PASS_RE.match(message))
                if is_pass:
                    message = "PASS"
                transcript_tuples.append(("turn", speaker, message))
                match = None if is_pass else AGREEMENT_RE.search(message)
                with room.lock:
                    room.transcript.append(
                        {"kind": "turn", "speaker": speaker, "text": message,
                         "turn": turn_no, "pass": is_pass}
                    )
                    if match:
                        room.agreement[speaker] = min(10, int(match.group(1)))
                    room.current_speaker = None
                checkpoint(f"turn {turn_no} of {total_turns} complete")

                if is_pass and prev_pass:
                    both_passed = True
                    break
                prev_pass = is_pass

        with room.lock:
            room.status = "stopped" if stopped else "done"
            room.current_speaker = None
        if stopped:
            checkpoint("ended by user")
        elif both_passed:
            checkpoint("ended early — both agents passed")
        else:
            checkpoint("complete")
    except Exception as exc:  # surface everything to the page
        with room.lock:
            room.status = "error"
            room.error = str(exc)
            room.current_speaker = None


class ChatRoomHandler(BaseHTTPRequestHandler):
    room: ChatRoom

    def log_message(self, *_args) -> None:
        pass

    def _send_json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object.")
        return payload

    def do_GET(self) -> None:
        if self.path == "/":
            body = CHAT_PAGE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/state":
            self._send_json(self.room.snapshot())
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        try:
            payload = self._read_json()
        except (ValueError, json.JSONDecodeError):
            self._send_json({"error": "invalid JSON body"}, 400)
            return

        if self.path == "/api/start":
            self._handle_start(payload)
        elif self.path == "/api/note":
            text = str(payload.get("text", "")).strip()
            if not text:
                self._send_json({"error": "empty note"}, 400)
                return
            with self.room.lock:
                if self.room.status != "running":
                    self._send_json({"error": "no conversation is running"}, 409)
                    return
                self.room.pending_notes.append(text)
            self._send_json({"ok": True})
        elif self.path == "/api/stop":
            with self.room.lock:
                self.room.stop_requested = True
            self._send_json({"ok": True})
        else:
            self._send_json({"error": "not found"}, 404)

    def _handle_start(self, payload: dict) -> None:
        task = str(payload.get("task", "")).strip()
        starter = str(payload.get("starter", "codex"))
        responder = str(payload.get("responder", "")) or default_partner(starter)
        models = payload.get("models") or {}
        efforts = payload.get("efforts") or {}
        try:
            rounds = int(payload.get("rounds", CONVERSE_DEFAULT_ROUNDS))
        except (TypeError, ValueError):
            rounds = 0

        if not task:
            self._send_json({"error": "enter a topic first"}, 400)
            return
        if starter not in AGENT_NAMES or responder not in AGENT_NAMES:
            self._send_json({"error": "unknown agent"}, 400)
            return
        if starter == responder:
            self._send_json({"error": "pick two different agents"}, 400)
            return
        if not 1 <= rounds <= MAX_CONVERSE_ROUNDS:
            self._send_json(
                {"error": f"rounds must be between 1 and {MAX_CONVERSE_ROUNDS}"},
                400,
            )
            return
        try:
            max_words = int(payload.get("maxWords", CONVERSE_DEFAULT_MAX_WORDS))
        except (TypeError, ValueError):
            max_words = 0
        if not CONVERSE_WORD_RANGE[0] <= max_words <= CONVERSE_WORD_RANGE[1]:
            self._send_json(
                {"error": "words per turn must be between "
                 f"{CONVERSE_WORD_RANGE[0]} and {CONVERSE_WORD_RANGE[1]}"},
                400,
            )
            return
        effort_levels = {
            "codex": CODEX_EFFORT_LEVELS, "claude": CLAUDE_EFFORT_LEVELS, "grok": (),
        }
        options: dict[str, dict[str, str | None]] = {}
        for agent in AGENT_NAMES:
            model = str(models.get(agent, "") or "").strip() or None
            effort = str(efforts.get(agent, "") or "").strip() or None
            if effort and effort not in effort_levels[agent]:
                self._send_json({"error": f"invalid effort for {agent}"}, 400)
                return
            options[agent] = {"model": model, "effort": effort}

        with self.room.lock:
            if self.room.status == "running":
                self._send_json({"error": "a conversation is already running"}, 409)
                return
            self.room._reset_locked()
            self.room.status = "running"
            self.room.task = task
            self.room.starter = starter
            self.room.responder = responder
            self.room.total_turns = rounds * 2
            output = str(default_output_path("converse").resolve())
            self.room.output = output

        config = {
            "task": task, "starter": starter, "responder": responder,
            "rounds": rounds, "options": options, "output": output,
            "max_words": max_words,
        }
        thread = threading.Thread(
            target=chat_worker, args=(self.room, config), daemon=True
        )
        self.room.thread = thread
        thread.start()
        self._send_json({"ok": True})


def run_chat_server(port: int, *, open_browser: bool = True) -> int:
    room = ChatRoom()
    handler = type("BoundChatRoomHandler", (ChatRoomHandler,), {"room": room})
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError as exc:
        raise DebateError(
            f"Could not bind 127.0.0.1:{port} ({exc}). "
            "Pass a different --port."
        ) from exc

    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"Chat room running at {url}")
    print("Conversations are still saved as timestamped Markdown files here.")
    print("Press Ctrl+C to stop the server.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        httpd.server_close()
    return 0


def add_agent_option_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--codex-model",
        help="Override the Codex model (passed to `codex exec -m`).",
    )
    parser.add_argument(
        "--codex-effort",
        choices=CODEX_EFFORT_LEVELS,
        help="Codex reasoning effort (sets model_reasoning_effort).",
    )
    parser.add_argument(
        "--claude-model",
        help="Override the Claude model (passed to `claude --model`).",
    )
    parser.add_argument(
        "--claude-effort",
        choices=CLAUDE_EFFORT_LEVELS,
        help="Claude reasoning effort (passed to `claude --effort`).",
    )
    parser.add_argument(
        "--grok-model",
        help="Override the Grok model (passed to `grok -m`; e.g. "
        + ", ".join(GROK_MODEL_EXAMPLES)
        + "). Grok Build documents no effort control.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=CALL_TIMEOUT,
        help=f"Seconds allowed per model call. Default: {CALL_TIMEOUT}.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a low-consumption Codex + Claude debate."
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    real = subparsers.add_parser(
        "real",
        help="Three calls: proposal, critique, final synthesis.",
    )
    real.add_argument(
        "task",
        nargs="*",
        help="Task text. Quote it when it contains spaces.",
    )
    real.add_argument(
        "--task-file",
        help="Read the task from a UTF-8 text or Markdown file.",
    )
    real.add_argument(
        "--primary",
        choices=AGENT_NAMES,
        default="codex",
        help="Agent that proposes and finalizes. Default: codex.",
    )
    real.add_argument(
        "--reviewer",
        choices=AGENT_NAMES,
        help="Agent that critiques. Default: claude, or codex when Claude is primary.",
    )
    real.add_argument(
        "--output",
        help="Output Markdown path. Default: timestamped file in current folder.",
    )
    real.add_argument(
        "--resume-from",
        help="Existing real-mode report to continue. Only the missing stages "
        "run; the file is updated in place unless --output is given.",
    )
    add_agent_option_arguments(real)

    converse = subparsers.add_parser(
        "converse",
        help="Live back-and-forth conversation between Codex and Claude, "
        "printed turn by turn.",
    )
    converse.add_argument(
        "task",
        nargs="*",
        help="Topic text. Quote it when it contains spaces.",
    )
    converse.add_argument(
        "--task-file",
        help="Read the topic from a UTF-8 text or Markdown file.",
    )
    converse.add_argument(
        "--starter",
        choices=AGENT_NAMES,
        default="codex",
        help="Agent that speaks first. Default: codex.",
    )
    converse.add_argument(
        "--responder",
        choices=AGENT_NAMES,
        help="The other participant. Default: claude, or codex when Claude starts.",
    )
    converse.add_argument(
        "--rounds",
        type=int,
        default=CONVERSE_DEFAULT_ROUNDS,
        help="Full exchanges — each agent speaks once per round (2 calls). "
        f"Default: {CONVERSE_DEFAULT_ROUNDS}, maximum: {MAX_CONVERSE_ROUNDS}.",
    )
    converse.add_argument(
        "--max-words",
        type=int,
        default=CONVERSE_DEFAULT_MAX_WORDS,
        help="Word cap per conversation turn "
        f"({CONVERSE_WORD_RANGE[0]}–{CONVERSE_WORD_RANGE[1]}). "
        f"Default: {CONVERSE_DEFAULT_MAX_WORDS}.",
    )
    converse.add_argument(
        "--interactive",
        action="store_true",
        help="Pause after each turn so you can leave a note both agents see "
        "(Enter to continue, q to end the conversation early).",
    )
    converse.add_argument(
        "--output",
        help="Output Markdown path. Default: timestamped file in current folder.",
    )
    converse.add_argument(
        "--resume-from",
        help="Existing conversation report to continue. Combine with a larger "
        "--rounds to extend a finished conversation.",
    )
    add_agent_option_arguments(converse)

    simulate = subparsers.add_parser(
        "simulate",
        help="One call: one model simulates Advocate, Skeptic, and Moderator.",
    )
    simulate.add_argument(
        "task",
        nargs="*",
        help="Task text. Quote it when it contains spaces.",
    )
    simulate.add_argument(
        "--task-file",
        help="Read the task from a UTF-8 text or Markdown file.",
    )
    simulate.add_argument(
        "--agent",
        choices=AGENT_NAMES,
        default="codex",
        help="Agent used for the simulation. Default: codex.",
    )
    simulate.add_argument(
        "--output",
        help="Output Markdown path. Default: timestamped file in current folder.",
    )
    add_agent_option_arguments(simulate)

    serve = subparsers.add_parser(
        "serve",
        help="Open the conversation as a chat room in your browser "
        "(local-only server on 127.0.0.1).",
    )
    serve.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port for the local chat-room server. Default: 8765.",
    )
    serve.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open the browser automatically.",
    )

    return parser


def main() -> int:
    global CALL_TIMEOUT
    argv = sys.argv[1:]
    if not argv and sys.stdin.isatty():
        try:
            wizard_argv = run_wizard()
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.", file=sys.stderr)
            return 130
        if wizard_argv is None:
            return 0
        argv = wizard_argv

    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        timeout = getattr(args, "timeout", None)
        if timeout is not None:
            if timeout < 30:
                raise DebateError("--timeout must be at least 30 seconds.")
            CALL_TIMEOUT = timeout

        if args.mode == "serve":
            ensure_no_usage_based_environment()
            return run_chat_server(args.port, open_browser=not args.no_open)

        resumed_stages: dict[str, str] = {}
        resumed_transcript: list[tuple[str, str | None, str]] = []
        partner: str | None = None

        if getattr(args, "resume_from", None):
            if args.task or args.task_file:
                raise DebateError(
                    "Do not combine --resume-from with a new task; "
                    "the task is read from the resume file."
                )
            resume_path = Path(args.resume_from).expanduser()
            if args.mode == "real":
                task, resumed_lead, resumed_partner, resumed_stages = (
                    load_resume_state(resume_path)
                )
                lead = resumed_lead or args.primary
                partner = resumed_partner or args.reviewer or default_partner(lead)
            else:
                task, resumed_lead, resumed_partner, resumed_transcript = (
                    load_conversation_state(resume_path)
                )
                lead = resumed_lead or args.starter
                partner = resumed_partner or args.responder or default_partner(lead)
            output = Path(args.output) if args.output else resume_path
        else:
            task = resolve_task(args.task, args.task_file)
            if args.mode == "real":
                lead = args.primary
                partner = args.reviewer or default_partner(lead)
            elif args.mode == "converse":
                lead = args.starter
                partner = args.responder or default_partner(lead)
            else:
                lead = args.agent
            output = Path(args.output) if args.output else default_output_path(args.mode)

        if partner is not None and lead == partner:
            raise DebateError(
                "Choose two different agents; "
                f"{lead} cannot debate with itself in this mode."
            )

        if resumed_stages.get(STAGE_FINAL):
            print(f"Nothing to do: {output} already contains a final decision.")
            return 0

        if args.mode == "converse":
            if not 1 <= args.rounds <= MAX_CONVERSE_ROUNDS:
                raise DebateError(
                    f"--rounds must be between 1 and {MAX_CONVERSE_ROUNDS} "
                    f"(hard cap: {MAX_CONVERSE_ROUNDS * 2} automated calls per run)."
                )
            if not CONVERSE_WORD_RANGE[0] <= args.max_words <= CONVERSE_WORD_RANGE[1]:
                raise DebateError(
                    "--max-words must be between "
                    f"{CONVERSE_WORD_RANGE[0]} and {CONVERSE_WORD_RANGE[1]}."
                )
            total_turns = args.rounds * 2
            turns_done = sum(1 for kind, _, _ in resumed_transcript if kind == "turn")
            if turns_done >= total_turns:
                print(
                    f"Nothing to do: the conversation already has {turns_done} "
                    "turns. Pass a larger --rounds to extend it."
                )
                return 0

        participants = (lead,) + ((partner,) if partner else ())
        ensure_commands_exist(participants)
        ensure_no_usage_based_environment()

        auth_lines = []
        if "codex" in participants:
            auth_lines.append(f"Codex: {verify_codex_subscription_auth()}")
        if "claude" in participants:
            claude_status = verify_claude_subscription_auth()
            auth_lines.append(
                "Claude: "
                f"authMethod={claude_status.get('authMethod')}, "
                f"subscriptionType={claude_status.get('subscriptionType', 'unknown')}"
            )
        if "grok" in participants:
            auth_lines.append(verify_grok_subscription_auth())

        print("Authentication checks passed.")
        for line in auth_lines:
            print(line)
        print(
            "Billing warning: this script blocks API-key/provider routes but cannot "
            "disable account-level purchased usage credits."
        )

        options = agent_options(args)

        with tempfile.TemporaryDirectory(prefix="debate-room-") as tmp:
            work_dir = Path(tmp)

            if args.mode == "converse":
                starter = lead
                responder = partner
                total_turns = args.rounds * 2
                transcript = list(resumed_transcript)

                agreement: dict[str, int] = {}
                prev_pass = False
                for kind, who, text in transcript:
                    if kind == "turn":
                        prev_pass = bool(PASS_RE.match(text))
                        match = AGREEMENT_RE.search(text)
                        if match:
                            agreement[str(who)] = min(10, int(match.group(1)))

                def agreement_summary() -> str:
                    if not agreement:
                        return ""
                    scores = ", ".join(
                        f"{name} {score}/10" for name, score in agreement.items()
                    )
                    return f" Latest agreement — {scores}."

                def speaker_for(turn_no: int) -> str:
                    return starter if turn_no % 2 == 1 else responder

                def turns_completed() -> int:
                    return sum(1 for kind, _, _ in transcript if kind == "turn")

                def conversation_sections() -> list[tuple[str, str]]:
                    sections = []
                    turn_no = 0
                    for kind, who, text in transcript:
                        if kind == "turn":
                            turn_no += 1
                            sections.append((f"Turn {turn_no} — {str(who).title()}", text))
                        else:
                            sections.append((f"Human Note after Turn {turn_no}", text))
                    return sections

                def checkpoint_conversation(status: str) -> None:
                    save_report(
                        output,
                        mode="converse",
                        task=task,
                        sections=conversation_sections(),
                        auth_summary=(
                            f"Mode: converse; starter: {starter}; rounds: {args.rounds}; "
                            f"status: {status}. Both agents run without tools in an "
                            "isolated temporary directory." + agreement_summary()
                        ),
                    )

                done = turns_completed()
                if done:
                    print(f"Resuming after turn {done} of {total_turns}.")

                try:
                    remaining = [
                        speaker_for(n) for n in range(done + 1, total_turns + 1)
                    ]
                    validated = {remaining[0]}
                    for agent_name in remaining[1:]:
                        if agent_name in validated:
                            continue
                        validated.add(agent_name)
                        if not options[agent_name]["model"]:
                            continue
                        print(
                            f"Preflight: verifying the {agent_name.title()} model "
                            f"{options[agent_name]['model']!r} with a minimal call..."
                        )
                        try:
                            run_agent(
                                agent_name,
                                "Reply with the single word OK.",
                                work_dir,
                                options,
                            )
                        except DebateError as probe_exc:
                            raise DebateError(
                                f"The configured {agent_name.title()} model failed "
                                "its preflight check, so the conversation was not "
                                f"started:\n{probe_exc}"
                            ) from probe_exc

                    ended_early = False
                    for turn_no in range(done + 1, total_turns + 1):
                        speaker = speaker_for(turn_no)
                        listener = responder if speaker == starter else starter
                        final_round = turn_no > total_turns - 2
                        print(f"\n─── {speaker.title()} — turn {turn_no} of {total_turns} ───")
                        message = run_agent(
                            speaker,
                            conversation_prompt(
                                task, transcript, speaker, listener,
                                turn_no, total_turns, final_round,
                                max_words=args.max_words,
                            ),
                            work_dir,
                            options,
                        )
                        is_pass = bool(PASS_RE.match(message))
                        if is_pass:
                            message = "PASS"
                            print("(passed — nothing new to add)")
                        else:
                            print(message)
                            match = AGREEMENT_RE.search(message)
                            if match:
                                agreement[speaker] = min(10, int(match.group(1)))
                        transcript.append(("turn", speaker, message))
                        checkpoint_conversation(
                            f"turn {turn_no} of {total_turns} complete"
                        )

                        if is_pass and prev_pass:
                            print(
                                "Both agents passed consecutively — ending the "
                                "conversation early."
                            )
                            ended_early = True
                            checkpoint_conversation(
                                f"ended early after turn {turn_no} — "
                                "both agents passed"
                            )
                            break
                        prev_pass = is_pass

                        if args.interactive and turn_no < total_turns and sys.stdin.isatty():
                            note = input(
                                "\nNote for both agents (Enter to continue, q to end): "
                            ).strip()
                            if note.lower() == "q":
                                ended_early = True
                                checkpoint_conversation(
                                    f"ended by user after turn {turn_no}"
                                )
                                break
                            if note:
                                transcript.append(("note", None, note))
                                checkpoint_conversation(
                                    f"turn {turn_no} of {total_turns} complete; note added"
                                )

                    if not ended_early:
                        checkpoint_conversation("complete")
                    if agreement:
                        print(
                            "\nAgreement — "
                            + ", ".join(
                                f"{name}: {score}/10"
                                for name, score in agreement.items()
                            )
                        )
                except DebateError as exc:
                    if turns_completed() > 0:
                        raise DebateError(
                            f"{exc}\n"
                            f"Partial conversation was saved to: {output}\n"
                            f'Resume with: python debate_room.py converse --resume-from "{output}"'
                        ) from exc
                    raise
            elif args.mode == "real":
                primary = lead
                reviewer = partner

                initial = resumed_stages.get(STAGE_PROPOSAL)
                critique = resumed_stages.get(STAGE_CRITIQUE)
                final = None

                def report_sections() -> list[tuple[str, str]]:
                    sections = []
                    if initial:
                        sections.append((f"{STAGE_PROPOSAL} — {primary.title()}", initial))
                    if critique:
                        sections.append((f"{STAGE_CRITIQUE} — {reviewer.title()}", critique))
                    if final:
                        sections.append((f"{STAGE_FINAL} — {primary.title()}", final))
                    return sections

                def checkpoint(status: str) -> None:
                    save_report(
                        output,
                        mode="real",
                        task=task,
                        sections=report_sections(),
                        auth_summary=(
                            f"Mode: real; primary: {primary}; reviewer: {reviewer}; "
                            f"status: {status}. Both agents run without tools in an "
                            "isolated temporary directory."
                        ),
                    )

                try:
                    # A typo in a later agent's model name would otherwise
                    # surface only after earlier stages already spent quota.
                    # The first caller needs no probe: an invalid model fails
                    # that call before anything is generated.
                    call_order = []
                    if initial is None:
                        call_order.append(primary)
                    if critique is None:
                        call_order.append(reviewer)
                    call_order.append(primary)

                    validated = {call_order[0]}
                    for agent in call_order[1:]:
                        if agent in validated:
                            continue
                        validated.add(agent)
                        if not options[agent]["model"]:
                            continue
                        print(
                            f"Preflight: verifying the {agent.title()} model "
                            f"{options[agent]['model']!r} with a minimal call..."
                        )
                        try:
                            run_agent(
                                agent,
                                "Reply with the single word OK.",
                                work_dir,
                                options,
                            )
                        except DebateError as probe_exc:
                            raise DebateError(
                                f"The configured {agent.title()} model failed its "
                                "preflight check, so the debate was not started:\n"
                                f"{probe_exc}"
                            ) from probe_exc

                    if initial is None:
                        print(f"[1/3] {primary.title()} is drafting the proposal...")
                        initial = run_agent(primary, proposal_prompt(task), work_dir, options)
                        checkpoint("proposal complete (1/3)")
                    else:
                        print("[1/3] Reusing the proposal from the resume file.")

                    if critique is None:
                        print(f"[2/3] {reviewer.title()} is reviewing the proposal...")
                        critique = run_agent(
                            reviewer,
                            critique_prompt(task, initial, primary),
                            work_dir,
                            options,
                        )
                        checkpoint("critique complete (2/3)")
                    else:
                        print("[2/3] Reusing the critique from the resume file.")

                    print(f"[3/3] {primary.title()} is producing the final decision...")
                    final = run_agent(
                        primary,
                        final_prompt(task, initial, critique, primary, reviewer),
                        work_dir,
                        options,
                    )
                    checkpoint("complete (3/3)")
                except DebateError as exc:
                    if initial is not None and final is None:
                        raise DebateError(
                            f"{exc}\n"
                            f"Partial progress was saved to: {output}\n"
                            f'Resume with: python debate_room.py real --resume-from "{output}"'
                        ) from exc
                    raise
            else:
                agent = args.agent
                print(f"[1/1] {agent.title()} is running the simulated debate...")
                result = run_agent(agent, simulation_prompt(task), work_dir, options)

                save_report(
                    output,
                    mode="simulate",
                    task=task,
                    sections=[(f"Simulated Debate — {agent.title()}", result)],
                    auth_summary=(
                        f"Mode: simulated; calls: 1; agent: {agent}. "
                        "The agent ran without tools in an isolated temporary directory."
                    ),
                )

        print(f"Saved: {output.resolve()}")
        return 0

    except DebateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
