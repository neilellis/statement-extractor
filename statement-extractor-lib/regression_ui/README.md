# Regression UI

Local FastAPI + vanilla-JS web app for iterating on the YAML-fixture regression suite. Complements the pytest runner (`tests/test_regression_fixtures.py`) — does **not** replace it. The pre-push hook still runs the pytest suite as the gate.

## What it's for

- Browse, edit, create, and delete fixtures under `tests/fixtures/regression/`.
- **Form-based editor** with per-expectation cards for the rule fields (`must_resolve`, the four regex rules, `reason`). Raw-YAML tab still available for power users and copy/paste; switching tabs round-trips through `parse-yaml` / `render-yaml` on the server so PyYAML is authoritative.
- **Live log streaming**: clicking Run opens a Server-Sent Events connection. Pipeline log lines stream into the "Log" results tab as they're emitted, so you can watch entity-resolution decisions happen in real time instead of staring at a spinner. The toolbar has a level selector (`DEBUG` / `INFO` / `WARNING` / `ERROR`, default `INFO`). The server forces `basicConfig(force=True)` at startup and explicitly lowers `statement_extractor`, `corp_entity_db`, `transformers`, and `gliner2` to the chosen level for the duration of each run — necessary because `transformers` and friends attach handlers at import time before our basicConfig would otherwise run, which silently makes `basicConfig` a no-op.
- **Analyse** button: after a run completes, generates a self-contained Markdown prompt (fixture + expectations + full `RunResult` JSON + log excerpt) and renders it in the **Analysis** tab. One-click **Copy to clipboard**; paste into a Claude Code session running in the corp-extractor repo for a free, repo-aware triage and fix plan. No CLI calls from the server, no API spend.
- **JSON** tab: full `RunResult` (statements, canonical entities, failures, error, durations) rendered with syntax-highlighted keys/values and collapsible objects/arrays — vanilla JS, no library, uses `<details>` for collapse state. Arrays like `canonical_entities` and `statements` start collapsed for a compact bird's-eye view.
- Inspect every `CanonicalEntity` the pipeline produced, with `canonical_id` / `canonical_name` / `match_method` — the same view the test asserts against, so you can pick rules empirically instead of guessing.

## Run

From `statement-extractor-lib/`:

```bash
uv run python -m regression_ui.server
```

Open <http://localhost:8123/>.

The pipeline loads lazily on the **first Run click**. First run: ~30 s warm-cache, several minutes cold. Subsequent runs in the same session: dominated by per-entity LLM qualifier calls (typically 1–3 s/entity).

Stop with `Ctrl+C`.

## Layout

```
regression_ui/
├── server.py     # FastAPI app + endpoints
├── index.html    # single-page UI (vanilla JS, no build step)
└── README.md
```

Fixtures stay where pytest expects them — `statement-extractor-lib/tests/fixtures/regression/*.yaml` — so any edit you make in the UI is picked up by the next pytest run and by the pre-push hook.

## Endpoints (handy for scripting / curl)

| Method | Path | Notes |
|---|---|---|
| `GET` | `/api/health` | fixture count + pipeline status + `run_in_progress` |
| `GET` | `/api/fixtures` | list with rule counts |
| `GET` | `/api/fixtures/{name}` | raw YAML text |
| `PUT` | `/api/fixtures/{name}` | save raw YAML (validates schema + name match) |
| `GET` | `/api/fixtures/{name}/parsed` | structured fixture JSON (used by the Form editor) |
| `PUT` | `/api/fixtures/{name}/parsed` | save structured JSON; server serialises to YAML with `|` block scalars for multi-line strings |
| `POST` | `/api/fixtures/parse-yaml` | pure transformation: `{yaml_text}` → structured JSON (used by YAML→Form tab switch) |
| `POST` | `/api/fixtures/render-yaml` | pure transformation: structured JSON → `{yaml_text}` (used by Form→YAML tab switch) |
| `POST` | `/api/fixtures` | create with `{name, yaml_text?}` — omitted `yaml_text` writes a template |
| `DELETE` | `/api/fixtures/{name}` | remove the file |
| `POST` | `/api/fixtures/{name}/run` | synchronous run, returns full `RunResult` JSON when finished (useful for curl). Also caches the result so `/analyse-prompt` works afterwards (with an empty log section since this path doesn't capture logs). |
| `GET` | `/api/fixtures/{name}/run-stream` | **Server-Sent Events** — streams pipeline logs while a run is in flight, then exactly one `event: done` (with `RunResult`) or `event: error`. Also fills the per-fixture last-run cache (result + last 200 log lines) used by `/analyse-prompt`. |
| `GET` | `/api/fixtures/{name}/analyse-prompt` | returns `{"prompt": "<markdown>"}` — a self-contained Markdown prompt embedding the fixture, the full `RunResult` JSON, and a log excerpt. `404` if no cached run for this fixture. |

Concurrent runs are rejected with HTTP `409`. The lock is held until the pipeline future actually completes, even if the client disconnects mid-stream.

### SSE event format

The streaming endpoint emits `text/event-stream` frames:

- `event: hello` — sent immediately so the browser knows the stream is alive (`{name}`).
- `event: log` — one record per emitted log line: `{ts, level, logger, message}`.
- `event: done` — exactly once at the end with the same shape as `POST /run`'s JSON body.
- `event: error` — exactly once if the run itself raised (replaces `done`).

Slug constraint: `^[a-z0-9][a-z0-9_-]{0,63}$`. The YAML's top-level `name:` must match the slug — both the file and pytest's parametrize ID depend on it.

## Caveats

- **Single-user, localhost-only.** Bound to `127.0.0.1:8123`. No auth.
- **Pipeline is cached.** Edits to plugin code under `src/statement_extractor/` won't take effect until you restart the server — the loaded pipeline holds the old code. Restart after qualifier / extractor / labeler changes.
- **Not a CI gate.** The pre-push hook runs the **pytest** suite, not this UI. Use the UI to iterate; commit YAML changes and let pytest run the whole suite on push.
