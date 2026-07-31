# AI Chat Room — Codex + Claude (+ Grok) Debate Room

Watch AI models genuinely debate each other, live in your browser — driven by
their official CLIs and your existing subscriptions. No API keys, no cloud
service, no dependencies beyond Python's standard library.

```bash
python3 debate_room.py serve     # chat room at http://127.0.0.1:8765
python3 debate_room.py           # interactive terminal wizard
```

## What it does

- **Conversation** — two agents chat turn by turn like colleagues. Interject
  anytime with your own notes, watch live agreement scores, continue a
  finished discussion with extra rounds, and optionally let a third agent
  deliver a verdict. Formats: free flow, Oxford, Socratic, steelman-swap.
  Personas per side (presets or your own).
- **Real debate** — a structured decision document: proposal → adversarial
  critique → final verdict. Optional tribunal (a second independent
  reviewer) or a rebuttal exchange.
- **Simulated debate** — one call, one model plays a full three-role debate
  (Advocate/Skeptic/Moderator, PM/Engineer/CFO, Red/Blue/Judge, or your own
  cast). The cheapest option.
- **Chat room** — a local web UI with live message bubbles, a history
  sidebar (view or delete past debates), mid-run interventions, and
  mode switching. Binds strictly to `127.0.0.1`.

Every debate is saved as a plain Markdown report, checkpointed after every
call, and resumable — a plan limit never wastes the calls you already spent.

## Design principles

- **Subscription-only**: agents authenticate through their own CLIs (ChatGPT
  sign-in for Codex, claude.ai OAuth for Claude Code, SuperGrok/X Premium+
  for Grok Build). The tool refuses to run when API-key or alternative
  provider environment variables are present.
- **Low consumption**: no tools, no repository access, no MCP, no session
  persistence for the agents; word caps per stage/turn; hard cap of 24 calls
  per conversation; model/effort knobs per agent; preflight model checks so
  a typo never wastes an expensive stage.
- **Local-first**: everything is files in the folder you run it from.
  History and its deletion are entirely yours.

## Getting started

1. Install the CLIs you want to use ([Codex](https://developers.openai.com/codex/cli),
   [Claude Code](https://code.claude.com/docs), optionally
   [Grok Build](https://x.ai)) and sign in with your subscriptions.
2. Read the full runbook — **[codex-claude-debate-room.md](codex-claude-debate-room.md)** —
   especially the billing checklist.
3. Run `python3 debate_room.py serve` and open the chat room, or use the
   wizard / [command builder](debate-room-builder.html).

## Testing

~200 mocked checks run without any model calls or quota:

```bash
for t in tests/test_*.py; do python3 "$t"; done
```

CI runs the same suites on every push and pull request.

## License

[MIT](LICENSE). Personal-use wrapper for your own accounts — don't turn
subscription OAuth into a hosted multi-user service; use the vendors' API
billing for that.
