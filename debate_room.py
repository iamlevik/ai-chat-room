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
from urllib.parse import parse_qs, urlparse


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

# "minimal" is not supported on gpt-5.6-sol (the common Codex default), so it
# is deliberately not offered.
CODEX_EFFORT_LEVELS = ("low", "medium", "high")
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_MODEL_ALIASES = ("fable", "opus", "sonnet", "haiku")

# Verified locally (from ~/.codex/config.toml); run /model inside interactive
# `codex` to see everything your ChatGPT plan offers.
CODEX_MODEL_EXAMPLES = ("gpt-5.6-sol",)
# From Grok Build docs as of July 2026; not verified on this machine.
GROK_MODEL_EXAMPLES = ("grok-build-0.1", "grok-4.3")

FORMAT_CHOICES = ("free", "oxford", "socratic", "steelman")

PERSONA_PRESETS = (
    "Ruthless pragmatist — ship fast, cut scope, hates gold-plating",
    "Cautious auditor — risk-first, demands evidence for every claim",
    "Visionary architect — optimizes for where the system should be in five years",
    "Scrappy startup CTO — obsessed with cost and speed over polish",
    "Devil's advocate — argues the least popular defensible position",
)

CAST_PRESETS = {
    "classic": ("Advocate", "Skeptic", "Moderator"),
    "product": ("Product Manager", "Staff Engineer", "CFO"),
    "redteam": ("Red Team", "Blue Team", "Judge"),
}

STAGE_SECOND_CRITIQUE = "Second Critical Review"
STAGE_REBUTTAL = "Rebuttal"
STAGE_UPDATED_CRITIQUE = "Updated Critical Review"
STAGE_VERDICT = "Moderator Verdict"
STAGE_SIMULATED = "Simulated Debate"
STAGE_SECOND_OPINION = "Second Opinion"
EXTENDED_STAGE_TITLES = (
    STAGE_SECOND_CRITIQUE, STAGE_REBUTTAL, STAGE_UPDATED_CRITIQUE, STAGE_VERDICT,
    STAGE_SIMULATED, STAGE_SECOND_OPINION,
)

HISTORY_FILE_RE = re.compile(
    r"^debate-(real|converse|simulate)-\d{8}-\d{6}(-\d+)?\.md$"
)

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


def remaining_agent(a: str, b: str) -> str:
    return next(name for name in AGENT_NAMES if name not in (a, b))


def resolve_cast(args: argparse.Namespace) -> tuple[str, str, str]:
    if getattr(args, "cast_roles", None):
        roles = tuple(r.strip() for r in args.cast_roles.split(",") if r.strip())
        if len(roles) != 3:
            raise DebateError(
                '--cast-roles needs exactly three comma-separated roles, '
                'e.g. "Founder,Investor,Customer".'
            )
        return roles
    return CAST_PRESETS[getattr(args, "cast", "classic")]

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


def critique_prompt(
    task: str, proposal: str, primary_name: str, persona: str | None = None
) -> str:
    persona_block = ""
    if persona:
        persona_block = (
            f"\nYOUR PERSONA\n{persona}\n"
            "Stay in character throughout, but keep the critique substantive.\n"
        )
    return f"""You are the independent critical reviewer in a two-agent debate.
{persona_block}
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


def final_prompt(
    task: str,
    original: str,
    review: str,
    primary_name: str,
    reviewer_name: str,
    extra_sections: str = "",
) -> str:
    return f"""You are {primary_name}, responsible for the final decision after an
independent review by {reviewer_name}.

ORIGINAL TASK
{task}

YOUR ORIGINAL PROPOSAL
{original}

{reviewer_name.upper()} REVIEW
{review}
{extra_sections}
Produce the final recommendation. Where multiple reviews or a rebuttal
exchange appear above, reconcile all of them — note where reviewers disagreed
with each other and which position you adopted.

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


def simulation_prompt(
    task: str, cast: tuple[str, str, str] = CAST_PRESETS["classic"]
) -> str:
    advocate, skeptic, moderator = cast
    return f"""Analyze the task as a structured expert debate.

TASK
{task}

Simulate three participants:

1. {advocate.upper()}
Argues for the strongest practical solution from their perspective.

2. {skeptic.upper()}
Challenges assumptions, identifies failure scenarios and hidden costs, and
argues for a materially different approach where justified.

3. {moderator.upper()}
Evaluates both positions and makes the final decision.

Rules:
- Maximum 800 words for the entire response.
- {advocate} and {skeptic} must genuinely disagree on at least two material points.
- Do not create artificial disagreement over trivial details.
- Each side must present the strongest version of its position.
- Separate facts from assumptions.
- State what evidence would change the decision.
- {moderator} must not automatically choose a compromise.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Opening Position — {advocate}
## Opening Challenge — {skeptic}
## {advocate} Response
## {skeptic} Rebuttal
## {moderator} Evaluation
## Final Decision
## Recommended Plan
## Unresolved Questions
## Confidence
"""


def verdict_prompt(
    task: str,
    transcript: list[tuple[str, str | None, str]],
    judge: str,
    starter: str,
    responder: str,
    persona: str | None = None,
) -> str:
    persona_block = ""
    if persona:
        persona_block = (
            f"\nYOUR PERSONA\n{persona}\n"
            "Stay in character throughout, but judge on substance.\n"
        )
    return f"""You are {judge.title()}, an impartial moderator. {starter.title()} and
{responder.title()} just finished the conversation below. Deliver your verdict.
{persona_block}
TOPIC
{task}

TRANSCRIPT
{render_transcript(transcript)}

Rules:
- Maximum 250 words.
- Judge the arguments as made in the transcript, not what could have been said.
- Do not split the difference out of politeness; if one side argued better, say so.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Ruling
## What {starter.title()} Got Right
## What {responder.title()} Got Right
## Final Recommendation
"""


def rebuttal_prompt(task: str, proposal: str, critique: str, primary_name: str,
                    reviewer_name: str) -> str:
    return f"""You are {primary_name.title()}. {reviewer_name.title()} just reviewed your proposal.
Respond to the critique before the final decision.

ORIGINAL TASK
{task}

YOUR PROPOSAL
{proposal}

{reviewer_name.upper()} CRITIQUE
{critique}

Rules:
- Maximum 300 words.
- Defend what deserves defending, concede what does not, and say which parts
  of the plan you are amending as a result.
- Do not simply restate the proposal.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Defended
## Conceded
## Amendments
"""


def updated_critique_prompt(task: str, proposal: str, critique: str,
                            rebuttal: str, primary_name: str) -> str:
    return f"""You are the independent critical reviewer. {primary_name.title()} has rebutted
your critique. Update your review in light of the rebuttal.

ORIGINAL TASK
{task}

PROPOSAL
{proposal}

YOUR ORIGINAL CRITIQUE
{critique}

{primary_name.upper()} REBUTTAL
{rebuttal}

Rules:
- Maximum 250 words.
- Withdraw objections the rebuttal genuinely answered; sharpen the ones it did not.
- Do not use tools, inspect files, execute commands, or browse.

Use exactly these headings:

## Withdrawn Objections
## Standing Objections
## Agreement Score
## Confidence

Under "Agreement Score", give a single line "N/10" with one justifying sentence.
"""


def render_transcript(transcript: list[tuple[str, str | None, str]]) -> str:
    if not transcript:
        return "(No messages yet — you open the conversation.)"
    parts = []
    for kind, speaker, text in transcript:
        label = "Human observer" if kind == "note" else str(speaker).title()
        parts.append(f"{label}:\n{text}")
    return "\n\n".join(parts)


def format_rules(fmt: str, turn_no: int, total_turns: int, is_starter: bool) -> str:
    if fmt == "oxford":
        if turn_no <= 2:
            return (
                "\n- Oxford format — opening statement: present your strongest "
                "case; do not address the other side's points yet."
            )
        if turn_no > total_turns - 2:
            return (
                "\n- Oxford format — closing statement: summarize your case and "
                "the single strongest reason you should prevail. No new arguments."
            )
        return (
            "\n- Oxford format — rebuttal: attack the weakest load-bearing point "
            "in the other side's last statement."
        )
    if fmt == "socratic":
        if is_starter:
            return (
                "\n- Socratic format: you hold the position; answer the questions "
                "directly, conceding wherever a question exposes a real gap."
            )
        if turn_no > total_turns - 2:
            return (
                "\n- Socratic format — final turn: state what the questioning "
                "revealed — which parts of the position survived and which did not."
            )
        return (
            "\n- Socratic format: you may ONLY ask probing questions — no "
            "assertions of your own. Ask at most two, aimed at the weakest "
            "assumption (this overrides the one-question rule)."
        )
    if fmt == "steelman":
        if turn_no <= total_turns // 2:
            return (
                "\n- Steelman format — first half: argue your own genuine position."
            )
        return (
            "\n- Steelman format — second half: now argue the OPPOSITE of the "
            "position you took earlier, as convincingly as you can."
        )
    return ""


def conversation_prompt(
    task: str,
    transcript: list[tuple[str, str | None, str]],
    speaker: str,
    listener: str,
    turn_no: int,
    total_turns: int,
    final_round: bool,
    max_words: int = CONVERSE_DEFAULT_MAX_WORDS,
    persona: str | None = None,
    fmt: str = "free",
    is_starter: bool = True,
) -> str:
    closing = ""
    if final_round:
        closing = (
            "\n- This is the final round: say where you have landed, name what "
            "you both agree on, and be explicit about any remaining "
            "disagreement before closing."
        )
    closing += format_rules(fmt, turn_no, total_turns, is_starter)
    persona_block = ""
    if persona:
        persona_block = (
            f"\nYOUR PERSONA\n{persona}\n"
            "Stay in character throughout, but keep every argument substantive.\n"
        )
    return f"""You are {speaker.title()}, in a frank working conversation with {listener.title()},
another AI engineer. A human observer may occasionally leave a note you should
take into account.
{persona_block}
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
            + EXTENDED_STAGE_TITLES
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

    for title in sections:
        if any(title.startswith(f"{stage} — ") for stage in
               (STAGE_SECOND_CRITIQUE, STAGE_REBUTTAL, STAGE_UPDATED_CRITIQUE)):
            raise DebateError(
                "This report came from an extended debate (tribunal or "
                "rebuttal); extended debates are not resumable."
            )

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


def conversation_settings_line(config: dict) -> str:
    """Machine-readable settings appended to a conversation report's
    Execution section, so any saved chat can later be continued faithfully."""
    payload = {
        "starter": config.get("starter"),
        "responder": config.get("responder"),
        "max_words": config.get("max_words", CONVERSE_DEFAULT_MAX_WORDS),
        "format": config.get("format", "free"),
        "personas": config.get("personas") or {},
        "verdict_agent": config.get("verdict_agent"),
        "judge_persona": config.get("judge_persona"),
        "options": config.get("options"),
    }
    return "\n\nSettings: " + json.dumps(payload, sort_keys=True)


def load_conversation_settings(path: Path) -> dict:
    """Recover the settings line from a saved report; {} for older files."""
    sections = parse_report_sections(path)
    match = re.search(r"Settings: (\{.*\})", sections.get("Execution", ""))
    if not match:
        return {}
    try:
        settings = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return settings if isinstance(settings, dict) else {}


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
    # Same-second starts must not overwrite each other's history.
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = Path.cwd() / f"debate-{mode}-{timestamp}.md"
    counter = 2
    while path.exists():
        path = Path.cwd() / f"debate-{mode}-{timestamp}-{counter}.md"
        counter += 1
    return path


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


def prompt_persona(agent: str, role: str) -> str | None:
    options: list[tuple[str | None, str]] = [(None, "No persona")]
    options.extend((preset, preset) for preset in PERSONA_PRESETS)
    options.append(("__custom__", "Custom (type your own)"))
    choice = prompt_choice(f"{agent.title()} ({role}) — persona:", options)
    if choice != "__custom__":
        return choice
    while True:
        text = input("Persona: ").strip()
        if text:
            return text
        print("Describe the persona, or Ctrl+C to cancel.")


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
        extra = prompt_choice(
            "Extras:",
            [
                (None, "Standard — 3 calls"),
                ("tribunal", "Tribunal — second independent critique (+1 call)"),
                ("rebuttal", "Rebuttal exchange (+2 calls)"),
            ],
        )
        if extra == "tribunal":
            judge = prompt_agent(
                "Tribunal judge (second reviewer; any agent except the primary):",
                exclude=lead,
            )
            argv += ["--second-reviewer", judge]
            judge_persona = prompt_persona(judge, "judge")
            if judge_persona:
                argv += ["--judge-persona", judge_persona]
        elif extra == "rebuttal":
            argv.append("--rebuttal")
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
        fmt = prompt_choice(
            "Format:",
            [
                (None, "Free flow"),
                ("oxford", "Oxford — openings, rebuttals, closings"),
                ("socratic", "Socratic — responder only asks questions"),
                ("steelman", "Steelman — swap positions halfway"),
            ],
        )
        if fmt:
            argv += ["--format", fmt]
        if prompt_choice(
            "Moderator verdict by the third agent after the last turn (+1 call)?",
            [(None, "No"), ("--verdict", "Yes")],
        ):
            argv.append("--verdict")
        agents = (lead, responder)
    else:
        lead = prompt_agent("Agent to run the simulation:")
        argv += ["--agent", lead]
        cast = prompt_choice(
            "Cast:",
            [
                (None, "Advocate / Skeptic / Moderator"),
                ("product", "Product Manager / Staff Engineer / CFO"),
                ("redteam", "Red Team / Blue Team / Judge"),
            ],
        )
        if cast:
            argv += ["--cast", cast]
        if prompt_choice(
            "Second opinion from the other vendor (+1 call)?",
            [(None, "No"), ("--second-opinion", "Yes")],
        ):
            argv.append("--second-opinion")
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
        if mode == "converse":
            persona = prompt_persona(agent, role)
            if persona:
                flag = ("--starter-persona" if agent == lead
                        else "--responder-persona")
                argv += [flag, persona]

    argv += prompt_task()

    command = shlex.join(["python", "debate_room.py", *argv])
    print("\nEquivalent command (runs the same debate without the wizard):")
    print(f"  {command}")
    raw = input("Run it now? [Y/n] ").strip().lower()
    if raw in ("", "y", "yes"):
        return argv
    print("Not running. Copy the command above when you are ready.")
    return None


CHAT_PAGE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Debate Room — Live Chat Room</title>
<style>
  :root {
    --bg: #eef0f4; --panel: #ffffff; --panel-2: #f7f8fa;
    --text: #191c20; --muted: #6b7280; --border: #e3e6eb;
    --accent: #3b6ff0; --accent-2: #2554d0; --on-accent: #ffffff;
    --codex: #0f9d78; --claude: #d9714e; --grok: #7c5cf0;
    --bubble-left: #ffffff; --bubble-right: #3b6ff0;
    --on-bubble-right: #ffffff; --note-bg: #fdf3d7; --note-text: #6b5518;
    --ok: #14934d; --err: #cc3b3b; --shadow: 0 1px 3px rgba(16,20,28,.08),
      0 8px 24px rgba(16,20,28,.06);
    --radius: 16px;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #101216; --panel: #191d24; --panel-2: #14171d;
      --text: #e9ebef; --muted: #98a1ad; --border: #2a2f38;
      --accent: #6b93ff; --accent-2: #8badff; --on-accent: #0e1320;
      --bubble-left: #21262f; --bubble-right: #32508f;
      --on-bubble-right: #e9ebef; --note-bg: #38321f; --note-text: #e6d495;
      --ok: #4cc38a; --err: #ef6b6b; --shadow: none;
    }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
      "Helvetica Neue", sans-serif;
    display: flex; flex-direction: column;
  }

  /* ── Header ─────────────────────────────────────────── */
  header {
    display: flex; align-items: center; gap: 0.9rem;
    padding: 0.65rem 1.1rem; background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 0.55rem; font-weight: 700; }
  .brand .logo {
    width: 28px; height: 28px; border-radius: 9px; display: grid;
    place-items: center; color: #fff; font-size: 15px;
    background: linear-gradient(135deg, var(--codex), var(--accent) 55%, var(--grok));
  }
  .pill {
    font-size: 0.75rem; font-weight: 600; padding: 0.22rem 0.65rem;
    border-radius: 99px; background: var(--panel-2); color: var(--muted);
    border: 1px solid var(--border); white-space: nowrap;
  }
  .pill.running { color: var(--accent); border-color: var(--accent); }
  .pill.done, .pill.stopped { color: var(--ok); border-color: var(--ok); }
  .pill.error { color: var(--err); border-color: var(--err); }
  #scores { display: flex; gap: 0.45rem; margin-left: auto; }
  .score {
    display: flex; align-items: center; gap: 0.4rem; font-size: 0.75rem;
    font-weight: 600; padding: 0.2rem 0.6rem 0.2rem 0.25rem;
    border: 1px solid var(--border); border-radius: 99px; background: var(--panel-2);
  }
  .score .bar {
    width: 42px; height: 5px; border-radius: 3px; background: var(--border);
    overflow: hidden;
  }
  .score .bar i { display: block; height: 100%; border-radius: 3px; }
  .av {
    width: 22px; height: 22px; border-radius: 50%; display: inline-grid;
    place-items: center; color: #fff; font-size: 11px; font-weight: 700;
    flex: none;
  }
  .av-codex { background: var(--codex); }
  .av-claude { background: var(--claude); }
  .av-grok { background: var(--grok); }
  button {
    font: inherit; font-weight: 600; border: 0; border-radius: 10px;
    padding: 0.45rem 1rem; cursor: pointer; background: var(--accent);
    color: var(--on-accent);
  }
  button:disabled { opacity: 0.45; cursor: default; }
  button.ghost {
    background: transparent; color: var(--muted); border: 1px solid var(--border);
  }
  button.danger { background: transparent; color: var(--err);
    border: 1px solid var(--err); }

  /* ── Main column ────────────────────────────────────── */
  main { flex: 1; overflow-y: auto; scroll-behavior: smooth; }
  .col { max-width: 760px; margin: 0 auto; padding: 1.1rem 1rem 1.4rem; }

  /* ── Setup card ─────────────────────────────────────── */
  #setup {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: var(--radius); box-shadow: var(--shadow);
    padding: 1.4rem 1.5rem 1.5rem;
  }
  #setup h2 { margin: 0 0 0.2rem; font-size: 1.15rem; }
  #setup .sub { color: var(--muted); font-size: 0.85rem; margin: 0 0 1rem; }
  label { display: block; font-size: 0.76rem; font-weight: 600;
    color: var(--muted); margin: 0.75rem 0 0.25rem; letter-spacing: 0.02em;
    text-transform: uppercase; }
  textarea, select, input[type=number], input[type=text] {
    width: 100%; font: inherit; color: var(--text); background: var(--panel-2);
    border: 1px solid var(--border); border-radius: 10px;
    padding: 0.55rem 0.7rem; outline: none;
  }
  textarea:focus, select:focus, input:focus { border-color: var(--accent); }
  textarea { min-height: 4.2rem; resize: vertical; }
  .duo { display: grid; grid-template-columns: 1fr auto 1fr; gap: 0.9rem;
    align-items: stretch; margin-top: 1rem; }
  @media (max-width: 620px) { .duo { grid-template-columns: 1fr; } }
  .side {
    border: 1px solid var(--border); border-radius: 12px; padding: 0.9rem 1rem;
    background: var(--panel-2);
  }
  .side .who { display: flex; align-items: center; gap: 0.5rem;
    font-weight: 700; margin-bottom: 0.2rem; }
  .side .who small { color: var(--muted); font-weight: 500; }
  .vs { display: grid; place-items: center; }
  #swap {
    background: var(--panel); color: var(--muted); border: 1px solid var(--border);
    border-radius: 50%; width: 40px; height: 40px; padding: 0; font-size: 17px;
  }
  .seg { display: flex; gap: 0.35rem; margin-top: 0.5rem; }
  .seg button {
    flex: 1; background: var(--panel); color: var(--muted);
    border: 1px solid var(--border); padding: 0.4rem 0; font-size: 0.85rem;
  }
  .seg button.on { color: var(--text); border-color: currentColor; }
  .seg button.on.codex { color: var(--codex); }
  .seg button.on.claude { color: var(--claude); }
  .seg button.on.grok { color: var(--grok); }
  .custom-model { margin-top: 0.4rem; display: none; }
  .custom-model.visible { display: block; }
  .opt-check { display: flex; align-items: center; gap: 0.45rem;
    margin-top: 0.4rem; font-size: 0.9rem; text-transform: none;
    letter-spacing: 0; color: var(--text); font-weight: 500; cursor: pointer; }
  .opt-check input { width: auto; }
  .mode-seg { margin: 0 0 0.9rem; }
  .mode-seg button { padding: 0.5rem 0; }
  .mode-seg button.on { color: var(--accent); border-color: var(--accent); }
  .stage-card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: var(--radius); box-shadow: var(--shadow);
    margin: 1rem 0; overflow: hidden;
  }
  .stage-card .head {
    display: flex; align-items: center; gap: 0.55rem;
    padding: 0.65rem 1rem; border-bottom: 1px solid var(--border);
    background: var(--panel-2); font-weight: 700;
  }
  .stage-card .head small { color: var(--muted); font-weight: 500;
    margin-left: auto; }
  .stage-card .stage-body {
    padding: 0.9rem 1.1rem; white-space: pre-wrap; word-break: break-word;
    font-size: 0.92rem;
  }
  .knobs { display: grid; grid-template-columns: 1fr 1fr; gap: 0.9rem; }
  #start { width: 100%; margin-top: 1.2rem; padding: 0.7rem;
    font-size: 1rem; border-radius: 12px; }
  #start:hover { background: var(--accent-2); }
  #start-error { color: var(--err); font-size: 0.85rem; margin-top: 0.5rem;
    text-align: center; }

  /* ── History sidebar ────────────────────────────────── */
  #shell { flex: 1; display: flex; min-height: 0; }
  #sidebar { width: 300px; flex: none; background: var(--panel);
    border-right: 1px solid var(--border); overflow-y: auto;
    display: flex; flex-direction: column; }
  .side-head { display: flex; align-items: center; gap: 0.5rem;
    padding: 0.75rem 1rem; font-weight: 700; font-size: 0.9rem;
    border-bottom: 1px solid var(--border); position: sticky; top: 0;
    background: var(--panel); z-index: 1; }
  .side-head button { padding: 0.22rem 0.6rem; font-size: 0.72rem; }
  .hist-item { padding: 0.7rem 1rem; border-bottom: 1px solid var(--border);
    cursor: pointer; position: relative; }
  .hist-item:hover { background: var(--panel-2); }
  .hist-item.active { background: var(--panel-2);
    box-shadow: inset 3px 0 0 var(--accent); }
  .hist-item .task { font-size: 0.85rem; line-height: 1.35;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden; margin-bottom: 0.3rem; padding-right: 1.3rem; }
  .hist-item .meta-row { display: flex; align-items: center; gap: 0.45rem;
    font-size: 0.68rem; color: var(--muted); }
  .mode-chip { font-size: 0.62rem; font-weight: 700; text-transform: uppercase;
    color: var(--accent); border: 1px solid var(--accent); border-radius: 99px;
    padding: 0.05rem 0.45rem; flex: none; }
  .hist-item .del { position: absolute; top: 0.5rem; right: 0.5rem;
    background: none; border: 0; color: var(--muted); font-size: 1rem;
    padding: 0.1rem 0.35rem; display: none; cursor: pointer; }
  .hist-item:hover .del { display: block; }
  .hist-item .del:hover { color: var(--err); }
  .hist-empty { padding: 1rem; color: var(--muted); font-size: 0.85rem; }
  @media (max-width: 760px) { #sidebar { position: absolute; z-index: 5;
    top: 0; bottom: 0; box-shadow: var(--shadow); } }

  /* ── Chat ───────────────────────────────────────────── */
  .topic-chip {
    margin: 0 auto 1rem; max-width: 88%; text-align: center;
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 12px; padding: 0.55rem 0.9rem; font-size: 0.85rem;
    color: var(--muted); box-shadow: var(--shadow);
  }
  .topic-chip b { color: var(--text); }
  .msg { display: flex; gap: 0.6rem; margin: 1rem 0; align-items: flex-end; }
  .msg.right { flex-direction: row-reverse; }
  .msg .av { width: 30px; height: 30px; font-size: 13px; margin-bottom: 2px; }
  .msg .body { max-width: 72%; }
  .meta { font-size: 0.72rem; color: var(--muted); margin: 0 0.25rem 0.2rem; }
  .msg.right .meta { text-align: right; }
  .bubble {
    padding: 0.65rem 0.9rem; border-radius: var(--radius);
    background: var(--bubble-left); border: 1px solid var(--border);
    box-shadow: var(--shadow); white-space: pre-wrap; word-break: break-word;
  }
  .msg.left .bubble { border-bottom-left-radius: 6px; }
  .msg.right .bubble {
    background: var(--bubble-right); color: var(--on-bubble-right);
    border-color: transparent; border-bottom-right-radius: 6px;
  }
  .bubble .agree {
    display: inline-block; margin-top: 0.5rem; font-size: 0.72rem;
    font-weight: 700; padding: 0.12rem 0.5rem; border-radius: 99px;
    background: rgba(127,127,127,0.15);
  }
  .bubble.passed { font-style: italic; opacity: 0.65; }
  .note-chip {
    margin: 0.9rem auto; max-width: 70%; text-align: center;
    background: var(--note-bg); color: var(--note-text); font-size: 0.85rem;
    border-radius: 12px; padding: 0.5rem 0.9rem;
  }
  .note-chip.queued { opacity: 0.55; }
  .dots span { display: inline-block; width: 6px; height: 6px; margin: 0 2px;
    border-radius: 50%; background: currentColor; opacity: 0.3;
    animation: blink 1.2s infinite; }
  .dots span:nth-child(2) { animation-delay: 0.2s; }
  .dots span:nth-child(3) { animation-delay: 0.4s; }
  @keyframes blink { 0%,80%,100%{opacity:0.25;} 40%{opacity:1;} }

  /* ── Composer ───────────────────────────────────────── */
  footer { background: var(--panel); border-top: 1px solid var(--border);
    padding: 0.7rem 1rem 0.6rem; }
  .composer { display: flex; gap: 0.55rem; max-width: 760px; margin: 0 auto; }
  .composer input {
    flex: 1; border-radius: 99px; padding: 0.6rem 1.1rem;
  }
  #send {
    width: 42px; height: 42px; border-radius: 50%; padding: 0; font-size: 17px;
    display: grid; place-items: center; flex: none;
  }
  #saved { max-width: 760px; margin: 0.45rem auto 0; font-size: 0.72rem;
    color: var(--muted); text-align: center; }
</style>
</head>
<body>
<header>
  <div class="brand"><span class="logo">⌁</span> Debate Room <span
    style="font-weight:400;color:var(--muted)">· Chat Room</span></div>
  <span class="pill" id="status">idle</span>
  <div id="scores"></div>
  <button id="history-btn" class="ghost">History</button>
  <button id="again" class="ghost">New chat</button>
  <button id="stop" class="danger" style="display:none">End</button>
</header>

<div id="shell">
<aside id="sidebar" style="display:none">
  <div class="side-head">
    History
    <span style="flex:1"></span>
    <button id="hist-delete-all" class="danger">Clear all</button>
  </div>
  <div id="hist-list"></div>
</aside>
<main id="main"><div class="col">
  <section id="setup">
    <h2>Start a debate</h2>
    <div class="seg mode-seg" id="mode-seg"></div>
    <p class="sub" id="mode-sub"></p>
    <label for="task">Topic</label>
    <textarea id="task"
      placeholder="Should we replace the Selenium suite with Playwright?"></textarea>
    <div class="duo">
      <div class="side" id="side-starter">
        <div class="who"><span class="av" id="starter-av">C</span>
          <span id="starter-name">Codex</span>
          <small id="starter-role">speaks first</small></div>
        <div class="seg" id="starter-seg"></div>
        <label>Model</label>
        <select id="starter-model"></select>
        <input type="text" id="starter-model-custom" class="custom-model"
          placeholder="model name">
        <label>Effort</label>
        <select id="starter-effort"></select>
        <div class="persona-field">
          <label>Persona (optional)</label>
          <select id="starter-persona-select"></select>
          <input type="text" id="starter-persona" class="custom-model"
            placeholder="describe the persona">
        </div>
      </div>
      <div class="vs" id="vs-col"><button id="swap" title="Swap sides">⇄</button></div>
      <div class="side" id="side-responder">
        <div class="who"><span class="av" id="responder-av">C</span>
          <span id="responder-name">Claude</span>
          <small id="responder-role">responds</small></div>
        <div class="seg" id="responder-seg"></div>
        <label>Model</label>
        <select id="responder-model"></select>
        <input type="text" id="responder-model-custom" class="custom-model"
          placeholder="model name">
        <label>Effort</label>
        <select id="responder-effort"></select>
        <div class="persona-field">
          <label>Persona (optional)</label>
          <select id="responder-persona-select"></select>
          <input type="text" id="responder-persona" class="custom-model"
            placeholder="describe the persona">
        </div>
      </div>
    </div>
    <div class="knobs" id="knobs">
      <div><label for="rounds">Rounds (2 calls each, max 12)</label>
        <input id="rounds" type="number" min="1" max="12" value="2"></div>
      <div><label for="maxwords">Words per turn (60–400)</label>
        <input id="maxwords" type="number" min="60" max="400" value="180"></div>
    </div>
    <div id="extras-converse">
      <div class="knobs">
        <div>
          <label for="format">Format</label>
          <select id="format">
            <option value="free">Free flow</option>
            <option value="oxford">Oxford — openings, rebuttals, closings</option>
            <option value="socratic">Socratic — responder only asks questions</option>
            <option value="steelman">Steelman — swap positions halfway</option>
          </select>
        </div>
        <div>
          <label>Moderator</label>
          <label class="opt-check">
            <input type="checkbox" id="verdict">
            <span>Verdict after the last turn (+1 call)</span>
          </label>
          <select id="verdict-judge-select" style="margin-top:0.35rem"></select>
        </div>
      </div>
    </div>
    <div id="extras-real" style="display:none">
      <label>Extras</label>
      <div class="seg" id="real-extras-seg"></div>
      <p class="hint" id="real-extras-hint"></p>
      <div class="knobs" id="tribunal-judge-row" style="display:none">
        <div>
          <label>Judge (second reviewer)</label>
          <select id="judge"></select>
        </div>
        <div>
          <label>Judge persona (optional)</label>
          <select id="judge-persona-select"></select>
          <input type="text" id="judge-persona" class="custom-model"
            placeholder="describe the persona">
        </div>
      </div>
    </div>
    <div id="extras-simulate" style="display:none">
      <div class="knobs">
        <div>
          <label for="cast">Cast</label>
          <select id="cast">
            <option value="classic">Advocate / Skeptic / Moderator</option>
            <option value="product">Product Manager / Staff Engineer / CFO</option>
            <option value="redteam">Red Team / Blue Team / Judge</option>
            <option value="__custom__">Custom…</option>
          </select>
          <input type="text" id="cast-custom" class="custom-model"
            placeholder="Founder, Investor, Customer">
        </div>
        <div>
          <label>Cross-check</label>
          <label class="opt-check">
            <input type="checkbox" id="second-opinion">
            <span>Second opinion from <b id="so-partner">Claude</b> (+1 call)</span>
          </label>
        </div>
      </div>
    </div>
    <button id="start">Start conversation</button>
    <div id="start-error"></div>
  </section>
  <section id="chat"></section>
</div></main>
</div>

<footer>
  <div class="composer" id="continue-bar" style="display:none">
    <input id="continue-note"
      placeholder="Optional: add your take before they resume…">
    <input id="continue-rounds" type="number" min="1" max="11" value="1"
      title="Extra rounds (each agent speaks once per round)"
      style="flex:none;width:4.6rem;border-radius:10px">
    <button id="continue-btn"
      style="width:auto;border-radius:10px;padding:0 1.1rem">Continue</button>
  </div>
  <div class="composer" id="note-bar">
    <input id="note" placeholder="Say something to both agents…" disabled>
    <button id="send" disabled>➤</button>
  </div>
  <div id="saved"></div>
</footer>

<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const AGENTS = ["codex", "claude", "grok"];
  const NAME = { codex: "Codex", claude: "Claude", grok: "Grok" };
  const MODELS = {
    codex: ["", "gpt-5.6-sol", "__custom__"],
    claude: ["", "fable", "opus", "sonnet", "haiku", "__custom__"],
    grok: ["", "grok-build-0.1", "grok-4.3", "__custom__"],
  };
  const MODEL_LABELS = { "": "CLI default", "__custom__": "Custom…" };
  const EFFORTS = {
    codex: ["", "low", "medium", "high"],
    claude: ["", "low", "medium", "high", "xhigh", "max"],
    grok: [],
  };
  const AGREE_RE = /Agreement:\s*(\d{1,2})\s*\/\s*10\s*$/i;
  const PERSONAS = [
    "Ruthless pragmatist — ship fast, cut scope, hates gold-plating",
    "Cautious auditor — risk-first, demands evidence for every claim",
    "Visionary architect — optimizes for where the system should be in five years",
    "Scrappy startup CTO — obsessed with cost and speed over polish",
    "Devil's advocate — argues the least popular defensible position",
  ];
  const sides = { starter: "codex", responder: "claude" };
  let showSetup = true;
  let historyView = null;
  let lastStatus = "idle";

  // Stick to the newest message only while the user is already near the
  // bottom; scrolling up to read pauses the auto-follow.
  let stickToBottom = true;
  $("main").addEventListener("scroll", () => {
    const m = $("main");
    stickToBottom = m.scrollHeight - m.scrollTop - m.clientHeight < 160;
  });

  function fillPersonaSelect(sel) {
    sel.innerHTML = "";
    const none = document.createElement("option");
    none.value = ""; none.textContent = "No persona";
    sel.appendChild(none);
    for (const p of PERSONAS) {
      const o = document.createElement("option");
      o.value = p; o.textContent = p;
      sel.appendChild(o);
    }
    const custom = document.createElement("option");
    custom.value = "__custom__"; custom.textContent = "Custom…";
    sel.appendChild(custom);
  }
  function personaOf(prefix) {
    const v = $(prefix + "-select").value;
    return v === "__custom__" ? $(prefix).value.trim() : v;
  }
  for (const prefix of ["starter-persona", "responder-persona", "judge-persona"]) {
    fillPersonaSelect($(prefix + "-select"));
    $(prefix + "-select").addEventListener("change", () => {
      $(prefix).classList.toggle(
        "visible", $(prefix + "-select").value === "__custom__");
    });
  }

  const MODES = {
    converse: { label: "Conversation", btn: "Start conversation",
      sub: "Two agents chat live, turn by turn. Interject anytime; each turn " +
        "ends with an agreement score. 2 calls per round.",
      starterRole: "speaks first", responderRole: "responds", pair: true },
    real: { label: "Real debate", btn: "Start debate",
      sub: "A structured decision: proposal, adversarial critique, final " +
        "verdict. Exactly 3 calls; the report is resumable from the CLI.",
      starterRole: "primary — proposes & finalizes",
      responderRole: "reviewer — critiques", pair: true },
    simulate: { label: "Simulated", btn: "Run simulation",
      sub: "One model plays Advocate, Skeptic, and Moderator in a single " +
        "call — the cheapest option.",
      starterRole: "runs the simulation", responderRole: "", pair: false },
  };
  let mode = "converse";

  function syncMode() {
    const seg = $("mode-seg");
    seg.innerHTML = "";
    for (const [key, info] of Object.entries(MODES)) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = info.label;
      b.className = key === mode ? "on" : "";
      b.addEventListener("click", () => { mode = key; syncMode(); });
      seg.appendChild(b);
    }
    const info = MODES[mode];
    $("mode-sub").textContent = info.sub;
    $("starter-role").textContent = info.starterRole;
    if (info.pair) $("responder-role").textContent = info.responderRole;
    $("side-responder").style.display = info.pair ? "" : "none";
    $("vs-col").style.display = info.pair ? "" : "none";
    $("knobs").style.display = mode === "converse" ? "" : "none";
    $("extras-converse").style.display = mode === "converse" ? "" : "none";
    $("extras-real").style.display = mode === "real" ? "" : "none";
    $("extras-simulate").style.display = mode === "simulate" ? "" : "none";
    document.querySelectorAll(".persona-field").forEach((el) => {
      el.style.display = mode === "converse" ? "" : "none";
    });
    $("start").textContent = info.btn;
    syncRealExtras();
    refreshLabels();
  }

  let realExtra = "none";
  const REAL_EXTRAS = {
    none: "Standard — 3 calls",
    tribunal: "Tribunal — 4 calls",
    rebuttal: "Rebuttal — 5 calls",
  };
  function remaining() {
    return AGENTS.find((a) => a !== sides.starter && a !== sides.responder);
  }
  function syncRealExtras() {
    const seg = $("real-extras-seg");
    seg.innerHTML = "";
    for (const key of Object.keys(REAL_EXTRAS)) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = REAL_EXTRAS[key];
      b.className = key === realExtra ? "on" : "";
      b.addEventListener("click", () => {
        realExtra = key; syncRealExtras(); refreshLabels();
      });
      seg.appendChild(b);
    }
    $("tribunal-judge-row").style.display =
      realExtra === "tribunal" ? "" : "none";
  }
  function fillAgentChoices(sel, exclude, fallback) {
    const current = sel.value;
    sel.innerHTML = "";
    for (const a of AGENTS) {
      if (exclude.includes(a)) continue;
      const o = document.createElement("option");
      o.value = a;
      o.textContent = NAME[a] + (a === fallback ? " (outside the debate)" : "");
      sel.appendChild(o);
    }
    sel.value = [...sel.options].some((o) => o.value === current)
      ? current : fallback;
  }
  function refreshLabels() {
    const third = remaining();
    fillAgentChoices($("verdict-judge-select"), [], third);
    fillAgentChoices($("judge"), [sides.starter], third);
    $("so-partner").textContent =
      NAME[sides.starter !== "claude" ? "claude" : "codex"];
    $("real-extras-hint").textContent =
      realExtra === "tribunal"
        ? "A second independent critique before the final decision. The " +
          "reviewer's vendor is allowed — every call is an independent " +
          "session. Not resumable."
        : realExtra === "rebuttal"
          ? "Primary rebuts the critique, the reviewer updates it, then the " +
            "final decision. Not resumable."
          : "Proposal → critique → final decision. Resumable from the CLI.";
  }

  function avatar(agent, big) {
    const s = document.createElement("span");
    s.className = "av av-" + agent;
    s.textContent = NAME[agent][0];
    return s;
  }
  function fillOptions(sel, values) {
    sel.innerHTML = "";
    const list = values.length ? values : [""];
    for (const v of list) {
      const o = document.createElement("option");
      o.value = v;
      o.textContent = values.length ? (MODEL_LABELS[v] || v || "CLI default")
        : "n/a — no effort control";
      sel.appendChild(o);
    }
    sel.disabled = values.length === 0;
  }
  function syncSide(side) {
    const agent = sides[side];
    $(side + "-av").className = "av av-" + agent;
    $(side + "-av").textContent = NAME[agent][0];
    $(side + "-name").textContent = NAME[agent];
    fillOptions($(side + "-model"), MODELS[agent]);
    fillOptions($(side + "-effort"), EFFORTS[agent]);
    $(side + "-model-custom").classList.remove("visible");
    const seg = $(side + "-seg");
    seg.innerHTML = "";
    for (const a of AGENTS) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = NAME[a];
      b.className = a === agent ? "on " + a : "";
      b.addEventListener("click", () => {
        const other = side === "starter" ? "responder" : "starter";
        if (sides[other] === a) sides[other] = sides[side];
        sides[side] = a;
        syncSide("starter"); syncSide("responder");
        refreshLabels();
      });
      seg.appendChild(b);
    }
  }
  function modelOf(side) {
    const v = $(side + "-model").value;
    return v === "__custom__" ? $(side + "-model-custom").value.trim() : v;
  }
  $("swap").addEventListener("click", () => {
    [sides.starter, sides.responder] = [sides.responder, sides.starter];
    syncSide("starter"); syncSide("responder");
    refreshLabels();
  });
  $("cast").addEventListener("change", () => {
    $("cast-custom").classList.toggle(
      "visible", $("cast").value === "__custom__");
  });
  for (const side of ["starter", "responder"]) {
    syncSide(side);
    $(side + "-model").addEventListener("change", () => {
      $(side + "-model-custom").classList.toggle(
        "visible", $(side + "-model").value === "__custom__");
    });
  }
  syncMode();

  const AGENT_COLOR = { codex: "var(--codex)", claude: "var(--claude)",
    grok: "var(--grok)" };
  function renderScores(state) {
    const holder = $("scores");
    holder.innerHTML = "";
    for (const [agent, score] of Object.entries(state.agreement || {})) {
      const chip = document.createElement("span");
      chip.className = "score";
      chip.appendChild(avatar(agent));
      const val = document.createElement("span");
      val.textContent = score + "/10";
      chip.appendChild(val);
      const bar = document.createElement("span");
      bar.className = "bar";
      const fill = document.createElement("i");
      fill.style.width = (score * 10) + "%";
      fill.style.background = AGENT_COLOR[agent] || "var(--accent)";
      bar.appendChild(fill);
      chip.appendChild(bar);
      holder.appendChild(chip);
    }
  }

  function stageCard(msg) {
    const card = document.createElement("div");
    card.className = "stage-card";
    const head = document.createElement("div");
    head.className = "head";
    head.appendChild(avatar(msg.speaker));
    const t = document.createElement("span");
    t.textContent = msg.title + " — " + (NAME[msg.speaker] || msg.speaker);
    head.appendChild(t);
    const n = document.createElement("small");
    n.textContent = msg.stage
      ? "stage " + msg.stage + "/" + msg.total : "verdict";
    head.appendChild(n);
    const body = document.createElement("div");
    body.className = "stage-body";
    body.textContent = msg.text;
    card.appendChild(head);
    card.appendChild(body);
    return card;
  }

  function bubbleFor(msg, state) {
    const isStarter = msg.speaker === state.starter;
    const row = document.createElement("div");
    row.className = "msg " + (isStarter ? "left" : "right");
    row.appendChild(avatar(msg.speaker));
    const body = document.createElement("div");
    body.className = "body";
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = (NAME[msg.speaker] || msg.speaker) + " · turn " + msg.turn;
    const b = document.createElement("div");
    b.className = "bubble";
    if (msg.pass) {
      b.classList.add("passed");
      b.textContent = "Passed — nothing new to add";
    } else {
      const m = msg.text.match(AGREE_RE);
      b.textContent = m ? msg.text.replace(AGREE_RE, "").trimEnd() : msg.text;
      if (m) {
        b.appendChild(document.createElement("br"));
        const tag = document.createElement("span");
        tag.className = "agree";
        tag.textContent = "Agreement " + m[1] + "/10";
        b.appendChild(tag);
      }
    }
    body.appendChild(meta); body.appendChild(b);
    row.appendChild(body);
    return row;
  }

  let lastKey = "";
  function render(state) {
    const st = $("status");
    st.className = "pill " + state.status;
    st.textContent =
      state.status === "running"
        ? (state.currentSpeaker
            ? NAME[state.currentSpeaker] + " is thinking · " +
              state.transcript.filter(
                m => m.kind === "turn" || m.kind === "stage").length + "/" +
              state.totalTurns
            : "running")
        : state.status === "error" ? "error" : state.status;
    if (state.status === "error" && state.error) st.title = state.error;
    renderScores(state);
    if (render.prevStatus === "running" && state.status !== "running"
        && $("sidebar").style.display !== "none") {
      loadHistoryList();
    }
    render.prevStatus = state.status;
    if (historyView) return;

    const running = state.status === "running";
    lastStatus = state.status;
    $("setup").style.display = showSetup ? "" : "none";
    $("chat").style.display = showSetup ? "none" : "";
    $("stop").style.display = running ? "" : "none";
    const canNote = running && state.mode === "converse";
    $("note").disabled = !canNote;
    $("send").disabled = !canNote;
    $("note").placeholder = running && !canNote
      ? "Notes are available in conversation mode"
      : "Say something to both agents…";
    const canContinue = !running && state.mode === "converse" &&
      ["done", "stopped"].includes(state.status) &&
      state.transcript.some((m) => m.kind === "turn");
    $("continue-bar").style.display = canContinue ? "" : "none";
    $("note-bar").style.display = canContinue ? "none" : "";
    $("saved").textContent = state.output ? "Transcript: " + state.output : "";

    const key = [state.transcript.length, state.currentSpeaker,
      state.pendingNotes.length, state.status, showSetup].join(":");
    if (key === lastKey) return;
    lastKey = key;

    const chat = $("chat");
    chat.innerHTML = "";
    if (state.task && !showSetup) {
      const t = document.createElement("div");
      t.className = "topic-chip";
      t.innerHTML = "<b>Topic</b> — ";
      t.appendChild(document.createTextNode(state.task));
      chat.appendChild(t);
    }
    for (const msg of state.transcript) {
      if (msg.kind === "note") {
        const d = document.createElement("div");
        d.className = "note-chip";
        d.textContent = "You — " + msg.text;
        chat.appendChild(d);
      } else if (msg.kind === "stage") {
        chat.appendChild(stageCard(msg));
      } else {
        chat.appendChild(bubbleFor(msg, state));
      }
    }
    for (const q of state.pendingNotes) {
      const d = document.createElement("div");
      d.className = "note-chip queued";
      d.textContent = "You (queued) — " + q;
      chat.appendChild(d);
    }
    if (state.currentSpeaker) {
      const row = document.createElement("div");
      const isStarter = state.currentSpeaker === state.starter;
      row.className = "msg " + (isStarter ? "left" : "right");
      row.appendChild(avatar(state.currentSpeaker));
      const body = document.createElement("div");
      body.className = "body";
      const meta = document.createElement("div");
      meta.className = "meta";
      meta.textContent = NAME[state.currentSpeaker];
      const b = document.createElement("div");
      b.className = "bubble dots";
      b.innerHTML = "<span></span><span></span><span></span>";
      body.appendChild(meta); body.appendChild(b);
      row.appendChild(body);
      chat.appendChild(row);
    }
    if (stickToBottom && !showSetup) {
      $("main").scrollTop = $("main").scrollHeight;
    }
  }

  async function poll() {
    try {
      const state = await (await fetch("/api/state")).json();
      render(state);
    } catch (e) {
      const st = $("status");
      st.className = "pill error";
      st.textContent = "server unreachable";
    }
  }
  setInterval(poll, 1200);
  poll();

  $("again").addEventListener("click", async () => {
    if (lastStatus === "running") {
      if (!confirm("End the current conversation and start a new one?")) return;
      await fetch("/api/stop", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: "{}" });
    }
    showSetup = true;
    historyView = null;
    $("setup").style.display = "";
    $("chat").style.display = "none";
    lastKey = "";
    $("main").scrollTop = 0;
    stickToBottom = false;
    poll();
  });

  $("continue-btn").addEventListener("click", async () => {
    const rounds = parseInt($("continue-rounds").value, 10) || 1;
    const body = { note: $("continue-note").value.trim(), rounds };
    let url = "/api/continue";
    if (historyView && historyView.mode === "converse") {
      url = "/api/history/continue";
      body.file = historyView.file;
    }
    const res = await fetch(url, { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body) });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      $("saved").textContent = err.error || ("HTTP " + res.status);
      return;
    }
    $("continue-note").value = "";
    historyView = null;
    showSetup = false;
    stickToBottom = true;
    lastKey = "";
    $("chat").style.display = "";
    poll();
    loadHistoryList();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !historyView) return;
    historyView = null;
    lastKey = "";
    poll();
    loadHistoryList();
  });

  /* ── Local history (left sidebar) ──────────────────── */
  async function loadHistoryList() {
    const list = $("hist-list");
    const data = await (await fetch("/api/history")).json();
    list.innerHTML = "";
    if (!data.items.length) {
      list.innerHTML =
        '<p class="hist-empty">No saved debates in this folder yet.</p>';
      return;
    }
    for (const item of data.items) {
      const row = document.createElement("div");
      row.className = "hist-item" +
        (historyView && historyView.file === item.file ? " active" : "");
      row.title = item.file;
      const task = document.createElement("div");
      task.className = "task";
      task.textContent = item.task || "(no topic)";
      const meta = document.createElement("div");
      meta.className = "meta-row";
      const chip = document.createElement("span");
      chip.className = "mode-chip";
      chip.textContent = item.mode;
      const when = document.createElement("span");
      when.textContent = item.modified + " · " + item.entries + " entries";
      meta.append(chip, when);
      const del = document.createElement("button");
      del.className = "del";
      del.textContent = "✕";
      del.title = "Delete";
      del.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm("Delete " + item.file + "? This cannot be undone.")) return;
        await fetch("/api/history/delete", { method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ file: item.file }) });
        if (historyView && historyView.file === item.file) {
          historyView = null; lastKey = ""; poll();
        }
        loadHistoryList();
      });
      row.addEventListener("click", () => openHistory(item.file));
      row.append(task, meta, del);
      list.appendChild(row);
    }
  }

  async function openHistory(file) {
    const res = await fetch("/api/history/item?file=" + encodeURIComponent(file));
    if (!res.ok) return;
    historyView = await res.json();
    renderHistoryView();
    loadHistoryList();
  }

  function renderHistoryView() {
    $("setup").style.display = "none";
    const continuable = historyView.mode === "converse" &&
      historyView.entries.some((e) => e.kind === "turn");
    $("continue-bar").style.display = continuable ? "" : "none";
    $("note-bar").style.display = continuable ? "none" : "";
    const chat = $("chat");
    chat.style.display = "";
    chat.innerHTML = "";
    const bar = document.createElement("div");
    bar.className = "note-chip";
    bar.textContent = "Viewing saved debate " + historyView.file + "  ·  ";
    const back = document.createElement("a");
    back.href = "#";
    back.textContent = "close";
    back.addEventListener("click", (e) => {
      e.preventDefault();
      historyView = null;
      lastKey = "";
      poll();
    });
    bar.appendChild(back);
    chat.appendChild(bar);
    if (historyView.task) {
      const t = document.createElement("div");
      t.className = "topic-chip";
      t.innerHTML = "<b>Topic</b> — ";
      t.appendChild(document.createTextNode(historyView.task));
      chat.appendChild(t);
    }
    const fakeState = { starter: historyView.starter || "codex" };
    for (const msg of historyView.entries) {
      if (msg.kind === "note") {
        const d = document.createElement("div");
        d.className = "note-chip";
        d.textContent = "You — " + msg.text;
        chat.appendChild(d);
      } else if (msg.kind === "stage") {
        chat.appendChild(stageCard(msg));
      } else {
        chat.appendChild(bubbleFor(msg, fakeState));
      }
    }
    $("main").scrollTop = 0;
  }

  $("history-btn").addEventListener("click", () => {
    const bar = $("sidebar");
    const show = bar.style.display === "none";
    bar.style.display = show ? "" : "none";
    if (show) loadHistoryList();
  });
  if (window.innerWidth >= 900) {
    $("sidebar").style.display = "";
    loadHistoryList();
  }
  $("hist-delete-all").addEventListener("click", async () => {
    if (!confirm("Delete ALL saved debates in this folder? This cannot be undone.")) return;
    await fetch("/api/history/delete", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ all: true }) });
    loadHistoryList();
  });

  $("start").addEventListener("click", async () => {
    $("start-error").textContent = "";
    const payload = {
      task: $("task").value.trim(),
      mode: mode,
      starter: sides.starter,
      responder: sides.responder,
      rounds: parseInt($("rounds").value, 10) || 0,
      maxWords: parseInt($("maxwords").value, 10) || 0,
      models: { [sides.starter]: modelOf("starter"),
                [sides.responder]: modelOf("responder") },
      efforts: { [sides.starter]: $("starter-effort").value,
                 [sides.responder]: $("responder-effort").value },
      format: $("format").value,
      personas: { [sides.starter]: personaOf("starter-persona"),
                  [sides.responder]: personaOf("responder-persona") },
      verdict: $("verdict").checked,
      verdictAgent: $("verdict-judge-select").value || remaining(),
      secondReviewer: realExtra === "tribunal"
        ? ($("judge").value || remaining()) : "",
      rebuttal: realExtra === "rebuttal",
      judgePersona: personaOf("judge-persona"),
      cast: $("cast").value === "__custom__"
        ? $("cast-custom").value.split(",").map((s) => s.trim()).filter(Boolean)
        : $("cast").value,
      secondOpinion: $("second-opinion").checked,
    };
    const res = await fetch("/api/start", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload) });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      $("start-error").textContent = err.error || ("HTTP " + res.status);
      return;
    }
    showSetup = false;
    stickToBottom = true;
    lastKey = "";
    $("chat").style.display = "";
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
  $("note").addEventListener("keydown", (e) => { if (e.key === "Enter") sendNote(); });
  $("stop").addEventListener("click", async () => {
    await fetch("/api/stop", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: "{}" });
  });
})();
</script>
</body>
</html>
"""


def list_history(directory: Path) -> list[dict]:
    items = []
    paths = [p for p in directory.glob("debate-*.md") if HISTORY_FILE_RE.match(p.name)]
    for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            sections = parse_report_sections(path)
        except (DebateError, OSError):
            continue
        turns = sum(1 for t in sections if TURN_HEADING_RE.match(t))
        stages = sum(
            1 for t in sections
            if " — " in t and not TURN_HEADING_RE.match(t)
        )
        items.append({
            "file": path.name,
            "mode": path.name.split("-")[1],
            "task": sections.get("Task", "").strip()[:160],
            "modified": datetime.fromtimestamp(
                path.stat().st_mtime
            ).strftime("%Y-%m-%d %H:%M"),
            "entries": turns + stages,
        })
    return items


def load_history_entries(path: Path) -> dict:
    """Parse a saved report into renderable transcript entries."""
    sections = parse_report_sections(path)
    entries: list[dict] = []
    turn_no = 0
    starter = None
    for title, body in sections.items():
        if title in ("Task", "Execution") or not body:
            continue
        match = TURN_HEADING_RE.match(title)
        if match:
            turn_no += 1
            speaker = match.group(1).lower()
            if starter is None:
                starter = speaker
            entries.append({
                "kind": "turn", "speaker": speaker, "text": body,
                "turn": turn_no, "pass": bool(PASS_RE.match(body)),
            })
        elif NOTE_HEADING_RE.match(title):
            entries.append({"kind": "note", "speaker": "you", "text": body})
        elif " — " in title:
            stage_title, _, agent = title.rpartition(" — ")
            entries.append({
                "kind": "stage", "title": stage_title,
                "speaker": agent.strip().lower(), "text": body,
            })
    return {
        "task": sections.get("Task", "").strip(),
        "starter": starter,
        "entries": entries,
    }


class ChatRoom:
    """Shared state between the HTTP handler and the conversation worker."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.last_config: dict | None = None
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
        self.mode = ""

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
                "mode": self.mode,
            }


def chat_worker(room: ChatRoom, config: dict) -> None:
    try:
        participants = tuple(dict.fromkeys(
            [a for a in (config["starter"], config.get("responder")) if a]
            + [a for a in (config.get("second_reviewer"),
                           config.get("verdict_agent")) if a]
            + ([default_partner(config["starter"])]
               if config.get("second_opinion") else [])
        ))
        ensure_commands_exist(participants)
        ensure_no_usage_based_environment()
        if "codex" in participants:
            verify_codex_subscription_auth()
        if "claude" in participants:
            verify_claude_subscription_auth()

        mode = config.get("mode", "converse")
        if mode == "real":
            _real_debate_worker(room, config)
        elif mode == "simulate":
            _simulate_worker(room, config)
        else:
            _conversation_worker(room, config)
    except Exception as exc:  # surface everything to the page
        with room.lock:
            room.status = "error"
            room.error = str(exc)
            room.current_speaker = None


def _real_debate_worker(room: ChatRoom, config: dict) -> None:
    task = config["task"]
    primary = config["starter"]
    reviewer = config["responder"]
    second_reviewer = config.get("second_reviewer") or None
    rebuttal = bool(config.get("rebuttal"))
    options = config["options"]
    output = Path(config["output"])
    total = 4 if second_reviewer else (5 if rebuttal else 3)

    stages_done: list[tuple[str, str, str]] = []

    def checkpoint(status: str) -> None:
        if stages_done:
            save_report(
                output,
                mode="real",
                task=task,
                sections=[
                    (f"{title} — {agent.title()}", body)
                    for title, agent, body in stages_done
                ],
                auth_summary=(
                    f"Mode: real (chat room); primary: {primary}; "
                    f"reviewer: {reviewer}"
                    + (f"; second reviewer: {second_reviewer}"
                       if second_reviewer else "")
                    + ("; rebuttal exchange" if rebuttal else "")
                    + f"; status: {status}. Agents run without tools in an "
                    "isolated temporary directory."
                ),
            )

    def stage_plan():
        yield STAGE_PROPOSAL, primary, lambda: proposal_prompt(task)
        yield STAGE_CRITIQUE, reviewer, lambda: critique_prompt(
            task, stages_done[0][2], primary
        )
        if second_reviewer:
            yield STAGE_SECOND_CRITIQUE, second_reviewer, lambda: critique_prompt(
                task, stages_done[0][2], primary,
                persona=config.get("judge_persona"),
            )
            yield STAGE_FINAL, primary, lambda: final_prompt(
                task, stages_done[0][2], stages_done[1][2], primary, reviewer,
                extra_sections=(
                    f"\n{second_reviewer.upper()} SECOND INDEPENDENT REVIEW\n"
                    f"{stages_done[2][2]}\n"
                ),
            )
        elif rebuttal:
            yield STAGE_REBUTTAL, primary, lambda: rebuttal_prompt(
                task, stages_done[0][2], stages_done[1][2], primary, reviewer
            )
            yield STAGE_UPDATED_CRITIQUE, reviewer, lambda: updated_critique_prompt(
                task, stages_done[0][2], stages_done[1][2],
                stages_done[2][2], primary,
            )
            yield STAGE_FINAL, primary, lambda: final_prompt(
                task, stages_done[0][2], stages_done[1][2], primary, reviewer,
                extra_sections=(
                    f"\nYOUR REBUTTAL\n{stages_done[2][2]}\n"
                    f"\n{reviewer.upper()} UPDATED REVIEW\n{stages_done[3][2]}\n"
                ),
            )
        else:
            yield STAGE_FINAL, primary, lambda: final_prompt(
                task, stages_done[0][2], stages_done[1][2], primary, reviewer
            )

    scored_stages = (STAGE_CRITIQUE, STAGE_SECOND_CRITIQUE, STAGE_UPDATED_CRITIQUE)
    stopped = False
    with tempfile.TemporaryDirectory(prefix="debate-room-") as tmp:
        work_dir = Path(tmp)
        for probe_agent in (reviewer, second_reviewer):
            if probe_agent and probe_agent != primary and options[probe_agent]["model"]:
                with room.lock:
                    room.current_speaker = probe_agent
                run_agent(
                    probe_agent, "Reply with the single word OK.",
                    work_dir, options,
                )

        for index, (title, agent, make_prompt) in enumerate(stage_plan(), start=1):
            with room.lock:
                if room.stop_requested:
                    stopped = True
                    break
                room.current_speaker = agent
            body = run_agent(agent, make_prompt(), work_dir, options)
            stages_done.append((title, agent, body))

            score = None
            if title in scored_stages:
                match = re.search(
                    r"Agreement Score.{0,80}?(\d{1,2})\s*/\s*10", body, re.S
                )
                if match:
                    score = min(10, int(match.group(1)))
            with room.lock:
                room.transcript.append(
                    {"kind": "stage", "title": title, "speaker": agent,
                     "text": body, "stage": index, "total": total}
                )
                if score is not None:
                    room.agreement[agent] = score
                room.current_speaker = None
            checkpoint(f"{title} complete ({index}/{total})")

    with room.lock:
        room.status = "stopped" if stopped else "done"
        room.current_speaker = None
    checkpoint("ended by user" if stopped else f"complete ({total}/{total})")


def _simulate_worker(room: ChatRoom, config: dict) -> None:
    task = config["task"]
    agent = config["starter"]
    options = config["options"]
    output = Path(config["output"])
    cast = tuple(config.get("cast") or CAST_PRESETS["classic"])
    second_opinion = bool(config.get("second_opinion"))
    total = 2 if second_opinion else 1

    runs = [(agent, "Simulated Debate")]
    if second_opinion:
        runs.append((default_partner(agent), "Second Opinion"))

    sections: list[tuple[str, str]] = []
    with tempfile.TemporaryDirectory(prefix="debate-room-") as tmp:
        work_dir = Path(tmp)
        for index, (who, title) in enumerate(runs, start=1):
            with room.lock:
                if room.stop_requested:
                    break
                room.current_speaker = who
            body = run_agent(who, simulation_prompt(task, cast), work_dir, options)
            sections.append((f"{title} — {who.title()}", body))
            with room.lock:
                room.transcript.append(
                    {"kind": "stage", "title": title, "speaker": who,
                     "text": body, "stage": index, "total": total}
                )
                room.current_speaker = None

    if sections:
        save_report(
            output,
            mode="simulate",
            task=task,
            sections=sections,
            auth_summary=(
                f"Mode: simulated (chat room); calls: {len(sections)}; "
                f"agent: {agent}"
                + (f"; second opinion: {default_partner(agent)}"
                   if second_opinion else "")
                + f"; cast: {', '.join(cast)}. Agents ran without tools in an "
                "isolated temporary directory."
            ),
        )
    with room.lock:
        room.status = "done"
        room.current_speaker = None


def _conversation_worker(room: ChatRoom, config: dict) -> None:
    task = config["task"]
    starter = config["starter"]
    responder = config["responder"]
    total_turns = config["rounds"] * 2
    options = config["options"]
    output = Path(config["output"])

    transcript_tuples: list[tuple[str, str | None, str]] = list(
        config.get("resume_transcript") or []
    )

    def conversation_sections() -> list[tuple[str, str]]:
        sections = []
        turn_no = 0
        for kind, who, text in transcript_tuples:
            if kind == "turn":
                turn_no += 1
                sections.append((f"Turn {turn_no} — {str(who).title()}", text))
            elif kind == "verdict":
                sections.append((f"{STAGE_VERDICT} — {str(who).title()}", text))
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
                    + conversation_settings_line(config)
                ),
            )

    try:
        stopped = False
        both_passed = False
        prev_pass = False
        done = 0
        for kind, _, text in transcript_tuples:
            if kind == "turn":
                done += 1
                prev_pass = bool(PASS_RE.match(text))
        with tempfile.TemporaryDirectory(prefix="debate-room-") as tmp:
            work_dir = Path(tmp)
            for turn_no in range(done + 1, total_turns + 1):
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
                        persona=(config.get("personas") or {}).get(speaker),
                        fmt=config.get("format", "free"),
                        is_starter=speaker == starter,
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

            verdict_agent = config.get("verdict_agent")
            if (verdict_agent and not stopped
                    and any(k == "turn" for k, _, _ in transcript_tuples)):
                with room.lock:
                    room.current_speaker = verdict_agent
                ruling = run_agent(
                    verdict_agent,
                    verdict_prompt(
                        task, transcript_tuples, verdict_agent,
                        starter, responder,
                        persona=config.get("judge_persona"),
                    ),
                    work_dir,
                    options,
                )
                transcript_tuples.append(("verdict", verdict_agent, ruling))
                with room.lock:
                    room.transcript.append(
                        {"kind": "stage", "title": STAGE_VERDICT,
                         "speaker": verdict_agent, "text": ruling}
                    )
                    room.current_speaker = None

        with room.lock:
            room.status = "stopped" if stopped else "done"
            room.current_speaker = None
        if stopped:
            checkpoint("ended by user")
        elif both_passed:
            checkpoint("ended early — both agents passed; verdict delivered"
                       if config.get("verdict_agent") else
                       "ended early — both agents passed")
        else:
            checkpoint("complete; verdict delivered"
                       if config.get("verdict_agent") else "complete")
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
        elif self.path == "/api/history":
            self._send_json({"items": list_history(Path.cwd())})
        elif self.path.startswith("/api/history/item"):
            query = parse_qs(urlparse(self.path).query)
            name = (query.get("file") or [""])[0]
            if not HISTORY_FILE_RE.match(name):
                self._send_json({"error": "unknown history file"}, 400)
                return
            path = Path.cwd() / name
            if not path.is_file():
                self._send_json({"error": "history file not found"}, 404)
                return
            payload = load_history_entries(path)
            payload["file"] = name
            payload["mode"] = name.split("-")[1]
            self._send_json(payload)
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
        elif self.path == "/api/continue":
            self._handle_continue(payload)
        elif self.path == "/api/history/continue":
            self._handle_history_continue(payload)
        elif self.path == "/api/history/delete":
            self._handle_history_delete(payload)
        else:
            self._send_json({"error": "not found"}, 404)

    def _handle_history_continue(self, payload: dict) -> None:
        name = str(payload.get("file", ""))
        note = str(payload.get("note", "") or "").strip()
        try:
            extra_rounds = int(payload.get("rounds", 1))
        except (TypeError, ValueError):
            extra_rounds = 0
        if extra_rounds < 1:
            self._send_json({"error": "rounds must be at least 1"}, 400)
            return
        if not HISTORY_FILE_RE.match(name):
            self._send_json({"error": "unknown history file"}, 400)
            return
        if name.split("-")[1] != "converse":
            self._send_json(
                {"error": "only conversations can be continued"}, 400
            )
            return
        path = Path.cwd() / name
        if not path.is_file():
            self._send_json({"error": "history file not found"}, 404)
            return

        try:
            task, starter, responder, transcript = load_conversation_state(path)
        except DebateError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        if not starter:
            self._send_json({"error": "no turns to continue from"}, 400)
            return
        responder = responder or default_partner(starter)
        turns_done = sum(1 for kind, _, _ in transcript if kind == "turn")
        new_total = ((turns_done + extra_rounds * 2 + 1) // 2) * 2
        if new_total > MAX_CONVERSE_ROUNDS * 2:
            self._send_json(
                {"error": "cap is "
                 f"{MAX_CONVERSE_ROUNDS * 2} turns per conversation"},
                400,
            )
            return

        settings = load_conversation_settings(path)
        options = {agent: {"model": None, "effort": None} for agent in AGENT_NAMES}
        for agent, opts in (settings.get("options") or {}).items():
            if agent in options and isinstance(opts, dict):
                options[agent] = {
                    "model": opts.get("model") or None,
                    "effort": opts.get("effort") or None,
                }
        config = {
            "task": task, "mode": "converse",
            "starter": starter, "responder": responder,
            "rounds": new_total // 2,
            "max_words": int(settings.get("max_words")
                             or CONVERSE_DEFAULT_MAX_WORDS),
            "format": settings.get("format") or "free",
            "personas": settings.get("personas") or {},
            "verdict_agent": settings.get("verdict_agent") or None,
            "judge_persona": settings.get("judge_persona") or None,
            "options": options,
            "output": str(path.resolve()),
            "resume_transcript": list(transcript),
        }

        with self.room.lock:
            if self.room.status == "running":
                self._send_json({"error": "a conversation is already running"}, 409)
                return
            self.room._reset_locked()
            self.room.status = "running"
            self.room.mode = "converse"
            self.room.task = task
            self.room.starter = starter
            self.room.responder = responder
            self.room.total_turns = new_total + (
                1 if config["verdict_agent"] else 0
            )
            self.room.output = config["output"]
            turn_no = 0
            for kind, who, text in transcript:
                if kind == "turn":
                    turn_no += 1
                    self.room.transcript.append(
                        {"kind": "turn", "speaker": who, "text": text,
                         "turn": turn_no, "pass": bool(PASS_RE.match(text))}
                    )
                    match = AGREEMENT_RE.search(text)
                    if match:
                        self.room.agreement[str(who)] = min(
                            10, int(match.group(1))
                        )
                else:
                    self.room.transcript.append(
                        {"kind": "note", "speaker": "you", "text": text}
                    )
            if note:
                self.room.pending_notes.append(note)
            self.room.last_config = config

        thread = threading.Thread(
            target=chat_worker, args=(self.room, config), daemon=True
        )
        self.room.thread = thread
        thread.start()
        self._send_json({"ok": True})

    def _handle_continue(self, payload: dict) -> None:
        note = str(payload.get("note", "") or "").strip()
        try:
            extra_rounds = int(payload.get("rounds", 1))
        except (TypeError, ValueError):
            extra_rounds = 0
        if extra_rounds < 1:
            self._send_json({"error": "rounds must be at least 1"}, 400)
            return

        with self.room.lock:
            if (self.room.status not in ("done", "stopped")
                    or self.room.mode != "converse"
                    or not self.room.last_config):
                self._send_json(
                    {"error": "only a finished conversation can be continued"},
                    409,
                )
                return
            turns_done = sum(
                1 for m in self.room.transcript if m.get("kind") == "turn"
            )
            if turns_done == 0:
                self._send_json({"error": "no turns to continue from"}, 409)
                return
            new_total = ((turns_done + extra_rounds * 2 + 1) // 2) * 2
            if new_total > MAX_CONVERSE_ROUNDS * 2:
                self._send_json(
                    {"error": "cap is "
                     f"{MAX_CONVERSE_ROUNDS * 2} turns per conversation"},
                    400,
                )
                return

            # Reopening the discussion invalidates an earlier verdict; a fresh
            # one is delivered at the new end if a verdict was requested.
            self.room.transcript = [
                m for m in self.room.transcript
                if not (m.get("kind") == "stage"
                        and m.get("title") == STAGE_VERDICT)
            ]
            resume_tuples: list[tuple[str, str | None, str]] = []
            for m in self.room.transcript:
                if m["kind"] == "turn":
                    resume_tuples.append(("turn", m["speaker"], m["text"]))
                elif m["kind"] == "note":
                    resume_tuples.append(("note", None, m["text"]))

            config = dict(self.room.last_config)
            config["rounds"] = new_total // 2
            config["resume_transcript"] = resume_tuples
            self.room.last_config = config
            self.room.status = "running"
            self.room.stop_requested = False
            self.room.error = None
            self.room.total_turns = new_total + (
                1 if config.get("verdict_agent") else 0
            )
            if note:
                self.room.pending_notes.append(note)

        thread = threading.Thread(
            target=chat_worker, args=(self.room, config), daemon=True
        )
        self.room.thread = thread
        thread.start()
        self._send_json({"ok": True})

    def _handle_history_delete(self, payload: dict) -> None:
        with self.room.lock:
            active = Path(self.room.output).name if self.room.output else ""
            running = self.room.status == "running"

        if payload.get("all"):
            deleted = 0
            for item in list_history(Path.cwd()):
                if running and item["file"] == active:
                    continue
                try:
                    (Path.cwd() / item["file"]).unlink()
                    deleted += 1
                except OSError:
                    pass
            self._send_json({"ok": True, "deleted": deleted})
            return

        name = str(payload.get("file", ""))
        if not HISTORY_FILE_RE.match(name):
            self._send_json({"error": "unknown history file"}, 400)
            return
        if running and name == active:
            self._send_json(
                {"error": "that conversation is still running"}, 409
            )
            return
        path = Path.cwd() / name
        if not path.is_file():
            self._send_json({"error": "history file not found"}, 404)
            return
        path.unlink()
        self._send_json({"ok": True, "deleted": 1})

    def _handle_start(self, payload: dict) -> None:
        task = str(payload.get("task", "")).strip()
        mode = str(payload.get("mode", "converse"))
        starter = str(payload.get("starter", "codex"))
        responder = str(payload.get("responder", "")) or default_partner(starter)
        if mode == "simulate":
            responder = ""
        models = payload.get("models") or {}
        efforts = payload.get("efforts") or {}
        rounds = CONVERSE_DEFAULT_ROUNDS
        max_words = CONVERSE_DEFAULT_MAX_WORDS

        if mode not in ("converse", "real", "simulate"):
            self._send_json({"error": "unknown mode"}, 400)
            return
        if not task:
            self._send_json({"error": "enter a topic first"}, 400)
            return
        if starter not in AGENT_NAMES or (responder and responder not in AGENT_NAMES):
            self._send_json({"error": "unknown agent"}, 400)
            return
        if responder and starter == responder:
            self._send_json({"error": "pick two different agents"}, 400)
            return
        if mode == "converse":
            try:
                rounds = int(payload.get("rounds", CONVERSE_DEFAULT_ROUNDS))
            except (TypeError, ValueError):
                rounds = 0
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
        fmt = str(payload.get("format", "free"))
        personas = {
            str(k): str(v).strip()
            for k, v in (payload.get("personas") or {}).items()
            if str(v).strip()
        }
        verdict_agent = ""
        second_reviewer = str(payload.get("secondReviewer", "") or "")
        rebuttal = bool(payload.get("rebuttal"))
        second_opinion = bool(payload.get("secondOpinion"))
        cast = CAST_PRESETS["classic"]

        if mode == "converse":
            if fmt not in FORMAT_CHOICES:
                self._send_json({"error": "unknown format"}, 400)
                return
            if payload.get("verdict"):
                verdict_agent = (
                    str(payload.get("verdictAgent", "") or "")
                    or remaining_agent(starter, responder)
                )
                if verdict_agent not in AGENT_NAMES:
                    self._send_json({"error": "unknown verdict agent"}, 400)
                    return
        if mode == "real":
            if second_reviewer and rebuttal:
                self._send_json(
                    {"error": "choose tribunal or rebuttal, not both"}, 400
                )
                return
            if second_reviewer and (
                second_reviewer not in AGENT_NAMES or second_reviewer == starter
            ):
                self._send_json(
                    {"error": "second reviewer cannot be the primary"}, 400
                )
                return
        else:
            second_reviewer = ""
            rebuttal = False
        if mode == "simulate":
            cast_raw = payload.get("cast") or "classic"
            if isinstance(cast_raw, list):
                roles = tuple(str(r).strip() for r in cast_raw if str(r).strip())
                if len(roles) != 3:
                    self._send_json(
                        {"error": "cast needs exactly three roles"}, 400
                    )
                    return
                cast = roles
            elif cast_raw in CAST_PRESETS:
                cast = CAST_PRESETS[cast_raw]
            else:
                self._send_json({"error": "unknown cast"}, 400)
                return
        else:
            second_opinion = False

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

        if mode == "converse":
            total_turns = rounds * 2 + (1 if verdict_agent else 0)
        elif mode == "real":
            total_turns = 4 if second_reviewer else (5 if rebuttal else 3)
        else:
            total_turns = 2 if second_opinion else 1
        with self.room.lock:
            if self.room.status == "running":
                self._send_json({"error": "a conversation is already running"}, 409)
                return
            self.room._reset_locked()
            self.room.status = "running"
            self.room.mode = mode
            self.room.task = task
            self.room.starter = starter
            self.room.responder = responder
            self.room.total_turns = total_turns
            output = str(default_output_path(mode).resolve())
            self.room.output = output

        config = {
            "task": task, "mode": mode, "starter": starter, "responder": responder,
            "rounds": rounds, "options": options, "output": output,
            "max_words": max_words, "format": fmt, "personas": personas,
            "verdict_agent": verdict_agent or None,
            "second_reviewer": second_reviewer or None, "rebuttal": rebuttal,
            "cast": list(cast), "second_opinion": second_opinion,
            "judge_persona": str(payload.get("judgePersona", "") or "").strip()
            or None,
        }
        self.room.last_config = config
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
        "--second-reviewer",
        choices=AGENT_NAMES,
        help="Tribunal mode: a second independent critique before the final "
        "decision (adds 1 call). Not combinable with --rebuttal; not resumable.",
    )
    real.add_argument(
        "--rebuttal",
        action="store_true",
        help="Add a rebuttal exchange: primary rebuts the critique, reviewer "
        "updates it, then the final decision (adds 2 calls). Not resumable.",
    )
    real.add_argument(
        "--judge-persona",
        help="Optional persona for the tribunal's second reviewer.",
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
        "--format",
        choices=FORMAT_CHOICES,
        default="free",
        help="Conversation format: free (default), oxford (openings → "
        "rebuttals → closings), socratic (responder only asks questions), "
        "steelman (sides swap positions halfway).",
    )
    converse.add_argument(
        "--starter-persona",
        help="Optional persona for the starter (e.g. 'ruthless pragmatist').",
    )
    converse.add_argument(
        "--responder-persona",
        help="Optional persona for the responder.",
    )
    converse.add_argument(
        "--verdict",
        action="store_true",
        help="After the last turn, the non-participating agent reads the "
        "transcript and delivers a ruling (adds 1 call).",
    )
    converse.add_argument(
        "--verdict-agent",
        choices=AGENT_NAMES,
        help="Agent that delivers the verdict. Default: the agent not in the "
        "conversation. The same vendor as a participant is allowed — every "
        "call is an independent session.",
    )
    converse.add_argument(
        "--judge-persona",
        help="Optional persona for the verdict judge.",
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
        "--cast",
        choices=tuple(CAST_PRESETS),
        default="classic",
        help="Simulated cast: classic (Advocate/Skeptic/Moderator), product "
        "(PM/Staff Engineer/CFO), redteam (Red Team/Blue Team/Judge).",
    )
    simulate.add_argument(
        "--cast-roles",
        help='Custom cast as three comma-separated roles, e.g. '
        '"Founder,Investor,Customer". Overrides --cast.',
    )
    simulate.add_argument(
        "--second-opinion",
        action="store_true",
        help="Run the same simulation on the other vendor too and include "
        "both results (adds 1 call).",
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

        verdict_agent = None
        if args.mode == "converse" and args.verdict:
            verdict_agent = args.verdict_agent or remaining_agent(lead, partner)
        if args.mode == "real":
            if args.second_reviewer and args.rebuttal:
                raise DebateError(
                    "Choose either --second-reviewer or --rebuttal, not both."
                )
            if (args.second_reviewer or args.rebuttal) and getattr(
                args, "resume_from", None
            ):
                raise DebateError(
                    "Extended debates (tribunal/rebuttal) are not resumable."
                )
            if args.second_reviewer and args.second_reviewer == lead:
                raise DebateError(
                    "--second-reviewer cannot be the primary — an agent "
                    "reviewing its own proposal defeats the tribunal. The "
                    "reviewer's vendor is allowed: calls are independent "
                    "sessions."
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

        extras = []
        if args.mode == "real" and args.second_reviewer:
            extras.append(args.second_reviewer)
        if verdict_agent:
            extras.append(verdict_agent)
        if args.mode == "simulate" and args.second_opinion:
            extras.append(default_partner(lead))
        participants = tuple(
            dict.fromkeys([lead] + ([partner] if partner else []) + extras)
        )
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
                personas = {
                    starter: args.starter_persona,
                    responder: args.responder_persona,
                }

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
                        elif kind == "verdict":
                            sections.append((f"{STAGE_VERDICT} — {str(who).title()}", text))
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
                            + conversation_settings_line({
                                "starter": starter, "responder": responder,
                                "max_words": args.max_words,
                                "format": args.format, "personas": personas,
                                "verdict_agent": verdict_agent,
                                "judge_persona": args.judge_persona,
                                "options": options,
                            })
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
                    user_quit = False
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
                                persona=personas.get(speaker),
                                fmt=args.format,
                                is_starter=speaker == starter,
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
                                user_quit = True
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
                    if verdict_agent and not user_quit and turns_completed() > 0:
                        print(f"\n─── {verdict_agent.title()} — moderator verdict ───")
                        ruling = run_agent(
                            verdict_agent,
                            verdict_prompt(
                                task, transcript, verdict_agent, starter, responder,
                                persona=args.judge_persona,
                            ),
                            work_dir,
                            options,
                        )
                        print(ruling)
                        transcript.append(("verdict", verdict_agent, ruling))
                        checkpoint_conversation("complete; verdict delivered")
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
            elif args.mode == "real" and (args.second_reviewer or args.rebuttal):
                primary = lead
                reviewer = partner
                second_reviewer = args.second_reviewer
                stages_done: list[tuple[str, str, str]] = []
                flavor = "tribunal" if second_reviewer else "rebuttal"
                total_stages = 4 if second_reviewer else 5

                def checkpoint_extended(status: str) -> None:
                    save_report(
                        output,
                        mode="real",
                        task=task,
                        sections=[
                            (f"{t} — {a.title()}", b) for t, a, b in stages_done
                        ],
                        auth_summary=(
                            f"Mode: real ({flavor}); primary: {primary}; "
                            f"reviewer: {reviewer}"
                            + (f"; second reviewer: {second_reviewer}"
                               if second_reviewer else "")
                            + f"; status: {status}. Extended debates are not "
                            "resumable. Agents run without tools in an "
                            "isolated temporary directory."
                        ),
                    )

                def stage_plan():
                    yield STAGE_PROPOSAL, primary, lambda: proposal_prompt(task)
                    yield STAGE_CRITIQUE, reviewer, lambda: critique_prompt(
                        task, stages_done[0][2], primary
                    )
                    if second_reviewer:
                        yield (
                            STAGE_SECOND_CRITIQUE,
                            second_reviewer,
                            lambda: critique_prompt(
                                task, stages_done[0][2], primary,
                                persona=args.judge_persona,
                            ),
                        )
                        yield STAGE_FINAL, primary, lambda: final_prompt(
                            task, stages_done[0][2], stages_done[1][2],
                            primary, reviewer,
                            extra_sections=(
                                f"\n{second_reviewer.upper()} SECOND INDEPENDENT "
                                f"REVIEW\n{stages_done[2][2]}\n"
                            ),
                        )
                    else:
                        yield STAGE_REBUTTAL, primary, lambda: rebuttal_prompt(
                            task, stages_done[0][2], stages_done[1][2],
                            primary, reviewer,
                        )
                        yield (
                            STAGE_UPDATED_CRITIQUE,
                            reviewer,
                            lambda: updated_critique_prompt(
                                task, stages_done[0][2], stages_done[1][2],
                                stages_done[2][2], primary,
                            ),
                        )
                        yield STAGE_FINAL, primary, lambda: final_prompt(
                            task, stages_done[0][2], stages_done[1][2],
                            primary, reviewer,
                            extra_sections=(
                                f"\nYOUR REBUTTAL\n{stages_done[2][2]}\n"
                                f"\n{reviewer.upper()} UPDATED REVIEW\n"
                                f"{stages_done[3][2]}\n"
                            ),
                        )

                try:
                    validated = {primary}
                    for agent_name in (reviewer, second_reviewer):
                        if not agent_name or agent_name in validated:
                            continue
                        validated.add(agent_name)
                        if not options[agent_name]["model"]:
                            continue
                        print(
                            f"Preflight: verifying the {agent_name.title()} model "
                            f"{options[agent_name]['model']!r} with a minimal call..."
                        )
                        run_agent(
                            agent_name, "Reply with the single word OK.",
                            work_dir, options,
                        )

                    for stage_no, (title, agent_name, make_prompt) in enumerate(
                        stage_plan(), start=1
                    ):
                        print(
                            f"[{stage_no}/{total_stages}] "
                            f"{agent_name.title()} — {title}..."
                        )
                        body = run_agent(agent_name, make_prompt(), work_dir, options)
                        stages_done.append((title, agent_name, body))
                        checkpoint_extended(
                            f"{title} complete ({stage_no}/{total_stages})"
                        )
                    checkpoint_extended(f"complete ({total_stages}/{total_stages})")
                except DebateError as exc:
                    if stages_done:
                        raise DebateError(
                            f"{exc}\nPartial report saved to: {output} "
                            "(extended debates are not resumable)."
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
                cast = resolve_cast(args)
                total_calls = 2 if args.second_opinion else 1
                print(
                    f"[1/{total_calls}] {agent.title()} is running the "
                    "simulated debate..."
                )
                result = run_agent(
                    agent, simulation_prompt(task, cast), work_dir, options
                )
                sections = [(f"Simulated Debate — {agent.title()}", result)]

                if args.second_opinion:
                    partner2 = default_partner(agent)
                    print(
                        f"[2/2] {partner2.title()} is giving a second opinion..."
                    )
                    second = run_agent(
                        partner2, simulation_prompt(task, cast), work_dir, options
                    )
                    sections.append((f"Second Opinion — {partner2.title()}", second))

                save_report(
                    output,
                    mode="simulate",
                    task=task,
                    sections=sections,
                    auth_summary=(
                        f"Mode: simulated; calls: {total_calls}; agent: {agent}"
                        + (f"; second opinion: {default_partner(agent)}"
                           if args.second_opinion else "")
                        + f"; cast: {', '.join(cast)}. Agents ran without tools "
                        "in an isolated temporary directory."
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
