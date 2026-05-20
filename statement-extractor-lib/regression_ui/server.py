"""Local FastAPI UI for the YAML-fixture regression suite.

Complements the pytest runner — does NOT replace it. Designed for fast iteration
on fixture text and assertions: list, edit, run, and add fixtures from a browser.

Run from ``statement-extractor-lib/``:

    uv run python -m regression_ui.server

Then open http://localhost:8123/.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import sys
import time
import traceback
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Any, Optional

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

LIB_ROOT = Path(__file__).resolve().parent.parent  # statement-extractor-lib/
TESTS_DIR = LIB_ROOT / "tests"
FIXTURES_DIR = TESTS_DIR / "fixtures" / "regression"
STATIC_DIR = Path(__file__).resolve().parent

# Reuse the same loader/asserter that pytest uses, so the UI and the suite stay in lockstep.
if str(LIB_ROOT) not in sys.path:
    sys.path.insert(0, str(LIB_ROOT))
from tests._regression import (  # noqa: E402
    RegressionFixture,
    assert_against,
)

logger = logging.getLogger("regression_ui")

# Library loggers we explicitly bring up to INFO so their records can reach our
# QueueHandler (attached to root in /run-stream). Defense in depth: some loaders
# (transformers, huggingface_hub) attach handlers / call basicConfig on import
# before our basicConfig runs, which can otherwise leave root at WARNING.
_TARGET_LOGGER_NAMES = ("statement_extractor", "corp_entity_db", "transformers", "gliner2")


def _setup_logging() -> None:
    # ``force=True`` clears any handler some earlier import installed on root and
    # installs ours; otherwise basicConfig is a no-op when handlers exist.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger().setLevel(logging.INFO)
    for ns in _TARGET_LOGGER_NAMES:
        logging.getLogger(ns).setLevel(logging.INFO)


_setup_logging()

# Slug constraint — must match the filename stem so the YAML and the file agree.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _fixture_path(name: str) -> Path:
    if not _SLUG.match(name):
        raise HTTPException(status_code=400, detail=f"invalid fixture name {name!r} (use lowercase, digits, _, -)")
    return FIXTURES_DIR / f"{name}.yaml"


# ----- pipeline lazy singleton ---------------------------------------------------

class _PipelineHolder:
    """Loads ExtractionPipeline once and reuses it. Thread-safe."""

    def __init__(self) -> None:
        self._pipeline: Any = None
        self._lock = Lock()
        self._loading = False
        self._error: Optional[str] = None

    @property
    def loaded(self) -> bool:
        return self._pipeline is not None

    @property
    def loading(self) -> bool:
        return self._loading

    @property
    def error(self) -> Optional[str]:
        return self._error

    def get(self):
        if self._pipeline is not None:
            return self._pipeline
        with self._lock:
            if self._pipeline is not None:
                return self._pipeline
            self._loading = True
            try:
                from statement_extractor.pipeline import ExtractionPipeline, PipelineConfig

                logger.info("Loading ExtractionPipeline (one-time)...")
                t0 = time.time()
                self._pipeline = ExtractionPipeline(PipelineConfig())
                logger.info("Pipeline loaded in %.1fs", time.time() - t0)
                return self._pipeline
            except Exception as e:
                self._error = f"{type(e).__name__}: {e}"
                logger.exception("Pipeline load failed")
                raise
            finally:
                self._loading = False


pipeline_holder = _PipelineHolder()

# Single-worker executor: pipeline holds heavy GPU/state, one run at a time.
_run_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="regression-run")
_run_lock = Lock()


# ----- request / response models -------------------------------------------------

class FixtureSummary(BaseModel):
    name: str
    entity_rules: int
    min_statements: int
    description: Optional[str] = None


class FixturePayload(BaseModel):
    name: str
    yaml_text: str


class CreateFixturePayload(BaseModel):
    name: str
    yaml_text: Optional[str] = None  # if None, a template is used


class YamlTextPayload(BaseModel):
    yaml_text: str


class CanonicalEntityView(BaseModel):
    text: str
    canonical_id: Optional[str]
    canonical_name: Optional[str]
    match_method: Optional[str]
    match_confidence: Optional[float]


class StatementView(BaseModel):
    subject_text: str
    subject_canonical_id: Optional[str] = None
    predicate: str
    object_text: str
    object_canonical_id: Optional[str] = None
    source_text: Optional[str] = None
    sentiment: Optional[str] = None
    relation_type: Optional[str] = None
    taxonomy: list[str] = []


class RunResult(BaseModel):
    status: str  # passed | failed | error
    duration_seconds: float
    statements_count: int
    statements: list[StatementView] = []
    canonical_entities: list[CanonicalEntityView]
    failures: list[str]  # one rule failure per line
    error: Optional[str] = None
    error_traceback: Optional[str] = None


TEMPLATE_YAML = """\
name: {name}
description: |
  One-line summary of the bug or behaviour this fixture pins down.
text: |
  Paste the input article here. Multiple paragraphs OK.
expect:
  min_statements: 1
  entities:
    - text: "Some Entity"
      must_resolve: true
      canonical_id_matches: "^wikidata:Q"
"""


# ----- YAML helpers --------------------------------------------------------------

class _FixtureYamlDumper(yaml.SafeDumper):
    """SafeDumper that emits multi-line strings as ``|`` block scalars."""


def _str_presenter(dumper, data):
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_FixtureYamlDumper.add_representer(str, _str_presenter)


def _dump_yaml(data: dict) -> str:
    """Serialise a fixture dict to YAML preserving key order and using ``|`` for multi-line strings."""
    return yaml.dump(
        data,
        Dumper=_FixtureYamlDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=10_000,
    )


def _fixture_to_ordered_dict(fixture: RegressionFixture) -> dict:
    """Convert a validated fixture to a dict with stable top-level ordering."""
    d: dict[str, Any] = {"name": fixture.name}
    if fixture.description is not None:
        d["description"] = fixture.description
    d["text"] = fixture.text
    expect: dict[str, Any] = {}
    if fixture.expect.min_statements:
        expect["min_statements"] = fixture.expect.min_statements
    expect["entities"] = [
        {
            k: v
            for k, v in {
                "text": e.text,
                "must_resolve": e.must_resolve if e.must_resolve else None,
                "canonical_id_matches": e.canonical_id_matches,
                "canonical_name_matches": e.canonical_name_matches,
                "canonical_id_must_not_match": e.canonical_id_must_not_match,
                "canonical_name_must_not_match": e.canonical_name_must_not_match,
                "reason": e.reason,
            }.items()
            if v is not None
        }
        for e in fixture.expect.entities
    ]
    d["expect"] = expect
    return d


# ----- app + endpoints -----------------------------------------------------------

app = FastAPI(title="corp-extractor regression UI")


@app.get("/", include_in_schema=False)
def root():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health():
    return {
        "fixtures_dir": str(FIXTURES_DIR),
        "fixtures_count": len(list(FIXTURES_DIR.glob("*.yaml"))) if FIXTURES_DIR.is_dir() else 0,
        "pipeline_loaded": pipeline_holder.loaded,
        "pipeline_loading": pipeline_holder.loading,
        "pipeline_error": pipeline_holder.error,
        "run_in_progress": _run_lock.locked(),
        "fixtures_with_cached_run": sorted(_last_runs.keys()),
    }


@app.get("/api/fixtures", response_model=list[FixtureSummary])
def list_fixtures():
    if not FIXTURES_DIR.is_dir():
        return []
    out: list[FixtureSummary] = []
    for path in sorted(FIXTURES_DIR.glob("*.yaml")):
        try:
            fx = RegressionFixture.from_yaml(path)
            out.append(
                FixtureSummary(
                    name=fx.name,
                    entity_rules=len(fx.expect.entities),
                    min_statements=fx.expect.min_statements,
                    description=fx.description,
                )
            )
        except Exception as e:
            out.append(
                FixtureSummary(
                    name=path.stem,
                    entity_rules=0,
                    min_statements=0,
                    description=f"(invalid YAML: {e})",
                )
            )
    return out


@app.get("/api/fixtures/{name}")
def get_fixture(name: str):
    path = _fixture_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"fixture {name!r} not found")
    return {"name": name, "yaml_text": path.read_text(encoding="utf-8")}


@app.put("/api/fixtures/{name}")
def save_fixture(name: str, body: FixturePayload):
    if body.name != name:
        raise HTTPException(status_code=400, detail="body.name must match URL")
    path = _fixture_path(name)
    try:
        parsed = yaml.safe_load(body.yaml_text)
        fixture = RegressionFixture.model_validate(parsed)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"YAML/schema error: {e}")
    if fixture.name != name:
        raise HTTPException(
            status_code=400,
            detail=f"fixture name in YAML ({fixture.name!r}) must match URL ({name!r})",
        )
    path.write_text(body.yaml_text, encoding="utf-8")
    return {"saved": str(path)}


@app.post("/api/fixtures")
def create_fixture(body: CreateFixturePayload):
    path = _fixture_path(body.name)
    if path.exists():
        raise HTTPException(status_code=409, detail=f"fixture {body.name!r} already exists")
    yaml_text = body.yaml_text or TEMPLATE_YAML.format(name=body.name)
    try:
        parsed = yaml.safe_load(yaml_text)
        fixture = RegressionFixture.model_validate(parsed)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"YAML/schema error: {e}")
    if fixture.name != body.name:
        raise HTTPException(
            status_code=400,
            detail=f"fixture name in YAML ({fixture.name!r}) must match request ({body.name!r})",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml_text, encoding="utf-8")
    return {"created": str(path)}


@app.delete("/api/fixtures/{name}")
def delete_fixture(name: str):
    path = _fixture_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"fixture {name!r} not found")
    path.unlink()
    return {"deleted": str(path)}


# ----- structured (parsed) endpoints --------------------------------------------

@app.get("/api/fixtures/{name}/parsed")
def get_fixture_parsed(name: str):
    """Return the fixture as structured JSON (for the form editor)."""
    path = _fixture_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"fixture {name!r} not found")
    try:
        fixture = RegressionFixture.from_yaml(path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"failed to parse {path.name}: {e}")
    return fixture.model_dump()


@app.put("/api/fixtures/{name}/parsed")
async def save_fixture_parsed(name: str, request: Request):
    """Accept structured fixture JSON; serialise to YAML and save."""
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"invalid JSON: {e}")
    path = _fixture_path(name)
    try:
        fixture = RegressionFixture.model_validate(body)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"schema error: {e}")
    if fixture.name != name:
        raise HTTPException(
            status_code=400,
            detail=f"fixture name in body ({fixture.name!r}) must match URL ({name!r})",
        )
    yaml_text = _dump_yaml(_fixture_to_ordered_dict(fixture))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml_text, encoding="utf-8")
    return {"saved": str(path), "yaml_text": yaml_text}


@app.post("/api/fixtures/parse-yaml")
def parse_yaml(body: YamlTextPayload):
    """Parse YAML text → structured JSON. Used by the YAML→Form tab switch."""
    try:
        parsed = yaml.safe_load(body.yaml_text)
        fixture = RegressionFixture.model_validate(parsed)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"YAML/schema error: {e}")
    return fixture.model_dump()


@app.post("/api/fixtures/render-yaml")
async def render_yaml(request: Request):
    """Render structured fixture JSON → YAML text. Used by the Form→YAML tab switch."""
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"invalid JSON: {e}")
    try:
        fixture = RegressionFixture.model_validate(body)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"schema error: {e}")
    return {"yaml_text": _dump_yaml(_fixture_to_ordered_dict(fixture))}


# ----- run (sync + streaming) ----------------------------------------------------

def _collect_canonical_view(ctx) -> list[CanonicalEntityView]:
    out: list[CanonicalEntityView] = []
    for ce in ctx.canonical_entities.values():
        cm = ce.canonical_match
        out.append(
            CanonicalEntityView(
                text=ce.qualified_entity.original_text,
                canonical_id=cm.canonical_id if cm else None,
                canonical_name=cm.canonical_name if cm else None,
                match_method=cm.match_method if cm else None,
                match_confidence=cm.match_confidence if cm else None,
            )
        )
    out.sort(key=lambda e: (e.canonical_id is None, e.text.lower()))
    return out


def _canonical_id_for(canonical) -> Optional[str]:
    if canonical is None:
        return None
    cm = getattr(canonical, "canonical_match", None)
    if cm and cm.canonical_id:
        return cm.canonical_id
    ids = getattr(getattr(canonical, "qualified_entity", None), "qualifiers", None)
    if ids and getattr(ids, "identifiers", None):
        return ids.identifiers.get("canonical_id")
    return None


def _collect_statements_view(ctx) -> list[StatementView]:
    """Project every LabeledStatement in the context into a flat StatementView."""
    out: list[StatementView] = []
    for ls in getattr(ctx, "labeled_statements", []) or []:
        try:
            stmt = ls.statement
            subj = ls.subject_canonical
            obj = ls.object_canonical
            sentiment = ls.get_label("sentiment") if hasattr(ls, "get_label") else None
            relation = ls.get_label("relation_type") if hasattr(ls, "get_label") else None
            taxonomy = [
                f"{t.category}:{t.label}"
                for t in (getattr(ls, "taxonomy_results", []) or [])
            ]
            out.append(
                StatementView(
                    subject_text=stmt.subject.text if stmt and stmt.subject else "",
                    subject_canonical_id=_canonical_id_for(subj),
                    predicate=stmt.predicate if stmt else "",
                    object_text=stmt.object.text if stmt and stmt.object else "",
                    object_canonical_id=_canonical_id_for(obj),
                    source_text=getattr(stmt, "source_text", None) if stmt else None,
                    sentiment=str(sentiment.label_value) if sentiment else None,
                    relation_type=str(relation.label_value) if relation else None,
                    taxonomy=taxonomy,
                )
            )
        except Exception:
            # Don't let one mangled statement break the whole projection.
            logger.exception("Failed to project a labeled statement; skipping")
    return out


def _run_fixture_sync(name: str) -> RunResult:
    """Common run path: load fixture, ensure pipeline, process text, assert. Returns a RunResult."""
    # Emitted via the regression_ui logger so a streaming client always sees at
    # least one event at the start of every run — even if the library is silent
    # for the first 30 s of model load.
    logger.info("Starting regression run for fixture %r", name)

    path = _fixture_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"fixture {name!r} not found")

    try:
        fixture = RegressionFixture.from_yaml(path)
    except Exception as e:
        return RunResult(
            status="error",
            duration_seconds=0.0,
            statements_count=0,
            canonical_entities=[],
            failures=[],
            error=f"failed to load fixture: {e}",
            error_traceback=traceback.format_exc(),
        )

    try:
        pipeline = pipeline_holder.get()
    except Exception as e:
        return RunResult(
            status="error",
            duration_seconds=0.0,
            statements_count=0,
            canonical_entities=[],
            failures=[],
            error=f"pipeline failed to load: {e}",
            error_traceback=traceback.format_exc(),
        )

    t0 = time.time()
    try:
        ctx = pipeline.process(fixture.text)
    except Exception as e:
        return RunResult(
            status="error",
            duration_seconds=time.time() - t0,
            statements_count=0,
            canonical_entities=[],
            failures=[],
            error=f"pipeline.process raised: {e}",
            error_traceback=traceback.format_exc(),
        )

    duration = time.time() - t0
    canonical_view = _collect_canonical_view(ctx)
    statements_view = _collect_statements_view(ctx)
    statements_count = len(ctx.labeled_statements)

    try:
        assert_against(fixture, ctx)
    except AssertionError as e:
        message = str(e)
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        failures = [line.lstrip("- ").strip() for line in lines[1:]] if len(lines) > 1 else lines
        return RunResult(
            status="failed",
            duration_seconds=duration,
            statements_count=statements_count,
            statements=statements_view,
            canonical_entities=canonical_view,
            failures=failures,
        )
    except Exception as e:
        return RunResult(
            status="error",
            duration_seconds=duration,
            statements_count=statements_count,
            statements=statements_view,
            canonical_entities=canonical_view,
            failures=[],
            error=f"assert_against raised non-Assertion error: {e}",
            error_traceback=traceback.format_exc(),
        )

    return RunResult(
        status="passed",
        duration_seconds=duration,
        statements_count=statements_count,
        statements=statements_view,
        canonical_entities=canonical_view,
        failures=[],
    )


@app.post("/api/fixtures/{name}/run", response_model=RunResult)
def run_fixture(name: str):
    if not _run_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="another run is already in progress")
    try:
        result = _run_fixture_sync(name)
        # Sync runs have no captured log stream; we still cache so /analyse-prompt works.
        _store_last_run(name, result, log_lines=[])
        return result
    finally:
        _run_lock.release()


class _QueueHandler(logging.Handler):
    """A logging handler that buffers formatted records into a queue and an optional ring buffer.

    The queue is consumed by the SSE generator (one event per record). The ring buffer
    retains the last N records so they can be embedded in the analyse-prompt after the
    SSE stream has long since closed.
    """

    def __init__(
        self,
        q: "queue.SimpleQueue[dict]",
        ring: Optional["deque[dict]"] = None,
        level: int = logging.INFO,
    ) -> None:
        super().__init__(level=level)
        self._queue = q
        self._ring = ring

    def emit(self, record: logging.LogRecord) -> None:
        try:
            row = {
                "ts": record.created,
                "level": record.levelname,
                "logger": record.name,
                "message": self.format(record),
            }
            self._queue.put_nowait(row)
            if self._ring is not None:
                self._ring.append(row)
        except Exception:
            pass  # never let logging break the app


# Last-run cache for the Analyse endpoint. Keyed by fixture name; cleared on server restart.
_LOG_RING_MAX = 200
_last_runs: dict[str, dict] = {}
_last_runs_lock = Lock()


def _store_last_run(name: str, result: RunResult, log_lines: list[dict]) -> None:
    with _last_runs_lock:
        _last_runs[name] = {"result": result, "log_lines": log_lines}


def _sse_event(event: str, data: Any) -> bytes:
    """Format one SSE event."""
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


@app.get("/api/fixtures/{name}/run-stream")
async def run_fixture_stream(name: str, request: Request, level: str = "INFO"):
    """Run a fixture and stream log lines + final RunResult as Server-Sent Events.

    Use ``new EventSource(...)`` on the client. The stream emits ``event: log`` frames
    while the pipeline runs, then exactly one terminal frame: ``event: done`` (with the
    RunResult JSON) or ``event: error``.

    Query params:
      - ``level``: minimum log level captured (``DEBUG`` / ``INFO`` / ``WARNING`` / ``ERROR``).
        Defaults to ``INFO``. Setting to ``DEBUG`` exposes every record but is very chatty.

    If the client disconnects mid-run, the future continues to completion. The lock and
    the log handler are released by a ``done_callback`` on the future — not by the
    generator's finally — so a subsequent run does not start until the previous one is
    fully done, and the second run's handler doesn't accidentally capture residual logs
    from the still-running first run.
    """
    if not _run_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="another run is already in progress")

    path = _fixture_path(name)
    if not path.is_file():
        _run_lock.release()
        raise HTTPException(status_code=404, detail=f"fixture {name!r} not found")

    log_level = getattr(logging, level.upper(), logging.INFO)
    log_queue: "queue.SimpleQueue[dict]" = queue.SimpleQueue()
    log_ring: "deque[dict]" = deque(maxlen=_LOG_RING_MAX)
    handler = _QueueHandler(log_queue, ring=log_ring, level=log_level)
    handler.setFormatter(logging.Formatter("%(message)s"))

    # Lower the root and library loggers to the requested level for the duration
    # of this run. We restore in the done callback. Without this, records below
    # the effective level are dropped before they ever reach our handler.
    root = logging.getLogger()
    prior_root_level = root.level
    prior_target_levels: dict[str, int] = {}
    root.setLevel(log_level)
    for ns in _TARGET_LOGGER_NAMES:
        lg = logging.getLogger(ns)
        prior_target_levels[ns] = lg.level
        lg.setLevel(log_level)
    root.addHandler(handler)

    future: Future = _run_executor.submit(_run_fixture_sync, name)

    def _on_done(fut: Future) -> None:
        try:
            root.removeHandler(handler)
            root.setLevel(prior_root_level)
            for ns, lvl in prior_target_levels.items():
                logging.getLogger(ns).setLevel(lvl)
            # Cache the result + captured log lines for the analyse-prompt endpoint.
            try:
                result = fut.result()
                if isinstance(result, RunResult):
                    _store_last_run(name, result, list(log_ring))
            except Exception:
                logger.exception("Failed to cache last-run state for %r", name)
        finally:
            try:
                _run_lock.release()
            except RuntimeError:
                pass  # already released somehow

    future.add_done_callback(_on_done)

    async def stream():
        try:
            yield _sse_event("hello", {"name": name})
            while True:
                drained_any = False
                while True:
                    try:
                        record = log_queue.get_nowait()
                    except queue.Empty:
                        break
                    drained_any = True
                    yield _sse_event("log", record)
                if future.done():
                    # Final drain.
                    while True:
                        try:
                            record = log_queue.get_nowait()
                        except queue.Empty:
                            break
                        yield _sse_event("log", record)
                    try:
                        result: RunResult = future.result()
                        yield _sse_event("done", result.model_dump())
                    except Exception as e:
                        yield _sse_event(
                            "error",
                            {"error": str(e), "traceback": traceback.format_exc()},
                        )
                    return
                if await request.is_disconnected():
                    logger.info("client disconnected mid-run; future continues in background")
                    return
                if not drained_any:
                    await asyncio.sleep(0.15)
        finally:
            # Cleanup lives in _on_done (fires when the future actually finishes).
            pass

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ----- analyse-prompt ------------------------------------------------------------

_ARTICLE_CAP_BYTES = 8 * 1024


def _format_expectations(fixture: RegressionFixture) -> str:
    lines: list[str] = []
    if fixture.expect.min_statements:
        lines.append(f"- `min_statements`: {fixture.expect.min_statements}")
    for e in fixture.expect.entities:
        rules: list[str] = []
        if e.must_resolve:
            rules.append("`must_resolve: true`")
        if e.canonical_id_matches:
            rules.append(f"`canonical_id_matches: {e.canonical_id_matches!r}`")
        if e.canonical_name_matches:
            rules.append(f"`canonical_name_matches: {e.canonical_name_matches!r}`")
        if e.canonical_id_must_not_match:
            rules.append(f"`canonical_id_must_not_match: {e.canonical_id_must_not_match!r}`")
        if e.canonical_name_must_not_match:
            rules.append(f"`canonical_name_must_not_match: {e.canonical_name_must_not_match!r}`")
        suffix = f"  — _{e.reason}_" if e.reason else ""
        rules_str = "; ".join(rules) if rules else "_(no rules — surface only)_"
        lines.append(f"- **{e.text}** → {rules_str}{suffix}")
    return "\n".join(lines) if lines else "_(no expectations)_"


def _format_log_excerpt(log_lines: list[dict]) -> str:
    if not log_lines:
        return "_(no log lines captured — sync /run endpoint was used, or the run produced no logs)_"
    out_lines: list[str] = []
    for r in log_lines:
        ts = r.get("ts", 0)
        try:
            t = time.strftime("%H:%M:%S", time.localtime(float(ts)))
        except Exception:
            t = "??:??:??"
        out_lines.append(f"{t} {r.get('level', '?'):<7} {r.get('logger', '?')}: {r.get('message', '')}")
    return "\n".join(out_lines)


_PROMPT_PREAMBLE = """\
I'm running a fixture-based regression test on `corp-extractor`, the entity-extraction
pipeline at `/Users/neil/IdeaProjects/corp-extractor/statement-extractor-lib`. The
fixture defines an input article and a set of sparse must/must-not assertions; the
pipeline emits subject-predicate-object statements plus `CanonicalEntity` records each
with `canonical_id`, `canonical_name`, `match_method`, and `match_confidence`.

I need you to do two things:

1. **Review whether the extraction output is correct for the input.** The fixture's
   assertions are sparse — they only cover a few entities. Even if the suite reports
   "passed", the output may contain entities that were missed, mis-typed (e.g. a
   policy programme classified as `ORG`), or canonicalised to the wrong record.
   Look at the full statements + canonical-entities JSON below and the log excerpt
   and tell me what's actually wrong.

2. **If anything's wrong, propose a concrete plan to fix it.** Read the relevant
   source files in this repo — start with:
     - `statement-extractor-lib/src/statement_extractor/plugins/qualifiers/embedding_company.py`
     - `statement-extractor-lib/src/statement_extractor/plugins/qualifiers/person.py`
     - `statement-extractor-lib/src/statement_extractor/plugins/extractors/gliner2.py`
     - `statement-extractor-lib/src/statement_extractor/pipeline/orchestrator.py`
   Cite file paths and line ranges. Output the plan as Markdown with these sections:
   **Assessment**, **Issues found**, **Proposed fix**, **Files to change**,
   **Verification** (which fixture rule or observation should change after the fix).
"""


def _build_analyse_prompt(name: str, state: dict) -> str:
    result: RunResult = state["result"]
    log_lines: list[dict] = state.get("log_lines", []) or []

    # Reload the fixture to get description + text. The cached RunResult doesn't store
    # those (it stores derived outputs only).
    fixture = RegressionFixture.from_yaml(_fixture_path(name))

    article = fixture.text
    truncated = ""
    if len(article.encode("utf-8")) > _ARTICLE_CAP_BYTES:
        article = article.encode("utf-8")[:_ARTICLE_CAP_BYTES].decode("utf-8", errors="ignore")
        truncated = "\n\n[truncated to first 8 KB]"

    result_json = json.dumps(result.model_dump(), indent=2, ensure_ascii=False, default=str)
    expectations_md = _format_expectations(fixture)
    log_md = _format_log_excerpt(log_lines)

    return (
        f"# Regression analysis request: {name}\n\n"
        f"{_PROMPT_PREAMBLE}\n"
        "---\n\n"
        "## Fixture\n\n"
        f"**Name:** {name}\n"
        f"**Description:** {fixture.description or '(none)'}\n\n"
        "### Article\n\n"
        "```\n"
        f"{article}{truncated}\n"
        "```\n\n"
        "### Expectations\n\n"
        f"{expectations_md}\n\n"
        "---\n\n"
        "## Run result\n\n"
        f"**Status:** {result.status}\n"
        f"**Duration:** {result.duration_seconds:.2f} s\n"
        f"**Statements produced:** {result.statements_count}\n"
        f"**Canonical entities produced:** {len(result.canonical_entities)}\n"
        f"**Rule failures:** {len(result.failures)}\n\n"
        "The complete pipeline output is the JSON below. It contains every statement "
        "(`subject_text` / `predicate` / `object_text` with their canonical IDs), every "
        "canonical entity (with `match_method` and `match_confidence`), and the list of "
        "rule failures. Use this as the authoritative record of what the pipeline did.\n\n"
        "```json\n"
        f"{result_json}\n"
        "```\n\n"
        "---\n\n"
        f"## Recent log excerpt (last {len(log_lines)} lines)\n\n"
        "```\n"
        f"{log_md}\n"
        "```\n\n"
        "---\n\n"
        "(End of prompt. Reply with the Markdown plan as described above.)\n"
    )


@app.get("/api/fixtures/{name}/analyse-prompt")
def get_analyse_prompt(name: str):
    """Return a self-contained Markdown prompt summarising the latest run of this fixture.

    The user is expected to copy the prompt and paste it into a Claude Code session running
    in the corp-extractor repo. We deliberately do NOT call the Claude CLI here — keeping
    this free of API spend.
    """
    _fixture_path(name)  # slug validation
    state = _last_runs.get(name)
    if state is None:
        raise HTTPException(
            status_code=404,
            detail=f"no cached run for fixture {name!r}; click Run first",
        )
    return {"prompt": _build_analyse_prompt(name, state)}


@app.exception_handler(Exception)
def _all_errors(_request, exc):  # type: ignore[no-untyped-def]
    logger.exception("Unhandled error")
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__}: {exc}"},
    )


def main():
    port = 8123
    print(f"Regression UI starting on http://localhost:{port}/  (fixtures: {FIXTURES_DIR})")
    uvicorn.run("regression_ui.server:app", host="127.0.0.1", port=port, reload=False, log_level="info")


if __name__ == "__main__":
    main()
