# Codex + Claude (+ Grok) Debate Room

A local, low-consumption debate workflow using the official **Codex CLI** and
**Claude Code CLI**, with optional **Grok Build CLI** support.

The included `debate_room.py` script supports:

- **Real debate:** three calls — proposal, critique, final decision.
- **Conversation:** a live back-and-forth between two agents, printed turn by
  turn, with optional human notes in between.
- **Chat room:** the same conversation rendered in your browser
  (`python debate_room.py serve`), local-only.
- **Simulated debate:** one call — Advocate, Skeptic, and Moderator simulated by one model.
- Subscription-authentication checks before any model call.
- No tools, repository scanning, MCP servers, session persistence, or agent fan-out.
- Markdown output containing the full result, updated after every stage or turn.
- A hard cap of 12 rounds (24 calls) per automated conversation, and an
  agreement score so interrupted debates still have a measurable outcome.

> [!IMPORTANT]
> The script blocks common API-key and alternative-provider routes, but no local script can disable purchased credits stored in your online accounts. Complete the billing checklist below before running it.

## 1. Consumption formats

### Real debate: three calls

```text
Call 1 — Primary agent proposes
Call 2 — Other agent critiques and improves
Call 3 — Primary agent makes the final decision
```

Default assignment:

```text
Codex proposes → Claude critiques → Codex finalizes
```

Use Claude as primary for product strategy, organizational policy, requirements analysis, or broader trade-off discussions:

```text
Claude proposes → Codex critiques → Claude finalizes
```

### Conversation: 2 calls per round

```text
Turn 1 — starter opens
Turn 2 — responder reacts
...alternating until the configured rounds are done (default 2, max 12)
```

Each turn is short (180 words by default, `--max-words` to change), ends with a
self-reported `Agreement: N/10` score, and the last round instructs both agents
to converge and state remaining disagreements. An agent with nothing new to add
may reply `PASS`; two consecutive passes end the conversation early as a
natural conclusion. Growing context: each turn's prompt includes the transcript
so far, so long conversations cost more per call.

### Simulated debate: one call

One selected model simulates:

```text
Advocate → Skeptic → Advocate response → Skeptic rebuttal → Moderator decision
```

This consumes less quota but does not provide genuine model independence.

## 2. Strict no-extra-billing checklist

### OpenAI / Codex

1. Authenticate Codex with **Sign in with ChatGPT**, not an API key.
2. Open the Codex usage settings in ChatGPT and turn **Auto top-up off**.
3. Do not purchase additional Codex credits.
4. Check whether your account already has a credit balance.

OpenAI currently uses included plan usage first and then draws from an existing credit balance after the plan limit is reached. The local script cannot stop an already-purchased balance from being consumed. For the strictest possible boundary, use an account/workspace with no purchased credit balance.

### Anthropic / Claude

1. In Claude web, open **Settings → Usage**.
2. Disable **Usage credits**.
3. Authenticate Claude Code with the Claude subscription account.
4. Do not sign in through Claude Console.
5. Do not enable Claude Code fast mode.

With usage credits disabled, Claude stops when the included subscription allowance is exhausted.

### xAI / Grok (optional)

Grok participates only when you explicitly select it (`--primary grok`,
`--reviewer grok`, `--starter/--responder grok`, or `--agent grok`).

1. Install Grok Build (macOS/Linux only): `curl -fsSL https://x.ai/cli/install.sh | bash`
2. Run `grok` once and sign in with your **SuperGrok or X Premium+** account
   (browser OAuth). Do **not** configure an xAI API key.
3. The script refuses to run when `XAI_API_KEY` or `GROK_CODE_XAI_API_KEY` is
   set — those are usage-based routes.
4. Check your prepaid credit balance with `/usage` inside `grok`; the same
   caveat applies as for OpenAI: a local script cannot stop an existing
   purchased balance from being consumed.

> [!NOTE]
> Grok Build ships no documented flags for disabling tools, no
> reasoning-effort control, and no non-interactive auth-status command. The
> integration uses its documented headless form (`grok -p ... -m ...`) and was
> written against July 2026 documentation without local verification — the
> first Grok call fails fast (and free) if the CLI's interface differs.

## 3. Install the CLIs

### Windows

Open PowerShell.

```powershell
winget install OpenAI.Codex
winget install Anthropic.ClaudeCode
```

When an OpenAI WinGet package is unavailable on your machine, install Codex through npm:

```powershell
npm install -g @openai/codex
```

Install Python 3 if needed:

```powershell
winget install Python.Python.3.13
```

Close and reopen PowerShell after installation.

### macOS

```bash
curl -fsSL https://chatgpt.com/codex/install.sh | sh
brew install --cask claude-code
```

Python 3 is normally available through Homebrew:

```bash
brew install python
```

### Linux / WSL

```bash
curl -fsSL https://chatgpt.com/codex/install.sh | sh
curl -fsSL https://claude.ai/install.sh | bash
```

Install Python with your package manager when necessary.

## 4. Authenticate using subscriptions

### Codex

```bash
codex logout
codex login
```

Choose **Sign in with ChatGPT** in the browser flow.

Verify:

```bash
codex login status
```

The output must identify ChatGPT authentication.

### Claude

```bash
claude auth logout
claude auth login
```

Choose the Claude account associated with your Pro, Max, Team, or Enterprise subscription.

Do **not** use:

```bash
claude auth login --console
```

Verify:

```bash
claude auth status --text
```

The login must use Claude subscription OAuth rather than an API key or alternative cloud provider.

## 5. Remove API environment variables

The Python script refuses to run when common usage-based variables are present.

### PowerShell

```powershell
Remove-Item Env:OPENAI_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:CODEX_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_BASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:CLAUDE_CODE_USE_BEDROCK -ErrorAction SilentlyContinue
Remove-Item Env:CLAUDE_CODE_USE_VERTEX -ErrorAction SilentlyContinue
Remove-Item Env:CLAUDE_CODE_USE_FOUNDRY -ErrorAction SilentlyContinue
Remove-Item Env:CLAUDE_CODE_USE_MANTLE -ErrorAction SilentlyContinue
Remove-Item Env:CLAUDE_CODE_USE_ANTHROPIC_AWS -ErrorAction SilentlyContinue
```

### Bash / Zsh

```bash
unset OPENAI_API_KEY CODEX_API_KEY
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
unset CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX
unset CLAUDE_CODE_USE_FOUNDRY CLAUDE_CODE_USE_MANTLE
unset CLAUDE_CODE_USE_ANTHROPIC_AWS
```

Remove persistent definitions from PowerShell profiles, `.bashrc`, `.zshrc`, `.profile`, or system environment settings as well.

## 6. Place the files together

Keep these files in the same folder:

```text
codex-claude-debate-room.md
debate_room.py
debate-room-builder.html
```

Open a terminal in that folder.

Check the script:

```bash
python debate_room.py --help
```

On Windows, use `py` when `python` is not recognized:

```powershell
py debate_room.py --help
```

### Interactive wizard

Run the script with no arguments to pick everything through numbered menus —
mode, which agent leads, and a model and reasoning effort for each side:

```bash
python debate_room.py
```

The wizard prints the equivalent one-line command before running, so you can
save it for next time.

### Browser command builder

Open `debate-room-builder.html` by double-clicking it. Choose the mode,
agents, models, effort levels, and task in the form, then copy the generated
command and paste it into a terminal in this folder. The page is a plain
local file: it runs nothing and sends nothing anywhere by itself.

### Model and effort options

Every run accepts these flags (lower effort consumes less quota):

```text
--codex-model NAME    --codex-effort  low|medium|high
--claude-model NAME   --claude-effort low|medium|high|xhigh|max
--grok-model NAME     (Grok has no documented effort control)
--timeout SECONDS     (per model call; default 1800)
```

Model-name legend:

- **Claude** accepts aliases: `fable`, `opus`, `sonnet`, `haiku`.
- **Codex** names follow your ChatGPT plan's lineup (e.g. `gpt-5.6-sol`); run
  `/model` inside interactive `codex` to list what your plan offers.
- **Grok** examples from the docs: `grok-build-0.1` (default), `grok-4.3`.

A typo'd model on a non-first caller is caught by a minimal preflight call
before any expensive stage runs.

### Live conversation and browser chat room

```bash
python debate_room.py converse "Should QA own e2e tests?"          # watch turns in the terminal
python debate_room.py converse --interactive --rounds 4 "topic"    # leave notes between turns
python debate_room.py converse --starter claude --responder grok "topic"
python debate_room.py serve                                        # chat room at http://127.0.0.1:8765
```

### Spice options

Every mode has optional extras (all available in the CLI, wizard, command
builder, and chat room):

```text
Conversation
  --format oxford|socratic|steelman   structured debate formats
  --starter-persona / --responder-persona  preset picker in the UIs, or any text
  --verdict [--verdict-agent X]       a judge rules on the transcript (+1 call)
  --judge-persona TEXT                persona for the verdict judge

Real debate
  --second-reviewer X   tribunal: a second independent critique (+1 call);
                        any agent except the primary — the reviewer's vendor
                        is allowed, every call is an independent session
  --judge-persona TEXT  persona for the tribunal judge
  --rebuttal            primary rebuts, reviewer updates, then final (+2 calls)
  (tribunal and rebuttal are mutually exclusive and not resumable)

Simulated
  --cast classic|product|redteam      or --cast-roles "Founder,Investor,Customer"
  --second-opinion                    same simulation on the other vendor (+1 call)
```

Persona presets offered by the pickers: ruthless pragmatist, cautious
auditor, visionary architect, scrappy startup CTO, devil's advocate — or type
your own. Two calls to the same vendor never share memory (sessions are
disabled and each call runs in a fresh empty directory), but they do share
the model's blind spots; cross-vendor pairings remain the strongest check.

In `--interactive` mode, press Enter after a turn to stay quiet, type a note
both agents will see, or `q` to end the conversation early.

The chat room keeps **History** in a left sidebar: every saved `debate-*.md`
in the folder is listed with its mode, topic, and date. Click one to reopen
it, hover to delete it, or clear them all (deletion is permanent and
protects the currently running conversation). **New chat** and **History**
are always available in the header.

Any saved conversation can be **continued** — open it from the sidebar, add
an optional interjection, choose how many more rounds, and it resumes in
the same file with its original settings (models, effort, personas, format,
verdict preference are recorded in each report). Conversations saved before
this feature continue with default settings. History lives entirely in
local files; nothing is stored anywhere else. In the browser
chat room you can send notes anytime and end the conversation with a button;
every conversation is still checkpointed to a Markdown file and can be
continued later with `converse --resume-from <file>` (use a larger `--rounds`
to extend a finished one). Conversations are capped at 12 rounds — 24 calls —
per run.

## 7. Run a real three-call debate

### Codex proposes and finalizes

```bash
python debate_room.py real \
  "Should every production bug found by QA require an automated regression test?"
```

PowerShell one-line form:

```powershell
py .\debate_room.py real "Should every production bug found by QA require an automated regression test?"
```

### Claude proposes and finalizes

```bash
python debate_room.py real \
  --primary claude \
  "Should our QA team stop manually gating releases and rely on Playwright?"
```

### Save to a chosen file

```bash
python debate_room.py real \
  --output qa-strategy-debate.md \
  "Should developers own all epic acceptance testing?"
```

## 8. Run a one-call simulated debate

### Simulate with Codex

```bash
python debate_room.py simulate \
  "Should every escaped defect create a Playwright test?"
```

### Simulate with Claude

```bash
python debate_room.py simulate \
  --agent claude \
  "Should the QA organization transition fully into Quality Engineering?"
```

## 9. Use a task file

For long tasks, put the complete task into `task.md`:

```markdown
# Decision

Should we replace the existing Selenium suite with Playwright?

## Constraints

- Six QA engineers
- Weekly release candidates
- Existing Selenium/Java legacy suite
- Playwright/TypeScript already used for newer flows
- CI duration must remain below 20 minutes
```

Run:

```bash
python debate_room.py real --task-file task.md
```

## 10. Output

The script creates a timestamped Markdown file such as:

```text
debate-real-20260731-180500.md
```

Real mode contains:

```text
Task
Initial Proposal
Critical Review
Final Decision
```

Simulated mode contains:

```text
Task
Opening Position — Advocate
Opening Challenge — Skeptic
Advocate Response
Skeptic Rebuttal
Moderator Evaluation
Final Decision
Recommended Plan
```

## 11. What the script does to reduce consumption

For Codex, it:

- Uses `codex exec`.
- Uses an ephemeral session.
- Runs in a temporary empty directory.
- Uses a read-only sandbox.
- Ignores local user configuration and execution rules.
- Sends no repository content.

For Claude, it:

- Uses `claude -p`.
- Disables all built-in tools.
- Prevents MCP servers from loading.
- Disables project instructions, skills, plugins, hooks, and auto-memory through safe mode.
- Disables session persistence.
- Disables fast mode and agent fan-out through environment controls.
- Runs in a temporary empty directory.

When a debate overrides the model of an agent that is not the first caller
(for example the reviewer), the script first verifies that model with a
minimal preflight call, so a typo in a model name cannot waste a full
proposal stage. The first caller needs no preflight: an invalid model fails
that call before anything is generated.

The prompts also enforce small response limits:

```text
Proposal: 350 words
Critique: 400 words
Final decision: 500 words
Simulation: 800 words
Conversation turn: 180 words (configurable 60–400 via --max-words)
```

Additional guardrails:

- Conversations are hard-capped at 12 rounds (24 calls) per run.
- Every conversation turn ends with a self-reported `Agreement: N/10` line,
  and the critique stage of a real debate includes an `## Agreement Score`
  section — so a run that stops before the final verdict still records how
  close the agents were.
- `--timeout` bounds each model call (default 1800 seconds).

## 12. Troubleshooting

### Codex authentication rejected

Run:

```bash
codex logout
codex login
codex login status
```

Choose ChatGPT sign-in rather than API-key authentication.

### Claude authentication rejected

Run:

```bash
claude auth logout
claude auth login
claude auth status
```

Do not select Claude Console.

### Script reports an API environment variable

Remove it from the current shell using the commands in section 5. Then remove it from your persistent shell or operating-system environment configuration.

### One plan reaches its limit

The call should stop or fail. Do not enable usage credits or API authentication. Wait for the included usage allowance to reset.

A real debate can be resumed manually by running the missing stage later, but the script intentionally starts clean rather than persisting model sessions.

### Codex says it cannot run outside a Git repository

Update Codex:

```bash
npm install -g @openai/codex@latest
```

The script uses the documented `--skip-git-repo-check` option.

### Claude does not recognize an option

Update Claude Code.

Windows:

```powershell
winget upgrade Anthropic.ClaudeCode
```

macOS Homebrew:

```bash
brew upgrade claude-code
```

Native installation:

```bash
claude update
```

## 13. Usage boundary

This workflow is suitable as a private local wrapper for your own accounts.

Do not turn subscription OAuth credentials into a hosted multi-user service or route other users through your accounts. A shared production service should use the vendors’ official API billing and authentication instead.
