---
name: new-regression
description: Author a new regression fixture from raw input text. Runs the corp-extractor pipeline on the text passed as arguments, validates the extracted entities and relationships (fixing pipeline code if they are wrong), then writes a YAML fixture capturing the verified output. Use when the user wants to turn a piece of text into a permanent regression case.
allowed-tools: Bash(uv:*), Bash(mktemp:*), Bash(rm:*), Read, Edit, Write, WebSearch, WebFetch
---

# Add a new regression fixture

Turn the input text below into a verified regression fixture for the corp-extractor pipeline. The companion `regression-tests` skill documents the fixture schema, rule semantics, and how the suite runs — read it if you need detail on any of that; this skill is the authoring workflow.

## Input

The text to build a fixture from:

```
$ARGUMENTS
```

## Pipeline output

The full pipeline has already been run on that text (this takes a while — the JSON below is the result):

```!
tmp=$(mktemp)
cat > "$tmp" <<'__NEW_REGRESSION_INPUT_EOF__'
$ARGUMENTS
__NEW_REGRESSION_INPUT_EOF__
cd /Users/neil/IdeaProjects/corp-extractor/statement-extractor-lib
uv run corp-extractor pipeline --verbose -o json -f "$tmp"
rm "$tmp"
```

## Workflow

1. **Validate the extraction.** Read the JSON above and check it against reality:
   - Are the right entities extracted, with the right boundaries?
   - Did each entity resolve to the correct canonical ID / name? Watch for wrong-kind-of-thing matches (a person resolved to a company, the wrong company of the same name, etc.).
   - Are subject → predicate → object relationships correct?
   - Use `WebSearch` / `WebFetch` to confirm anything you are unsure about (who an executive actually works for, a company's canonical name, a Wikidata ID).

2. **If the output is wrong, fix the code — not the expectations.** Per the repo conventions, never tweak a test to match broken output. Diagnose the root cause (splitter, GLiNER2 extractor, or qualifier) and fix it in `src/statement_extractor/`. The `regression-tests` skill's "Debugging a failing fixture" section lists the common failure modes and a `/tmp/probe.py` template for isolating DB-miss vs. filter-cut vs. LLM-reject. Re-run the pipeline after fixing and confirm the output is now correct. Ask the user if you hit an ambiguous judgement call (e.g. two plausible canonical matches).

3. **Once the output is correct, write the fixture.** Create `statement-extractor-lib/tests/fixtures/regression/<slug>.yaml`:
   - `<slug>` is a short, descriptive, lowercase name matching `^[a-z0-9][a-z0-9_-]{0,63}$` (e.g. `gm_ceo_barra`). The `name:` field inside the file must equal the stem.
   - Put the verbatim input text in `text:` as a `|` block scalar.
   - Write `expect` rules that lock in what you just verified. Prefer the tightest rules that capture the intent without being brittle:
     - For each entity that **should** resolve, add `must_resolve: true` plus a `canonical_id_matches` anchor (`^wikidata:Q`, `^UK-CH:`, `^SEC-CIK:`) and/or `canonical_name_matches` when you know the expected value.
     - For each bug you just fixed (entity wrongly resolved to the wrong thing), add `canonical_id_must_not_match` / `canonical_name_must_not_match` so the regression can never silently return.
     - Add `min_statements:` if the text exercises a count-related issue.
     - Use the `reason:` field to record why each rule exists — it shows up on failure.

4. **Confirm the fixture loads and passes:**
   ```bash
   cd statement-extractor-lib
   uv run pytest tests/test_regression_fixtures.py -v -m slow -k "<slug>"
   ```
   The fixture is auto-discovered, so no registration step is needed. Report the 
    result to the user.

   If the new test does not pass go back to step 1.
