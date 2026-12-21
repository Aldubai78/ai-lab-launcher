# MISSION BRIEF — AI Lab Launcher UI Fixes
**Date:** 2026-12-21 · **Repo:** `~/.openclaw/workspace/projects/ai-lab-launcher` (branch `omarchy`) · **File:** `launcher.py` (2,833 lines)
**Triage:** DIRECT (recorded in chat 14:28) — UI/state-flag fixes only; no auth/security/data-integrity triggers.
**Reported by:** Allen, live incident (Qwen4 Basalt bad load → stuck yellow "Stopping...", unrestartable; Kill appeared dead; kill + shutdown popups clipped).

---

## Bug 1 — Bad load leaves a service permanently stuck (PRIMARY)

### Symptom
Service fails during model load → UI never reports the failure. Press Stop → "Stopping... (5s)" countdown runs → lands on yellow "Stopping..." and **stays there forever**. Stop again → no effect. Kill → session actually dies but UI never resets. No way to restart without restarting the launcher.

### Root cause — the `_starting` guard swallows every recovery update
`launcher.py:1058` in `_update_service_ui`:

```python
if not running and state._starting:
    return          # ← swallows EVERY "mark stopped" update while _starting is True
```

`_starting` lifecycle:
- Set `True` on start (`launcher.py:2657`, `2705`).
- Cleared ONLY by (a) a `_update_service_ui` call that passes the guard, or (b) `_reset_to_stopped` (`launcher.py:1041`) — which only fires when `tmux new-session` itself fails (CalledProcessError/FileNotFoundError/OSError at `2689-2703`).

Failure chain for a bad load:
1. `tmux new-session` succeeds → `_starting = True`, health poll starts.
2. llama-server dies mid-load → port never opens → `_check_health` returns False → `_update_service_ui(key, False)` → **swallowed by the guard** → UI sits on "⏳ Starting..." forever. The load error is never surfaced.
3. User presses Stop → `_stop_service` (2716) → Ctrl+C + 5s countdown → at 0, tmux session is killed AND verified gone → `_update_service_ui(key, False)` → **swallowed again** (`_starting` still True) → stuck on "⏳ Stopping...".
4. Stop again → `_toggle_service` sees `_starting=True` → another `_stop_service` → **re-entrant second countdown chain** (toggle button is never disabled while stopping) → same swallow → stuck.
5. Kill → `do_kill` (2455) kills the tmux session (this part WORKS) → then calls the same swallowed `_update_service_ui(key, False)` → UI never resets. "Kill doesn't kill it" is a UI-state bug, not a kill bug.

### Fix — Phase 1 (minimum, required)
1. `_stop_service`: clear `state._starting = False` at the top. An explicit user stop/kill must override the "don't flip to Stopped while starting" guard — that guard exists only to stop health-poll races during slow loads.
2. `do_kill`: same — `state._starting = False` before the final UI update.
3. Terminal-path consolidation: in `_countdown`'s final branch, call `_reset_to_stopped(key)` (resets `_starting`, `running`, `_stop_event`, then updates UI) instead of the bare `_update_service_ui(key, False)`. One path, no flags left dirty. Same in `do_kill`.
4. Re-entrancy guard: add `state._stopping` flag (ServiceState, `215`); `_stop_service` returns early if already stopping; clear it when the UI resets. Optionally disable the toggle button during the countdown.

### Fix — Phase 2 (optional, recommended — Allen's call)
Bad-load detection so the failure is surfaced without user guessing:
- Health poll counts consecutive unhealthy checks while `_starting`; after N (suggest 15 ≈ 30s) → `_reset_to_stopped` + status "❌ Failed to start — check logs".
- Constraint: the launch command (`cmd | tee log; tail -f /dev/null & wait`, `2677`) deliberately keeps the tmux session alive after a crash (for log visibility), so session-liveness cannot detect death — consecutive-unhealthy counting is the practical signal.

---

## Bug 2 — Confirmation dialogs too small, buttons clipped

### Findings
- **Kill dialog:** fixed `geometry("400x200")` (`2421`). Content math: msg label (~4 lines @ size 15 ≈ 90px + 30 pady) + italic label (~20 + 20) + button row (32 + 12) ≈ **205-225px needed vs 200 allotted** → Kill/Cancel clipped to ~10px. Matches Allen's report exactly.
- **Shutdown dialog:** `geometry("320x400")` (`1954`); content ≈ 340-390px depending on font metrics → borderline, clips on Allen's setup.
- **Same fragile pattern file-wide** (hardcoded WxH + separate position call): delete dialog `400x250` (2497), standard-services `400x500` (1294), reorder `350x400` (1613), tailscale `480x320` (1729), service form `520x480` (2169), shutdown progress windows `380x250`/`380x200` (2055/2127). Floating log window `700x450` (886) stays fixed-size (terminal viewer, not a confirm).

### Fix
Content-sizing helper: pack children → `update_idletasks()` → set geometry from `winfo_reqwidth()`/`winfo_reqheight()` + padding → center on root. Apply to all confirmation dialogs (kill, shutdown, delete, standard, reorder, tailscale, form). Kills the whole bug class instead of patching two numbers.

---

## Execution protocol
1. **Backup first:** `cp launcher.py dougs_backups/launcher.py.pre-ui-fixes-20261221` + sha256 record.
2. **Triage commit** before code (per ledger); fix commits after.
3. Edit → `python -m py_compile` → manual test matrix:
   - Bad-load sim: temp test service with a command that dies instantly (e.g. `sleep 1 && exit 1`) → Start → verify Starting behavior → (Phase 2: ❌ Failed within ~30s) → Stop → clean reset to green Start button, restartable.
   - Kill from stuck state → UI resets.
   - Double-Stop during countdown → no stacking, single clean reset.
   - Kill / shutdown / delete dialogs fully visible with buttons clickable.
4. **Deploy:** running GUI has old code loaded → restart required. Services live in tmux and survive launcher restart (`_on_close` leaves them running). Restart GUI, verify new code live (process start time + behavior check).
5. Commit. **No push without explicit go.**

## Risk / rollback
- Low: UI + state-flag changes only. No `services.json` schema change, no API change, no tmux contract change.
- Rollback: restore backup file, restart GUI.

## Estimate
Phase 1 + dialog fix: ~60-90 lines touched, one session. Phase 2 adds ~20 lines + poll-loop change.
