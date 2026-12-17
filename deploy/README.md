# Deployment: login-triggered services (FINAL, 2026-12-17)

Architecture decision (Allen, 2026-12-17): **post-lock-screen** — everything
starts at LOGIN, not boot. Type password -> user manager starts -> these units
fire -> launcher headless API + 3 standard servers + OpenClaw Gateway.

## Units (user-level, ~/.config/systemd/user/, enabled)
- `openclaw-gateway.service` — OpenClaw's installer-default unit (kept as-is;
  an OpenClaw update/repair expects it here).
- `ai-lab-launcher-api.service` — headless API, `--boot-start-standard`
  (launches basalt-qwen4/archivist/embedding sequentially with health waits;
  skips anything already running). ExecStop calls /shutdown for graceful stops.

## History (why not system units)
Boot-time system units were tried 2026-12-17 (14:43, 15:11) and removed same
day: they started pre-login but hit boot-window fragility (masked
NetworkManager-wait-online -> telegram sends failed into flapping network;
basalt engine stall/crash window). Login-triggered start happens on a stable
system and matches the post-lock-screen goal.

## Known deferred issues (not part of this architecture)
- Basalt engine 0.7.3 stalls at "prompt chunk token 19257" (deterministic,
  code 70, self-restarts ~1-1.5min). Investigate separately.
- NetworkManager-wait-online masked (boot-time network gate absent — irrelevant
  for login-triggered start).
- LUKS root without TPM2 auto-unlock: boot requires disk passphrase.
  Pre-lock-screen/wife scenario deferred by Allen 2026-12-17.

## Rollback
`systemctl --user disable --now <unit>` to stop; units are plain files —
re-copy from this directory if ever lost.

## Update 2026-12-17 17:05 — connectivity gate on the Gateway unit
Added `ExecStartPre` probe (curl api.telegram.org, ~30s cap, always exits 0)
+ `TimeoutStartSec` 30→90. Reason: at instant-autologin the Gateway used to race
a still-associating WiFi → Telegram connect timeouts → first message answered
1-2 min late (observed 16:48-16:51 boot). Probe passes in <1s on a healthy
network (no noticeable change in normal use); waits up to ~30s then starts
anyway if network is down (graceful). NOTE: `After=network-online.target` in
the unit is INERT in user context (user manager can't see system targets —
verified); NM-wait-online stays masked on purpose. Backup of pre-change unit:
workspace dougs_backups/openclaw-gateway.service.bak-20261217.
