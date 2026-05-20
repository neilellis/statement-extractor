---
name: regression-tests
description: Manage YAML-fixture regression tests for the corp-extractor pipeline. Use when adding a new regression case, debugging a failing fixture, running the slow suite, or interpreting pre-push hook output.
allowed-tools: Bash(uv:*), Bash(pytest:*), Bash(git:*), Read, Edit, Write
---

# corp-extractor regression-test suite

Fixture-driven, end-to-end regression tests that run the **real** `ExtractionPipeline` against a known article and assert structured rules on the output. Each known bug becomes a permanent YAML fixture. The suite gates `git push` via a local pre-push hook.

## Where things live

- Fixtures: `statement-extractor-lib/tests/fixtures/regression/*.yaml`
- Loader / assertion helper: `statement-extractor-lib/tests/_regression.py`
- Pytest runner: `statement-extractor-lib/tests/test_regression_fixtures.py`
- Pre-push hook: `.githooks/pre-push` (activate per clone with `git config core.hooksPath .githooks`)

The runner is parametrised — any new `*.yaml` is auto-discovered. The pipeline fixture is **module-scoped**, so adding more fixtures costs only the extra `pipeline.process(text)` time, not another full model load.

## Fixture schema

```yaml
name: <slug>                       # matches the filename stem; used as the pytest test id
description: |                     # optional — explain the bug and intent
  Why this case exists.
text: |                            # the input text passed to ExtractionPipeline.process()
  The article body, multi-line, verbatim.
expect:
  min_statements: 5                # optional; default 0
  entities:
    - text: "Surface Form"         # case-insensitive; matched against CanonicalEntity.qualified_entity.original_text
      must_resolve: true           # ≥1 matching CanonicalEntity has non-null canonical_match.canonical_id
      canonical_id_matches: "^wikidata:Q"            # regex; ≥1 must match
      canonical_name_matches: "(?i)apple inc"        # regex; ≥1 must match
      canonical_id_must_not_match: "^UK-CH:"         # regex; EVERY match must NOT match
      canonical_name_must_not_match: "(?i)evil corp" # regex; EVERY match must NOT match
      reason: "free-text note shown on failure"
```

### Rule semantics (cheat sheet)

| Field | Quantifier | Meaning |
|---|---|---|
| `must_resolve` | ∃ | at least one CanonicalEntity for this surface text resolved to **some** canonical_id |
| `canonical_id_matches` | ∃ | at least one matching CanonicalEntity has a canonical_id satisfying the regex |
| `canonical_name_matches` | ∃ | same, for canonical_name |
| `canonical_id_must_not_match` | ∀ | **every** matching CanonicalEntity has canonical_id NOT satisfying the regex (null is OK) |
| `canonical_name_must_not_match` | ∀ | same, for canonical_name |
| `min_statements` | – | `len(ctx.labeled_statements) >= N` |

If a fixture references a surface text that the pipeline didn't extract at all, that is a failure — the entity disappearing is itself a regression worth catching.

Regex tips: anchor with `^` for canonical-id prefixes (`^wikidata:Q`, `^UK-CH:`, `^SEC-CIK:`). Use `(?i)` for case-insensitive name matches. The failure message includes the observed `canonical_id` / `canonical_name`, so writing a bad regex is debuggable.

## Adding a new regression case

1. Save the input text to a new YAML file under `tests/fixtures/regression/`. Filename should be a short slug (e.g. `apple_iphone_pricing.yaml`); `name:` inside must match the stem.
2. Decide rules:
   - For each **mismatch bug** (entity X wrongly resolved to canonical Y), write `canonical_id_must_not_match` or `canonical_name_must_not_match`.
   - For each **expected resolution** that should remain stable, write `must_resolve: true` and (when known) `canonical_id_matches: "^wikidata:Q"` or the relevant prefix.
   - Add `min_statements:` if the bug also caused over- or under-extraction.
3. Validate the YAML loads correctly:
   ```bash
   cd statement-extractor-lib
   uv run python -c "from tests._regression import RegressionFixture, discover_fixtures; [print(p.name, '->', RegressionFixture.from_yaml(p).name, len(RegressionFixture.from_yaml(p).expect.entities), 'rules') for p in discover_fixtures()]"
   ```
4. Run just the new fixture:
   ```bash
   uv run pytest tests/test_regression_fixtures.py -v -m slow -k "<slug>"
   ```

## Running the suite

```bash
cd statement-extractor-lib
uv run pytest tests/test_regression_fixtures.py -v -m slow            # all fixtures
uv run pytest tests/test_regression_fixtures.py -m slow -k electric   # one
uv run pytest -m "not slow"                                            # everything except slow
```

First run on a new machine downloads several GB (entity DB + embeddinggemma + Gemma-3-12B GGUF + T5-Gemma + GLiNER2). Subsequent runs ≈ 30 s model load + 1–2 s/entity for qualifier LLM calls.

## Debugging a failing fixture

The assertion message lists every failed rule with the observed canonical_id / canonical_name. The common failure modes:

- **`must_resolve: true` failed with all `canonical_id=None`** — the qualifier rejected. Two pre-LLM places to look first:
  1. Was the entity even returned by the embedding DB? Check the qualifier's debug log for "Found N candidates".
  2. Did `min_similarity` filter cut the right candidate before the boost was applied? Famous-people queries (name + extracted role + extracted org) often score 0.4–0.48 raw against a DB record that uses a different role/org; the +0.25 exact-name boost brings them to ~0.7. Person qualifier filters on the boosted score; if you're modifying the org qualifier (`embedding_company.py`), do the same.
- **`canonical_id_must_not_match` violated** — the LLM disambiguator picked a wrong-kind-of-thing. Look at `COMPANY_MATCH_PROMPT` / `PERSON_MATCH_PROMPT`. Don't relax the rule unless the canonical match is actually correct.
- **Surface text never appears in `ctx.canonical_entities`** — extraction (Stage 1–2) lost the entity. Likely a splitter or GLiNER2 issue, not a qualifier one.

Useful one-shot probe script template for the person qualifier (drop in `/tmp/`):

```python
from statement_extractor.plugins.qualifiers.person import PersonQualifierPlugin, PERSON_MATCH_PROMPT
plugin = PersonQualifierPlugin(use_llm=True, use_database=True, auto_download_db=True)
emb = plugin._get_embedder().embed("Mary Barra | CEO | General Motors")
for rec, sim in plugin._get_database().search(emb, top_k=10):
    print(f"{sim:.3f}  {rec.name!r}  wikidata={rec.source_id!r}  role={rec.known_for_role!r}  org={rec.known_for_org_name!r}")
```

Run with `uv run python /tmp/probe.py` from `statement-extractor-lib/`. This skips the full pipeline and is the fastest way to isolate "DB has the wrong record" from "filter cut a good record" from "LLM rejected a good candidate".

## Local web UI (`regression_ui/`)

For interactive iteration there's a local FastAPI app that uses the same loader/asserter as pytest. Start it from `statement-extractor-lib/`:

```bash
uv run python -m regression_ui.server         # serves http://localhost:8123/
```

What it offers:

- Sidebar list of fixtures with rule counts.
- **Two editor tabs:** *Form* (default — per-expectation cards with the rule fields surfaced as inputs/checkboxes) and *YAML* (raw textarea). Switching tabs round-trips through the server (`POST /api/fixtures/parse-yaml` and `/render-yaml`) so PyYAML is authoritative and multi-line strings stay in `|` block scalar form.
- **Live log streaming.** Click Run and the "Log" results tab fills with pipeline INFO/WARNING records in real time via Server-Sent Events (`GET /api/fixtures/{name}/run-stream`). Watch entity-resolution decisions happen — qualifier candidate lists, LLM verdicts, matches — instead of staring at a spinner. Toolbar `DEBUG` / `INFO` / `WARNING` / `ERROR` selector lets you dial volume.
- **Analyse** button: after a run, generates a self-contained Markdown prompt (fixture + expectations + full `RunResult` JSON + log excerpt). Copy and paste into a Claude Code session running in the corp-extractor repo. The prompt asks Claude to *review whether the extraction output is correct for the input* — not just to explain rule failures, so even a "passed" run can surface missed entities or wrong canonical IDs — then propose a concrete fix plan citing file paths. No CLI calls from the server; no API spend.
- **JSON** results tab: full `RunResult` (now including `statements` with subject/predicate/object texts and canonical IDs, plus canonical entities, failures, error, durations) rendered with syntax-coloured keys/values and collapsible `{ … }` / `[ … ]` blocks. **Copy JSON** button. Useful when debugging an obscure field that isn't surfaced in the Summary / Canonical entities / Failures tabs.
- Tabbed results pane: *Log* | *Summary* | *Canonical entities* | *Failures* | *Analysis* | *JSON*. Auto-focuses Canonical entities on pass and Summary on fail so the interesting view is immediately visible.
- "New" creates an empty fixture from a template; the slug must satisfy `^[a-z0-9][a-z0-9_-]{0,63}$`.
- Run executes the **real** `ExtractionPipeline` on `text` and renders the same assertions pytest would run, plus the full table of `CanonicalEntity` records (text / canonical_id / canonical_name / method / confidence). Pick rules empirically by inspecting what actually came out, rather than guessing.
- The pipeline is loaded once on the first Run click and cached in-process. **Restart the server after editing plugin code under `src/statement_extractor/`** — the cached pipeline holds the old code.
- Edits land directly in `tests/fixtures/regression/*.yaml`, so the next pytest run and the pre-push hook pick them up automatically.

Use the UI to author and debug fixtures; use pytest (and the pre-push hook) as the gate. The UI is single-user, localhost-only, no auth.

Endpoints (handy for scripted bulk edits / curl):

| Method | Path |
|---|---|
| `GET`    | `/api/health` |
| `GET`    | `/api/fixtures` |
| `GET`    | `/api/fixtures/{name}` (raw YAML) |
| `PUT`    | `/api/fixtures/{name}` (validates schema + name) |
| `GET`    | `/api/fixtures/{name}/parsed` (structured JSON) |
| `PUT`    | `/api/fixtures/{name}/parsed` (server serialises to YAML) |
| `POST`   | `/api/fixtures/parse-yaml` (pure transform) |
| `POST`   | `/api/fixtures/render-yaml` (pure transform) |
| `POST`   | `/api/fixtures` (`{name, yaml_text?}`) |
| `DELETE` | `/api/fixtures/{name}` |
| `POST`   | `/api/fixtures/{name}/run` (sync, returns full RunResult incl. `statements`) |
| `GET`    | `/api/fixtures/{name}/run-stream` (SSE — log + done/error events) |
| `GET`    | `/api/fixtures/{name}/analyse-prompt` (returns `{prompt}` — Markdown to paste into Claude Code) |

Concurrent runs return `409`. The lock stays held until the pipeline future actually completes, even if the browser closes the stream — so closing a tab mid-run doesn't let a second run capture the first run's still-flowing logs.

See `regression_ui/README.md` for more.

## Pre-push hook

The hook (`.githooks/pre-push`) runs this suite on every `git push`. Activate once per clone:

```bash
git config core.hooksPath .githooks
```

To bypass intentionally (docs-only push, hot-fix, etc.):

```bash
git push --no-verify
```

**Common gotcha**: the suite takes ~9 minutes; if `~/.ssh/config` has no `ServerAliveInterval` for `github.com`, the SSH connection idles out and the post-hook push fails with SIGPIPE / exit 141 **even when the suite passed**. Fix in `~/.ssh/config`:

```
Host github.com
  ServerAliveInterval 30
  ServerAliveCountMax 20
```

## When NOT to use this suite

- **Quick unit tests for a single plugin** — use `tests/test_*.py` with mocks. The regression suite is for end-to-end behavioural anchors, not isolated function tests.
- **Library-internal refactors with no observable behaviour change** — running the slow suite is wasteful; rely on `pytest -m "not slow"`.
- **Reproducing a bug before you have a fix** — start with the `/tmp/probe.py` pattern above. Promote to a YAML fixture only once you understand which assertion captures the bug class.
