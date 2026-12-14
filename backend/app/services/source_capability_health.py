"""Per-source, per-capability health accounting for source plugins.

The scheduler records outcomes it already observed while serving a real
request; nothing here issues extra probes. Each ``(source_id, capability)``
pair owns an independent bucket, so a failing search endpoint never demotes a
healthy chapter endpoint of the same source.

Only repeated *site* errors open a cooldown. Empty results, proxy faults, auth
walls, missing chapters, alignment rejections and "no update" outcomes are
recorded for diagnostics but must not cool a source down, because they usually
describe the reader's request or a transient upstream condition rather than a
broken plugin.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

CAPABILITIES = ("search", "toc", "chapter_full", "alignment_pass")

FAILURE_KINDS = (
    "site_error",
    "empty_result",
    "proxy_error",
    "auth_error",
    "chapter_missing",
    "alignment_reject",
    "no_update",
)

MIN_SAMPLES_FOR_PENALTY = 3
COOLDOWN_FAILURE_THRESHOLD = 3
BASE_COOLDOWN_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 1800.0
NEUTRAL_PRIORITY_SCORE = 0.5


def _text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_failure_kind(kind: str | None) -> str:
    value = _text(kind).lower()
    return value if value in FAILURE_KINDS else "site_error"


def _normalize_capability(capability: str | None) -> str:
    return _text(capability).lower() or "search"


def classify_failure_kind(
    code: str = "",
    message: str = "",
    *,
    proxy_used: bool = False,
) -> str:
    """Map one observed failure into a cooldown-relevant category.

    Ordering matters: a proxy error that happens to return 502 must stay a
    proxy error, and an auth wall that returns 403 must not be mistaken for a
    missing chapter.
    """
    code_text = _text(code).upper()
    haystack = f"{code_text} {_text(message)}".lower()

    if proxy_used and ("proxy" in haystack or "502" in haystack or "504" in haystack):
        return "proxy_error"
    if "PROXY" in code_text:
        return "proxy_error"
    if any(token in code_text for token in ("AUTH", "LOGIN", "COOKIE", "VIP", "TOKEN", "SESSION")):
        return "auth_error"
    if any(token in haystack for token in ("401", "403", "需要登录", "请登录", "登录过期", "鉴权失败", "cookie 失效")):
        return "auth_error"
    if any(
        token in code_text
        for token in ("CHAPTER_NOT_FOUND", "CHAPTER_MISSING", "NOT_FOUND", "MISSING_CHAPTER")
    ):
        return "chapter_missing"
    if any(token in haystack for token in ("404", "章节不存在", "章节缺失")):
        return "chapter_missing"
    if "ALIGNMENT" in code_text or "对齐" in haystack or "alignment" in haystack:
        return "alignment_reject"
    if "NO_UPDATE" in code_text or "NO_CHANGE" in code_text:
        return "no_update"
    if any(token in haystack for token in ("no update", "no change", "无更新", "未更新")):
        return "no_update"
    if "EMPTY" in code_text or any(token in haystack for token in ("empty result", "no results", "空结果")):
        return "empty_result"
    return "site_error"


@dataclass
class _CapabilityBucket:
    samples: int = 0
    successes: int = 0
    failures: int = 0
    error_counts: dict[str, int] = field(
        default_factory=lambda: {kind: 0 for kind in FAILURE_KINDS}
    )
    consecutive_site_errors: int = 0
    total_latency_ms: float = 0.0
    latency_samples: int = 0
    first_hit_latency_ms: float | None = None
    state: str = "closed"
    cooldown_until: float = 0.0
    cooldown_level: int = 0
    probe_in_flight: bool = False

    @property
    def avg_latency_ms(self) -> float:
        if self.latency_samples <= 0:
            return 0.0
        return self.total_latency_ms / self.latency_samples


class SourceCapabilityHealth:
    """Bounded, in-memory record of observed plugin outcomes per capability."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        *,
        failure_threshold: int = COOLDOWN_FAILURE_THRESHOLD,
        base_cooldown_seconds: float = BASE_COOLDOWN_SECONDS,
        max_cooldown_seconds: float = MAX_COOLDOWN_SECONDS,
    ):
        self._clock = clock or time.monotonic
        self.failure_threshold = max(1, int(failure_threshold))
        self.base_cooldown_seconds = max(0.0, float(base_cooldown_seconds))
        self.max_cooldown_seconds = max(
            self.base_cooldown_seconds,
            float(max_cooldown_seconds),
        )
        self._buckets: dict[tuple[str, str], _CapabilityBucket] = {}

    def _bucket(self, source_id: str, capability: str) -> _CapabilityBucket:
        key = (_text(source_id), _normalize_capability(capability))
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _CapabilityBucket()
            self._buckets[key] = bucket
        return bucket

    def _cooldown_duration(self, level: int) -> float:
        if self.base_cooldown_seconds <= 0:
            return 0.0
        exponent = max(0, int(level) - 1)
        return min(self.max_cooldown_seconds, self.base_cooldown_seconds * (2**exponent))

    def record_success(
        self,
        source_id: str,
        capability: str,
        *,
        latency_ms: float = 0.0,
        has_results: bool = True,
        first_hit_ms: float | None = None,
        empty_kind: str = "empty_result",
    ) -> dict[str, Any]:
        """Record a served request, whether or not it produced content."""
        bucket = self._bucket(source_id, capability)
        bucket.samples += 1
        bucket.successes += 1
        if latency_ms:
            bucket.total_latency_ms += float(latency_ms)
            bucket.latency_samples += 1
        if bucket.first_hit_latency_ms is None:
            if first_hit_ms is not None:
                bucket.first_hit_latency_ms = float(first_hit_ms)
            elif latency_ms:
                bucket.first_hit_latency_ms = float(latency_ms)
        if not has_results:
            # An empty page is not a site fault: record it for diagnostics and
            # leave the cooldown machinery untouched.
            bucket.error_counts[_normalize_failure_kind(empty_kind)] += 1
        bucket.consecutive_site_errors = 0
        bucket.cooldown_level = 0
        bucket.cooldown_until = 0.0
        bucket.probe_in_flight = False
        bucket.state = "closed"
        return self._bucket_snapshot(source_id, capability, bucket)

    def record_failure(
        self,
        source_id: str,
        capability: str,
        *,
        failure_kind: str = "site_error",
        latency_ms: float = 0.0,
    ) -> dict[str, Any]:
        """Record a failure; only repeated site errors open a cooldown."""
        bucket = self._bucket(source_id, capability)
        kind = _normalize_failure_kind(failure_kind)
        bucket.samples += 1
        bucket.failures += 1
        bucket.error_counts[kind] += 1
        if latency_ms:
            bucket.total_latency_ms += float(latency_ms)
            bucket.latency_samples += 1

        if kind != "site_error":
            bucket.probe_in_flight = False
            if bucket.state == "half_open":
                bucket.state = "closed"
                bucket.consecutive_site_errors = 0
            return self._bucket_snapshot(source_id, capability, bucket)

        bucket.consecutive_site_errors += 1
        should_open = (
            bucket.state == "half_open"
            or bucket.consecutive_site_errors >= self.failure_threshold
        )
        if should_open:
            bucket.state = "open"
            bucket.cooldown_level += 1
            bucket.cooldown_until = self._clock() + self._cooldown_duration(bucket.cooldown_level)
            bucket.probe_in_flight = False
        return self._bucket_snapshot(source_id, capability, bucket)

    def allow_request(
        self,
        source_id: str,
        capability: str,
        *,
        enabled: bool = True,
    ) -> tuple[bool, str]:
        """Decide whether one request may be issued for this capability."""
        if not enabled:
            return False, "source_disabled"
        bucket = self._bucket(source_id, capability)
        if bucket.state == "closed":
            reason = (
                "neutral_new_source"
                if bucket.samples < MIN_SAMPLES_FOR_PENALTY
                else "healthy"
            )
            return True, reason
        now = self._clock()
        if bucket.state == "open":
            if now < bucket.cooldown_until:
                return False, "capability_cooling_down"
            bucket.state = "half_open"
            if bucket.probe_in_flight:
                return False, "half_open_probe_busy"
            bucket.probe_in_flight = True
            return True, "half_open_probe"
        if bucket.state == "half_open":
            if bucket.probe_in_flight:
                return False, "half_open_probe_busy"
            bucket.probe_in_flight = True
            return True, "half_open_probe"
        return True, "healthy"

    def is_cooling_down(self, source_id: str, capability: str = "search") -> bool:
        """True while an opened capability is still inside its cooldown window."""
        bucket = self._buckets.get((_text(source_id), _normalize_capability(capability)))
        if bucket is None or bucket.state != "open":
            return False
        return self._clock() < bucket.cooldown_until

    def explain_priority(
        self,
        source_id: str,
        capability: str = "search",
    ) -> dict[str, Any]:
        """Explain the ordering weight for one source/capability pair."""
        bucket = self._bucket(source_id, capability)
        if bucket.samples < MIN_SAMPLES_FOR_PENALTY:
            return {
                "sourceId": _text(source_id),
                "capability": _normalize_capability(capability),
                "score": NEUTRAL_PRIORITY_SCORE,
                "reason": "neutral_new_source",
                "samples": bucket.samples,
                "state": bucket.state,
            }

        score = bucket.successes / bucket.samples if bucket.samples else 0.0
        reasons: list[str] = []
        if bucket.state == "open":
            score = 0.0
            reasons.append("cooling_down")
        elif bucket.state == "half_open":
            score *= 0.5
            reasons.append("half_open_probe")
        elif bucket.consecutive_site_errors:
            score *= max(0.0, 1.0 - 0.2 * bucket.consecutive_site_errors)
            reasons.append("consecutive_site_errors")
        latency = bucket.avg_latency_ms
        if latency > 0:
            latency_factor = 1.0 / (1.0 + latency / 5000.0)
            score *= latency_factor
            if latency_factor < 0.5:
                reasons.append("slow_response")
        return {
            "sourceId": _text(source_id),
            "capability": _normalize_capability(capability),
            "score": round(max(0.0, min(1.0, score)), 4),
            "reason": "+".join(reasons) or "healthy",
            "samples": bucket.samples,
            "state": bucket.state,
        }

    def _bucket_snapshot(
        self,
        source_id: str,
        capability: str,
        bucket: _CapabilityBucket,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        current = self._clock() if now is None else now
        return {
            "sourceId": _text(source_id),
            "capability": _normalize_capability(capability),
            "samples": bucket.samples,
            "successes": bucket.successes,
            "failures": bucket.failures,
            "successRate": round(
                bucket.successes / bucket.samples if bucket.samples else 0.0,
                4,
            ),
            "avgLatencyMs": round(bucket.avg_latency_ms, 3),
            "firstHitLatencyMs": bucket.first_hit_latency_ms,
            "consecutiveSiteErrors": bucket.consecutive_site_errors,
            "state": bucket.state,
            "cooldownLevel": bucket.cooldown_level,
            "cooldownRemainingSeconds": round(max(0.0, bucket.cooldown_until - current), 3),
            "probeInFlight": bucket.probe_in_flight,
            "errors": dict(bucket.error_counts),
        }

    def snapshot(self, source_id: str | None = None) -> dict[str, Any]:
        """Return a read-only view keyed by source id then capability."""
        now = self._clock()
        target = _text(source_id) if source_id is not None else None
        result: dict[str, Any] = {}
        for (bucket_source_id, capability), bucket in self._buckets.items():
            if target is not None and bucket_source_id != target:
                continue
            result.setdefault(bucket_source_id, {})[capability] = self._bucket_snapshot(
                bucket_source_id,
                capability,
                bucket,
                now=now,
            )
        return result


__all__ = [
    "BASE_COOLDOWN_SECONDS",
    "CAPABILITIES",
    "COOLDOWN_FAILURE_THRESHOLD",
    "FAILURE_KINDS",
    "MAX_COOLDOWN_SECONDS",
    "MIN_SAMPLES_FOR_PENALTY",
    "NEUTRAL_PRIORITY_SCORE",
    "SourceCapabilityHealth",
    "classify_failure_kind",
]
