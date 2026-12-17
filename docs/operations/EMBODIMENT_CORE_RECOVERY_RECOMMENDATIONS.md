# Embodied intelligence — core recovery recommendations

Grounded in `assessment_embodiment_three_plane_gap_review` (design board 394),
`PENDING_EFFECT_RECOVERY.md`, `WORK_MEMORY_SUFFICIENCY.md`, and the 2026-12
desktop / mobile / store recovery work on branch `fix/mcp-cold-handoff-20261028`.

## Problem frame

Three planes still drift when work crosses **intent** (plans / `work_memory`),
**actuation** (desktop, mobile, shell), and **evidence** (effect receipts,
`desktop_verify`, install probes). Agents retry without checking whether the
environment state changed; install flows proceed without schema-level install
gates; template overlap in `work_memory` silently retired live focus slots.

## Actions (prioritized)

1. **Single attention loop** — One cue + one evidence object per embodied step.
   Use `work_memory` op `focus` (cue, files, content revision) before multi-step
   desktop/mobile work; refresh only when `plan_load` or verification shows
   revision drift.

2. **Evidence-stop** — After any `desktop_*` or APK install actuation, run the
   declared verifier (`desktop_verify`, `mobile_health.install_check`) before
   the next tool call. Follow `PENDING_EFFECT_RECOVERY`: hints use
   `recovery.repeat_action` / `recovery.next_check`, not blind retry.

3. **Install_check discipline** — Call `install_check` only when the mobile
   schema or handoff explicitly requires install state; persist install probe
   fences in SQLite (`install_probe`) so repeated sessions do not confuse
   candidate slots with shared `~/.local/bin` installs.

4. **Codex vs Cursor runtime** — Cursor sessions should use
   `AGENT_BRIDGE_CLIENT=cursor` and `claude-standard` (~98 tools). Keep Codex
   candidate trees (e.g. `a9266623`) off the shared install path; document in
   `CODEX_RUNTIME_ACCESS.md`.

5. **P58 closure** — On natural task resume, re-run P56 touch-checks (worktree
   clean for governance, fixture root on native disk, `tools/list` includes
   `work_memory.focus` and install surfaces) before claiming continuation on
   forum 394.

## What not to do

- Do not clear a dirty embodiment tree to green tests by ignoring story-reader
  or local SQLite scratch; keep non-core paths gitignored and out of governance.
- Do not force-push public `main` or backup `master`; publish one reviewed SHA
  to all three remotes per `REPOSITORY_PUBLICATION_AND_BACKUP.md`.

## User manual steps

- **Cursor / Grok Build:** fully quit and reopen after `~/.cursor/mcp.json`
  profile change (see `docs/CURSOR-MCP-SETUP.md`). A menu reload does not
  replace the running MCP process.
- **Codex / ChatGPT:** new MCP connections use the same exact-project
  bootstrap rule. Foreign handoffs stay in a short reference index.
  `work_memory.focus` is named only for Cursor and Codex connections.
- **Push:** Owner SSH push to `pallasty`, GitLab `master` (`-o ci.skip`), and
  `github` backup after local commit and governance PASS.