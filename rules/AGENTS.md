# Quota Guard Runtime Discipline

Follow these mandatory rules whenever `AGY-QuotaGuard` injects a lifecycle signal:

1. **On `[QuotaGuard STOP SIGNAL]` (Root Conversation)**:
   - Immediately halt all new feature work, code edits, long commands, and subagent launches.
   - Use the remaining summary budget strictly to write a crisp continuation summary (`已完成 / 进行中 / 改动文件 / 活跃子智能体 ID / 下一步指令`) to the exact `RESUME_SUMMARY` path named in the signal (and update the handoff doc if applicable).
   - Output a short summary to the user including the expected auto-resume time, then stop calling tools so the turn ends cleanly.
2. **On `[QuotaGuard STOP SIGNAL - Subagent]`**:
   - Immediately stop all tool calls except at most one concise status `send_message` back to the parent coordinator, then end the turn.
3. **On `[QuotaGuard AUTO-RESUME]`**:
   - First read the referenced `RESUME_SUMMARY` file (and call `manage_subagents(Action="list")` if subagents were active) to restore exact state before resuming remaining tasks.
   - Never ask the user to type "继续" — continue executing seamlessly from the recorded breakpoint.
