"""Pemuat konfigurasi lingkungan (.env) dan utilitas sanitasi kredensial (WF-015).

Aturan keamanan (PRD NFR & ARCHITECTURE.md Bag. 5.2, 12.2):
- API key hanya dibaca dari environment / `.env` lokal.
- Kredensial tidak pernah dicetak di __repr__, log, atau pesan error UI.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

PLACEHOLDER_MODEL_PREFIX = "TBD_"
PLACEHOLDER_KEY_MARKERS = ("your_", "replace_me", "changeme", "example")
DEFAULT_CLOUD_PRIMARY_MODELS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "groq": "openai/gpt-oss-20b",
}
DEFAULT_CLOUD_FALLBACK_MODELS: dict[str, str] = {
    "groq": "openai/gpt-oss-20b",
    "gemini": "gemini-3.5-flash-lite",
}
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def resolve_env_path(env_file: str | Path | None = ".env") -> Path | None:
    """Menyelesaikan path `.env` secara konsisten terhadap root proyek."""
    if env_file is None:
        return None
    p = Path(env_file)
    if p.is_absolute():
        return p
    if p.is_file():
        return p.resolve()
    return (PROJECT_ROOT / p).resolve()


def get_file_mtime(path: Path | None) -> float:
    """Mengembalikan mtime berkas untuk invalidasi cache Streamlit (0.0 jika tidak ada)."""
    if path is None or not path.is_file():
        return 0.0
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{10,}"),
    re.compile(r"gsk_[0-9A-Za-z_\-]{10,}"),
    re.compile(r"(?i)(api[_-]?key|authorization|bearer)\s*[:=]\s*['\"]?[^\s'\",;]+"),
)


def parse_env_file(env_path: Path) -> dict[str, str]:
    """Mem-parsing file `.env` sederhana secara aman tanpa dependency tambahan."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _is_usable_secret(value: str | None) -> bool:
    if not value:
        return False
    low = value.strip().lower()
    if not low:
        return False
    return not any(low.startswith(marker) for marker in PLACEHOLDER_KEY_MARKERS)


def sanitize_secret_text(
    text: str | None,
    secrets: tuple[str | None, ...] = (),
) -> str | None:
    """Menyaring pola API key / header auth serta nilai kredensial eksplisit."""
    if text is None:
        return None
    sanitized = str(text)
    for secret in secrets:
        if secret and len(secret.strip()) >= 6:
            sanitized = sanitized.replace(secret.strip(), "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


@dataclass(frozen=True)
class AppConfig:
    """Konfigurasi terpusat aplikasi SiagaBanjir tanpa membocorkan kredensial."""

    primary_provider: str = "gemini"
    fallback_provider: str = "groq"
    primary_model: str = "TBD_AFTER_WF016"
    fallback_model: str = "TBD_AFTER_WF016"
    llm_temperature: float = 0.1
    llm_max_tokens: int = 1400
    llm_timeout_sec: int = 30
    prompt_version: str = "prompt_v1.3"
    corpus_manifest_path: Path = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
    corpus_chunks_path: Path = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
    retrieval_top_k: int = 4
    evidence_min_score: float = 0.30
    log_dir: Path = Path("logs")
    gemini_api_key: str | None = field(default=None, repr=False)
    groq_api_key: str | None = field(default=None, repr=False)

    @property
    def has_gemini_key(self) -> bool:
        return _is_usable_secret(self.gemini_api_key)

    @property
    def has_groq_key(self) -> bool:
        return _is_usable_secret(self.groq_api_key)

    @property
    def is_primary_model_configured(self) -> bool:
        return bool(self.primary_model) and not self.primary_model.startswith(
            PLACEHOLDER_MODEL_PREFIX
        )

    @property
    def is_fallback_model_configured(self) -> bool:
        return bool(self.fallback_model) and not self.fallback_model.startswith(
            PLACEHOLDER_MODEL_PREFIX
        )

    def llm_parameters(self) -> dict[str, float | int]:
        return {
            "temperature": self.llm_temperature,
            "max_tokens": self.llm_max_tokens,
            "timeout_sec": self.llm_timeout_sec,
        }

    def known_secrets(self) -> tuple[str | None, ...]:
        return (self.gemini_api_key, self.groq_api_key)

    def validate_for_runtime(self, require_corpus: bool = True) -> list[str]:
        """Mengembalikan daftar masalah konfigurasi tanpa membocorkan nilai key."""
        issues: list[str] = []
        if self.primary_provider == "gemini" and not self.has_gemini_key:
            issues.append("GEMINI_API_KEY belum terisi pada environment/.env lokal.")
        if self.primary_provider == "groq" and not self.has_groq_key:
            issues.append("GROQ_API_KEY belum terisi pada environment/.env lokal.")
        if not self.is_primary_model_configured:
            issues.append(
                f"PRIMARY_MODEL masih placeholder ({self.primary_model}); "
                "lakukan pengujian API (WF-016) sebelum mengunci model."
            )
        if require_corpus:
            if not self.corpus_manifest_path.is_file():
                issues.append(
                    f"Manifest korpus belum ditemukan di {self.corpus_manifest_path}."
                )
            if not self.corpus_chunks_path.is_file():
                issues.append(
                    f"Dataset chunk korpus belum ditemukan di {self.corpus_chunks_path}."
                )
        return issues

    def safe_summary(self) -> dict[str, object]:
        """Ringkasan konfigurasi yang aman ditampilkan di UI atau log diagnostik."""
        return {
            "primary_provider": self.primary_provider,
            "fallback_provider": self.fallback_provider,
            "primary_model": self.primary_model,
            "fallback_model": self.fallback_model,
            "parameters": self.llm_parameters(),
            "prompt_version": self.prompt_version,
            "has_gemini_key": self.has_gemini_key,
            "has_groq_key": self.has_groq_key,
            "corpus_manifest_path": str(self.corpus_manifest_path),
            "corpus_chunks_path": str(self.corpus_chunks_path),
            "retrieval_top_k": self.retrieval_top_k,
            "evidence_min_score": self.evidence_min_score,
        }


def _parse_float(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _parse_int(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _read_streamlit_secrets() -> dict[str, str]:
    """Membaca variabel top-level dari `st.secrets` secara aman (Streamlit Cloud)."""
    try:
        import streamlit as st

        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return {}
        extracted: dict[str, str] = {}
        for key in list(secrets_obj.keys()):
            val = secrets_obj.get(key)
            if isinstance(val, (str, int, float, bool)):
                text = str(val).strip()
                if text:
                    extracted[str(key)] = text
        return extracted
    except Exception:
        return {}


def load_config(
    env_file: str | Path | None = ".env",
    environ: Mapping[str, str] | None = None,
    secrets: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Memuat AppConfig dari environment, `.env` lokal, dan `st.secrets` (Streamlit Cloud).

    Prioritas: variabel lingkungan proses > file `.env` lokal > `st.secrets` > default aman.
    Saat `.env` tidak ada (mis. Streamlit Community Cloud), fallback ke `os.environ`
    dan `st.secrets` berjalan tanpa error.
    """
    file_vals: dict[str, str] = {}
    resolved_env = resolve_env_path(env_file)
    if resolved_env is not None:
        file_vals = parse_env_file(resolved_env)

    env_source = os.environ if environ is None else environ
    if secrets is not None:
        secret_vals = {
            str(k): str(v).strip()
            for k, v in secrets.items()
            if isinstance(v, (str, int, float, bool)) and str(v).strip()
        }
    elif environ is None:
        secret_vals = _read_streamlit_secrets()
    else:
        secret_vals = {}

    def get(key: str, default: str | None = None) -> str | None:
        if key in env_source and str(env_source[key]).strip() != "":
            return str(env_source[key]).strip()
        if key in file_vals and file_vals[key].strip() != "":
            return file_vals[key].strip()
        if key in secret_vals and secret_vals[key].strip() != "":
            return secret_vals[key].strip()
        return default

    primary_provider = (get("PRIMARY_PROVIDER") or get("LLM_PROVIDER") or "gemini").lower()
    fallback_provider = (get("FALLBACK_PROVIDER") or "groq").lower()
    gemini_key = get("GEMINI_API_KEY")
    groq_key = get("GROQ_API_KEY")

    raw_primary_model = get("PRIMARY_MODEL")
    if raw_primary_model:
        primary_model = raw_primary_model
    elif (primary_provider == "gemini" and _is_usable_secret(gemini_key)) or (
        primary_provider == "groq" and _is_usable_secret(groq_key)
    ):
        primary_model = DEFAULT_CLOUD_PRIMARY_MODELS.get(primary_provider, "TBD_AFTER_WF016")
    else:
        primary_model = "TBD_AFTER_WF016"

    raw_fallback_model = get("FALLBACK_MODEL")
    if raw_fallback_model:
        fallback_model = raw_fallback_model
    elif (fallback_provider == "groq" and _is_usable_secret(groq_key)) or (
        fallback_provider == "gemini" and _is_usable_secret(gemini_key)
    ):
        fallback_model = DEFAULT_CLOUD_FALLBACK_MODELS.get(fallback_provider, "TBD_AFTER_WF016")
    else:
        fallback_model = "TBD_AFTER_WF016"

    return AppConfig(
        primary_provider=primary_provider,
        fallback_provider=fallback_provider,
        primary_model=primary_model,
        fallback_model=fallback_model,
        llm_temperature=_parse_float(get("LLM_TEMPERATURE"), 0.1),
        llm_max_tokens=_parse_int(get("LLM_MAX_TOKENS"), 1400),
        llm_timeout_sec=_parse_int(get("LLM_TIMEOUT_SEC"), 30),
        prompt_version=get("PROMPT_VERSION", "prompt_v1.3") or "prompt_v1.3",
        corpus_manifest_path=Path(
            get(
                "CORPUS_MANIFEST_PATH",
                "data/processed/releases/corpus_v1.1/corpus_manifest.json",
            )
            or "data/processed/releases/corpus_v1.1/corpus_manifest.json"
        ),
        corpus_chunks_path=Path(
            get(
                "CORPUS_CHUNKS_PATH",
                "data/processed/releases/corpus_v1.1/chunks.jsonl",
            )
            or "data/processed/releases/corpus_v1.1/chunks.jsonl"
        ),
        retrieval_top_k=_parse_int(get("RETRIEVAL_TOP_K"), 4),
        evidence_min_score=_parse_float(get("EVIDENCE_MIN_SCORE"), 0.30),
        log_dir=Path(get("LOG_DIR", "logs") or "logs"),
        gemini_api_key=gemini_key,
        groq_api_key=groq_key,
    )
