---
name: orbit-worker
description: >-
  Delegate coding, research, and verification tasks to the local Orbit agent (Qwen4-35B-A3B)
  as a worker node, then independently inspect modified files and test results for acceptance.
  Use when the user asks to assign a task to Orbit/Qwen, organize a request into a task card
  for Orbit to execute, or run the "task card -> Orbit execution -> acceptance review" workflow.
---

# Orbit Worker Workflow

Use `orbit_worker.py` in the workspace root to delegate tasks to the running local Orbit instance (`http://127.0.0.1:8765`) and collect structured evidence for independent acceptance.

## Important Rules

1. **Always check Orbit first**: Run `python -X utf8 orbit_worker.py status` (outside the sandbox when connecting to `127.0.0.1:8765` if sandboxed networking blocks loopback). Verify Orbit is online and has an active or configured model.
2. **Write a crisp Task Card before dispatching**: Never forward vague one-liners directly. Structure the prompt with:
   - **目标** (exact deliverable)
   - **范围与文件** (target files/directories or MCP tools to use)
   - **约束** (do not break existing tests/configs, no fake claims)
   - **自检与输出要求** (what to verify and report back)
3. **Pass `--title` and `--mode`**:
   - Orbit automatically displays a prominent `外部托管` banner in the UI whenever `orbit_worker.py run` dispatches a task.
   - Default `--mode review` (or `--mode human` when file writes / host terminal commands need explicit user approval; `--mode allow` only when the user explicitly requests hands-off execution).
   - If there is an objective verification command (e.g. `python -X utf8 -m unittest ...`), pass it via `--validation "..."` or run it yourself during acceptance.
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
