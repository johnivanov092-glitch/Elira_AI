# Elira AI

Local AI workspace: Tauri 2, React/Vite/TypeScript and FastAPI/Python. The client
PC owns tools, conversations, resources and orchestration. A LAN server supplies
OpenAI-compatible local inference. Start with [the documentation index](docs/README.md)
and [repository working rules](AGENTS.md).

## Run from Git

Start `Elira.bat` in this checkout. It runs the local FastAPI backend and Tauri desktop.
Cargo embeds the Git frontend at `http://tauri.localhost`, preserving the desktop's
WebView2 settings and Helpnet access. Unchanged frontend files reuse the cached build.
Restart the application after backend changes. Atlas checks the working tree.
Create a checkpoint by committing the intended source files and pushing the branch to GitHub.
To undo a shared change, use `git revert <commit>` and restart Elira.
The application keeps its databases, settings, journals and installed skills on this machine.

## Development setup

The current Windows development environment uses Python 3.10. The following
commands assume Python on PATH, Node/npm and the Windows Rust/Cargo toolchain.

```powershell
cd D:\AIWork\Elira_AI
python -m venv backend\.venv
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
npm --prefix frontend ci
```

`backend/requirements.txt` is the current bounded core dependency list.
`requirements-optional.txt` adds the listed optional application integrations.
Browser/document/admin skill dependencies belong to their own skill environment
and requirements, not to an assumed second builtin runtime.

`backend/requirements.lock` is an older pinned snapshot: it currently omits the
`pywinpty`/`pyte` entries present in `requirements.txt`. It is not a verified lock
for the current core and must not be advertised as its reproducible installer.
Updating dependency pins is separate from this documentation change.

Do not link a disposable worktree's dependency directories to the live checkout
with Windows junctions. Give it its own environments or invoke an external
interpreter explicitly; cleanup of a linked tree can affect the target files.

For PDF rendering, keep the complete Poppler distribution in `.runtime/poppler/`
(or an appropriate installation on PATH), including its DLLs/resources. OCR and
Web/browser dependencies follow the corresponding mutable skill instructions;
local Tesseract is not a universal application prerequisite.

## Configuration and access

Keep machine values and credentials out of Git. The primary settings and their
source owners are listed in [SERVER.md](docs/SERVER.md). Configure the actual
endpoint, model ID and authorization; example names/default URLs are not a live
connection receipt.

For direct Python startup, `app.main` loads backend `.env` and then `.env.local`
without overwriting existing environment values. BAT launchers also parse these
files according to their own code. Avoid duplicate keys across the two files;
verify the effective process configuration when changing the launch path.
`ELIRA_CONFIG_ROOT` can select another backend configuration directory.

API authentication is implemented in `backend/app/core/auth.py`. Non-local
callers use `ELIRA_API_TOKEN` (or the generated, ignored `data/elira_api_token`).
The LAN UI uses the matching `VITE_ELIRA_API_TOKEN`. Browser Origin checks also
apply; loopback alone is not a promise that an arbitrary web page is trusted.
`ELIRA_API_AUTH=off` explicitly disables enforcement for a configured trusted setup.

## Development launchers

| Entry point | Purpose |
| --- | --- |
| `Elira.bat` | Run this Git checkout |
| `Elira_Mobile.bat` | LAN/mobile launcher |
| `kill_elira.bat` | Existing process-stop helper |
| `scripts\run_tauri_dev.bat` | Alias for `Elira.bat`. Opens the Git desktop with the existing WebView2 profile and its loopback backend. |
| `scripts\build_exe.bat` | Tauri installer build |

For browser development, start these in separate terminals:

```powershell
cd D:\AIWork\Elira_AI\backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

```powershell
cd D:\AIWork\Elira_AI
npm --prefix frontend run dev
```

## Verification

Use Atlas and focused tests while work has open questions. The final repository
gates from [AGENTS.md](AGENTS.md) run in this order; full pytest is last:

```powershell
npm --prefix frontend run typecheck
npm --prefix frontend run build
backend\.venv\Scripts\python.exe -m pytest -q
git diff --check
```

A failed check remains a failure in the report. Verify live model tasks and
native UI behavior separately.
[AGENT_EVALS.md](docs/AGENT_EVALS.md) distinguishes these forms of evidence.

## Repository layout

[PROJECT_MAP.md](docs/PROJECT_MAP.md) maps current owners. Keep the root for
entry points, instructions and tool/build configuration; docs live in `docs/`,
helpers in `scripts/`, visual sources in `assets/`, history in `docs/archive/`.

Runtime DATA, journals, uploads, secrets, dependencies, caches and model weights
are intentionally ignored. A clean Git status does not mean those folders are
empty. A worktree or old branch name does not prove unmerged work: compare current
refs, ancestry and diffs against `main` before reporting it.

Work in a named branch in a separate worktree; do not switch the live checkout
away from `main`. Commit/merge/push follow the user's authorization.
