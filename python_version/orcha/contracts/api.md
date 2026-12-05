# Orcha - UI HTTP API

Base: `http://127.0.0.1:8765`. Every route takes `?project=<abs path>` (default: the `--project` the UI was started with).
POST routes require the header `X-ACP-Dashboard: 1` (cross-site requests must preflight, which is never answered → CSRF-safe)
and a JSON body (max 16 KiB; `/api/question` 12 MB). Unknown routes: `404`.

## Read

| Method · path | Query | Response | Schema |
|---|---|---|---|
| `GET /` | — | the page (`ui/index.html` + `styles.css` + `js/*.js` inlined) | — |
| `GET /events` | — | **SSE**, one `TelemetrySnapshot` per message (1 s while running, else 2.5 s). Page reloads when `dashboard_version` changes. | `api-telemetry` |
| `GET /api/state` | — | one `TelemetrySnapshot` | `api-telemetry` |
| `GET /api/health` | — | `{ok, version, pid, default_project}` | `api-health` |
| `GET /api/agent` | `slot`, `after` (cursor) | `{slot, events[], total, reset}` — the raw stream of one agent, incremental | `api-agent-events` |
| `GET /api/doc` | `name` | `{name, content, …}` or `404 {error}` | — |
| `GET /api/thoughts` | `lang` (`en`/`de`) | `{available, thoughts{slot: text}}` (local Ollama) | `api-thoughts` |
| `GET /api/roster` | — | providers, models, the team, `age`, `fallback`, `active_default` (`true` when no team is saved and the default providers are shown) | `api-roster` |
| `GET /api/preview-targets` | — | `{targets[{key,label,issue?,task?}], preview_url, index}` | `api-preview-targets` |
| `GET /preview/<target>/<path>` | — | static files of the checkout / a worker spot, with an injected live-reload script; sets cookie `orcha_preview`; `403` on traversal | — |
| `GET /preview/<target>/__stamp` | — | `{stamp}` — newest mtime; the page reloads when it moves | — |
| `GET /api/tts-status` | — | `{state, step, progress, error, installed}` (local Kokoro) | `api-tts-status` |
| `GET /api/tts` | `text`, `voice`, `speed` | `audio/wav` or `503 {error}` | — |
| `GET /orcha-tts-worker.js` | — | the TTS web worker | — |

## Write

| Method · path | Body | Response | Effect |
|---|---|---|---|
| `POST /api/command` | `{command, args}` | `{ok, id}` | writes `ui/inbox/<id>.json` (`ui-inbox-command`); the server runs it like a slash command and writes `ui/results/<id>.json` (`ui-result`), which comes back via `orcha.results` in the snapshot |
| `POST /api/todos` | `{action: add\|edit\|toggle\|delete\|move\|tag\|clear-done\|local\|briefed\|auto, id?, text?, tag?, order?[], on?}` | `{ok, todos}` | edits the local todo board (`ui/todos.json`); `auto` sets `todos_to_issues` |
| `POST /api/question` | `{id, answer?, images?[{mime, data(base64)}]}` | `{ok}` / `{ok:false,error}` | answers a pending question (`ui/questions.json`); images go to `.agent-team/uploads/` |
| `POST /api/break` | `{action: break\|resume_now, until?: "21:00"\|"2h"…}` | `{ok, action, until}` / `400` | writes `break_request.json` |
| `POST /api/doc-archive` | `{name, state: archived\|active}` | `{ok}` | hides/unhides a document (`doc_archive.json`) |
| `POST /api/tts-install` | `{}` | `{started, …tts-status}` | installs the local Kokoro voice in the background |

Roster changes go through `POST /api/command` with `{command: "roster", args: "set <json>"}`: `{"provider": id, "on": bool}` recruits or dismisses exactly one provider (unknown ids and dismissing the last one are refused with a note); `{"active": [...]}` still replaces the whole team.

## The TelemetrySnapshot (top level)

`project_name, project_path, team_dir_exists, server_time, server_epoch, dashboard_version, config, active_providers,
status` (lanes, agents, phase — from `status.json`), `goals, checkpoint, scene, shared` (memory, team log, groups, claims),
`documents, provider_limits` (5 h / week usage), `github` (issue columns), `orcha` (`server` heartbeat, `results`, `pending`,
`briefings`, `todos`, `repo`, `questions`, `mcp`, `extensions`). Full shape: `schemas/api-telemetry.schema.json`.
