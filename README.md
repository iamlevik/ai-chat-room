# AI Chat Room — Codex + Claude (+ Grok) Debate Room

A **subscription-only, zero-dependency, local** debate room for AI models.
Codex, Claude, and Grok argue live in your browser — driven by their official
CLIs and the subscriptions you already pay for. No API keys, no cloud
service, nothing beyond Python's standard library.

```bash
python3 debate_room.py serve     # chat room at http://127.0.0.1:8765
python3 debate_room.py           # interactive terminal wizard
```

## Why this instead of an LLM council?

Multi-model debate is an established idea — Karpathy's LLM Council spawned an
ecosystem, and Perplexity shipped Model Council to the mainstream in 2026.
Those tools run on **API keys and usage billing**. This one occupies a
different point in the design space:

- **Runs on your subscriptions, not your wallet.** Agents authenticate
  through their own CLIs' OAuth. The tool *refuses to start* if API-key or
  alternative-provider environment variables are present.
- **Billing guardrails as a design constraint.** Hard call caps, word caps
  per turn, per-agent model/effort knobs, preflight model checks, and
  checkpoint/resume — hitting a plan limit never wastes the calls you
  already spent.
- **Local-first to a fault.** One Python file, a stdlib HTTP server bound to
  `127.0.0.1`, and markdown files as the only database. Your chat history is
  a folder you can `ls`, and deleting it is deleting files.
- **Debates about decisions, not code review.** The output of a real debate
  is a decision document — proposal, adversarial critique with an agreement
  score, and a final verdict that must accept or reject each criticism.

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
