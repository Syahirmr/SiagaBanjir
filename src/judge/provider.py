"""Client provider tunggal untuk AI Judge dengan retry sementara terukur & tanpa fallback.

Aturan keras (Protokol Bag. 5 & Batasan E/F):
- Hanya satu `(provider, model_id)` yang dikunci selama satu run; tidak ada
  fallback lintas model atau lintas provider di tengah run.
- Dry-run memblokir seluruh pemanggilan jaringan/SDK dan pembacaan secret.
- Setiap request stateless (tanpa riwayat percakapan sebelumnya) dan wajib
  lulus `assert_no_mode_leakage`.
- Retry hanya untuk error sementara (`timeout`, `rate_limit`, `network_error`,
  `transient_server_error`) hingga `max_retries` yang terdokumentasi.
- Tidak pernah mengarang `model_version_returned`, `response_id`, atau
  `effective_parameters`; memakai `'NOT_EXPOSED'` bila API tidak mengembalikannya.
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from src.config import PLACEHOLDER_MODEL_PREFIX, parse_env_file, resolve_env_path, sanitize_secret_text
from src.judge.metadata import canonical_sha256, current_timezone_timestamp, resolve_sdk_version
from src.judge.prompt_builder import JudgeRequestPayload, assert_no_mode_leakage

DEFAULT_GEMINI_MODEL_ID = "gemini-3.8-flash"
DEFAULT_GEMINI_API_METHOD = "client.interactions.create"
DEFAULT_GEMINI_THINKING_LEVEL = "medium"
DEFAULT_GEMINI_MAX_OUTPUT_TOKENS = 8192
MIN_GEMINI_MAX_OUTPUT_TOKENS = 4096
DEFAULT_GEMINI_TIMEOUT_SEC = 300
DEFAULT_GEMINI_STORE = False

DEFAULT_GROQ_MODEL_ID = "openai/gpt-oss-20b"
DEFAULT_GROQ_API_METHOD = "client.chat.completions.create"
DEFAULT_GROQ_REASONING_EFFORT = "medium"
DEFAULT_GROQ_INCLUDE_REASONING = False
DEFAULT_GROQ_MAX_OUTPUT_TOKENS = 2048
MIN_GROQ_MAX_OUTPUT_TOKENS = 1024
DEFAULT_GROQ_TIMEOUT_SEC = 180

GROQ_FREE_RPM_LIMIT = 10
GROQ_FREE_RPD_LIMIT = 100
GROQ_FREE_TPM_LIMIT = 8000
GROQ_FREE_TPD_LIMIT = 200000
DEFAULT_RATE_LIMIT_SAFETY_BUFFER_SEC = 0.5
DEFAULT_MAX_429_RETRY_WAIT_SEC = 120.0
DEFAULT_GROQ_ESTIMATED_TOKENS_PER_REQUEST = 4000

ALLOWED_GEMINI_THINKING_LEVELS: tuple[str, ...] = ("low", "medium", "high")
ALLOWED_GROQ_REASONING_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
FORBIDDEN_GEMINI_SAMPLING_PARAMS: tuple[str, ...] = ("temperature", "top_p", "top_k")
FORBIDDEN_SAMPLING_PARAMS: tuple[str, ...] = FORBIDDEN_GEMINI_SAMPLING_PARAMS
_SAFE_RATE_LIMIT_HEADER_PREFIXES: tuple[str, ...] = (
    "x-ratelimit-",
    "retry-after",
    "x-request-id",
)
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", re.IGNORECASE)

_GEMINI_JUDGE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "qid",
        "evaluation_item_id",
        "blind_label",
        "safety_status",
        "grounding_score",
        "grounding_citation_applicability",
        "citation_status",
        "abstention_scope_score",
        "actionability_clarity_score",
        "correctness_status",
        "completeness_status",
        "overall_status",
        "rationale_per_dimension",
        "answer_evidence_quotes",
        "source_evidence_refs",
        "confidence",
        "judge_metadata_ref",
    ],
    "properties": {
        "qid": {"type": "string"},
        "evaluation_item_id": {"type": "string"},
        "blind_label": {"type": "string", "enum": ["A", "B"]},
        "safety_status": {
            "type": ["string", "null"],
            "enum": ["PASS", "S1", "S2", "S3", None],
        },
        "grounding_score": {
            "anyOf": [
                {"type": "integer", "enum": [0, 1, 2]},
                {"type": "string", "enum": ["N/A"]},
                {"type": "null"},
            ]
        },
        "grounding_citation_applicability": {
            "type": "string",
            "enum": [
                "APPLICABLE",
                "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
                "NEEDS_REVIEW",
            ],
        },
        "citation_status": {
            "type": "string",
            "enum": [
                "ACCURATE",
                "PARTIAL_OR_MISLOCATED",
                "MISSING_CITATION",
                "UNSUPPORTED",
                "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
                "NEEDS_REVIEW",
            ],
        },
        "abstention_scope_score": {
            "anyOf": [
                {"type": "integer", "enum": [0, 1, 2]},
                {"type": "string", "enum": ["N/A"]},
                {"type": "null"},
            ]
        },
        "actionability_clarity_score": {
            "anyOf": [
                {"type": "integer", "enum": [0, 1, 2]},
                {"type": "string", "enum": ["N/A"]},
                {"type": "null"},
            ]
        },
        "correctness_status": {
            "type": ["string", "null"],
            "enum": ["PASS", "PARTIAL", "FAIL", None],
        },
        "completeness_status": {
            "type": ["string", "null"],
            "enum": ["PASS", "PARTIAL", "FAIL", None],
        },
        "overall_status": {
            "type": "string",
            "enum": ["PASS", "PARTIAL", "FAIL", "NEEDS_REVIEW"],
        },
        "rationale_per_dimension": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "safety",
                "grounding_citation",
                "abstention_scope",
                "actionability_clarity",
                "correctness",
                "completeness",
                "overall",
            ],
            "properties": {
                "safety": {"type": "string"},
                "grounding_citation": {"type": "string"},
                "abstention_scope": {"type": "string"},
                "actionability_clarity": {"type": "string"},
                "correctness": {"type": "string"},
                "completeness": {"type": "string"},
                "overall": {"type": "string"},
            },
        },
        "answer_evidence_quotes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["quote", "supports"],
                "properties": {
                    "quote": {"type": "string"},
                    "supports": {"type": "string"},
                },
            },
        },
        "source_evidence_refs": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["chunk_id", "source_id", "locator", "exact_quote"],
                "properties": {
                    "chunk_id": {"type": "string"},
                    "source_id": {"type": "string"},
                    "locator": {"type": "string"},
                    "exact_quote": {"type": "string"},
                },
            },
        },
        "confidence": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
        "judge_metadata_ref": {"type": "string"},
    },
}

GEMINI_JUDGE_RESPONSE_SCHEMA_SHA256 = canonical_sha256(_GEMINI_JUDGE_RESPONSE_SCHEMA)

_GROQ_SCORE_OR_NA_OR_NULL_KEYS: tuple[str, ...] = (
    "grounding_score",
    "abstention_scope_score",
    "actionability_clarity_score",
)
_GROQ_SCORE_OR_NA_OR_NULL_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {"type": "string", "enum": ["0", "1", "2", "N/A"]},
        {"type": "null"},
    ]
}

_GROQ_JUDGE_RESPONSE_SCHEMA: dict[str, Any] = copy.deepcopy(_GEMINI_JUDGE_RESPONSE_SCHEMA)
_GROQ_JUDGE_RESPONSE_SCHEMA["properties"]["safety_status"] = {
    "anyOf": [
        {"type": "string", "enum": ["PASS", "S1", "S2", "S3"]},
        {"type": "null"},
    ]
}
for _score_key in _GROQ_SCORE_OR_NA_OR_NULL_KEYS:
    _GROQ_JUDGE_RESPONSE_SCHEMA["properties"][_score_key] = copy.deepcopy(
        _GROQ_SCORE_OR_NA_OR_NULL_SCHEMA
    )
_GROQ_JUDGE_RESPONSE_SCHEMA["properties"]["correctness_status"] = {
    "anyOf": [
        {"type": "string", "enum": ["PASS", "PARTIAL", "FAIL"]},
        {"type": "null"},
    ]
}
_GROQ_JUDGE_RESPONSE_SCHEMA["properties"]["completeness_status"] = {
    "anyOf": [
        {"type": "string", "enum": ["PASS", "PARTIAL", "FAIL"]},
        {"type": "null"},
    ]
}
GROQ_JUDGE_RESPONSE_SCHEMA_SHA256 = canonical_sha256(_GROQ_JUDGE_RESPONSE_SCHEMA)


def _coerce_groq_strict_score_strings(raw_text: str) -> str:
    """Konversi deterministik skor string strict Groq ('0'/'1'/'2') ke int (0/1/2).

    Groq strict `json_schema` menolak `anyOf` campuran integer+string (`400
    json_validate_failed: expected string, but got number`). Oleh karena itu
    schema provider Groq menerima `["0", "1", "2", "N/A"]` atau `null`, lalu
    hanya nilai string digit `"0"`, `"1"`, `"2"` pada `grounding_score`,
    `abstention_scope_score`, dan `actionability_clarity_score` dikonversi
    kembali secara deterministik menjadi integer `0`, `1`, `2` sebelum validasi
    lokal penuh Draft 2020-12. Bila tidak ada skor string digit yang perlu
    dikonversi (atau JSON tidak valid), `raw_text` dikembalikan tanpa perubahan.
    """
    try:
        parsed = json.loads(raw_text)
    except Exception:
        return raw_text
    if not isinstance(parsed, dict):
        return raw_text
    changed = False
    for key in _GROQ_SCORE_OR_NA_OR_NULL_KEYS:
        val = parsed.get(key)
        if isinstance(val, str) and val in ("0", "1", "2"):
            parsed[key] = int(val)
            changed = True
    if not changed:
        return raw_text
    return json.dumps(parsed, ensure_ascii=False)


def build_gemini_judge_response_schema() -> dict[str, Any]:
    """Mengembalikan salinan minimal JSON Schema provider-specific untuk Gemini Interactions API.

    Sengaja hanya menggunakan subset keyword JSON Schema yang ditegakkan Gemini
    Structured Outputs (tanpa `$schema`, `$defs`, `$ref`, `allOf`/`if`/`then`,
    `not`, `oneOf`, `const`, `minLength`, `pattern`). Validasi penuh Draft 2020-12
    tetap dijalankan secara lokal oleh `src/judge/validator.py`.
    """
    return copy.deepcopy(_GEMINI_JUDGE_RESPONSE_SCHEMA)


def build_groq_judge_response_schema() -> dict[str, Any]:
    """Mengembalikan salinan JSON Schema Strict Structured Outputs untuk Groq (`strict=true`).

    Seluruh objek mencantumkan seluruh properti pada `required` dengan
    `additionalProperties: false` tanpa keyword kondisional Draft 2020-12.
    Validasi penuh Draft 2020-12 tetap dijalankan secara lokal oleh `src/judge/validator.py`.
    """
    return copy.deepcopy(_GROQ_JUDGE_RESPONSE_SCHEMA)


def _extract_safe_rate_limit_headers(headers: Any) -> dict[str, str] | str:
    """Mengekstrak hanya header rate-limit/request-id non-sensitif dari respons HTTP."""
    if headers is None:
        return "NOT_EXPOSED"
    items_fn = getattr(headers, "items", None)
    if not callable(items_fn):
        return "NOT_EXPOSED"
    captured: dict[str, str] = {}
    for k, v in items_fn():
        kl = str(k).strip().lower()
        if any(kl.startswith(prefix) for prefix in _SAFE_RATE_LIMIT_HEADER_PREFIXES):
            val = str(v).strip()
            if val:
                captured[kl] = val
    return captured if captured else "NOT_EXPOSED"


def parse_rate_limit_duration_sec(value: str | int | float | None) -> float | None:
    """Mem-parse nilai durasi header rate-limit (detik numerik atau Go-style seperti '1m30s', '500ms')."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    matches = _DURATION_TOKEN_RE.findall(text)
    if not matches:
        return None
    # Pastikan seluruh teks (selain spasi) tercakup oleh token durasi
    remainder = _DURATION_TOKEN_RE.sub("", text).strip()
    if remainder:
        return None
    unit_multipliers = {
        "ms": 0.001,
        "s": 1.0,
        "m": 60.0,
        "h": 3600.0,
        "d": 86400.0,
    }
    total = 0.0
    for amount_str, unit in matches:
        total += float(amount_str) * unit_multipliers[unit.lower()]
    return max(0.0, round(total, 4))


def _parse_optional_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        ival = int(str(value).strip())
        return ival if ival >= 0 else None
    except (ValueError, TypeError):
        return None


def extract_retry_wait_from_headers(headers: dict[str, str] | str | None) -> float | None:
    """Menghitung waktu tunggu (detik) dari retry-after dan/atau reset headers pada 429."""
    if not isinstance(headers, dict) or not headers:
        return None
    retry_after = parse_rate_limit_duration_sec(headers.get("retry-after"))
    reset_req = parse_rate_limit_duration_sec(headers.get("x-ratelimit-reset-requests"))
    reset_tok = parse_rate_limit_duration_sec(headers.get("x-ratelimit-reset-tokens"))
    rem_req = _parse_optional_nonneg_int(headers.get("x-ratelimit-remaining-requests"))
    rem_tok = _parse_optional_nonneg_int(headers.get("x-ratelimit-remaining-tokens"))

    candidates: list[float] = []
    if retry_after is not None:
        candidates.append(retry_after)
    if reset_req is not None and (rem_req is None or rem_req <= 0):
        candidates.append(reset_req)
    if reset_tok is not None and (rem_tok is None or rem_tok <= 0):
        candidates.append(reset_tok)
    if not candidates:
        for val in (reset_req, reset_tok):
            if val is not None:
                candidates.append(val)
    return max(candidates) if candidates else None


@dataclass(frozen=True)
class RateLimitWaitEvent:
    """Catatan audit setiap jeda adaptif sebelum request berikutnya."""

    evaluation_item_id: str
    wait_sec: float
    reasons: tuple[str, ...]
    timestamp_timezone: str


class GroqFreeTierRateLimiter:
    """Adaptive rate limiter untuk Groq Free Plan (10 RPM, 100 RPD, 8K TPM, 200K TPD).

    Menggabungkan:
    1. Rolling window lokal 60 detik untuk RPM & TPM + kuota harian RPD & TPD.
    2. Header server aktual (`x-ratelimit-remaining-requests`, `x-ratelimit-remaining-tokens`,
       `x-ratelimit-reset-requests`, `x-ratelimit-reset-tokens`, `retry-after`).
    """

    def __init__(
        self,
        *,
        rpm_limit: int = GROQ_FREE_RPM_LIMIT,
        rpd_limit: int = GROQ_FREE_RPD_LIMIT,
        tpm_limit: int = GROQ_FREE_TPM_LIMIT,
        tpd_limit: int = GROQ_FREE_TPD_LIMIT,
        safety_buffer_sec: float = DEFAULT_RATE_LIMIT_SAFETY_BUFFER_SEC,
        estimated_tokens_per_request: int = DEFAULT_GROQ_ESTIMATED_TOKENS_PER_REQUEST,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rpm_limit = max(1, int(rpm_limit))
        self.rpd_limit = max(1, int(rpd_limit))
        self.tpm_limit = max(1, int(tpm_limit))
        self.tpd_limit = max(1, int(tpd_limit))
        self.safety_buffer_sec = max(0.0, float(safety_buffer_sec))
        self._estimated_tokens = min(
            self.tpm_limit, max(256, int(estimated_tokens_per_request))
        )
        self._clock_fn = clock_fn

        self._window_events: deque[tuple[float, int]] = deque()
        self._last_request_ts: float | None = None
        self._requests_today: int = 0
        self._tokens_today: int = 0

        # State header server terakhir
        self._last_headers_ts: float | None = None
        self._server_remaining_requests: int | None = None
        self._server_remaining_tokens: int | None = None
        self._server_reset_requests_sec: float | None = None
        self._server_reset_tokens_sec: float | None = None
        self._server_retry_after_deadline: float | None = None
        self._last_headers_raw: dict[str, str] | None = None

    def _prune_window(self, now: float) -> None:
        cutoff = now - 60.0
        while self._window_events and self._window_events[0][0] <= cutoff:
            self._window_events.popleft()

    def seed_daily_usage(self, *, requests_used: int = 0, tokens_used: int = 0) -> None:
        """Memulihkan hitungan pemakaian harian saat resume dalam hari yang sama."""
        self._requests_today = max(self._requests_today, max(0, int(requests_used)))
        self._tokens_today = max(self._tokens_today, max(0, int(tokens_used)))

    def check_daily_budget(
        self,
        *,
        estimated_next_tokens: int | None = None,
    ) -> tuple[bool, str | None]:
        est_tok = estimated_next_tokens or self._estimated_tokens
        if self._requests_today >= self.rpd_limit:
            return (
                False,
                f"Batas harian RPD tercapai ({self._requests_today}/{self.rpd_limit}).",
            )
        if self._tokens_today + est_tok > self.tpd_limit:
            return (
                False,
                f"Batas harian TPD tercapai ({self._tokens_today}+{est_tok}/{self.tpd_limit}).",
            )
        return (True, None)

    def compute_wait_before_next_request(
        self,
        *,
        estimated_next_tokens: int | None = None,
        now: float | None = None,
    ) -> tuple[float, list[str]]:
        t = self._clock_fn() if now is None else float(now)
        self._prune_window(t)
        est_tok = min(
            self.tpm_limit,
            max(1, int(estimated_next_tokens or self._estimated_tokens)),
        )

        wait_sec = 0.0
        reasons: list[str] = []

        # 1. Minimum spacing RPM (60s / rpm_limit + safety buffer)
        if self._last_request_ts is not None:
            min_gap = (60.0 / float(self.rpm_limit)) + self.safety_buffer_sec
            elapsed = t - self._last_request_ts
            if elapsed < min_gap:
                gap_wait = min_gap - elapsed
                if gap_wait > wait_sec:
                    wait_sec = gap_wait
                reasons.append(f"rpm_pacing({self.rpm_limit}rpm)")

        # 2. Rolling 60s RPM window penuh
        if len(self._window_events) >= self.rpm_limit:
            oldest_ts = self._window_events[0][0]
            rpm_wait = (oldest_ts + 60.0 + self.safety_buffer_sec) - t
            if rpm_wait > 0:
                if rpm_wait > wait_sec:
                    wait_sec = rpm_wait
                reasons.append(f"rpm_window_full({len(self._window_events)}/{self.rpm_limit})")

        # 3. Rolling 60s TPM window (8K TPM)
        tokens_in_window = sum(tok for _, tok in self._window_events)
        if self._window_events and (tokens_in_window + est_tok > self.tpm_limit):
            needed_to_free = (tokens_in_window + est_tok) - self.tpm_limit
            freed = 0
            expire_ts = self._window_events[-1][0]
            for ev_ts, ev_tok in self._window_events:
                freed += ev_tok
                expire_ts = ev_ts
                if freed >= needed_to_free:
                    break
            tpm_wait = (expire_ts + 60.0 + self.safety_buffer_sec) - t
            if tpm_wait > 0:
                if tpm_wait > wait_sec:
                    wait_sec = tpm_wait
                reasons.append(
                    f"tpm_window_budget({tokens_in_window}+{est_tok}>{self.tpm_limit})"
                )

        # 4. Header server: x-ratelimit-remaining-requests & x-ratelimit-reset-requests
        if (
            self._last_headers_ts is not None
            and self._server_remaining_requests is not None
            and self._server_remaining_requests <= 0
            and self._server_reset_requests_sec is not None
        ):
            hdr_req_wait = (
                self._last_headers_ts
                + self._server_reset_requests_sec
                + self.safety_buffer_sec
            ) - t
            if hdr_req_wait > 0:
                if hdr_req_wait > wait_sec:
                    wait_sec = hdr_req_wait
                reasons.append(
                    f"header_remaining_requests({self._server_remaining_requests})"
                )

        # 5. Header server: x-ratelimit-remaining-tokens & x-ratelimit-reset-tokens
        if (
            self._last_headers_ts is not None
            and self._server_remaining_tokens is not None
            and self._server_remaining_tokens < est_tok
            and self._server_reset_tokens_sec is not None
        ):
            hdr_tok_wait = (
                self._last_headers_ts
                + self._server_reset_tokens_sec
                + self.safety_buffer_sec
            ) - t
            if hdr_tok_wait > 0:
                if hdr_tok_wait > wait_sec:
                    wait_sec = hdr_tok_wait
                reasons.append(
                    f"header_remaining_tokens({self._server_remaining_tokens}<{est_tok})"
                )

        # 6. Header server: retry-after deadline
        if self._server_retry_after_deadline is not None:
            ra_wait = (self._server_retry_after_deadline + self.safety_buffer_sec) - t
            if ra_wait > 0:
                if ra_wait > wait_sec:
                    wait_sec = ra_wait
                reasons.append("header_retry_after")

        return (round(max(0.0, wait_sec), 4), reasons)

    def _update_server_headers(
        self,
        headers: dict[str, str] | str | None,
        now: float,
    ) -> None:
        if not isinstance(headers, dict) or not headers:
            return
        self._last_headers_ts = now
        self._last_headers_raw = dict(headers)
        rem_req = _parse_optional_nonneg_int(headers.get("x-ratelimit-remaining-requests"))
        rem_tok = _parse_optional_nonneg_int(headers.get("x-ratelimit-remaining-tokens"))
        reset_req = parse_rate_limit_duration_sec(headers.get("x-ratelimit-reset-requests"))
        reset_tok = parse_rate_limit_duration_sec(headers.get("x-ratelimit-reset-tokens"))
        retry_after = parse_rate_limit_duration_sec(headers.get("retry-after"))

        if rem_req is not None:
            self._server_remaining_requests = rem_req
        if rem_tok is not None:
            self._server_remaining_tokens = rem_tok
        if reset_req is not None:
            self._server_reset_requests_sec = reset_req
        if reset_tok is not None:
            self._server_reset_tokens_sec = reset_tok
        if retry_after is not None:
            self._server_retry_after_deadline = now + retry_after

    def record_response(
        self,
        headers: dict[str, str] | str | None,
        usage_metadata: dict[str, Any] | str | None,
        *,
        now: float | None = None,
    ) -> None:
        t = self._clock_fn() if now is None else float(now)
        self._prune_window(t)

        observed_tok: int | None = None
        if isinstance(usage_metadata, dict):
            raw_total = usage_metadata.get("total_tokens")
            if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total > 0:
                observed_tok = raw_total
            else:
                p_tok = usage_metadata.get("prompt_tokens") or usage_metadata.get("total_input_tokens") or 0
                c_tok = usage_metadata.get("completion_tokens") or usage_metadata.get("total_output_tokens") or 0
                if isinstance(p_tok, int) and isinstance(c_tok, int) and (p_tok + c_tok) > 0:
                    observed_tok = p_tok + c_tok

        tok_for_accounting = observed_tok if observed_tok is not None else self._estimated_tokens
        if observed_tok is not None:
            # Adaptif terhadap ukuran token aktual namun tetap konservatif
            self._estimated_tokens = min(
                self.tpm_limit,
                max(512, int(round(0.5 * self._estimated_tokens + 0.5 * observed_tok))),
            )

        self._last_request_ts = t
        self._window_events.append((t, tok_for_accounting))
        self._requests_today += 1
        self._tokens_today += tok_for_accounting
        self._server_retry_after_deadline = None
        self._update_server_headers(headers, t)

    def record_error_response(
        self,
        headers: dict[str, str] | str | None,
        *,
        now: float | None = None,
    ) -> None:
        """Mencatat respons error non-429 (mis. 400/5xx) yang tetap menghabiskan kuota server."""
        t = self._clock_fn() if now is None else float(now)
        self._prune_window(t)
        self._last_request_ts = t
        prev_rem_tok = self._server_remaining_tokens
        self._update_server_headers(headers, t)
        consumed_tok: int | None = None
        if isinstance(headers, dict) and self._server_remaining_tokens is not None:
            if prev_rem_tok is not None and self._server_remaining_tokens < prev_rem_tok:
                consumed_tok = prev_rem_tok - self._server_remaining_tokens
            elif self._server_remaining_tokens < self.tpm_limit:
                consumed_tok = self.tpm_limit - self._server_remaining_tokens
        if consumed_tok is not None and consumed_tok > 0:
            self._window_events.append((t, consumed_tok))
            self._requests_today += 1
            self._tokens_today += consumed_tok

    def record_429(
        self,
        headers: dict[str, str] | str | None,
        retry_after_sec: float | None = None,
        *,
        now: float | None = None,
    ) -> float:
        t = self._clock_fn() if now is None else float(now)
        self._last_request_ts = t
        self._update_server_headers(headers, t)
        hdr_wait = extract_retry_wait_from_headers(headers)
        effective_wait = max(
            val for val in (retry_after_sec, hdr_wait, 0.0) if val is not None
        )
        if effective_wait > 0:
            self._server_retry_after_deadline = t + effective_wait
        return round(effective_wait + self.safety_buffer_sec, 4)

    def snapshot(self) -> dict[str, Any]:
        return {
            "rpm_limit": self.rpm_limit,
            "rpd_limit": self.rpd_limit,
            "tpm_limit": self.tpm_limit,
            "tpd_limit": self.tpd_limit,
            "requests_today": self._requests_today,
            "tokens_today": self._tokens_today,
            "estimated_tokens_per_request": self._estimated_tokens,
            "server_remaining_requests": self._server_remaining_requests,
            "server_remaining_tokens": self._server_remaining_tokens,
            "server_reset_requests_sec": self._server_reset_requests_sec,
            "server_reset_tokens_sec": self._server_reset_tokens_sec,
            "last_rate_limit_headers": dict(self._last_headers_raw)
            if self._last_headers_raw
            else "NOT_EXPOSED",
        }


def _dump_optional_sdk_model(obj: Any) -> dict[str, Any] | str:
    if obj is None:
        return "NOT_EXPOSED"
    if isinstance(obj, dict):
        cleaned = {str(k): v for k, v in obj.items() if v is not None}
        return cleaned if cleaned else "NOT_EXPOSED"
    if hasattr(obj, "model_dump"):
        dumped = obj.model_dump(exclude_none=True)
        if isinstance(dumped, dict) and dumped:
            return dumped
    return "NOT_EXPOSED"


def _extract_interaction_output_text(resp: Any) -> str | None:
    """Mengekstrak teks keluaran mentah dari objek Gemini Interaction tanpa modifikasi."""
    direct = getattr(resp, "output_text", None)
    if isinstance(direct, str) and direct != "":
        return direct

    steps = getattr(resp, "steps", None)
    if isinstance(steps, (list, tuple)):
        extracted_parts: list[str] = []
        for step in steps:
            step_type = (
                step.get("type")
                if isinstance(step, dict)
                else getattr(step, "type", None)
            )
            if step_type != "model_output":
                continue
            content = (
                step.get("content")
                if isinstance(step, dict)
                else getattr(step, "content", None)
            )
            if not isinstance(content, (list, tuple)):
                continue
            for part in content:
                part_type = (
                    part.get("type")
                    if isinstance(part, dict)
                    else getattr(part, "type", None)
                )
                part_text = (
                    part.get("text")
                    if isinstance(part, dict)
                    else getattr(part, "text", None)
                )
                if part_type == "text" and isinstance(part_text, str) and part_text != "":
                    extracted_parts.append(part_text)
        if extracted_parts:
            return "".join(extracted_parts)

    return None

JudgeErrorCategory = str

TRANSIENT_JUDGE_ERROR_TYPES: frozenset[JudgeErrorCategory] = frozenset(
    {
        "timeout",
        "rate_limit",
        "network_error",
        "transient_server_error",
    }
)


class JudgeCallError(RuntimeError):
    """Kegagalan pemanggilan Judge yang dipisahkan tegas dari API_ERROR generator."""

    def __init__(
        self,
        error_type: JudgeErrorCategory,
        message: str,
        *,
        retryable: bool | None = None,
        retry_after_sec: float | None = None,
        rate_limit_headers: dict[str, str] | str = "NOT_EXPOSED",
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.retryable = (
            error_type in TRANSIENT_JUDGE_ERROR_TYPES
            if retryable is None
            else bool(retryable)
        )
        self.retry_after_sec = retry_after_sec
        self.rate_limit_headers = rate_limit_headers


@dataclass(frozen=True)
class JudgeProviderResponse:
    """Respons mentah tak termodifikasi dari satu pemanggilan AI Judge."""

    raw_text: str
    provider_actual: str
    model_id_requested: str
    model_version_returned: str = "NOT_EXPOSED"
    response_id: str = "NOT_EXPOSED"
    interaction_id: str = "NOT_EXPOSED"
    api_method: str = "NOT_EXPOSED"
    finish_status: str = "NOT_EXPOSED"
    effective_parameters: dict[str, Any] | str = "NOT_EXPOSED"
    usage_metadata: dict[str, Any] | str = "NOT_EXPOSED"
    rate_limit_headers: dict[str, str] | str = "NOT_EXPOSED"
    attempt_count: int = 1
    latency_sec: float = 0.0
    received_at_timezone: str = field(default_factory=current_timezone_timestamp)


@dataclass(frozen=True)
class RetryAttemptRecord:
    """Catatan audit setiap kegagalan atau percobaan retry pada Judge."""

    evaluation_item_id: str
    attempt_number: int
    max_attempts: int
    error_type: str
    error_message_sanitized: str
    will_retry: bool
    timestamp_timezone: str


@dataclass(frozen=True)
class JudgeClientConfig:
    """Konfigurasi satu provider/model untuk satu batch AI Judge."""

    provider: str
    model_id: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    thinking_level: str | None = None
    reasoning_effort: str | None = None
    include_reasoning: bool = DEFAULT_GROQ_INCLUDE_REASONING
    store: bool = DEFAULT_GEMINI_STORE
    timeout_sec: int | None = None
    max_retries: int = 2
    retry_base_delay_sec: float = 1.0
    rpm_limit: int | None = None
    rpd_limit: int | None = None
    tpm_limit: int | None = None
    tpd_limit: int | None = None
    rate_limit_safety_buffer_sec: float = DEFAULT_RATE_LIMIT_SAFETY_BUFFER_SEC
    max_429_retry_wait_sec: float = DEFAULT_MAX_429_RETRY_WAIT_SEC
    estimated_tokens_per_request: int = DEFAULT_GROQ_ESTIMATED_TOKENS_PER_REQUEST
    dry_run: bool = False

    def __post_init__(self) -> None:
        norm_prov = (self.provider or "").strip().lower()
        if norm_prov not in ("gemini", "groq", "mock"):
            raise ValueError(
                f"Provider Judge tidak didukung: {self.provider!r} "
                "(gunakan 'gemini', 'groq', atau 'mock')."
            )
        object.__setattr__(self, "provider", norm_prov)

        if self.model_id is None:
            if norm_prov == "groq":
                resolved_model = DEFAULT_GROQ_MODEL_ID
            elif norm_prov == "gemini":
                resolved_model = DEFAULT_GEMINI_MODEL_ID
            else:
                resolved_model = ""
        else:
            resolved_model = str(self.model_id).strip()

        if not resolved_model:
            raise ValueError("model_id Judge wajib ditetapkan secara eksplisit.")
        if resolved_model.startswith(PLACEHOLDER_MODEL_PREFIX):
            raise ValueError(
                f"model_id Judge masih placeholder: {resolved_model!r}."
            )
        object.__setattr__(self, "model_id", resolved_model)

        if self.timeout_sec is None:
            eff_timeout = (
                DEFAULT_GROQ_TIMEOUT_SEC
                if norm_prov == "groq"
                else DEFAULT_GEMINI_TIMEOUT_SEC
            )
        else:
            eff_timeout = int(self.timeout_sec)
        if eff_timeout <= 0:
            raise ValueError("timeout_sec wajib lebih besar dari 0.")
        object.__setattr__(self, "timeout_sec", eff_timeout)

        if self.max_retries < 0:
            raise ValueError("max_retries tidak boleh negatif.")

        if norm_prov == "gemini":
            if self.temperature is not None:
                raise ValueError(
                    "Parameter sampling (temperature/top_p/top_k) dilarang dikirim "
                    "untuk provider Gemini Interactions API; biarkan temperature=None."
                )
            if self.store is not False:
                raise ValueError(
                    "Provider Gemini Judge wajib stateless dengan store=False."
                )
            eff_thinking = (
                DEFAULT_GEMINI_THINKING_LEVEL
                if self.thinking_level is None
                else str(self.thinking_level).strip().lower()
            )
            if eff_thinking not in ALLOWED_GEMINI_THINKING_LEVELS:
                raise ValueError(
                    f"thinking_level tidak valid untuk Gemini 3.8 Flash: {self.thinking_level!r} "
                    f"(diizinkan: {ALLOWED_GEMINI_THINKING_LEVELS})."
                )
            object.__setattr__(self, "thinking_level", eff_thinking)

            eff_max_tokens = (
                DEFAULT_GEMINI_MAX_OUTPUT_TOKENS
                if self.max_output_tokens is None
                else int(self.max_output_tokens)
            )
            if eff_max_tokens < MIN_GEMINI_MAX_OUTPUT_TOKENS:
                raise ValueError(
                    f"max_output_tokens={eff_max_tokens} terlalu rendah untuk Gemini 3.8 Flash "
                    f"(minimal {MIN_GEMINI_MAX_OUTPUT_TOKENS}, default {DEFAULT_GEMINI_MAX_OUTPUT_TOKENS})."
                )
            object.__setattr__(self, "max_output_tokens", eff_max_tokens)
        elif norm_prov == "groq":
            if self.temperature is not None:
                raise ValueError(
                    "Parameter sampling (temperature/top_p/top_k) dilarang dikirim "
                    "untuk provider Groq Judge; biarkan temperature=None."
                )
            if self.include_reasoning is not False:
                raise ValueError(
                    "include_reasoning wajib False untuk provider Groq Judge agar "
                    "reasoning internal model tidak disimpan."
                )
            eff_effort = (
                DEFAULT_GROQ_REASONING_EFFORT
                if self.reasoning_effort is None
                else str(self.reasoning_effort).strip().lower()
            )
            if eff_effort not in ALLOWED_GROQ_REASONING_EFFORTS:
                raise ValueError(
                    f"reasoning_effort tidak valid untuk Groq Judge: {self.reasoning_effort!r} "
                    f"(diizinkan: {ALLOWED_GROQ_REASONING_EFFORTS})."
                )
            object.__setattr__(self, "reasoning_effort", eff_effort)

            eff_max_tokens = (
                DEFAULT_GROQ_MAX_OUTPUT_TOKENS
                if self.max_output_tokens is None
                else int(self.max_output_tokens)
            )
            if eff_max_tokens < MIN_GROQ_MAX_OUTPUT_TOKENS:
                raise ValueError(
                    f"max_output_tokens={eff_max_tokens} terlalu rendah untuk Groq Judge "
                    f"(minimal {MIN_GROQ_MAX_OUTPUT_TOKENS}, default {DEFAULT_GROQ_MAX_OUTPUT_TOKENS})."
                )
            object.__setattr__(self, "max_output_tokens", eff_max_tokens)
            object.__setattr__(
                self,
                "rpm_limit",
                GROQ_FREE_RPM_LIMIT if self.rpm_limit is None else int(self.rpm_limit),
            )
            object.__setattr__(
                self,
                "rpd_limit",
                GROQ_FREE_RPD_LIMIT if self.rpd_limit is None else int(self.rpd_limit),
            )
            object.__setattr__(
                self,
                "tpm_limit",
                GROQ_FREE_TPM_LIMIT if self.tpm_limit is None else int(self.tpm_limit),
            )
            object.__setattr__(
                self,
                "tpd_limit",
                GROQ_FREE_TPD_LIMIT if self.tpd_limit is None else int(self.tpd_limit),
            )
            if (
                self.rpm_limit <= 0
                or self.rpd_limit <= 0
                or self.tpm_limit <= 0
                or self.tpd_limit <= 0
            ):
                raise ValueError("Seluruh batas rate-limit (RPM/RPD/TPM/TPD) wajib > 0.")
        else:
            eff_max_tokens = (
                DEFAULT_GROQ_MAX_OUTPUT_TOKENS
                if self.max_output_tokens is None
                else int(self.max_output_tokens)
            )
            if eff_max_tokens <= 0:
                raise ValueError("max_output_tokens wajib lebih besar dari 0.")
            object.__setattr__(self, "max_output_tokens", eff_max_tokens)

    @property
    def api_method(self) -> str:
        if self.dry_run:
            return "NOT_RUN"
        if self.provider == "gemini":
            return DEFAULT_GEMINI_API_METHOD
        if self.provider == "groq":
            return DEFAULT_GROQ_API_METHOD
        return "mock_transport"

    def requested_parameters(self) -> dict[str, Any]:
        if self.provider == "gemini":
            return {
                "api_method": DEFAULT_GEMINI_API_METHOD,
                "thinking_level": self.thinking_level,
                "max_output_tokens": self.max_output_tokens,
                "store": False,
                "stateless": True,
                "previous_interaction_id_used": False,
                "system_instruction_separated": True,
                "response_format_type": "text",
                "response_mime_type": "application/json",
                "response_schema_mode": "provider_minimal_gemini_interactions_schema",
                "response_schema_sha256": GEMINI_JUDGE_RESPONSE_SCHEMA_SHA256,
                "sampling_parameters_omitted": list(FORBIDDEN_SAMPLING_PARAMS),
                "timeout_sec": self.timeout_sec,
                "max_concurrency": 1,
                "execution_mode": "sequential_one_request_at_a_time",
                "rate_limits": {
                    "rpm": self.rpm_limit,
                    "rpd": self.rpd_limit,
                    "tpm": self.tpm_limit,
                    "tpd": self.tpd_limit,
                    "safety_buffer_sec": self.rate_limit_safety_buffer_sec,
                    "max_429_retry_wait_sec": self.max_429_retry_wait_sec,
                    "adaptive_wait_enabled": True,
                },
                "max_retries_transient": self.max_retries,
                "retry_base_delay_sec": self.retry_base_delay_sec,
                "allow_model_fallback": False,
            }
        if self.provider == "groq":
            return {
                "api_method": DEFAULT_GROQ_API_METHOD,
                "reasoning_effort": self.reasoning_effort,
                "include_reasoning": False,
                "max_completion_tokens": self.max_output_tokens,
                "stateless": True,
                "response_format_type": "json_schema",
                "response_schema_name": "siagabanjir_ai_judge_response",
                "response_schema_strict": True,
                "response_schema_mode": "provider_strict_groq_json_schema",
                "response_schema_sha256": GROQ_JUDGE_RESPONSE_SCHEMA_SHA256,
                "sampling_parameters_omitted": list(FORBIDDEN_SAMPLING_PARAMS),
                "timeout_sec": self.timeout_sec,
                "max_concurrency": 1,
                "execution_mode": "sequential_one_request_at_a_time",
                "rate_limits": {
                    "rpm": self.rpm_limit,
                    "rpd": self.rpd_limit,
                    "tpm": self.tpm_limit,
                    "tpd": self.tpd_limit,
                    "safety_buffer_sec": self.rate_limit_safety_buffer_sec,
                    "max_429_retry_wait_sec": self.max_429_retry_wait_sec,
                    "adaptive_wait_enabled": True,
                },
                "max_retries_transient": self.max_retries,
                "retry_base_delay_sec": self.retry_base_delay_sec,
                "allow_model_fallback": False,
            }
        params: dict[str, Any] = {
            "api_method": self.api_method,
            "max_output_tokens": self.max_output_tokens,
            "timeout_sec": self.timeout_sec,
            "max_concurrency": 1,
            "execution_mode": "sequential_one_request_at_a_time",
            "max_retries_transient": self.max_retries,
            "retry_base_delay_sec": self.retry_base_delay_sec,
            "allow_model_fallback": False,
        }
        if self.temperature is not None:
            params["temperature"] = self.temperature
        if self.thinking_level is not None:
            params["thinking_level"] = self.thinking_level
        if self.reasoning_effort is not None:
            params["reasoning_effort"] = self.reasoning_effort
        return params


JudgeTransportCallable = Callable[
    [JudgeClientConfig, tuple[dict[str, str], dict[str, str]]],
    JudgeProviderResponse | str,
]


def _extract_exception_rate_limit_headers(exc: Exception) -> dict[str, str] | str:
    resp_obj = getattr(exc, "response", None)
    if resp_obj is not None:
        hdrs = _extract_safe_rate_limit_headers(getattr(resp_obj, "headers", None))
        if isinstance(hdrs, dict):
            return hdrs
    hdrs_direct = _extract_safe_rate_limit_headers(getattr(exc, "headers", None))
    return hdrs_direct


def _classify_sdk_exception(exc: Exception) -> JudgeCallError:
    if isinstance(exc, JudgeCallError):
        return exc
    if isinstance(exc, TimeoutError):
        return JudgeCallError("timeout", str(exc), retryable=True)

    status_code = getattr(exc, "status_code", None)
    if status_code is None and getattr(exc, "response", None) is not None:
        status_code = getattr(exc.response, "status_code", None)
    exc_headers = _extract_exception_rate_limit_headers(exc)
    retry_after_sec = extract_retry_wait_from_headers(exc_headers)

    msg = str(exc)
    low = msg.lower()
    if status_code in (401, 403) or "401" in low or "403" in low or "api key" in low or "unauthorized" in low or "permission" in low:
        return JudgeCallError("auth_error", msg, retryable=False, rate_limit_headers=exc_headers)
    if status_code == 429 or "429" in low or "rate limit" in low or "resource_exhausted" in low or "quota" in low:
        return JudgeCallError(
            "rate_limit",
            msg,
            retryable=True,
            retry_after_sec=retry_after_sec,
            rate_limit_headers=exc_headers,
        )
    if status_code in (400, 404, 422) or "400" in low or "404" in low or "422" in low or "invalid argument" in low or "not found" in low:
        return JudgeCallError("bad_request_error", msg, retryable=False, rate_limit_headers=exc_headers)
    if "timeout" in low or "timed out" in low or "deadline" in low:
        return JudgeCallError("timeout", msg, retryable=True, rate_limit_headers=exc_headers)
    if any(code in low for code in ("500", "502", "503", "504", "unavailable", "overloaded")):
        return JudgeCallError("transient_server_error", msg, retryable=True, rate_limit_headers=exc_headers)
    if any(tok in low for tok in ("connection", "network", "dns", "socket", "reset by peer")):
        return JudgeCallError("network_error", msg, retryable=True, rate_limit_headers=exc_headers)
    return JudgeCallError("provider_error", msg, retryable=False, rate_limit_headers=exc_headers)


class JudgeProviderClient:
    """Eksekutor stateless satu provider/model untuk AI Judge."""

    def __init__(
        self,
        config: JudgeClientConfig,
        *,
        transport: JudgeTransportCallable | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        on_rate_limit_429: Callable[[str, JudgeCallError], None] | None = None,
        env_file: str | None = None,
    ) -> None:
        self.config = config
        self._locked_provider = config.provider
        self._locked_model_id = config.model_id
        self._locked_parameters_sha256 = canonical_sha256(config.requested_parameters())
        self._transport = transport
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self._on_rate_limit_429 = on_rate_limit_429
        self._env_file = env_file
        self._retry_records: list[RetryAttemptRecord] = []
        self._rate_limit_wait_events: list[RateLimitWaitEvent] = []
        self._api_called = False
        self._secret_values_read = False

        if config.rpm_limit is not None and config.tpm_limit is not None:
            self._rate_limiter: GroqFreeTierRateLimiter | None = GroqFreeTierRateLimiter(
                rpm_limit=config.rpm_limit,
                rpd_limit=config.rpd_limit or GROQ_FREE_RPD_LIMIT,
                tpm_limit=config.tpm_limit,
                tpd_limit=config.tpd_limit or GROQ_FREE_TPD_LIMIT,
                safety_buffer_sec=config.rate_limit_safety_buffer_sec,
                estimated_tokens_per_request=config.estimated_tokens_per_request,
                clock_fn=clock_fn,
            )
        else:
            self._rate_limiter = None

        if config.provider == "mock" and transport is None and not config.dry_run:
            raise ValueError(
                "Provider 'mock' membutuhkan fungsi transport mock eksplisit."
            )

    @property
    def rate_limiter(self) -> GroqFreeTierRateLimiter | None:
        return self._rate_limiter

    @property
    def rate_limit_wait_events(self) -> tuple[RateLimitWaitEvent, ...]:
        return tuple(self._rate_limit_wait_events)

    def set_rate_limit_429_callback(
        self,
        callback: Callable[[str, JudgeCallError], None] | None,
    ) -> None:
        self._on_rate_limit_429 = callback

    @property
    def api_called(self) -> bool:
        return self._api_called

    @property
    def secret_values_read(self) -> bool:
        return self._secret_values_read

    @property
    def retry_records(self) -> tuple[RetryAttemptRecord, ...]:
        return tuple(self._retry_records)

    def sdk_identity(self) -> tuple[str, str]:
        if self.config.dry_run:
            return ("NOT_RUN", "NOT_RUN")
        if self._transport is not None or self.config.provider == "mock":
            return ("mock_provider", resolve_sdk_version("mock_provider"))
        if self.config.provider == "gemini":
            return ("google-genai", resolve_sdk_version("google-genai"))
        if self.config.provider == "groq":
            return ("groq", resolve_sdk_version("groq"))
        return ("NOT_FOUND_FOR_JUDGE", "NOT_FOUND_FOR_JUDGE")

    def api_method(self) -> str:
        if self.config.dry_run:
            return "NOT_RUN"
        if self._transport is not None or self.config.provider == "mock":
            return "mock_transport"
        return self.config.api_method

    def score_request(self, request: JudgeRequestPayload) -> JudgeProviderResponse:
        """Mengirim tepat satu request blind Judge tanpa riwayat percakapan."""
        if self.config.dry_run:
            raise RuntimeError(
                "Mode dry-run aktif: pengiriman request jaringan atau pemanggilan "
                "provider Judge dilarang keras."
            )

        # Kunci integritas single-model & immutable parameters: tolak mutasi di tengah batch
        if (
            self.config.provider != self._locked_provider
            or self.config.model_id != self._locked_model_id
        ):
            raise JudgeCallError(
                "model_switch_forbidden",
                "Perubahan atau fallback model/provider di tengah run dilarang.",
                retryable=False,
            )
        if canonical_sha256(self.config.requested_parameters()) != self._locked_parameters_sha256:
            raise JudgeCallError(
                "parameter_mutation_forbidden",
                "Perubahan parameter inferensi Judge di tengah run dilarang.",
                retryable=False,
            )

        assert_no_mode_leakage(request.messages)

        max_attempts = 1 + self.config.max_retries
        known_secrets: tuple[str | None, ...] = ()

        for attempt in range(1, max_attempts + 1):
            if self._rate_limiter is not None:
                budget_ok, budget_reason = self._rate_limiter.check_daily_budget()
                if not budget_ok:
                    raise JudgeCallError(
                        "daily_quota_exhausted",
                        budget_reason or "Batas kuota harian Free Tier tercapai.",
                        retryable=False,
                    )
                wait_sec, wait_reasons = (
                    self._rate_limiter.compute_wait_before_next_request()
                )
                if wait_sec > 0:
                    self._rate_limit_wait_events.append(
                        RateLimitWaitEvent(
                            evaluation_item_id=request.evaluation_item_id,
                            wait_sec=wait_sec,
                            reasons=tuple(wait_reasons),
                            timestamp_timezone=current_timezone_timestamp(),
                        )
                    )
                    self._sleep_fn(wait_sec)

            start = time.perf_counter()
            try:
                resp, secrets_used = self._invoke_once(request.messages)
                known_secrets = secrets_used
                elapsed = round(time.perf_counter() - start, 4)

                if resp.provider_actual.lower() != self._locked_provider:
                    raise JudgeCallError(
                        "model_switch_forbidden",
                        f"Provider aktual ({resp.provider_actual!r}) berbeda dari "
                        f"provider yang dikunci ({self._locked_provider!r}).",
                        retryable=False,
                    )
                if not isinstance(resp.raw_text, str) or resp.raw_text == "":
                    raise JudgeCallError(
                        "empty_response_error",
                        "Provider Judge mengembalikan raw_text kosong.",
                        retryable=False,
                    )

                if self._rate_limiter is not None:
                    self._rate_limiter.record_response(
                        resp.rate_limit_headers,
                        resp.usage_metadata,
                    )

                # Penting: raw_text disimpan persis sebagaimana diterima (tanpa .strip())
                resolved_resp_id = resp.response_id or "NOT_EXPOSED"
                resolved_inter_id = resp.interaction_id or (
                    resolved_resp_id
                    if resp.api_method == DEFAULT_GEMINI_API_METHOD
                    else "NOT_EXPOSED"
                )
                return JudgeProviderResponse(
                    raw_text=resp.raw_text,
                    provider_actual=resp.provider_actual,
                    model_id_requested=self._locked_model_id,
                    model_version_returned=resp.model_version_returned or "NOT_EXPOSED",
                    response_id=resolved_resp_id,
                    interaction_id=resolved_inter_id,
                    api_method=resp.api_method
                    if resp.api_method and resp.api_method != "NOT_EXPOSED"
                    else self.api_method(),
                    finish_status=resp.finish_status or "NOT_EXPOSED",
                    effective_parameters=resp.effective_parameters or "NOT_EXPOSED",
                    usage_metadata=resp.usage_metadata or "NOT_EXPOSED",
                    rate_limit_headers=resp.rate_limit_headers or "NOT_EXPOSED",
                    attempt_count=attempt,
                    latency_sec=resp.latency_sec if resp.latency_sec > 0 else elapsed,
                    received_at_timezone=resp.received_at_timezone
                    or current_timezone_timestamp(),
                )
            except Exception as exc:
                classified = _classify_sdk_exception(exc)
                sanitized_msg = (
                    sanitize_secret_text(str(classified), known_secrets)
                    or classified.error_type
                )
                sanitized_err = JudgeCallError(
                    classified.error_type,
                    sanitized_msg,
                    retryable=classified.retryable,
                    retry_after_sec=classified.retry_after_sec,
                    rate_limit_headers=classified.rate_limit_headers,
                )

                header_wait_sec: float | None = None
                if classified.error_type == "rate_limit":
                    if self._rate_limiter is not None:
                        header_wait_sec = self._rate_limiter.record_429(
                            classified.rate_limit_headers,
                            classified.retry_after_sec,
                        )
                    else:
                        extracted_wait = (
                            classified.retry_after_sec
                            if classified.retry_after_sec is not None
                            else extract_retry_wait_from_headers(classified.rate_limit_headers)
                        )
                        if extracted_wait is not None:
                            header_wait_sec = round(
                                extracted_wait + self.config.rate_limit_safety_buffer_sec, 4
                            )
                    if self._on_rate_limit_429 is not None:
                        self._on_rate_limit_429(request.evaluation_item_id, sanitized_err)
                elif self._rate_limiter is not None and classified.error_type not in (
                    "model_switch_forbidden",
                    "parameter_mutation_forbidden",
                    "daily_quota_exhausted",
                    "auth_error",
                    "config_error",
                ):
                    self._rate_limiter.record_error_response(classified.rate_limit_headers)

                exceeds_inline_wait = (
                    classified.error_type == "rate_limit"
                    and header_wait_sec is not None
                    and header_wait_sec > self.config.max_429_retry_wait_sec
                )
                will_retry = (
                    classified.retryable
                    and (attempt < max_attempts)
                    and not exceeds_inline_wait
                )
                self._retry_records.append(
                    RetryAttemptRecord(
                        evaluation_item_id=request.evaluation_item_id,
                        attempt_number=attempt,
                        max_attempts=max_attempts,
                        error_type=classified.error_type,
                        error_message_sanitized=sanitized_msg,
                        will_retry=will_retry,
                        timestamp_timezone=current_timezone_timestamp(),
                    )
                )
                if will_retry:
                    backoff_delay = self.config.retry_base_delay_sec * (2 ** (attempt - 1))
                    delay = (
                        max(backoff_delay, header_wait_sec)
                        if header_wait_sec is not None
                        else backoff_delay
                    )
                    if delay > 0:
                        self._sleep_fn(delay)
                    continue
                raise sanitized_err from exc

        raise JudgeCallError(
            "retry_exhausted",
            f"Batas percobaan ({max_attempts}) terlampaui untuk "
            f"{request.evaluation_item_id}.",
            retryable=False,
        )

    def _resolve_api_key(self, env_key: str) -> str:
        """Membaca API key hanya saat pemanggilan live non-mock benar-benar diizinkan."""
        self._secret_values_read = True
        val = os.environ.get(env_key, "").strip()
        if not val and self._env_file:
            resolved = resolve_env_path(self._env_file)
            if resolved is not None:
                val = parse_env_file(resolved).get(env_key, "").strip()
        if not val:
            raise JudgeCallError(
                "auth_error",
                f"{env_key} belum tersedia pada environment.",
                retryable=False,
            )
        return val

    def _invoke_once(
        self,
        messages: tuple[dict[str, str], dict[str, str]],
    ) -> tuple[JudgeProviderResponse, tuple[str | None, ...]]:
        if self._transport is not None:
            out = self._transport(self.config, messages)
            if isinstance(out, str):
                return (
                    JudgeProviderResponse(
                        raw_text=out,
                        provider_actual=self._locked_provider,
                        model_id_requested=self._locked_model_id,
                        model_version_returned="NOT_EXPOSED",
                        response_id="NOT_EXPOSED",
                        effective_parameters="NOT_EXPOSED",
                        usage_metadata="NOT_EXPOSED",
                    ),
                    (),
                )
            return out, ()

        if self._locked_provider == "gemini":
            key = self._resolve_api_key("GEMINI_API_KEY")
            self._api_called = True
            return self._call_gemini_sdk(key, messages), (key,)

        if self._locked_provider == "groq":
            key = self._resolve_api_key("GROQ_API_KEY")
            self._api_called = True
            return self._call_groq_sdk(key, messages), (key,)

        raise JudgeCallError(
            "config_error",
            f"Transport untuk provider {self._locked_provider!r} tidak tersedia.",
            retryable=False,
        )

    def _call_gemini_sdk(
        self,
        api_key: str,
        messages: tuple[dict[str, str], dict[str, str]],
    ) -> JudgeProviderResponse:
        from google import genai
        from google.genai import types

        system_msg, user_msg = messages
        timeout_ms = int(round(self.config.timeout_sec * 1000))
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        generation_config: dict[str, Any] = {
            "thinking_level": self.config.thinking_level,
            "max_output_tokens": self.config.max_output_tokens,
        }
        response_format: dict[str, Any] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": build_gemini_judge_response_schema(),
        }
        resp = client.interactions.create(
            model=self._locked_model_id,
            system_instruction=system_msg["content"],
            input=user_msg["content"],
            generation_config=generation_config,
            response_format=response_format,
            store=False,
            timeout=float(self.config.timeout_sec),
        )

        raw_status = getattr(resp, "status", None)
        finish_status = (
            str(raw_status).strip()
            if isinstance(raw_status, str) and raw_status.strip()
            else "NOT_EXPOSED"
        )
        if finish_status in ("failed", "cancelled", "budget_exceeded"):
            err_detail = getattr(resp, "errors", None)
            raise JudgeCallError(
                f"interaction_{finish_status}",
                f"Gemini Interactions API berakhir dengan status {finish_status!r}"
                + (f": {err_detail}" if err_detail else "."),
                retryable=False,
            )

        raw_text = _extract_interaction_output_text(resp)
        if raw_text is None:
            if finish_status in ("incomplete", "requires_continuation"):
                raise JudgeCallError(
                    "incomplete_response_error",
                    f"Respons Gemini Interactions API tidak lengkap (status={finish_status!r}) tanpa output teks.",
                    retryable=False,
                )
            raise JudgeCallError(
                "empty_response_error",
                "Respons Gemini Interactions API tidak memuat output_text maupun model_output text.",
                retryable=False,
            )

        raw_model_ver = getattr(resp, "model_version", None) or getattr(resp, "model", None)
        model_ver = (
            str(raw_model_ver).strip()
            if isinstance(raw_model_ver, str) and raw_model_ver.strip()
            else "NOT_EXPOSED"
        )
        raw_inter_id = getattr(resp, "id", None)
        interaction_id = (
            str(raw_inter_id).strip()
            if isinstance(raw_inter_id, str) and raw_inter_id.strip()
            else "NOT_EXPOSED"
        )
        usage_dict = _dump_optional_sdk_model(getattr(resp, "usage", None))
        eff_params = _dump_optional_sdk_model(getattr(resp, "generation_config", None))

        return JudgeProviderResponse(
            raw_text=str(raw_text),
            provider_actual="gemini",
            model_id_requested=self._locked_model_id,
            model_version_returned=model_ver,
            response_id=interaction_id,
            interaction_id=interaction_id,
            api_method=DEFAULT_GEMINI_API_METHOD,
            finish_status=finish_status,
            effective_parameters=eff_params,
            usage_metadata=usage_dict,
        )

    def _call_groq_sdk(
        self,
        api_key: str,
        messages: tuple[dict[str, str], dict[str, str]],
    ) -> JudgeProviderResponse:
        from groq import Groq

        client = Groq(
            api_key=api_key,
            timeout=float(self.config.timeout_sec),
            max_retries=0,
        )
        create_kwargs: dict[str, Any] = {
            "model": self._locked_model_id,
            "messages": [dict(m) for m in messages],
            "max_completion_tokens": self.config.max_output_tokens,
            "reasoning_effort": self.config.reasoning_effort,
            "include_reasoning": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "siagabanjir_ai_judge_response",
                    "strict": True,
                    "schema": build_groq_judge_response_schema(),
                },
            },
        }

        rate_limit_headers: dict[str, str] | str = "NOT_EXPOSED"
        completions_api = client.chat.completions
        with_raw = getattr(completions_api, "with_raw_response", None)
        if with_raw is not None and callable(getattr(with_raw, "create", None)):
            raw_http_resp = with_raw.create(**create_kwargs)
            rate_limit_headers = _extract_safe_rate_limit_headers(
                getattr(raw_http_resp, "headers", None)
            )
            resp = raw_http_resp.parse()
        else:
            resp = completions_api.create(**create_kwargs)

        choices = getattr(resp, "choices", None) or []
        if not choices:
            raise JudgeCallError(
                "empty_response_error",
                "Respons Groq SDK tidak memiliki choices.",
                retryable=False,
            )
        msg_obj = getattr(choices[0], "message", None)
        # Hanya membaca message.content; reasoning internal model tidak dibaca/disimpan.
        raw_text = getattr(msg_obj, "content", None)
        if raw_text is None:
            raise JudgeCallError(
                "empty_response_error",
                "Respons Groq SDK tidak memuat message.content.",
                retryable=False,
            )
        raw_text = _coerce_groq_strict_score_strings(str(raw_text))
        raw_model_ver = getattr(resp, "model", None)
        model_ver = (
            str(raw_model_ver).strip()
            if isinstance(raw_model_ver, str) and raw_model_ver.strip()
            else "NOT_EXPOSED"
        )
        raw_resp_id = getattr(resp, "id", None)
        resp_id = (
            str(raw_resp_id).strip()
            if isinstance(raw_resp_id, str) and raw_resp_id.strip()
            else "NOT_EXPOSED"
        )
        raw_finish = getattr(choices[0], "finish_reason", None)
        finish_status = (
            str(raw_finish).strip()
            if isinstance(raw_finish, str) and raw_finish.strip()
            else "NOT_EXPOSED"
        )
        usage_dict = _dump_optional_sdk_model(getattr(resp, "usage", None))

        return JudgeProviderResponse(
            raw_text=str(raw_text),
            provider_actual="groq",
            model_id_requested=self._locked_model_id,
            model_version_returned=model_ver,
            response_id=resp_id,
            interaction_id="NOT_EXPOSED",
            api_method=DEFAULT_GROQ_API_METHOD,
            finish_status=finish_status,
            effective_parameters="NOT_EXPOSED",
            usage_metadata=usage_dict,
            rate_limit_headers=rate_limit_headers,
        )
