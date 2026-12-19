"""Util canonicalization, hashing SHA-256 deterministik, dan pencatatan metadata Judge.

Memenuhi spesifikasi docs/AI_JUDGE_EXECUTION_METADATA_TEMPLATE.json dan
docs/AI_JUDGE_PROTOCOL.md Bag. 5:
- Tidak mengarang parameter efektif maupun response metadata yang tidak diekspos API
  (menggunakan `'NOT_EXPOSED'` atau `'NOT_RUN'` secara jujur).
- Tidak pernah membaca atau mengekspos nilai API key / secret.
- Timestamp wajib timezone-aware ISO-8601.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_PROTOCOL_PATH = Path("docs/AI_JUDGE_PROTOCOL.md")
_PROTOCOL_METADATA_RE = re.compile(
    r"<!--\s*PROTOCOL_METADATA:\s*(\{.*?\})\s*-->",
    re.DOTALL,
)
_ALLOWED_PROTOCOL_STATUSES = frozenset({"CANDIDATE", "FROZEN"})


class ProtocolMetadataError(ValueError):
    """Dilempar (fail closed) bila marker PROTOCOL_METADATA hilang atau tidak valid."""


@dataclass(frozen=True)
class ProtocolMetadata:
    """Status dan versi protokol yang dibaca langsung dari docs/AI_JUDGE_PROTOCOL.md."""

    protocol_status: str
    protocol_version: str
    source_path: str

    @property
    def is_frozen(self) -> bool:
        return self.protocol_status == "FROZEN"

    @property
    def prompt_version(self) -> str:
        return f"{self.protocol_version}-blind"


def load_protocol_metadata(
    protocol_path: str | Path = DEFAULT_PROTOCOL_PATH,
) -> ProtocolMetadata:
    """Membaca dan memvalidasi marker PROTOCOL_METADATA secara fail-closed."""
    p = Path(protocol_path)
    if not p.is_file():
        raise ProtocolMetadataError(f"Berkas protokol tidak ditemukan: {p}")

    text = p.read_text(encoding="utf-8")
    matches = _PROTOCOL_METADATA_RE.findall(text)
    if len(matches) != 1:
        raise ProtocolMetadataError(
            f"Marker PROTOCOL_METADATA wajib muncul tepat satu kali pada {p} "
            f"(ditemukan: {len(matches)})."
        )

    try:
        raw_obj = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise ProtocolMetadataError(
            f"JSON pada marker PROTOCOL_METADATA tidak valid di {p}: {exc}"
        ) from exc

    if not isinstance(raw_obj, dict):
        raise ProtocolMetadataError(
            f"Payload PROTOCOL_METADATA pada {p} wajib berupa JSON object."
        )

    status = raw_obj.get("protocol_status")
    version = raw_obj.get("protocol_version")
    if not isinstance(status, str) or status.strip() not in _ALLOWED_PROTOCOL_STATUSES:
        raise ProtocolMetadataError(
            f"protocol_status tidak valid pada {p}: {status!r} "
            f"(diizinkan: {sorted(_ALLOWED_PROTOCOL_STATUSES)})."
        )
    if not isinstance(version, str) or not version.strip():
        raise ProtocolMetadataError(
            f"protocol_version kosong/tidak valid pada {p}: {version!r}."
        )

    norm_status = status.strip()
    norm_version = version.strip()

    # Fail-closed bila status FROZEN bertentangan dengan header dokumen
    if norm_status == "FROZEN":
        header_without_comment = _PROTOCOL_METADATA_RE.sub("", text[:800]).upper()
        if "NOT YET FROZEN" in header_without_comment or "CANDIDATE" in header_without_comment:
            raise ProtocolMetadataError(
                f"Inkonsistensi protokol pada {p}: PROTOCOL_METADATA menyatakan "
                "FROZEN tetapi header dokumen masih mencantumkan CANDIDATE/NOT YET FROZEN."
            )

    return ProtocolMetadata(
        protocol_status=norm_status,
        protocol_version=norm_version,
        source_path=p.as_posix(),
    )


def extract_schema_version(schema: dict[str, Any]) -> str:
    """Mengekstrak pengenal versi skema secara dinamis dari berkas JSON Schema."""
    schema_id = str(schema.get("$id") or "").strip()
    if schema_id:
        return schema_id
    title = str(schema.get("title") or "").strip()
    if title:
        return title
    return "NOT_FOUND"

CANONICALIZATION_METHOD = (
    "UTF-8 JSON via json.dumps(obj, ensure_ascii=False, sort_keys=True, "
    "separators=(',', ':')) with CRLF normalized to LF"
)
HASH_METHOD = "SHA-256 hex digest over canonical UTF-8 serialized bytes"


def _normalize_newlines(obj: Any) -> Any:
    if isinstance(obj, str):
        return obj.replace("\r\n", "\n")
    if isinstance(obj, dict):
        return {str(k): _normalize_newlines(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_normalize_newlines(x) for x in obj]
    return obj


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialisasi JSON deterministik lintas platform untuk hashing audit."""
    normalized = _normalize_newlines(obj)
    serialized = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return serialized.encode("utf-8")


def canonical_sha256(obj: Any) -> str:
    """Menghitung SHA-256 hex lowercase dari struktur data JSON yang dikanonisasi."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def compute_file_sha256(path: str | Path) -> str:
    """Menghitung SHA-256 hex lowercase dari byte mentah berkas di disk."""
    p = Path(path)
    digest = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def current_timezone_timestamp() -> str:
    """Mengembalikan timestamp ISO-8601 timezone-aware lokal (fallback UTC)."""
    now = datetime.now().astimezone()
    if now.tzinfo is None:
        now = datetime.now(timezone.utc)
    return now.isoformat(timespec="seconds")


def detect_available_sdks(
    candidates: tuple[str, ...] = ("google-genai", "groq", "requests", "jsonschema"),
) -> dict[str, str]:
    """Mendata versi aktual paket SDK yang terpasang tanpa mengimpor modul jaringan."""
    inventory: dict[str, str] = {}
    for pkg in candidates:
        try:
            inventory[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return inventory


def resolve_sdk_version(sdk_name: str | None) -> str:
    """Mengembalikan versi paket SDK aktual atau penanda non-paket yang jujur."""
    if not sdk_name or sdk_name in ("NOT_RUN", "NOT_FOUND_FOR_JUDGE"):
        return sdk_name or "NOT_FOUND_FOR_JUDGE"
    if sdk_name == "mock_provider":
        return "offline-mock-v1"
    try:
        return importlib.metadata.version(sdk_name)
    except importlib.metadata.PackageNotFoundError:
        return "NOT_FOUND"


def build_execution_metadata(
    *,
    scoring_batch_id: str,
    execution_status: str,
    protocol_status: str,
    protocol_version: str,
    ground_truth_sha256: str,
    output_schema_version: str,
    provider_requested: str,
    model_id_requested: str,
    provider_actual: str,
    model_id_actual: str | list[str],
    model_versions_returned: list[str] | str,
    sdk_name: str,
    sdk_version: str,
    requested_inference_parameters: dict[str, Any] | str,
    effective_inference_parameters: dict[str, Any] | str,
    prompt_version: str,
    prompt_sha256: str,
    payload_sha256_per_request: dict[str, str] | str,
    evaluation_inventory_count: int,
    scoreable_count: int,
    not_scoreable_api_error_count: int,
    judge_request_count: int,
    successfully_scored_count: int,
    needs_review_count: int,
    api_method: str = "NOT_RUN",
    execution_concurrency: int = 1,
    interaction_ids_by_item: dict[str, str] | str = "NOT_RUN",
    finish_statuses_by_item: dict[str, str] | str = "NOT_RUN",
    usage_summary: dict[str, Any] | str = "NOT_RUN",
    rate_limit_headers_by_item: dict[str, Any] | str = "NOT_RUN",
    ground_truth_version: str = "v1.0-frozen",
    ground_truth_status: str = "APPROVED",
    judge_failed_count: int = 0,
    retry_count: int = 0,
    input_files: list[dict[str, str]],
    raw_output_file: dict[str, str] | None = None,
    normalized_output_file: dict[str, str] | None = None,
    mapping_file: str = "NOT_OPENED",
    mapping_sha256: str = "NOT_OPENED",
    mapping_opened_before_raw_saved: bool = False,
    errors_and_retries: list[dict[str, Any]] | str = "NOT_RUN",
    secret_values_read: bool = False,
    api_called: bool = False,
    blind_input_warnings: list[str] | None = None,
    execution_timestamp: str | None = None,
) -> dict[str, Any]:
    """Menyusun metadata eksekusi Judge yang kompatibel dengan template proyek."""
    if not protocol_status or not protocol_version:
        raise ProtocolMetadataError(
            "protocol_status dan protocol_version wajib berasal dari PROTOCOL_METADATA."
        )
    ts = execution_timestamp or current_timezone_timestamp()
    if tz_check := datetime.fromisoformat(ts):
        if tz_check.tzinfo is None:
            raise ValueError("execution_timestamp wajib timezone-aware.")

    return {
        "status": protocol_status,
        "protocol_status": protocol_status,
        "protocol_version": protocol_version,
        "ground_truth_version": ground_truth_version,
        "ground_truth_status": ground_truth_status,
        "ground_truth_sha256": ground_truth_sha256,
        "output_schema_version": output_schema_version,
        "scoring_batch_id": scoring_batch_id,
        "execution_status": execution_status,
        "provider_requested": provider_requested,
        "model_id_requested": model_id_requested,
        "api_method": api_method,
        "execution_concurrency": execution_concurrency,
        "provider_actual": provider_actual,
        "model_id_actual": model_id_actual,
        "model_version_returned": model_versions_returned,
        "sdk_name": sdk_name,
        "sdk_version": sdk_version,
        "available_sdk_inventory": detect_available_sdks(),
        "requested_inference_parameters": requested_inference_parameters,
        "effective_inference_parameters": effective_inference_parameters,
        "interaction_ids_by_item": interaction_ids_by_item,
        "finish_statuses_by_item": finish_statuses_by_item,
        "usage_summary": usage_summary,
        "rate_limit_headers_by_item": rate_limit_headers_by_item,
        "prompt_version": prompt_version,
        "prompt_sha256": prompt_sha256,
        "payload_sha256_per_request": payload_sha256_per_request,
        "hash_method": HASH_METHOD,
        "canonicalization_method": CANONICALIZATION_METHOD,
        "execution_timestamp_timezone": ts,
        "evaluation_inventory_count": evaluation_inventory_count,
        "scoreable_count": scoreable_count,
        "not_scoreable_api_error_count": not_scoreable_api_error_count,
        "judge_request_count": judge_request_count,
        "successfully_scored_count": successfully_scored_count,
        "needs_review_count": needs_review_count,
        "judge_failed_count": judge_failed_count,
        "retry_count": retry_count,
        "input_files": input_files,
        "output_files": {
            "raw_judge_responses": raw_output_file
            or {"path": "NOT_CREATED", "sha256": "NOT_RUN"},
            "normalized_ratings": normalized_output_file
            or {"path": "NOT_CREATED", "sha256": "NOT_RUN"},
        },
        "mapping_file": mapping_file,
        "mapping_sha256": mapping_sha256,
        "mapping_opened_before_new_raw_response": mapping_opened_before_raw_saved,
        "errors_and_retries": errors_and_retries,
        "blind_input_warnings": list(blind_input_warnings or []),
        "secret_values_read": bool(secret_values_read),
        "api_called": bool(api_called),
    }
