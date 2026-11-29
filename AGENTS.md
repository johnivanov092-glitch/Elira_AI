# Repository Instructions (Elira_AI)

Local AI agent: Tauri (Rust shell) + FastAPI/Python backend + React/Vite/TS
frontend, talking to a LAN llama.cpp server. Read `docs/README.md` for the map.

The UI rebuild, code-agent rewrite, and unified chat/code-agent core plans are
shipped and archived. For the repo map/guardrails read `docs/README.md`,
`docs/ARCHITECTURE.md`, `docs/PROJECT_MAP.md`, and `docs/UI_BASELINE.md`.

## Encoding & Russian text — CRITICAL (read before writing any file)

This repo is **UTF-8 WITHOUT BOM, LF line endings**. Russian strings must stay
readable Russian (e.g. `привет` stays `привет`) — never let them turn into
garbled Latin-1 sequences. That corruption ("mojibake") comes from cp1251/UTF-8
round-trips and from a BOM being added by Windows tooling.

Rules:
- Author/save every text file as **UTF-8, no BOM, LF**.
- **Do NOT use PowerShell 5.1 `Set-Content`/`Out-File -Encoding utf8`** — it
  writes a BOM. Use the editor's write, or `python` (`open(...,encoding="utf-8")`),
  or PS7 `-Encoding utf8NoBOM`, or `[System.Text.UTF8Encoding]::new($false)`.
- Keep priority Russian strings correct and written in proper Russian. The
  highest-value ones: `backend/app/core/persona_defaults.py` (persona prompts),
  `frontend/src/elira_ru_labels.ts`, and any UI labels / system prompts.
- Never "fix" Russian by transliterating or escaping it away — keep it Cyrillic.
- If you see mojibake, repair with `app.utils.text_encoding.repair_mojibake_text`
  / `repair_mojibake_payload`; do not hand-edit byte soup.

Enforcement (must stay green): `backend/tests/test_text_encoding_persona_mojibake.py`
scans `backend/app`, `frontend/src`, `src-tauri`, `docs/`, root `*.md`, and
`*.bat` for mojibake AND for a UTF-8 BOM. A red suite means you introduced bad
encoding — fix it, don't suppress the test.

## Working rules
- Reuse existing runtimes/modules — do NOT add a second executor, tool registry,
  provider, or DB layer (see `docs/ARCHITECTURE.md` → Runtime Guardrails).
- Reuse the project's existing `lucide-react` icons in the frontend; don't add a
  new icon set.
- Prefer minimal, focused changes; match surrounding style.

## Atlas and Git state

- Before a structural edit, use `atlas_contract` / `atlas_file` and read
  `atlas_decisions` for that area; use `atlas_find` to locate the owner.
- Before completion/commit, read fresh `atlas_check` and `atlas_tests` results.
  Worktree checks need their `code_root`; main-checkout calls omit it.
- Do not switch the live checkout away from `main`; use a named worktree branch.
- Check current refs, ancestry and diffs before calling work unmerged. A leftover
  worktree, detached HEAD or old branch list alone does not establish that fact.
- Keep disposable worktree dependencies independent; Windows junctions to live
  `.venv` / `node_modules` are unsafe during recursive worktree cleanup.
- Record the user's lasting code/behavior decisions in Atlas as instructed.

## LLM: everything goes into Atlas

John, 2026-11-30: keep all data about Elira's LLMs, model changes in code and
on the AI server, and the sampling/temperature profiles in Atlas.

- Any change touching the LLM is recorded in Atlas the same day
  (`atlas_decision_add` with the affected code paths). This covers: switching
  the model or AI-server mode, image/weights/revisions/drafter, vLLM/Paiton/
  llama.cpp flags, chat template, context window and batching, sampling
  (temperature, top_p, top_k, min_p, penalties, DRY), reasoning controls,
  prompt layout and cache, model-specific code paths, `LLAMA_SERVER_*` in
  `backend/.env.local`, switch scripts. Include before/after values, commits
  (Elira_AI and Elira_AI_Server), who asked, how to revert, measurements.
- Read the Atlas entries titled «LLM-справочник: …» before touching model code
  or the server; a changed fact gets a new entry naming the one it replaces.
- Elira detects the model itself (vLLM `/v1/models` root containing
  «inkling» → Inkling profile and append layout; otherwise Qwen profile and one
  leading system message). Switching models is a server action (AI-Switch /
  `Elira_AI_Server/scripts/Switch-AI.ps1`), not a code change.

## Git checkpoints and persistent data

- Run the working checkout with `Elira.bat`. Record source checkpoints as Git
  commits and push the requested branch to GitHub. Use `git revert` to undo a
  published change. Atlas continues to check edits. Elira follows this same
  workflow when editing its own source.
- Keep personal data, local configuration, packages, journals, skill environments
  and database backups on their existing paths. Roll back code independently of data.
- Do not recursively copy the full working folder into tests or backups.
  Exclude `.runtime`, `data`, `models`, `.git`, dependency trees and Rust `target`;
  use tracked code and small isolated fixtures with independent dependencies.
- Reuse task-owned scratch/build paths between attempts. At task completion,
  remove unused disposable copies, dependency trees and caches created by that
  task; retain small scripts, patches and verification reports. Preserve active
  worktrees, unique changes, shared dependencies and files used by live processes.
- Apply the same rule to Atlas test sandboxes; never remove or copy its live
  SQLite DB/WAL/SHM as ordinary scratch files. Preserve complete database backups.
- Before a large copy/build, measure free space and the expected write size.
  After cleanup, verify exact target removal and protected paths, and report
  folder size and actual free disk space. Never accumulate full timestamped
  copies on every retry or rebuild just to validate a documentation-only change.

## Gates (run before finishing)
```powershell
cd D:\AIWork\Elira_AI
npm --prefix frontend run typecheck
npm --prefix frontend run build
backend\.venv\Scripts\python.exe -m pytest -q
```
Full `pytest -q` is the LAST step (John, 2026-10-05): run it only when the work
has no open questions — everything works, no problems, nothing waits on John's
decision. While questions remain, run only the tests of the touched area
(`atlas_tests`, or the specific test files) — no full-suite runs.
Green tests do not prove the problem is solved: prove it on the real task
(sandbox/golden run, live result) instead of re-running tests again and again.

Commit/push only when asked; create named branches so work is visible.

## Agent skills

### Issue tracker

Tasks live as markdown under `.scratch/<feature>/` (local; no `gh` required).
See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage` / `needs-info` / `ready-for-agent` /
`ready-for-human` / `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context; domain language lives in `docs/ARCHITECTURE.md` +
`docs/PROJECT_MAP.md` (no `CONTEXT.md` yet). See `docs/agents/domain.md`.
