"""
EmbeddingCompanyQualifier - Qualifies ORG entities using embedding similarity.

Uses a local embedding database to:
1. Find similar company names by embedding
2. Use LLM to confirm the best match
3. Return CanonicalEntity with FQN and qualifiers
"""

import logging
from typing import Optional

from ..base import BaseQualifierPlugin, PluginCapability
from ...pipeline.context import PipelineContext
from ...pipeline.registry import PluginRegistry
from ...models import (
    ExtractedEntity,
    EntityQualifiers,
    EntityType,
    QualifiedEntity,
    CanonicalEntity,
    CanonicalMatch,
)

logger = logging.getLogger(__name__)


# LLM prompt template for company matching confirmation.
#
# The LLM is the final arbiter: it must VERIFY that a candidate refers to the
# same real-world company, not merely pick the closest-looking string. Embedding
# similarity gets us candidates; the LLM rejects them when the extracted name
# isn't actually a company at all (a policy/programme/act/event/etc.) or when
# the candidate is a different legal entity that just happens to share words.
COMPANY_MATCH_PROMPT = """You are verifying whether any candidate refers to the SAME real-world company as a name extracted from text.

Extracted name: "{query_name}"
Extracted type: {extracted_type}
{context_line}
Candidate matches (sorted by similarity):
{candidates}

Task: Select the candidate that refers to the SAME real-world company as "{query_name}", or respond "NONE" if no candidate is a verified match.

Rules (apply in order):
1. Reject (respond "NONE") if "{query_name}" does NOT refer to a company at all. Government policies, programmes, initiatives, acts, bills, strategies, plans, events, products, treaties, and agencies are NOT companies. Trailing words like "Initiative", "Plan", "Programme"/"Program", "Act", "Bill", "Strategy", "Accord", "Treaty", "Agreement", "Summit", "Coalition" are strong signals that the extracted name is NOT a company.
2. Reject if "{query_name}" is a phrase that *describes something associated with a company* rather than the company itself. Patterns like "<COMPANY> career", "<COMPANY> season", "<COMPANY> era", "<COMPANY> history", "<COMPANY> tenure", "<COMPANY> experience", "<COMPANY> journey", "<COMPANY> legacy", "<COMPANY> player", "<COMPANY> employee" refer to a person's relationship with the company, not the company. For example: "NBA career" is NOT the NBA, "Google employee" is NOT Google, "Microsoft era" is NOT Microsoft.
3. Different organisations that share words are NOT matches. "Electric Future Initiative" is NOT "ELECTRIC FUTURE LIMITED"; "X Inc" is NOT "X Foundation"; "X Limited" is NOT "X Group plc" unless the candidate row says so.
4. Similar-sounding or similar-spelled names are NOT matches unless they refer to the same legal entity. Minor abbreviations of the SAME company are OK (e.g., "Apple" matches "Apple Inc.").
5. Consider the REGION and source-text context. Prefer companies from regions consistent with the context.
6. When in doubt, prefer "NONE" over a wrong match.

Respond with ONLY the number of the best match (1, 2, 3, etc.) or "NONE".
"""


# Deterministic gate for "<COMPANY> career"-style phrases. The LLM prompt asks it to
# reject these (see rule 2 in COMPANY_MATCH_PROMPT) but small models like Gemma-3-12B
# don't reliably follow that rule, so we add a belt-and-braces check before the LLM
# is even consulted. These suffixes mark phrases that describe an association with a
# company rather than the company itself: "NBA career" is not the NBA, "Google
# employee" is not Google. Singular/plural are both covered by stripping a trailing
# "s" before lookup.
_ASSOCIATIONAL_SUFFIXES: frozenset[str] = frozenset(
    {
        "career",
        "season",
        "era",
        "history",
        "tenure",
        "experience",
        "journey",
        "legacy",
        "story",
        "saga",
        "lifetime",
        "player",
        "employee",
        "worker",
        "executive",
        "officer",
        "fan",
        "customer",
        "shareholder",
        "investor",
        "owner",
        "founder",
        "alumnus",
        "alumni",
        "alumna",
        "alumnae",
        "alum",
        "graduate",
        "veteran",
    }
)


def _is_associational_phrase(name: str) -> bool:
    """Return True if ``name`` looks like '<COMPANY> career' / 'X employee' / etc."""
    tokens = name.strip().split()
    if len(tokens) < 2:
        return False
    last = tokens[-1].lower().rstrip(".").rstrip(",")
    if last.endswith("s") and len(last) > 1:
        last = last[:-1]
    return last in _ASSOCIATIONAL_SUFFIXES


# Common legal suffixes stripped during candidate-name normalization. Used by
# the brand-vs-company dedup below to recognise that 'Apple' and 'Apple Inc.'
# refer to the same entity (after suffix removal) so a wikidata brand record
# can be filtered out when an authoritative company record is also present.
_COMPANY_SUFFIXES: tuple[str, ...] = (
    " inc.", " inc", " corp.", " corp", " corporation",
    " ltd.", " ltd", " limited", " plc", " llc", " l.l.c.",
    " co.", " co", " company", " group", " holdings", " s.a.", " s.a",
    " ag", " gmbh", " bv", " n.v.", " nv", " sas", " sa",
)


def _normalize_company_name(name: str) -> str:
    """Lowercase and strip a trailing legal suffix. Used only to detect duplicates."""
    n = name.lower().strip().rstrip(",.")
    while True:
        for s in _COMPANY_SUFFIXES:
            if n.endswith(s):
                n = n[: -len(s)].strip().rstrip(",.")
                break
        else:
            break
    return n


def _is_likely_brand_record(record) -> bool:
    """Detect Wikidata records that describe a brand rather than the underlying company.

    Wikidata stores brand assets (Apple Q136298537, Coca-Cola the brand, etc.) as
    separate items from the company that owns them. These records carry a
    description like "brand owned by …" and lack the corporate metadata
    (executives, LEI, exchange listings) that real-company records have. When
    they appear alongside an authoritative same-name company record they
    confuse the LLM into picking the brand. We treat the literal word "brand"
    in the description as a strong signal.
    """
    if getattr(record, "source", None) != "wikidata":
        return False
    desc = (record.record or {}).get("description") or ""
    return "brand" in desc.lower()


def _drop_brand_duplicates(candidates: list[tuple]) -> list[tuple]:
    """Drop wikidata brand records when an authoritative same-name candidate exists.

    Operates on the post-similarity-filter candidate list. A candidate is
    dropped iff:
      1. It is flagged by :func:`_is_likely_brand_record`, AND
      2. Another candidate exists whose normalized name (legal-suffix-stripped,
         lowercased) matches AND which is *not* itself a brand record.

    No-op for queries where the only same-name candidates are themselves
    Wikidata records (e.g. some non-US companies whose only DB entries come
    from Wikidata) — those keep their existing resolution.
    """
    has_other_name = set()
    for record, _ in candidates:
        if not _is_likely_brand_record(record):
            has_other_name.add(_normalize_company_name(record.name))
    out = [
        (r, s)
        for r, s in candidates
        if not (_is_likely_brand_record(r) and _normalize_company_name(r.name) in has_other_name)
    ]
    return out


def _sentence_around_span(text: str, span: tuple[int, int], max_chars: int = 400) -> str:
    """Slice ``text`` outward from ``span`` to nearest sentence boundary, capped at ``max_chars``."""
    start, end = span
    if start < 0 or end > len(text) or start >= end:
        return text[:max_chars]
    half = max_chars // 2
    left_bound = max(0, start - half)
    right_bound = min(len(text), end + half)
    window = text[left_bound:right_bound]
    rel_start = start - left_bound
    boundary_chars = ".!?\n"
    left_cut = 0
    for i in range(rel_start - 1, -1, -1):
        if window[i] in boundary_chars:
            left_cut = i + 1
            break
    rel_end = end - left_bound
    right_cut = len(window)
    for i in range(rel_end, len(window)):
        if window[i] in boundary_chars:
            right_cut = i + 1
            break
    return window[left_cut:right_cut].strip()


@PluginRegistry.qualifier
class EmbeddingCompanyQualifier(BaseQualifierPlugin):
    """
    Qualifier plugin for ORG entities using embedding similarity.

    Uses a pre-built embedding database to find and confirm company matches.
    This runs before API-based qualifiers (GLEIF, Companies House, SEC Edgar)
    and provides faster, offline matching when the database is available.
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        top_k: int = 20,
        min_similarity: float = 0.3,
        use_llm_confirmation: bool = True,
        auto_download_db: bool = True,
    ):
        """
        Initialize the embedding company qualifier.

        Args:
            db_path: Path to company database (auto-detects if None)
            top_k: Number of candidates to retrieve
            min_similarity: Minimum similarity threshold
            use_llm_confirmation: Whether to use LLM for match confirmation
            auto_download_db: Whether to auto-download database from HuggingFace
        """
        self._db_path = db_path
        self._top_k = top_k
        self._min_similarity = min_similarity
        self._use_llm_confirmation = use_llm_confirmation
        self._auto_download_db = auto_download_db

        # Lazy-loaded components
        self._database = None
        self._embedder = None
        self._llm = None
        self._cache: dict[str, Optional[CanonicalEntity]] = {}

    @property
    def name(self) -> str:
        return "embedding_company_qualifier"

    @property
    def priority(self) -> int:
        return 5  # Runs before API-based qualifiers (GLEIF=10, CH=20, SEC=30)

    @property
    def capabilities(self) -> PluginCapability:
        caps = PluginCapability.CACHING | PluginCapability.BATCH_PROCESSING
        if self._use_llm_confirmation:
            caps |= PluginCapability.LLM_REQUIRED
        return caps

    @property
    def description(self) -> str:
        return "Qualifies ORG entities using embedding similarity search with optional LLM confirmation"

    @property
    def supported_entity_types(self) -> set[EntityType]:
        return {EntityType.ORG}

    @property
    def supported_identifier_types(self) -> list[str]:
        return ["lei", "sec_cik", "ch_number"]

    @property
    def provided_identifier_types(self) -> list[str]:
        return ["lei", "sec_cik", "ch_number", "canonical_id"]

    def _get_database(self):
        """Get or initialize the company database."""
        if self._database is not None:
            return self._database

        from ...database.store import get_database
        from ...database.hub import get_database_path

        # Find database path
        db_path = self._db_path
        if db_path is None:
            db_path = get_database_path(auto_download=self._auto_download_db)

        if db_path is None:
            logger.warning("Company database not available. Skipping embedding qualification.")
            return None

        # Use singleton to ensure index is only loaded once
        self._database = get_database(db_path=db_path)
        logger.info(f"Loaded company database from {db_path}")
        return self._database

    def _get_embedder(self):
        """Get or initialize the embedder."""
        if self._embedder is not None:
            return self._embedder

        from ...database import CompanyEmbedder
        self._embedder = CompanyEmbedder()
        return self._embedder

    def _get_llm(self):
        """Get or initialize the LLM for confirmation."""
        if self._llm is not None:
            return self._llm

        if not self._use_llm_confirmation:
            return None

        try:
            from ...llm import get_llm
            self._llm = get_llm()
            return self._llm
        except Exception as e:
            logger.warning(f"LLM not available for confirmation: {e}")
            return None

    def qualify(
        self,
        entity: ExtractedEntity,
        context: PipelineContext,
    ) -> Optional[CanonicalEntity]:
        """
        Qualify an ORG entity using embedding similarity.

        Args:
            entity: The ORG entity to qualify
            context: Pipeline context

        Returns:
            CanonicalEntity with qualifiers, FQN, and canonical match, or None if no match
        """
        if entity.type != EntityType.ORG:
            return None

        # Check cache
        cache_key = entity.text.lower().strip()
        if cache_key in self._cache:
            return self._cache[cache_key]

        # Get database
        database = self._get_database()
        if database is None:
            return None

        # Get embedder
        embedder = self._get_embedder()

        # Embed query name
        logger.debug(f"    Embedding query: '{entity.text}'")
        query_embedding = embedder.embed(entity.text)

        # Search for similar companies using embeddings-only (fast KNN MATCH path)
        logger.debug(f"    Searching database for similar companies...")
        results = database.search(
            query_embedding,
            top_k=self._top_k,
        )

        # Filter by minimum similarity
        results = [(r, s) for r, s in results if s >= self._min_similarity]

        if not results:
            logger.debug(f"    No matches found above threshold {self._min_similarity}")
            self._cache[cache_key] = None
            return None

        # Drop wikidata "brand" records (description contains "brand") whenever
        # a same-name authoritative record is also present. Stops 'Apple' from
        # resolving to Q136298537 ("brand owned by Apple, Inc.") when Apple Inc.
        # is on the candidate list.
        pre_brand = len(results)
        results = _drop_brand_duplicates(results)
        dropped_brand = pre_brand - len(results)
        if dropped_brand:
            logger.info(
                f"    Dropped {dropped_brand} wikidata brand-record duplicate(s) for '{entity.text}'"
            )

        # Log all candidates (scores are prominence-adjusted)
        logger.info(f"    Found {len(results)} candidates for '{entity.text}' (prominence-adjusted):")
        for i, (record, score) in enumerate(results[:10], 1):
            region_str = f" [{record.region}]" if record.region else ""
            ticker = record.record.get("ticker", "")
            ticker_str = f" ticker={ticker}" if ticker else ""
            logger.info(f"      {i}. {record.name}{region_str} (score={score:.3f}, source={record.source}{ticker_str})")

        # Get best match (optionally with LLM confirmation)
        logger.info(f"    Selecting best match (LLM={self._use_llm_confirmation})...")
        best_match = self._select_best_match(entity, results, context)

        if best_match is None:
            logger.info(f"    No confident match for '{entity.text}'")
            self._cache[cache_key] = None
            return None

        record, similarity = best_match
        logger.info(f"    Matched: '{record.name}' (source={record.source}, similarity={similarity:.3f})")

        # Build CanonicalEntity from matched record
        canonical = self._build_canonical_entity(entity, record, similarity)

        self._cache[cache_key] = canonical
        return canonical

    def _select_best_match(
        self,
        entity: ExtractedEntity,
        candidates: list[tuple],
        context: "PipelineContext",
    ) -> Optional[tuple]:
        """
        Select the best match from candidates.

        When LLM confirmation is enabled, the LLM is the sole arbiter: an
        exception or unparseable response yields ``None``. No silent fallback
        to the top embedding match.

        When ``use_llm_confirmation=False`` (test/dev), falls back to the top
        match if its similarity is high enough.
        """
        if not candidates:
            return None

        # Deterministic short-circuit: "<COMPANY> career" / "X employee" / etc. are
        # not companies — they describe a relationship with a company. Reject before
        # the LLM is consulted, both to save a token and because Gemma-3-12B doesn't
        # reliably follow the corresponding rule in COMPANY_MATCH_PROMPT.
        if _is_associational_phrase(entity.text):
            logger.info(
                f"    '{entity.text}' looks like an associational phrase "
                f"('<company> career' / 'X employee' etc.); rejecting without LLM consultation"
            )
            return None

        # LLM is the arbiter when confirmation is enabled.
        if self._use_llm_confirmation:
            llm = self._get_llm()
            if llm is None:
                logger.warning(
                    f"    LLM confirmation requested but LLM unavailable for '{entity.text}'; rejecting match (fail closed)"
                )
                return None
            try:
                return self._llm_select_match(entity, candidates, context)
            except Exception as e:
                logger.warning(f"    LLM confirmation failed: {e}; rejecting match (fail closed)")
                return None

        # No-LLM path (tests / local dev): use top match if similarity is high enough.
        top_record, top_similarity = candidates[0]
        if top_similarity >= 0.85:
            logger.info(f"    No LLM, using top match: '{top_record.name}' (sim={top_similarity:.3f})")
            return candidates[0]

        logger.info(f"    No confident match for '{entity.text}' (top sim={top_similarity:.3f} < 0.85)")
        return None

    def _llm_select_match(
        self,
        entity: ExtractedEntity,
        candidates: list[tuple],
        context: "PipelineContext",
    ) -> Optional[tuple]:
        """Use LLM to select the best match. Returns None when the LLM rejects or its answer is unparseable."""
        query_name = entity.text

        # Format candidates for prompt with region info
        candidate_lines = []
        for i, (record, similarity) in enumerate(candidates[:10], 1):  # Limit to top 10
            region_str = f", region: {record.region}" if record.region else ""
            candidate_lines.append(
                f"{i}. {record.name} (source: {record.source}{region_str}, similarity: {similarity:.3f})"
            )

        # Build context line: sentence around the entity span when available,
        # otherwise a short document prefix.
        context_line = ""
        if context.source_text:
            if entity.span is not None:
                snippet = _sentence_around_span(context.source_text, entity.span)
                if snippet:
                    context_line = f"Source text context: \"{snippet}\"\n"
            if not context_line:
                source_preview = context.source_text[:500] + "..." if len(context.source_text) > 500 else context.source_text
                context_line = f"Source text context: \"{source_preview}\"\n"

        prompt = COMPANY_MATCH_PROMPT.format(
            query_name=query_name,
            extracted_type=entity.type.value,
            context_line=context_line,
            candidates="\n".join(candidate_lines),
        )

        # Get LLM response
        response = self._llm.generate(prompt, max_tokens=10, stop=["\n"])
        response = response.strip()

        logger.info(f"    LLM response for '{query_name}': {response}")

        # Parse response
        if response.upper() == "NONE":
            logger.info(f"    LLM chose: NONE (no match)")
            return None

        try:
            idx = int(response) - 1
        except ValueError:
            logger.warning(f"    LLM response '{response}' could not be parsed as number; rejecting match")
            return None

        if 0 <= idx < len(candidates):
            chosen = candidates[idx]
            logger.info(f"    LLM chose: #{idx + 1} '{chosen[0].name}' (sim={chosen[1]:.3f})")
            return chosen

        logger.warning(f"    LLM picked index {idx + 1} outside range [1, {len(candidates)}]; rejecting match")
        return None

    def _build_canonical_entity(
        self,
        entity: ExtractedEntity,
        record,
        similarity: float,
    ) -> CanonicalEntity:
        """Build CanonicalEntity from a matched company record."""
        # Map source names to identifier prefixes
        source = record.source
        source_id = record.source_id
        source_prefix_map = {
            "gleif": "LEI",
            "sec_edgar": "SEC-CIK",
            "companies_house": "UK-CH",
            "wikidata": "WIKIDATA",
        }
        source_prefix = source_prefix_map.get(source, source.upper())

        # Build identifiers dict
        identifiers = {
            "source": source_prefix,
            "source_id": source_id,
            "canonical_id": f"{source_prefix}:{source_id}",
        }

        # Add source-specific identifiers for compatibility
        if source == "gleif":
            identifiers["lei"] = source_id
        elif source == "sec_edgar":
            identifiers["sec_cik"] = source_id
            if record.record.get("ticker"):
                identifiers["ticker"] = record.record["ticker"]
        elif source == "companies_house":
            identifiers["ch_number"] = source_id

        # Extract location info from record
        record_data = record.record
        jurisdiction = record_data.get("jurisdiction")
        country = record_data.get("country")
        city = record_data.get("city")
        region = record.region  # From CompanyRecord

        # Build qualifiers
        qualifiers = EntityQualifiers(
            legal_name=record.name,
            region=region,
            jurisdiction=jurisdiction,
            country=country,
            city=city,
            identifiers=identifiers,
        )

        # Create QualifiedEntity
        qualified = QualifiedEntity(
            entity_ref=entity.entity_ref,
            original_text=entity.text,
            entity_type=entity.type,
            qualifiers=qualifiers,
            qualification_sources=[self.name],
        )

        # Build FQN: "LEGAL_NAME (SOURCE,REGION)"
        fqn_parts = [source_prefix]
        if region:
            fqn_parts.append(region)
        fqn = f"{record.name} ({','.join(fqn_parts)})"

        # Create canonical match (clamp confidence to [0, 1] for float precision)
        clamped_confidence = min(max(similarity, 0.0), 1.0)
        canonical_match = CanonicalMatch(
            canonical_id=f"{source_prefix}:{source_id}",
            canonical_name=record.name,
            match_method="embedding",
            match_confidence=clamped_confidence,
            match_details={"source": source, "similarity": similarity},
        )

        return CanonicalEntity(
            entity_ref=entity.entity_ref,
            qualified_entity=qualified,
            canonical_match=canonical_match,
            fqn=fqn,
        )


# For testing without decorator
EmbeddingCompanyQualifierClass = EmbeddingCompanyQualifier
