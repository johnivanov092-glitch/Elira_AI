"""OpenAI-compatible function-calling tool schemas for the code-agent.

Extracted verbatim from tools.py (no behaviour change) — pure static data,
no dependencies on the tool implementations. Re-exported from tools for
backward compatibility.
"""
from __future__ import annotations

from typing import Any

from app.application.code_agent.capabilities import (
    CAPABILITY_GROUPS,
    capability_catalog_text,
)


def build_tool_schemas() -> list[dict[str, Any]]:
    schemas = _base_tool_schemas()
    for schema in schemas:
        schema["function"]["parameters"]["additionalProperties"] = False
    return schemas


def _checklist_item_schema(required: list[str]) -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "id": {"type": "string"}, "text": {"type": "string"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
            "position": {"type": "integer"}, "blocker": {"type": "string"},
        },
        "required": required,
    }


def _base_tool_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "Все запросы одного пакета пиши на одном языке: для технической документации на английском, "
                    "для regional:<страна> выбери один подходящий язык региона. Если язык вопроса пользователя "
                    "используется в регионе, выбери его для всего пакета. Не дублируй запросы переводами. "
                    "Search via the mutable web-research engine; batch all subquestions in one call. "
                    "Example: web_search(queries=[\"English query\"],audience=\"global\",mode=\"quick\"). "
                    "Вопрос на русском о Казахстане: web_search(queries=[\"новости Казахстана за неделю\","
                    "\"экономика Казахстана за неделю\"],audience=\"regional:Kazakhstan\",mode=\"deep\"). "
                    "quick: 1 search + 1 parallel read of 2–3 pages, then answer. Explicit deep analysis, "
                    "research or weekly news: mode=deep, plan subquestions, up to 3 search/read rounds, "
                    "5–8 pages per read, 20 sites total. Follow up only gaps, contradictions or news with one source. "
                    "At 30s finish soon; at 60s web stops and you answer from collected sources, naming gaps."
                ),
                "parameters": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "queries": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8,
                                    "description": "Все запросы пакета на одном языке: технические темы — английский; regional:<страна> — язык вопроса пользователя, если он используется в регионе, иначе один подходящий язык региона. Не дублируй запросы переводами."},
                        "audience": {"type": "string", "description": "global or regional:<country>"},
                        "mode": {"type": "string", "enum": ["quick", "deep"]},
                        "time_range": {"type": "string", "enum": ["", "day", "week", "month", "year"]},
                        "categories": {"type": "string", "enum": ["", "general", "news", "it", "science", "images", "videos", "map", "music", "files"]},
                    },
                    "required": ["queries", "audience", "mode"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "web_fetch",
                "description": (
                    "Read all needed HTTP(S) pages in one parallel call through web-research. "
                    "Example: web_fetch(urls=[\"S1\",\"S3\",\"L2\"]). "
                    "Use one call for 2–3 quick pages or 5–8 deep pages. Repeat URLs use this run's cache. "
                    "find selects the same verbatim phrase from each URL; metadata includes title and publication dates. "
                    "Open pages by their label from results — S3 (search result), L7 (article on a read page) — "
                    "or an address the user gave; never compose an address yourself. "
                    "Cite read pages by their number [n] from the result; Elira inserts the address. "
                    "A home/section page is headlines: open the article before stating its facts. "
                    "List unavailable pages separately. "
                    "JS interactions use Playwright MCP; PDF/DOCX uses document-read via run_bash."
                ),
                "parameters": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "urls": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8,
                                 "description": "Метки из результатов (S3, L7) или адрес из сообщения пользователя."},
                        "mode": {"type": "string", "enum": ["quick", "deep"],
                                 "description": "Режим чтения; если не передан, наследуется режим исследования текущего запуска."},
                        "find": {"type": "string", "maxLength": 200,
                                 "description": "Точная фраза до 200 символов; ищется отдельно в каждой странице из urls."},
                    },
                    "required": ["urls"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "capability_load",
                "description": (
                    "Load a tool group for this run; its tools appear on the next turn. "
                    "Not a permission. Groups:\n"
                    + capability_catalog_text()
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "group": {
                            "type": "string",
                            "enum": list(CAPABILITY_GROUPS),
                        },
                    },
                    "required": ["group"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "mcp",
                "description": (
                    "MCP servers from data/mcp_servers.json. First read the server's skill "
                    "(<id>-mcp in the skills catalog). action=list shows servers; start "
                    "(server_id, query) starts one and its tools appear on the next turn; tools "
                    "(server_id, query) reveals more of its tools; stop/restart; add (server_id, "
                    "config) adds or changes a server; remove deletes it. Start only the server "
                    "the task needs. Credentials go in config as env_secret_refs/"
                    "secret_header_refs with sref_ values, never plain text."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": [
                            "list", "start", "stop", "restart", "tools", "add", "remove",
                        ]},
                        "server_id": {"type": "string"},
                        "query": {"type": "string", "description": "start/tools: which tools are needed."},
                        "config": {"type": "object", "description": "add: description, command/args/env/cwd or url/headers."},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a contiguous, bounded page of a plain text file with line numbers. "
                               "Follow next_read using the same path and its opaque cursor until EOF; "
                               "a cursor binds the file version and continues within a very long line. "
                               "For PDF/Office or OCR, read the matching skill and run its script; "
                               "materialize attached ResourceRefs first.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative paths start at project root; any absolute filesystem path is accepted."},
                        "offset": {"type": "integer", "description": "Starting line (0-based). Default 0."},
                        "limit": {"type": "integer", "description": "Max lines to read. Default 2000."},
                        "cursor": {"type": "string", "description": "Opaque next_cursor from the previous page of this file. Overrides offset; limit remains a line count. Omit to restart after file changes."},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Create a new file or overwrite an existing one with the given content.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": "Replace the single occurrence of `old_string` with `new_string` in `path`. Errors if old_string is not unique.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_string": {"type": "string"},
                        "new_string": {"type": "string"},
                    },
                    "required": ["path", "old_string", "new_string"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "glob",
                "description": "Find files matching a glob pattern (e.g. '**/*.py').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                    },
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "resource_process",
                "description": (
                    "Inspect metadata of an attachment in THIS chat by its real resource_id, never a filename or URL. "
                    "The only operation is 'inspect'; execution_target accepts 'auto' or "
                    "'local_cpu'. For content, use resource_materialize and the matching "
                    "mutable document-read, ocr or audio-transcribe skill. Run its script "
                    "with ordinary tools and publish finished files with resource_publish. "
                    "Example: resource_process(resource_id=\"<id from chat attachments>\", operation=\"inspect\")."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "resource_id": {"type": "string", "description": "Opaque durable resource id (never a filesystem path)."},
                        "operation": {"type": "string", "enum": ["inspect"], "description": "Inspect metadata only."},
                        "execution_target": {"type": "string", "enum": ["auto", "local_cpu"], "description": "Metadata inspection runs on local CPU; auto selects it."},
                    },
                    "required": ["resource_id", "operation"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "resource_materialize",
                "description": (
                    "Материализовать ПРИКРЕПЛЁННЫЙ файл (ресурс/вложение) в текущую папку "
                    "проекта, чтобы дальше обрабатывать его обычными инструментами "
                    "(run_bash/ffmpeg/python/конвертация/архивы). Copy an attached resource "
                    "(by resource_id) into THIS run's project workspace so the normal file / "
                    "run_bash tools can process it. Takes a resource_id (NOT a path) and an "
                    "optional destination_name (a RELATIVE name inside the workspace; default "
                    "= the resource's safe basename). Writes a NEW file — it never overwrites "
                    "an existing one. Returns a project-relative path only. Use this when the "
                    "user wants to convert/encode/run/unpack an attached file locally. Only attachments of THIS chat; "
                    "files already in the task folder use run_bash and the matching skill, URLs use web_fetch. "
                    "Example: resource_materialize(resource_id=\"<id from chat attachments>\")."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "resource_id": {"type": "string", "description": "Opaque durable resource id (never a filesystem path)."},
                        "destination_name": {"type": "string", "description": "Optional relative filename inside the project workspace (no absolute path, no '..'). Default: the resource's safe basename."},
                    },
                    "required": ["resource_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "resource_publish",
                "description": (
                    "Опубликовать ГОТОВЫЙ файл из папки проекта пользователю для скачивания "
                    "(кнопка «Скачать» в интерфейсе). Publish an already-produced workspace "
                    "file to the user as a downloadable artifact. Use this AFTER you have "
                    "created/converted/encoded the file with the normal tools (run_bash / "
                    "ffmpeg / python / a skill script). Takes project_path (a RELATIVE path to an "
                    "existing file in the project workspace, NOT absolute) and an optional "
                    "download_name (a plain filename, no directories; default = the source's "
                    "safe basename). For PDF/DOCX the runtime performs external document QA "
                    "before publication. If the task promises an exact page count, pass the "
                    "optional expected_page_count; omit it otherwise. It copies the file to the download area and returns a "
                    "download_url and the actual download_name. A taken name gets a free numbered suffix, without overwriting. "
                    "An invalid Vision verdict still delivers the file marked visually unverified; known document defects fail QA. "
                    "Example: resource_publish(project_path=\"transcript.txt\")."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "project_path": {"type": "string", "description": "Relative path to an existing file in the project workspace to deliver (never absolute, no '..')."},
                        "download_name": {"type": "string", "description": "Optional plain filename for the download (no path, no directories). Default: the source's safe basename."},
                        "expected_page_count": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Optional exact page-count contract for PDF/DOCX. Use only when the user/task explicitly requires it."},
                    },
                    "required": ["project_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "grep",
                "description": "Search file contents for a regex pattern. Returns 'file:line:match' lines.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "path": {"type": "string", "description": "Directory or file to search. Default: project root."},
                        "glob": {"type": "string", "description": "Glob filter for files. Default: '*'"},
                    },
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "project_map",
                "description": (
                    "One-call structural overview of a codebase: a pruned file "
                    "tree (ignores .git/node_modules/.venv/build caches), detected "
                    "manifests/config files, conventional entry points, and "
                    "top-level signatures (functions/classes) for the main "
                    "languages. Use this FIRST on an unfamiliar or non-trivial "
                    "project to understand its shape before reading files."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Subdirectory to map. Default: project root."},
                        "max_depth": {"type": "integer", "description": "Tree depth (1-8). Default 4."},
                        "max_files": {"type": "integer", "description": "Max files listed (20-2000). Default 400."},
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "recall",
                "description": (
                    "Search the project index: code chunks and summaries of earlier runs "
                    "('where is X implemented', 'what did we do about Y'). action=index "
                    "builds/refreshes the index of the project (or path), action=status "
                    "reports it. Facts about the user are the memory tool."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["search", "index", "status"], "description": "Default search."},
                        "query": {"type": "string", "description": "What to find (search)."},
                        "path": {"type": "string", "description": "Folder to index/report; default the project."},
                        "top_k": {"type": "integer", "description": "Max results (default 5)."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "memory",
                "description": (
                    "Long-term memory about the user: facts, preferences, corrections. "
                    "search before answering a personal question (list when search finds "
                    "nothing). add only when the user asks to remember or correct something; "
                    "keep the user's wording. Correction: search for the record, then add "
                    "with correction=true and id of the replaced record. delete by id."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["search", "list", "add", "delete"]},
                        "query": {"type": "string", "description": "search: what to find."},
                        "text": {"type": "string", "description": "add: the fact to save."},
                        "id": {"type": "integer", "description": "delete / correction: record id."},
                        "correction": {"type": "boolean", "description": "add: replaces record id."},
                        "limit": {"type": "integer", "description": "search/list: max records (default 10)."},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "library",
                "description": (
                    "Search/read the user's documents curated in Settings, when the task needs them. "
                    "Use the web-research skill for public information. An empty query lists documents; "
                    "an empty list ends Library search. Do not repeat an identical no-match query. "
                    "For a document, try separate words before concluding something is absent; "
                    "read by id page by page with offset."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["search", "read"]},
                        "query": {"type": "string", "description": "search: words to find."},
                        "id": {"type": "integer", "description": "read: document id from search."},
                        "offset": {"type": "integer", "description": "read: continue from this character."},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "todo_update",
                "description": (
                    "Read or update the durable checklist for this run. "
                    "Use items to create checklist entries and updates to "
                    "change status/blocker. Valid statuses: pending, "
                    "in_progress, completed."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": _checklist_item_schema(["text"]),
                            "description": "New or replacement checklist items with text/status/position/blocker.",
                        },
                        "updates": {
                            "type": "array",
                            "items": _checklist_item_schema(["id"]),
                            "description": "Updates for existing checklist items; each update needs id.",
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "delegate_task",
                "description": (
                    "Delegate a subtask to a child agent. "
                    "Roles: explore, plan, verify, review. The child gets its own "
                    "run_id, context, and inherits the workflow permission mode."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "role": {
                            "type": "string",
                            "enum": ["explore", "plan", "verify", "review"],
                            "description": "One of: explore, plan, verify, review.",
                        },
                        "task": {
                            "type": "string",
                            "description": "Concrete subtask to perform.",
                        },
                        "num_ctx": {
                            "type": "integer",
                            "description": "Optional child context request; 0 uses the server default.",
                        },
                    },
                    "required": ["task"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_bash",
                "description": (
                    "Run a platform-native shell command inside the project root. "
                    "On Windows this is cmd.exe (use dir/type/where or explicitly invoke "
                    "powershell.exe -NoProfile -Command); single quotes and /dev/null are not cmd syntax. "
                    "On POSIX it is /bin/sh. Returns stdout, stderr, and exit code. "
                    "A long command returns running and keeps executing. Inspect its output and diagnose delays "
                    "via run_server(logs, pid) or an empty command in the same terminal tab. Do not relaunch. "
                    "For a long-lived process that "
                    "never returns on its own — a dev server, watcher, `npm run dev`, `uvicorn`, "
                    "`flask run` — use run_server so the runtime can track it."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "terminal": {
                            "type": "string",
                            "description": (
                                "Run in a tab of the Console panel, where the user watches it live "
                                "(PowerShell, cmd or Git Bash): \"active\" — the open tab (a PowerShell tab "
                                "is created if none), \"new\" — a new PowerShell tab, or a tab id. "
                                "An empty command returns what the user ran in the tab with its output "
                                "(kept even after cls) — use it to look; never echo/cls to look, never clear "
                                "the user's screen unasked."
                            ),
                        },
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_server",
                "description": (
                    "Background process that keeps running across turns: kind='server' for a "
                    "dev server/watcher, kind='job' for a long build, download or scan. start "
                    "returns the pid at once; logs(pid, wait_seconds) returns on new output, job "
                    "completion or the 30-second observation interval. For a job, logs can also "
                    "show recent CPU and output changes across its observed process tree. Pass "
                    "the last event_cursor as after_event to wake on the next useful event. stop(pid) ends it."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["start", "list", "logs", "stop", "stop_all"],
                            "description": "Default 'start'.",
                        },
                        "command": {"type": "string", "description": "Shell command to launch (action='start')."},
                        "port": {"type": "integer", "description": "Optional port the server binds, for reporting."},
                        "pid": {"type": "integer", "description": "Target server pid (action='logs'|'stop')."},
                        "kind": {
                            "type": "string",
                            "enum": ["server", "job"],
                            "description": "Background process kind; default 'server'.",
                        },
                        "wait_seconds": {
                            "type": "integer",
                            "description": "action='logs': wait up to N seconds (agent observes at most 30 at a time) until the job "
                                           "finishes or the server exits/prints new output.",
                        },
                        "after_event": {
                            "type": "string",
                            "description": "For logs of a finite job, copy its event_cursor here. Returns "
                                           "on the next test start, test error, new separately captured stderr, "
                                           "observed child exit, command completion, or after wait_seconds "
                                           "(up to 30 seconds).",
                        },
                        "expected_artifacts": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "For start with kind='job': exact output file paths relative to the job's "
                                           "working directory or absolute. The result reports stable file sizes and "
                                           "SHA-256 before and after the command, independently of its exit code.",
                        },
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "math",
                "description": (
                    "Exact calculation in one call through the MATH skill engine. request is the MATH "
                    "JSON: operation and its parameters at top level, numbers as decimal strings. Forms: "
                    '{"operation":"evaluate","expression":"125000*16/100"}; '
                    '{"operation":"solve","expression":"2*x+y=10;x-y=2"}; '
                    '{"operation":"unit_convert","value":"2","from_unit":"TB","to_unit":"GiB","places":2} '
                    "(TB/GB decimal, TiB/GiB binary); "
                    '{"operation":"vat_add","amount":"125000","vat_percent":"16"} (vat_extract: VAT included); '
                    '{"operation":"markup","cost":"300000","markup_percent":"25"}; '
                    '{"operation":"invoice","items":[{"name":"RAM","qty":2,"price":"45500.50"}],'
                    '"markup_percent":"10","vat_percent":"16"}. '
                    "Other operations (loans, statistics, geometry, dates, CIDR/RAID, plots): read the "
                    "needed guide of skill math first. Independent calculations: one call each, same turn."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "request": {"type": "object", "description": "MATH request: operation and its parameters."},
                    },
                    "required": ["request"],
                },
            },
        },
    ]
