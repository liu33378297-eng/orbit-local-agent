---
name: orbit-worker
description: >-
  Delegate coding, research, and verification tasks to the local Orbit agent (Qwen4-35B-A3B)
  as a worker node, then independently inspect modified files and test results for acceptance.
  Use when the user asks to assign a task to Orbit/Qwen, organize a request into a task card
  for Orbit to execute, or run the "task card -> Orbit execution -> acceptance review" workflow.
---

# Orbit Worker Workflow

Use `orbit_worker.py` in the workspace root (`G:\agent\orbit_worker.py`) to delegate tasks to the running local Orbit instance (`http://127.0.0.1:8765`) and collect structured evidence for independent acceptance.

## Important Rules

1. **Always check Orbit first**: Run `python -X utf8 orbit_worker.py status` (outside the sandbox when connecting to `127.0.0.1:8765` if sandboxed networking blocks loopback). Verify Orbit is online and has an active or configured model.
2. **Write a crisp Task Card before dispatching**: Never forward vague one-liners directly. Structure the prompt with:
   - **目标** (exact deliverable)
   - **范围与文件** (target files/directories or MCP tools to use)
   - **约束** (do not break existing tests/configs, no fake claims)
   - **自检与输出要求** (what to verify and report back)
3. **Budget & Mode Alignment**:
   - `orbit_worker.py run` and `orbit_worker.py resume` **default to unlimited ("track only, no caps") mode** (`budget = {rounds: 0, tools: 0, seconds: 0, tokens: 0}`), matching the Web UI default. Run progress, rounds, tool calls, elapsed seconds, and tokens are still fully recorded, while safety relies on Orbit's anti-loop guards, per-request `ctx` compaction/handoff, tool approvals, and manual `control cancel` / stop button.
   - Only pass `--finite` (uses `16/12/600/48000` or `24/16/600/64000` on resume) or explicit limits (e.g. `--rounds 30 --tokens 100000`) when running a controlled bounded experiment. (`--unlimited` remains accepted as an explicit flag.)
   - Orbit automatically displays a prominent `外部托管` banner in the UI whenever `orbit_worker.py run` dispatches a task.
   - Default `--mode review` (or `--mode human` when file writes / host terminal commands need explicit user approval; `--mode allow` only when the user explicitly requests hands-off execution).
   - If there is an objective verification command (e.g. `python -X utf8 -m unittest ...`), pass it via `--validation "..."` or run it yourself during acceptance.
   - **Single-Call Denial vs. Task Cancel**: Rejecting a single tool call in the Web UI (`拒绝此次调用`) or via `review` mode feeds the rejection reason and constraints back to Orbit so the model can adjust its next step and finish; to abort the entire task immediately, use `orbit_worker.py control cancel` (or `拒绝并取消任务` in the approval modal).
4. **Never trust self-reports blindly (Independent Acceptance)**:
   - After `orbit_worker.py run` returns the JSON bundle, inspect `task.status`, `task.reason`, `events`, and `assistantReply`.
   - Independently read modified files (`read_file`) and run relevant tests (`unittest` / `node --check` / browser checks) yourself before reporting acceptance to the user.
   - If the task paused (`status == "已暂停"`) for human approval (`pending`) or budget limit, inform the user clearly (or use `orbit_worker.py control inject` / `resume` as instructed).

## Quick Commands

```powershell
# 1. Check Orbit worker status
python -X utf8 orbit_worker.py status

# 2. Dispatch a task card file in a fresh, titled session
python -X utf8 orbit_worker.py run `
  --title "任务卡标题" `
  --prompt-file "path\to\card.md" `
  --mode review `
  --validation "python -X utf8 -m unittest test_xxx"

# 3. Resume a paused task after adding guidance
python -X utf8 orbit_worker.py control inject --text "补充说明..."
python -X utf8 orbit_worker.py resume
```
