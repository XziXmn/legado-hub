"""Source-family normalisation and strict maximum-clique consensus.

Roadmap §7.2 separates three questions that the legacy code answered with one
plugin id:

* **Storage identity** — same plugin + source book + source chapter + body hash
  is one captured asset, never a second vote.
* **Text identity** — a body hash decides whether two assets carry the same
  text, not whether their sites are independent.
* **Support identity** — only a distinct source *family* may act as an
  independent witness.

Mirrors (same backend, same canonical landing host, or an explicit family
annotation) collapse into one family and therefore one vote. Correlated sites
that share a rare insertion or the same unusual typo across several chapters
are reported as suspected relatives instead of being trusted.

This module is pure: it never imports the catalog, the plugin scheduler or any
HTTP client, and it never writes to the database.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from itertools import combinations
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

CROSS_SOURCE_CONTENT_SIMILARITY_THRESHOLD = 0.90
SUSPECTED_SHARED_SEGMENT_SIMILARITY = 0.92
SUSPECTED_SHARED_SEGMENT_MIN_LENGTH = 8
SUSPECTED_RARE_FRAGMENT_MIN_LENGTH = 6
SUSPECTED_MIN_CONTROL_SOURCES = 2
MAX_EXACT_CLIQUE_FAMILIES = 12

_EXPLICIT_FAMILY_KEYS = ("sourceFamilyId", "familyId", "mirrorOf", "backendId")
_PLUGIN_FAMILY_KEYS = ("family", "mirror_of", "source_family", "backend_id")
_URL_KEYS = ("canonicalBookUrl", "bookUrl", "rawBookUrl", "sourceUrl", "chapterUrl")
_HOST_PREFIXES = ("www.", "m.", "wap.", "mobile.", "touch.")
_AD_PATTERNS = (
    re.compile(r"(?:www|m|wap)\.[a-z0-9\-]+\.[a-z]{2,}", re.IGNORECASE),
    re.compile(r"(?:https?://|\.(?:com|net|org|cc|info|tw|la|co)\b)", re.IGNORECASE),
    re.compile(r"(?:请记住|记住本站|本站域名|最新章节|无弹窗|手机阅读|求月票|求推荐票|求订阅)"),
)


# ── identity helpers ─────────────────────────────────────────────────────────


def _clean(value: Any) -> str:
    return str(value or "").strip()


def content_hash(content: Any) -> str:
    """Return the sha256 of one body, tolerating non-string values."""
    text = content if isinstance(content, str) else str(content or "")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def candidate_content_hash(candidate: dict[str, Any]) -> str:
    """Prefer a captured hash, otherwise hash the body itself."""
    for key in ("contentHash", "content_hash", "finalContentHash", "final_content_hash"):
        value = _clean(candidate.get(key))
        if value:
            return value
    return content_hash(candidate.get("content") or candidate.get("clean_content"))


def candidate_asset_key(candidate: dict[str, Any]) -> str:
    """Stable per-asset key used for caches and diagnostics."""
    source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
    source_book_id = _clean(
        candidate.get("source_book_id")
        or candidate.get("sourceBookId")
        or candidate.get("bookId")
    )
    source_chapter_id = _clean(
        candidate.get("source_chapter_id")
        or candidate.get("sourceChapterId")
        or candidate.get("chapterId")
    )
    return "|".join(
        (source_id, source_book_id, source_chapter_id, candidate_content_hash(candidate))
    )


def _canonical_host(value: Any) -> str:
    text = _clean(value)
    if not text:
        return ""
    parsed = urlparse(text if "://" in text else f"//{text}")
    host = (parsed.netloc or parsed.path or "").split("/")[0].strip().lower()
    if not host:
        return ""
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    host = host.split(":")[0]
    for prefix in _HOST_PREFIXES:
        if host.startswith(prefix):
            host = host[len(prefix) :]
            break
    return host


def candidate_host(candidate: dict[str, Any]) -> str:
    """Return the candidate's declared or derived canonical landing host."""
    explicit = _clean(candidate.get("canonicalHost"))
    if explicit:
        return _canonical_host(explicit)
    for key in _URL_KEYS:
        host = _canonical_host(candidate.get(key))
        if host:
            return host
    return ""


def resolve_source_family_id(
    candidate: dict[str, Any],
    *,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
    host_families: dict[str, str] | None = None,
) -> str:
    """Resolve which source family one candidate belongs to.

    Priority: explicit override → candidate annotation → plugin metadata →
    shared canonical host → the plugin id itself. Two bodies that merely look
    alike never merge families.
    """
    source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
    overrides = family_overrides or {}
    if source_id and overrides.get(source_id):
        return f"family:{_clean(overrides[source_id])}"
    for key in _EXPLICIT_FAMILY_KEYS:
        value = _clean(candidate.get(key))
        if value:
            return f"family:{value}"
    metadata = (plugin_metadata or {}).get(source_id) or {}
    for key in _PLUGIN_FAMILY_KEYS:
        value = _clean(metadata.get(key))
        if value:
            return f"family:{value}"
    explicit_host = _clean(candidate.get("canonicalHost"))
    if explicit_host:
        return f"host:{_canonical_host(explicit_host)}"
    shared_host = (host_families or {}).get(source_id)
    if shared_host:
        return f"host:{shared_host}"
    if source_id:
        return f"source:{source_id}"
    return f"asset:{candidate_asset_key(candidate)}"


# ── asset de-duplication ─────────────────────────────────────────────────────


def _captured_at(candidate: dict[str, Any]) -> str:
    for key in ("capturedAt", "fetchedAt", "createdAt", "versionCreatedAt"):
        value = _clean(candidate.get(key))
        if value:
            return value
    return ""


def deduplicate_candidate_assets(
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collapse repeated captures of the same source chapter into one asset.

    * Same plugin + source book + source chapter + hash: one asset.
    * Same source chapter with different hashes: a revision, not a new source.
      A clearly truncated newer body (below 80% of the older length) keeps the
      older, more complete body and is reported as a version conflict.
    """
    kept: list[dict[str, Any]] = []
    by_chapter: dict[tuple[str, str, str], int] = {}
    version_conflicts: list[dict[str, Any]] = []
    duplicates = 0
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
        source_book_id = _clean(
            candidate.get("source_book_id")
            or candidate.get("sourceBookId")
            or candidate.get("bookId")
        )
        source_chapter_id = _clean(
            candidate.get("source_chapter_id")
            or candidate.get("sourceChapterId")
            or candidate.get("chapterId")
        )
        digest = candidate_content_hash(candidate)
        if source_chapter_id:
            chapter_key = (source_id, source_book_id, source_chapter_id)
        else:
            chapter_key = (source_id, "", digest)
        existing_index = by_chapter.get(chapter_key)
        if existing_index is None:
            by_chapter[chapter_key] = len(kept)
            kept.append(dict(candidate))
            continue
        existing = kept[existing_index]
        if candidate_content_hash(existing) == digest:
            duplicates += 1
            continue
        new_length = len(_clean(candidate.get("content") or candidate.get("clean_content")))
        old_length = len(_clean(existing.get("content") or existing.get("clean_content")))
        new_time = _captured_at(candidate)
        old_time = _captured_at(existing)
        truncated = old_length > 0 and new_length * 5 < old_length * 4
        time_regressed = bool(new_time and old_time and new_time < old_time)
        if truncated or time_regressed:
            version_conflicts.append(
                {
                    "sourceId": source_id,
                    "sourceChapterId": source_chapter_id,
                    "keptContentHash": candidate_content_hash(existing),
                    "rejectedContentHash": digest,
                    "keptLength": old_length,
                    "rejectedLength": new_length,
                    "reason": "truncated_revision" if truncated else "time_regressed",
                }
            )
            duplicates += 1
            continue
        # A complete newer revision replaces the older one in place, keeping the
        # original ordering so callers stay deterministic.
        kept[existing_index] = dict(candidate)
        version_conflicts.append(
            {
                "sourceId": source_id,
                "sourceChapterId": source_chapter_id,
                "keptContentHash": digest,
                "rejectedContentHash": candidate_content_hash(existing),
                "keptLength": new_length,
                "rejectedLength": old_length,
                "reason": "newer_revision",
            }
        )
    meta = {
        "inputCount": len([item for item in candidates if isinstance(item, dict)]),
        "assetCount": len(kept),
        "duplicateRemoved": duplicates,
        "versionConflicts": version_conflicts,
    }
    return kept, meta


# ── family collapse ──────────────────────────────────────────────────────────


def _shared_host_families(candidates: list[dict[str, Any]]) -> dict[str, str]:
    """Map source ids onto a host only when several sources share that host."""
    hosts_by_source: dict[str, Counter[str]] = {}
    for candidate in candidates:
        source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
        host = candidate_host(candidate)
        if not source_id or not host:
            continue
        hosts_by_source.setdefault(source_id, Counter())[host] += 1
    primary_host: dict[str, str] = {}
    for source_id, counter in hosts_by_source.items():
        primary_host[source_id] = counter.most_common(1)[0][0]
    by_host: dict[str, set[str]] = {}
    for source_id, host in primary_host.items():
        by_host.setdefault(host, set()).add(source_id)
    return {
        source_id: host
        for host, source_ids in by_host.items()
        if len(source_ids) > 1
        for source_id in source_ids
    }


def collapse_candidates_by_family(
    candidates: list[dict[str, Any]],
    *,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
    suspected_correlated_sources: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep at most one candidate per independent source family."""
    assets, asset_meta = deduplicate_candidate_assets(candidates)
    host_families = _shared_host_families(assets)
    suspected = set(suspected_correlated_sources or set())
    family_map: dict[str, str] = {}
    family_members: dict[str, list[str]] = {}
    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, candidate in enumerate(assets):
        family_id = resolve_source_family_id(
            candidate,
            family_overrides=family_overrides,
            plugin_metadata=plugin_metadata,
            host_families=host_families,
        )
        source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
        if source_id:
            family_map[source_id] = family_id
            family_members.setdefault(family_id, [])
            if source_id not in family_members[family_id]:
                family_members[family_id].append(source_id)
        grouped.setdefault(family_id, []).append((index, candidate))

    representatives: list[tuple[int, dict[str, Any]]] = []
    for family_id, members in grouped.items():
        def _rank(entry: tuple[int, dict[str, Any]]) -> tuple:
            index, candidate = entry
            source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
            alignment = candidate.get("alignment_json") or {}
            preview_similarity = float(
                alignment.get("previewSimilarity")
                or alignment.get("headPreviewSimilarity")
                or 0.0
            )
            return (
                1 if source_id in suspected else 0,
                -round(preview_similarity, 4),
                index,
            )

        best_index, best = min(members, key=_rank)
        representative = dict(best)
        representative_families = representative.get("familyId")
        if representative_families is None:
            representative["familyId"] = family_id
        representative["familyMemberSourceIds"] = list(family_members.get(family_id, []))
        representatives.append((best_index, representative))

    representatives.sort(key=lambda item: item[0])
    collapsed = [candidate for _, candidate in representatives]
    meta = {
        **asset_meta,
        "familyMap": family_map,
        "familyMembers": family_members,
        "independentFamilyCount": len(grouped),
        "collapsedMirrorCount": max(0, len(assets) - len(collapsed)),
        "hostFamilies": host_families,
        "suspectedExcludedFromVote": sorted(
            source_id for source_id in suspected if source_id in family_map
        ),
    }
    return collapsed, meta


# ── maximum clique search ────────────────────────────────────────────────────


def find_maximum_support_cliques(
    node_ids: Iterable[str],
    pair_supports: set[frozenset[str]],
    *,
    max_exact_nodes: int = MAX_EXACT_CLIQUE_FAMILIES,
) -> dict[str, Any]:
    """Enumerate maximum cliques; refuse chain-style or tied majorities.

    Bron–Kerbosch over at most ``max_exact_nodes`` nodes. A chain
    ``A≈B, B≈C, A≉C`` produces two tied two-cliques, and a 2-vs-2 split
    produces two tied two-cliques as well: both are rejected because no unique
    maximum clique exists.
    """
    nodes = sorted({_clean(node) for node in node_ids if _clean(node)})
    if not nodes:
        return {
            "status": "no_active_families",
            "maxCliques": [],
            "maxSize": 0,
            "uniqueMaxClique": None,
            "nodeCount": 0,
        }
    if len(nodes) > max_exact_nodes:
        return {
            "status": "exceeds_clique_search_limit",
            "maxCliques": [],
            "maxSize": 0,
            "uniqueMaxClique": None,
            "nodeCount": len(nodes),
        }

    neighbours: dict[str, set[str]] = {
        node: {peer for peer in nodes if peer != node and frozenset((node, peer)) in pair_supports}
        for node in nodes
    }
    cliques: list[set[str]] = []

    def _bron_kerbosch(r: set[str], p: set[str], x: set[str]) -> None:
        if not p and not x:
            if r:
                cliques.append(set(r))
            return
        for node in list(p):
            _bron_kerbosch(r | {node}, p & neighbours[node], x & neighbours[node])
            p.discard(node)
            x.add(node)

    _bron_kerbosch(set(), set(nodes), set())
    if not cliques:
        # No supporting pair at all: every node is its own trivial clique.
        cliques = [{node} for node in nodes]
    max_size = max(len(clique) for clique in cliques)
    max_cliques = sorted(
        (sorted(clique) for clique in cliques if len(clique) == max_size),
        key=lambda items: items,
    )
    unique = max_cliques[0] if len(max_cliques) == 1 else None
    return {
        "status": "unique" if unique is not None else "tied_max_cliques",
        "maxCliques": max_cliques,
        "maxSize": max_size,
        "uniqueMaxClique": unique,
        "nodeCount": len(nodes),
    }


# ── consensus evaluation ─────────────────────────────────────────────────────


def _default_similarity_fn() -> Callable[[str, str], float]:
    from app.services import aggregate_alignment

    # Attribute lookup (not a direct import) so existing monkeypatches of
    # ``aggregate_alignment.cross_source_content_similarity`` keep working.
    return aggregate_alignment.cross_source_content_similarity


def _sentence_order_audits(
    candidates: list[dict[str, Any]],
    order_cache: dict | None,
) -> dict[str, dict[str, Any]]:
    from app.services import aggregate_alignment

    try:
        return aggregate_alignment.analyze_sentence_order_consensus(
            candidates, pair_cache=order_cache
        )
    except TypeError:
        return aggregate_alignment.analyze_sentence_order_consensus(candidates)


def _content_sha(candidates: list[dict[str, Any]]) -> dict[str, str]:
    return {
        _clean(candidate.get("source_id") or candidate.get("sourceId")): content_hash(
            candidate.get("content") or ""
        )
        for candidate in candidates
        if _clean(candidate.get("source_id") or candidate.get("sourceId"))
    }


def evaluate_clique_consensus(
    candidates: list[dict[str, Any]],
    *,
    require_unanimous: bool,
    allow_two_source_degraded: bool = False,
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
    suspected_correlated_sources: set[str] | None = None,
    similarity_fn: Callable[[str, str], float] | None = None,
    pair_cache: dict | None = None,
    order_cache: dict | None = None,
) -> dict[str, Any]:
    """Evaluate strict family-level consensus for one chapter.

    Returns ``selected`` plus the diagnostics every caller needs. ``stable`` is
    the equivalent of the legacy ``_has_stable_candidate_consensus`` result and
    can be consumed directly.
    """
    similarity = similarity_fn or _default_similarity_fn()
    collapsed, family_meta = collapse_candidates_by_family(
        candidates,
        family_overrides=family_overrides,
        plugin_metadata=plugin_metadata,
        suspected_correlated_sources=suspected_correlated_sources,
    )
    digests = _content_sha(collapsed)
    order_audits = _sentence_order_audits(collapsed, order_cache)

    active: list[dict[str, Any]] = []
    consensus: list[dict[str, Any]] = []
    original_index: dict[str, int] = {}
    for index, candidate in enumerate(collapsed):
        source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
        original_index[source_id] = index
        audit = order_audits.get(source_id, {})
        alignment_json = dict(candidate.get("alignment_json") or {})
        alignment_json["sentenceOrder"] = audit
        candidate["alignment_json"] = alignment_json
        if audit.get("rejected"):
            consensus.append(
                {
                    "sourceId": source_id,
                    "supportingSourceIds": [],
                    "supportCount": 0,
                    "averageSimilarity": 0.0,
                    "sentenceOrderStatus": "rejected_order_mismatch",
                    "sentenceOrder": audit,
                    "familyId": candidate.get("familyId", ""),
                }
            )
            continue
        active.append(candidate)

    scores: dict[str, dict[str, float]] = {
        _clean(candidate.get("source_id") or candidate.get("sourceId")): {}
        for candidate in active
    }
    pair_supports: set[frozenset[str]] = set()
    pair_support_details: list[dict[str, Any]] = []
    for left, right in combinations(active, 2):
        left_id = _clean(left.get("source_id") or left.get("sourceId"))
        right_id = _clean(right.get("source_id") or right.get("sourceId"))
        cache_key = (left_id, right_id)
        if pair_cache is not None and cache_key in pair_cache:
            forward = float(pair_cache[cache_key])
        else:
            forward = float(
                similarity(left.get("content") or "", right.get("content") or "")
            )
            if pair_cache is not None:
                pair_cache[cache_key] = forward
        reverse_key = (right_id, left_id)
        if pair_cache is not None and reverse_key in pair_cache:
            backward = float(pair_cache[reverse_key])
        else:
            backward = float(
                similarity(right.get("content") or "", left.get("content") or "")
            )
            if pair_cache is not None:
                pair_cache[reverse_key] = backward
        # A pair needs both directions to clear the threshold: an asymmetric
        # match means one side is only a partial fragment.
        matched = min(forward, backward) >= CROSS_SOURCE_CONTENT_SIMILARITY_THRESHOLD
        scores[left_id][right_id] = forward
        scores[right_id][left_id] = backward
        if matched:
            pair_supports.add(frozenset((left_id, right_id)))
        pair_support_details.append(
            {
                "left": left_id,
                "right": right_id,
                "forward": round(forward, 4),
                "backward": round(backward, 4),
                "matched": matched,
            }
        )

    active_ids = [
        _clean(candidate.get("source_id") or candidate.get("sourceId"))
        for candidate in active
    ]
    active_count = len(active_ids)
    clique = find_maximum_support_cliques(active_ids, pair_supports)
    unique_clique = clique.get("uniqueMaxClique")
    clique_size = int(clique.get("maxSize") or 0)

    for candidate in active:
        source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
        peers = sorted(
            peer
            for peer in active_ids
            if peer != source_id and frozenset((source_id, peer)) in pair_supports
        )
        similarities = [scores[source_id][peer] for peer in peers]
        entry: dict[str, Any] = {
            "sourceId": source_id,
            "supportingSourceIds": peers,
            "supportCount": len(peers),
            "averageSimilarity": round(sum(similarities) / len(similarities), 4)
            if similarities
            else 0.0,
            "sentenceOrderStatus": order_audits.get(source_id, {}).get(
                "status", "insufficient_evidence"
            ),
            "familyId": candidate.get("familyId", ""),
            "familyMemberSourceIds": list(
                candidate.get("familyMemberSourceIds") or []
            ),
            "cliqueStatus": clique.get("status", ""),
            "cliqueSize": clique_size,
            "uniqueMaxClique": list(unique_clique or []),
            "activeFamilyCount": active_count,
            "collapsedMirrorCount": int(family_meta.get("collapsedMirrorCount") or 0),
            "inUniqueMaxClique": bool(
                unique_clique and source_id in unique_clique
            ),
        }
        if peers:
            from app.services.aggregate_line_consensus import direct_consensus_gap_count

            entry["directConsensusGapCount"] = direct_consensus_gap_count(
                str(candidate.get("content") or ""),
                active,
                selected_source_id=source_id,
            )
        else:
            entry["directConsensusGapCount"] = 0
        consensus.append(entry)

    by_source = {
        _clean(candidate.get("source_id") or candidate.get("sourceId")): candidate
        for candidate in active
    }

    def _rank_inside(ids: Iterable[str]) -> dict[str, Any] | None:
        candidates_inside = [by_source[source_id] for source_id in ids if source_id in by_source]
        if not candidates_inside:
            return None

        entries = {
            entry["sourceId"]: entry
            for entry in consensus
            if entry.get("sourceId") in {item_id for item_id in ids}
        }

        def _sort_key(candidate: dict[str, Any]) -> tuple:
            source_id = _clean(candidate.get("source_id") or candidate.get("sourceId"))
            entry = entries.get(source_id, {})
            return (
                int(entry.get("directConsensusGapCount") or 0),
                -float(entry.get("averageSimilarity") or 0.0),
                original_index.get(source_id, 0),
            )

        return sorted(candidates_inside, key=_sort_key)[0]

    selected: dict[str, Any] | None = None
    stable = False
    rejected_reason = ""
    two_source_conflict = False
    conservative_review = False
    legacy_degraded_accepted = False

    if active_count == 0:
        rejected_reason = "no_active_family"
    elif active_count == 1:
        if allow_two_source_degraded:
            selected = active[0]
            legacy_degraded_accepted = True
        rejected_reason = "" if selected else "single_source_not_allowed"
    elif active_count == 2:
        if clique_size >= 2:
            stable = True
            selected = _rank_inside(active_ids)
        else:
            two_source_conflict = True
            conservative_review = True
            rejected_reason = "two_source_conflict"
            if allow_two_source_degraded:
                selected = _rank_inside(active_ids)
                legacy_degraded_accepted = True
                rejected_reason = ""
    else:
        if clique.get("status") != "unique" or unique_clique is None:
            rejected_reason = (
                "clique_search_limit"
                if clique.get("status") == "exceeds_clique_search_limit"
                else "no_unique_max_clique"
            )
            conservative_review = True
        elif require_unanimous:
            if clique_size == active_count and clique_size >= 3:
                stable = True
                selected = _rank_inside(unique_clique)
            else:
                rejected_reason = "no_unanimous_clique"
                conservative_review = True
        else:
            if (
                clique_size >= 3
                and clique_size * 2 > active_count
            ):
                stable = True
                selected = _rank_inside(unique_clique)
            else:
                rejected_reason = "no_strict_majority_clique"
                conservative_review = True

    # ``bestCandidate`` mirrors the historical ``_select_consistent_candidate``
    # behaviour: the best-ranked member of the unique maximum clique is offered
    # to callers that still apply their own stability gate. ``selected`` keeps
    # the strict semantics (an outlier or a non-unanimous three-family set is
    # never auto-accepted here).
    best_candidate: dict[str, Any] | None = None
    if clique.get("status") == "unique" and unique_clique and clique_size >= 2:
        best_candidate = _rank_inside(unique_clique)
    elif active_count in (1, 2) and allow_two_source_degraded:
        best_candidate = _rank_inside(active_ids)

    return {
        "selected": selected,
        "bestCandidate": best_candidate,
        "consensus": sorted(
            consensus,
            key=lambda entry: original_index.get(str(entry.get("sourceId") or ""), 0),
        ),
        "stable": stable,
        "rejectedReason": rejected_reason,
        "twoSourceConflict": two_source_conflict,
        "conservativeReviewRecommended": conservative_review,
        "legacyDegradedAccepted": legacy_degraded_accepted,
        "activeFamilyCount": active_count,
        "cliqueStatus": clique.get("status", ""),
        "cliqueSize": clique_size,
        "uniqueMaxClique": list(unique_clique or []),
        "maxCliques": clique.get("maxCliques", []),
        "familyMap": family_meta.get("familyMap", {}),
        "familyMembers": family_meta.get("familyMembers", {}),
        "collapsedMirrorCount": int(family_meta.get("collapsedMirrorCount") or 0),
        "independentFamilyCount": int(family_meta.get("independentFamilyCount") or 0),
        "assetCount": int(family_meta.get("assetCount") or 0),
        "duplicateRemoved": int(family_meta.get("duplicateRemoved") or 0),
        "versionConflicts": list(family_meta.get("versionConflicts") or []),
        "pairSupports": pair_support_details,
        "contentDigests": digests,
        "sentenceOrderAudits": order_audits,
    }


def diff_legacy_vs_family_policy(
    candidates: list[dict[str, Any]],
    *,
    legacy_selected_source_id: str = "",
    family_overrides: dict[str, str] | None = None,
    plugin_metadata: dict[str, dict[str, Any]] | None = None,
    suspected_correlated_sources: set[str] | None = None,
    require_unanimous: bool = True,
) -> dict[str, Any]:
    """List targets the old per-plugin vote accepted but the family rule holds."""
    result = evaluate_clique_consensus(
        candidates,
        require_unanimous=require_unanimous,
        allow_two_source_degraded=True,
        family_overrides=family_overrides,
        plugin_metadata=plugin_metadata,
        suspected_correlated_sources=suspected_correlated_sources,
    )
    selected = result.get("selected") or {}
    family_selected_source_id = _clean(
        selected.get("source_id") or selected.get("sourceId")
    )
    legacy_accepted = bool(legacy_selected_source_id)
    family_accepted = bool(family_selected_source_id) and bool(result.get("stable"))
    return {
        "legacyAcceptedSourceId": legacy_selected_source_id,
        "familySelectedSourceId": family_selected_source_id,
        "familyStable": bool(result.get("stable")),
        "changed": legacy_accepted != family_accepted
        or (
            legacy_accepted
            and family_accepted
            and legacy_selected_source_id != family_selected_source_id
        ),
        "verdict": (
            "legacy_accepted_family_holds"
            if legacy_accepted and not family_accepted
            else "legacy_rejected_family_accepts"
            if family_accepted and not legacy_accepted
            else "unchanged"
        ),
        "familyResult": result,
    }


# ── suspected correlation detection ─────────────────────────────────────────


def _paragraphs(content: Any) -> list[str]:
    text = str(content or "")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _looks_like_insertion(paragraph: str) -> bool:
    if len(paragraph) < SUSPECTED_SHARED_SEGMENT_MIN_LENGTH:
        return False
    return any(pattern.search(paragraph) for pattern in _AD_PATTERNS)


def detect_suspected_correlations(
    chapter_snapshots_by_source: dict[str, dict[str, str]],
    *,
    min_shared_chapters: int = 2,
    min_control_sources: int = SUSPECTED_MIN_CONTROL_SOURCES,
) -> dict[str, Any]:
    """Flag pairs that keep sharing an otherwise-unique anomaly.

    Two sites that share the same insertion or the same unusual typo across
    several chapters are reported as suspected relatives. A pair is only
    flagged when at least ``min_control_sources`` other sources carry the same
    chapter, so a normal two-source agreement can never be mistaken for a
    shared base text.
    """
    source_ids = sorted(
        source_id
        for source_id, chapters in chapter_snapshots_by_source.items()
        if source_id and isinstance(chapters, dict) and chapters
    )
    suspected_counts: Counter[tuple[str, str]] = Counter()
    evidence: list[dict[str, Any]] = []
    rare_fragment_counts: Counter[tuple[str, str]] = Counter()

    for chapter_key in {key for chapters in chapter_snapshots_by_source.values() for key in chapters}:
        present = {
            source_id: chapter_snapshots_by_source[source_id][chapter_key]
            for source_id in source_ids
            if chapter_key in chapter_snapshots_by_source[source_id]
        }
        if len(present) < 3:
            continue
        paragraph_sets = {
            source_id: {_normalize_segment(paragraph) for paragraph in _paragraphs(content)}
            for source_id, content in present.items()
        }
        for left_id, right_id in combinations(sorted(present), 2):
            others = [
                source_id
                for source_id in present
                if source_id not in {left_id, right_id}
            ]
            if len(others) < min_control_sources:
                continue
            shared = paragraph_sets[left_id] & paragraph_sets[right_id]
            if not shared:
                continue
            control_union: set[str] = set()
            for other_id in others:
                control_union |= paragraph_sets[other_id]
            unique_shared = [
                segment
                for segment in shared
                if segment and segment not in control_union and _looks_like_insertion(segment)
            ]
            if unique_shared:
                suspected_counts[(left_id, right_id)] += 1
                evidence.append(
                    {
                        "chapter": chapter_key,
                        "sources": [left_id, right_id],
                        "signal": "shared_insertion",
                        "samples": sorted(unique_shared)[:3],
                    }
                )
                continue
            rare = _shared_rare_fragment(present[left_id], present[right_id], control_union)
            if rare:
                rare_fragment_counts[(left_id, right_id)] += 1
                evidence.append(
                    {
                        "chapter": chapter_key,
                        "sources": [left_id, right_id],
                        "signal": "shared_rare_fragment",
                        "samples": rare[:3],
                    }
                )

    pairs = [
        {
            "sources": list(pair),
            "chapterCount": count,
        }
        for pair, count in sorted(
            {**dict(suspected_counts), **dict(rare_fragment_counts)}.items()
        )
        if count >= min_shared_chapters
    ]
    suspected_source_ids = sorted({source_id for pair in pairs for source_id in pair["sources"]})
    return {
        "suspectedPairs": pairs,
        "suspectedSourceIds": suspected_source_ids,
        "evidence": evidence,
        "minSharedChapters": int(min_shared_chapters),
        "minControlSources": int(min_control_sources),
    }


def _normalize_segment(value: str) -> str:
    return re.sub(r"[\W_]+", "", str(value or "").casefold())


def _paragraph_ngrams(content: str, size: int) -> list[str]:
    """Return unique normalized n-grams taken inside paragraphs only.

    Normalizing the whole chapter in one pass lets an n-gram straddle a
    paragraph boundary. Such a fragment can never appear inside a single
    control paragraph, so the ``gram in control`` guard stops working and
    ordinary shared prose is reported as a rare fragment. Slicing each
    paragraph on its own keeps every candidate comparable with the
    paragraph-level control set.
    """
    grams: list[str] = []
    seen: set[str] = set()
    for paragraph in _paragraphs(content):
        normalized = _normalize_segment(paragraph)
        if len(normalized) < size:
            continue
        for start in range(len(normalized) - size + 1):
            gram = normalized[start : start + size]
            if gram in seen:
                continue
            seen.add(gram)
            grams.append(gram)
    return grams


def _shared_rare_fragment(
    left: str,
    right: str,
    control_union: set[str],
) -> list[str]:
    """Return identical rare n-grams that no control source contains."""
    size = SUSPECTED_RARE_FRAGMENT_MIN_LENGTH
    left_grams = _paragraph_ngrams(left, size)
    if not left_grams:
        return []
    right_grams = set(_paragraph_ngrams(right, size))
    if not right_grams:
        return []
    findings: list[str] = []
    for gram in left_grams:
        if gram not in right_grams:
            continue
        if any(gram in control for control in control_union):
            continue
        findings.append(gram)
        if len(findings) >= 3:
            break
    return findings
