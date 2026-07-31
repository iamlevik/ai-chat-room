"""Quota-free tests for the interactive wizard (scripted input())."""
import builtins
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import debate_room as dr

failures = []


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def run_with_inputs(inputs):
    it = iter(inputs)
    original = builtins.input
    builtins.input = lambda prompt="": next(it)
    try:
        return dr.run_wizard()
    finally:
        builtins.input = original


parser = dr.build_parser()

# Real debate: Claude primary, Codex reviewer, standard extras, sonnet/low.
argv = run_with_inputs(["1", "2", "1", "1", "4", "2", "1", "2", "Should we?", "y"])
check("real: argv", argv == [
    "real", "--primary", "claude", "--reviewer", "codex",
    "--claude-model", "sonnet", "--claude-effort", "low",
    "--codex-effort", "low",
    "Should we?",
], str(argv))
check("real: argv parses", parser.parse_args(argv).reviewer == "codex")

# Real debate with tribunal: judge picked explicitly (any agent except primary).
argv = run_with_inputs(["1", "1", "1", "2", "2", "1", "1", "1", "1", "1", "Task", "y"])
check("real tribunal: argv", argv == [
    "real", "--primary", "codex", "--reviewer", "claude",
    "--second-reviewer", "grok", "Task",
], str(argv))

# Tribunal judge may share the reviewer's vendor, with a preset persona.
argv = run_with_inputs(["1", "1", "1", "2", "1", "2", "1", "1", "1", "1", "Task", "y"])
check("same-vendor judge with persona", argv == [
    "real", "--primary", "codex", "--reviewer", "claude",
    "--second-reviewer", "claude",
    "--judge-persona", dr.PERSONA_PRESETS[0], "Task",
], str(argv))

# Simulate with Claude, defaults, task from file.
argv = run_with_inputs(["3", "2", "1", "1", "1", "1", "@notes/task.md", ""])
check("simulate: argv", argv == [
    "simulate", "--agent", "claude", "--task-file", "notes/task.md",
], str(argv))

# Simulate with product cast and second opinion.
argv = run_with_inputs(["3", "1", "2", "2", "1", "1", "Task", "y"])
check("simulate spiced: argv", argv == [
    "simulate", "--agent", "codex", "--cast", "product",
    "--second-opinion", "Task",
], str(argv))

# Custom Codex model via Other… (menu: 1=default, 2=gpt-5.6-sol, 3=other).
argv = run_with_inputs(["1", "1", "1", "1", "3", "gpt-5.2-codex", "1", "1", "1", "Task", "y"])
check("custom codex model", argv is not None and "--codex-model" in argv
      and argv[argv.index("--codex-model") + 1] == "gpt-5.2-codex", str(argv))

# Codex example model selectable straight from the legend menu.
argv = run_with_inputs(["1", "1", "1", "1", "2", "1", "1", "1", "Task", "y"])
check("codex example model from legend", argv is not None and "--codex-model" in argv
      and argv[argv.index("--codex-model") + 1] == "gpt-5.6-sol", str(argv))

# Empty answers pick defaults everywhere; declining returns None.
argv = run_with_inputs(["", "", "", "", "", "", "", "", "Task", "n"])
check("decline returns None", argv is None, str(argv))

# Invalid menu entries re-prompt instead of crashing.
argv = run_with_inputs(["9", "abc", "1", "1", "1", "1", "1", "1", "1", "1", "Task", "y"])
check("invalid entries re-prompt",
      argv == ["real", "--primary", "codex", "--reviewer", "claude", "Task"], str(argv))

# Converse with Grok responding: rounds, interactive, oxford, verdict,
# a preset persona for the starter, none for the responder.
argv = run_with_inputs(["2", "2", "2", "3", "2", "2", "2",
                        "1", "1", "2", "2", "1", "T", "y"])
check("converse: argv", argv == [
    "converse", "--starter", "claude", "--responder", "grok",
    "--rounds", "3", "--interactive", "--format", "oxford", "--verdict",
    "--starter-persona", dr.PERSONA_PRESETS[0],
    "--grok-model", "grok-build-0.1",
    "T",
], str(argv))
check("converse: argv parses", parser.parse_args(argv).responder == "grok")

# Serve mode short-circuits straight to the browser chat room.
argv = run_with_inputs(["4"])
check("serve: argv", argv == ["serve"], str(argv))

print()
print("FAILED: " + ", ".join(failures) if failures else "All wizard tests passed.")
sys.exit(1 if failures else 0)
