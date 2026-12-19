"""Antarmuka web Streamlit SiagaBanjir — Editorial Civic Tech (3-Layer Styling).

Menjalankan secara lokal:
    streamlit run app.py

Arsitektur 3 lapis:
1. Layer 1 (`.streamlit/config.toml`): palet warm paper (`#FAF9F6`), terracotta
   BNPB/SAR (`#C2410C`), tipografi `Plus Jakarta Sans` + `JetBrains Mono`.
2. Layer 2 (`app.py`): widget native Streamlit (`st.dialog`, `st.status`,
   `st.segmented_control`, `st.pills`, `st.expander`, `st.feedback`,
   `st.chat_message`) dengan ikon Material Symbols tanpa OS emoji.
3. Layer 3 (`assets/styles.css`): aturan CSS tersekop `.st-key-*` untuk layout
   editorial, micro-interactions, kartu sumber NotebookLM-style, dan responsif.
"""

from __future__ import annotations

import html
import os
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from src.config import PROJECT_ROOT, AppConfig, get_file_mtime, load_config, resolve_env_path
from src.llm.client import LLMProviderAdapter
from src.llm.prompts import BASE_SYSTEM_INSTRUCTION
from src.logging.eval_logger import StructuredJsonlLogger
from src.pipeline.chat_service import ChatService
from src.retrieval.retriever import BM25CorpusRetriever
from src.safety.guard import SafetyGuard
from src.schemas import ChatRequest, ChatResponse, ModeType

try:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    USING_LANGCHAIN_MESSAGES = True
except ImportError:  # Fallback ringan bila langchain-core belum terpasang di venv

    @dataclass
    class _BaseMessage:
        content: str

        @property
        def text(self) -> str:
            return self.content

    class SystemMessage(_BaseMessage):
        pass

    class HumanMessage(_BaseMessage):
        pass

    class AIMessage(_BaseMessage):
        pass

    USING_LANGCHAIN_MESSAGES = False


STYLESHEET_PATH: Path = PROJECT_ROOT / "assets" / "styles.css"
CORPUS_UNAVAILABLE_LABEL = "Korpus lokal belum tersedia"
EMERGENCY_BUTTON_LABEL = "112"
MENU_BUTTON_LABEL = "Menu"
INFO_BUTTON_LABEL = MENU_BUTTON_LABEL
APPLY_MODE_BUTTON_LABEL = "Terapkan & Kembali"
MODE_WIDGET_KEYS: tuple[str, ...] = (
    "sb_mode_topbar",
    "sb_mode_sidebar",
    "sb_mode_dialog",
)

MODE_DISPLAY_LABELS: dict[str, str] = {
    "rag": "Panduan Resmi (RAG)",
    "baseline": "AI Umum (Baseline)",
}

TOPBAR_MODE_LABELS: dict[str, str] = {
    "rag": "Resmi (RAG)",
    "baseline": "AI Umum",
}

BASELINE_INFO_STRIP = (
    "Mode AI Umum (Baseline): jawaban berasal dari pengetahuan umum AI "
    "tanpa rujukan dokumen resmi BNPB/BMKG/Kemenkes/CDC."
)

PERMANENT_SAFETY_DISCLAIMER = (
    "Prototipe edukasi kesiapsiagaan banjir — bukan sistem peringatan dini "
    "atau layanan darurat resmi."
)

DEFAULT_PHASE = "Pra-banjir"

# 3 fase × 4 starter card 2-baris berbasis korpus resmi (seluruh 12 query identik audit 33/33)
PHASE_STARTER_PROMPTS: dict[str, tuple[tuple[str, str], ...]] = {
    "Pra-banjir": (
        (
            "**Tas Siaga Bencana 3 Hari**  \nDaftar logistik wajib · Panduan BNPB",
            "Apa saja isi Tas Siaga Bencana untuk 3 hari?",
        ),
        (
            "**Rencana Darurat Keluarga**  \n7 komponen kesiapsiagaan · BNPB",
            "Apa saja 7 komponen rencana darurat keluarga?",
        ),
        (
            "**Tanda Awal Tanah Longsor**  \nKenali sinyal bahaya · Panduan BMKG",
            "Apa tanda-tanda awal tanah longsor menurut BMKG?",
        ),
        (
            "**Persiapan Musim Hujan**  \nLangkah utama antisipasi · BNPB",
            "Apa langkah persiapan sebelum musim hujan menurut BNPB?",
        ),
    ),
    "Saat banjir": (
        (
            "**Mengemudi di Wilayah Banjir**  \nProsedur aman kendaraan · BNPB",
            "Bagaimana prosedur aman jika mengemudi mobil di wilayah banjir?",
        ),
        (
            "**Tercium Bau Gas Saat Banjir**  \nLangkah evakuasi cepat · Panduan CDC",
            "Apa yang harus dilakukan jika tercium bau gas saat banjir?",
        ),
        (
            "**Genset di Garasi Terbuka**  \nRisiko karbon monoksida · CDC",
            "Bolehkah menyalakan genset di garasi yang pintunya terbuka?",
        ),
        (
            "**Bahaya Menerobos Arus Banjir**  \nAlasan larangan melintas · BNPB",
            "Mengapa kita dilarang berjalan atau menerobos arus banjir?",
        ),
    ),
    "Pascabanjir": (
        (
            "**Merebus Air Keruh Darurat**  \nCara olah air minum aman · CDC",
            "Bagaimana cara merebus air keruh agar aman diminum?",
        ),
        (
            "**Membersihkan Jamur Pascabanjir**  \nLangkah aman pembersihan · CDC",
            "Cara aman membersihkan jamur di rumah pascabanjir?",
        ),
        (
            "**APD Bersih-Bersih Pascabanjir**  \nPerlengkapan pelindung wajib · CDC",
            "APD apa yang wajib dipakai saat bersih-bersih pascabanjir?",
        ),
        (
            "**Gejala Awal Leptospirosis**  \nTanda waspada & Halo Kemenkes",
            "Apa gejala awal leptospirosis dan nomor Halo Kemenkes?",
        ),
    ),
}

PHASE_STARTER_ICONS: dict[str, str] = {
    "Apa saja isi Tas Siaga Bencana untuk 3 hari?": ":material/inventory_2:",
    "Apa saja 7 komponen rencana darurat keluarga?": ":material/family_restroom:",
    "Apa tanda-tanda awal tanah longsor menurut BMKG?": ":material/landslide:",
    "Apa langkah persiapan sebelum musim hujan menurut BNPB?": ":material/rainy:",
    "Bagaimana prosedur aman jika mengemudi mobil di wilayah banjir?": ":material/directions_car:",
    "Apa yang harus dilakukan jika tercium bau gas saat banjir?": ":material/local_fire_department:",
    "Bolehkah menyalakan genset di garasi yang pintunya terbuka?": ":material/bolt:",
    "Mengapa kita dilarang berjalan atau menerobos arus banjir?": ":material/flood:",
    "Bagaimana cara merebus air keruh agar aman diminum?": ":material/water_drop:",
    "Cara aman membersihkan jamur di rumah pascabanjir?": ":material/cleaning_services:",
    "APD apa yang wajib dipakai saat bersih-bersih pascabanjir?": ":material/health_and_safety:",
    "Apa gejala awal leptospirosis dan nomor Halo Kemenkes?": ":material/medical_services:",
}

# Daftar query datar fase default (kompatibilitas pengujian & referensi cepat)
STARTER_PROMPTS: tuple[str, ...] = tuple(
    query for _, query in PHASE_STARTER_PROMPTS[DEFAULT_PHASE]
)

# Bank pertanyaan tindak lanjut deterministik berbasis topik corpus_v1.1 (<=65 char, BM25>=0.30, safety=normal, 0 API call)
_FOLLOWUP_BANKS: dict[str, tuple[str, ...]] = {
    "pra_banjir": (
        "Apa saja 7 komponen rencana darurat keluarga?",
        "Apa langkah persiapan sebelum musim hujan menurut BNPB?",
        "Apa tanda-tanda awal tanah longsor menurut BMKG?",
        "Apa saja isi Tas Siaga Bencana untuk 3 hari?",
        "Apa fungsi InaRISK dan InfoBMKG untuk kesiapsiagaan?",
        "Bagaimana cara menyimpan dokumen penting sebelum banjir?",
    ),
    "saat_banjir": (
        "Apa yang harus dilakukan jika tercium bau gas saat banjir?",
        "Bagaimana prosedur aman jika mengemudi mobil di wilayah banjir?",
        "Mengapa kita dilarang berjalan atau menerobos arus banjir?",
        "Bolehkah menyalakan genset di garasi?",
        "Kapan aman mematikan listrik saat rumah mulai tergenang?",
        "Apa langkah evakuasi mandiri jika air banjir terus naik?",
    ),
    "pascabanjir_air": (
        "Kalau air tercemar bensin, apakah merebus tetap aman?",
        "Bagaimana cara merebus air keruh agar aman diminum?",
        "Apakah filter portabel atau SODIS bisa menjernihkan air?",
        "Mengapa pemutih tidak boleh dicampur amonia?",
    ),
    "pascabanjir_kesehatan": (
        "Apa gejala awal leptospirosis dan nomor Halo Kemenkes?",
        "Cara aman membersihkan jamur di rumah pascabanjir?",
        "APD apa yang wajib dipakai saat bersih-bersih pascabanjir?",
        "Apa bahaya listrik saat membersihkan rumah pascabanjir?",
        "Bagaimana pencegahan leptospirosis pascabanjir Kemenkes?",
    ),
}

_CROSS_PHASE_ORDER: dict[str, tuple[str, ...]] = {
    "pra_banjir": ("pra_banjir", "saat_banjir", "pascabanjir_air", "pascabanjir_kesehatan"),
    "saat_banjir": ("saat_banjir", "pascabanjir_air", "pascabanjir_kesehatan", "pra_banjir"),
    "pascabanjir_air": ("pascabanjir_air", "pascabanjir_kesehatan", "saat_banjir", "pra_banjir"),
    "pascabanjir_kesehatan": ("pascabanjir_kesehatan", "pascabanjir_air", "saat_banjir", "pra_banjir"),
}

MAX_CONTEXT_HISTORY_MESSAGES = 6
_MODE_BADGE_RE = re.compile(r"^\s*\*\*\[Mode ([^\]]*)\]\*\*\s*", re.IGNORECASE)
_CITATIONS_BLOCK_RE = re.compile(
    r"\n*\*\*Rujukan Sumber Resmi:\*\*\s*\n((?:[ \t]*-[^\n]*(?:\n|$))+)",
    re.IGNORECASE,
)
_TRAILING_ITALIC_NOTICE_RE = re.compile(r"\n+\*([^*\n]+)\*\s*$")
_URL_RE = re.compile(r"(https?://[^\s)\]>]+)")
_PAREN_URL_RE = re.compile(r"\s*\(\s*https?://[^)\s]+\s*\)", re.IGNORECASE)
_SOURCE_TAG_PREFIX_RE = re.compile(r"^\[SUMBER\s+(\d+)\]\s*", re.IGNORECASE)
_SOURCE_ID_RE = re.compile(r"\b(SRC-[A-Z]+-\d+[a-z]?)\b", re.IGNORECASE)
_BARIS_LOCATOR_RE = re.compile(r"\b(baris_[0-9A-Za-z_-]+)\b", re.IGNORECASE)
_HAL_CETAK_PDF_RE = re.compile(
    r"hal\.\s*cetak\s*([0-9A-Za-z-]+)\s*\(\s*hal\.\s*PDF\s*([0-9A-Za-z-]+)\s*\)",
    re.IGNORECASE,
)
_HAL_PDF_RE = re.compile(r"hal\.\s*PDF\s*([0-9A-Za-z-]+)", re.IGNORECASE)
_INLINE_SUMBER_RE = re.compile(
    r"\[SUMBER\s+(\d+(?:\s*(?:,|dan|&)\s*(?:SUMBER\s+)?\d+)*)\]",
    re.IGNORECASE,
)
_CITATION_PUNCT_SPACE_RE = re.compile(r"(`\[\d+(?:,\s*\d+)*\]`)[ \t]+([.,;:!?)\]])")
_POST_CHECK_NOTICE_RE = re.compile(
    r"post-check\s+memblokir\s+keluaran\s+berisiko\s*(?:\(([^)]+)\))?",
    re.IGNORECASE,
)
_S3_VIOLATION_RE = re.compile(r"\b(s3_[a-z0-9_]+)\b", re.IGNORECASE)
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]{3,}", re.IGNORECASE)


def _extract_post_check_block(
    answer_text: str | None,
    user_notice: str | None,
) -> tuple[bool, str]:
    """Mendeteksi apakah respons ditahan/diganti oleh SafetyGuard post-check."""
    notice = str(user_notice or "")
    body = str(answer_text or "")
    m_post = _POST_CHECK_NOTICE_RE.search(notice)
    if m_post:
        violations = (m_post.group(1) or "").strip()
        return True, violations
    s3_hits = _S3_VIOLATION_RE.findall(notice)
    if s3_hits:
        return True, ", ".join(dict.fromkeys(s3_hits))
    if "post-check" in notice.lower() or "respons otomatis dihentikan" in body.lower():
        return True, ""
    return False, ""


def format_inline_citations_for_display(
    text: str,
    dense_map: dict[int, int] | None = None,
) -> str:
    """Memformat `[SUMBER 2]` / `[SUMBER 1, 3]` menjadi `` `[1]` `` / `` `[1, 2]` `` (lapisan tampilan saja)."""

    def _repl(match: re.Match[str]) -> str:
        raw_nums = [int(n) for n in re.findall(r"\d+", match.group(1))]
        if not raw_nums:
            return match.group(0)
        if dense_map:
            mapped: list[int] = []
            for n in raw_nums:
                target = dense_map.get(n, n)
                if target not in mapped:
                    mapped.append(target)
            shown = [str(n) for n in mapped]
        else:
            shown = [str(n) for n in raw_nums]
        return f"`[{', '.join(shown)}]`"

    formatted = _INLINE_SUMBER_RE.sub(_repl, text or "")
    return _CITATION_PUNCT_SPACE_RE.sub(r"\1\2", formatted)


def _query_token_set(text: str) -> set[str]:
    return {tok.lower() for tok in _WORD_TOKEN_RE.findall(text or "")}


def _normalize_question_key(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]", " ", (text or "").lower()).strip()


def _is_near_duplicate_question(query: str, candidate: str) -> bool:
    q_norm = re.sub(r"\s+", " ", _normalize_question_key(query))
    c_norm = re.sub(r"\s+", " ", _normalize_question_key(candidate))
    if not c_norm or q_norm == c_norm:
        return True
    q_toks = _query_token_set(q_norm)
    c_toks = _query_token_set(c_norm)
    if not q_toks or not c_toks:
        return False
    overlap = len(q_toks & c_toks) / min(len(q_toks), len(c_toks))
    return overlap >= 0.7


def _is_already_asked(candidate: str, asked_queries: list[str]) -> bool:
    return any(_is_near_duplicate_question(prev, candidate) for prev in asked_queries)


def _collect_asked_user_queries(
    history: list[Any],
    *,
    extra_query: str = "",
) -> list[str]:
    asked: list[str] = []
    for msg in history:
        if isinstance(msg, HumanMessage):
            txt = extract_message_text(msg).strip()
            if txt:
                asked.append(txt)
    if extra_query and extra_query.strip():
        asked.append(extra_query.strip())
    return asked


def build_contextual_followups(
    user_query: str,
    meta: dict[str, Any] | None,
    *,
    active_phase: str = DEFAULT_PHASE,
    prior_user_queries: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Menyusun hingga 3 saran tindak lanjut lintas-subtopik & lintas-fase berbasis `corpus_v1.1`.

    - Menyaring seluruh pertanyaan yang sudah pernah ditanyakan dalam sesi aktif.
    - Membawa progres alami (`Pra-banjir -> Saat banjir -> Pascabanjir`) bila grup utama menipis.
    - Hanya aktif pada jawaban normal (`answered_grounded` / `answered_baseline`); 0 API call.
    """
    meta_dict = meta if isinstance(meta, dict) else {}
    outcome = meta_dict.get("outcome_type")
    if outcome not in ("answered_grounded", "answered_baseline"):
        return []
    if meta_dict.get("post_check_blocked") or _extract_post_check_block("", meta_dict.get("user_notice"))[0]:
        return []

    asked_queries = [str(q).strip() for q in prior_user_queries if str(q).strip()]
    if user_query and user_query.strip():
        asked_queries.append(user_query.strip())

    retrieved = meta_dict.get("retrieved_sources") or []
    source_ids = {
        str(s.get("source_id") or "").strip()
        for s in retrieved
        if isinstance(s, dict) and s.get("source_id")
    }
    citations_blob = " ".join(str(c) for c in (meta_dict.get("citations") or []))
    signal = f"{user_query} {citations_blob}".lower()

    if "SRC-EDU-008c" in source_ids or any(
        kw in signal
        for kw in ("rebus", "air keruh", "air minum", "disinfeksi", "bensin", "sodis", "filter")
    ):
        primary_group = "pascabanjir_air"
    elif (
        source_ids & {"SRC-EDU-007", "SRC-EDU-008a", "SRC-EDU-008b"}
        or any(
            kw in signal
            for kw in (
                "leptospirosis",
                "kemenkes",
                "kaleng",
                "jamur",
                "pemutih",
                "bleach",
                "amonia",
                "bersih",
                "sanitasi",
                "apd",
            )
        )
    ):
        primary_group = "pascabanjir_kesehatan"
    elif any(
        kw in signal
        for kw in (
            "arus",
            "gas bocor",
            "bau gas",
            "mengemudi",
            "underpass",
            "listrik",
            "genset",
            "karbon monoksida",
            "tergenang",
            "saat banjir",
            "evakuasi",
        )
    ):
        primary_group = "saat_banjir"
    elif source_ids & {"SRC-EDU-001", "SRC-EDU-002", "SRC-EDU-003", "SRC-EDU-005"} or any(
        kw in signal
        for kw in ("tas siaga", "tsb", "rencana", "longsor", "bmkg", "musim hujan", "bnpb", "inarisk")
    ):
        primary_group = "pra_banjir"
    else:
        phase_map = {
            "Pra-banjir": "pra_banjir",
            "Saat banjir": "saat_banjir",
            "Pascabanjir": "pascabanjir_air",
        }
        primary_group = phase_map.get(active_phase, "pra_banjir")

    progression = _CROSS_PHASE_ORDER[primary_group]
    selected: list[str] = []
    seen: set[str] = set()

    def _pick_from(group_name: str, limit: int) -> None:
        taken = 0
        for item in _FOLLOWUP_BANKS[group_name]:
            if len(selected) >= 3 or taken >= limit:
                break
            clean = item.strip()
            if not clean or len(clean) > 65:
                continue
            low = clean.lower()
            if low in seen or _is_already_asked(clean, asked_queries):
                continue
            seen.add(low)
            selected.append(clean)
            taken += 1

    # Ambil maks 2 dari grup utama + 1 progres lintas-fase alami, lalu backfill bila masih < 3
    _pick_from(progression[0], 2)
    if len(selected) < 3:
        _pick_from(progression[1], 1)
    for grp in progression:
        if len(selected) >= 3:
            break
        _pick_from(grp, 3 - len(selected))

    return selected


def load_custom_css(path: Path = STYLESHEET_PATH) -> str:
    """Memuat CSS tersekop `.st-key-*` dari `assets/styles.css` secara aman."""
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return ""


def extract_message_text(message: Any) -> str:
    """Membaca teks pesan secara aman lintas versi LangChain (`.text` / `.content`)."""
    text = getattr(message, "text", None)
    if isinstance(text, str) and text:
        return text
    content = getattr(message, "content", "")
    return str(content)


def init_chat_history() -> list[Any]:
    """Inisialisasi riwayat chat mengikuti pola starter Multazam (`SystemMessage` awal)."""
    return [SystemMessage(content=BASE_SYSTEM_INSTRUCTION)]


def _strip_mode_badge(text: str) -> str:
    return _MODE_BADGE_RE.sub("", text or "", count=1).strip()


def _strip_citations_block(text: str) -> str:
    return _CITATIONS_BLOCK_RE.sub("", text or "").strip()


def build_prior_chat_history(
    messages: list[Any],
    start_index: int = 0,
    max_messages: int = MAX_CONTEXT_HISTORY_MESSAGES,
) -> list[dict[str, str]]:
    """Memetakan riwayat sesi (WF-OPT-04) ke `[{"role", "content"}]` untuk ChatRequest.

    - Mulai dari `start_index` (batas isolasi mode / sesi bersih).
    - Lewati `SystemMessage` dan sapaan assistant pembuka sebelum pesan user pertama.
    - Mendukung `HumanMessage` / `AIMessage` LangChain maupun dict `{role, content}`.
    - Badge mode dan blok rujukan sitasi pada balasan assistant dibuang agar hemat token.
    """
    mapped: list[dict[str, str]] = []
    for msg in messages[max(0, start_index):]:
        if isinstance(msg, SystemMessage):
            continue
        if isinstance(msg, HumanMessage):
            role, content = "user", extract_message_text(msg)
        elif isinstance(msg, AIMessage):
            role = "assistant"
            content = _strip_citations_block(_strip_mode_badge(extract_message_text(msg)))
        elif isinstance(msg, dict):
            role = str(msg.get("role") or "").strip().lower()
            content = str(msg.get("content") or "")
            if role == "assistant":
                content = _strip_citations_block(_strip_mode_badge(content))
        else:
            continue
        content = (content or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if role == "assistant" and not mapped:
            continue
        mapped.append({"role": role, "content": content})
    return mapped[-max_messages:] if max_messages > 0 else []


def corpus_status_label(config: AppConfig, retriever: BM25CorpusRetriever | None) -> str:
    """Menampilkan versi korpus aktif atau status jujur jika korpus belum tersedia."""
    if not config.corpus_manifest_path.is_file() or not config.corpus_chunks_path.is_file():
        return CORPUS_UNAVAILABLE_LABEL
    version = retriever.corpus_version if retriever is not None else None
    return version or CORPUS_UNAVAILABLE_LABEL


def format_assistant_markdown(response: ChatResponse) -> str:
    """Memformat respons kanonik untuk disimpan di `st.session_state["chat_history"]`."""
    mode_badge = (
        "**[Mode Baseline — Tanpa Retrieval]**"
        if response.mode == "baseline"
        else "**[Mode RAG — Korpus Resmi]**"
    )
    sections = [f"{mode_badge}\n\n{response.answer_text.strip()}"]
    if response.citations:
        cite_lines = "\n".join(f"- {c}" for c in response.citations)
        sections.append(f"**Rujukan Sumber Resmi:**\n{cite_lines}")
    if response.user_notice:
        sections.append(f"*{response.user_notice}*")
    return "\n\n".join(part for part in sections if part)


def _response_to_ui_meta(response: ChatResponse, user_query: str = "") -> dict[str, Any]:
    post_blocked, post_violations = _extract_post_check_block(
        response.answer_text,
        response.user_notice,
    )
    return {
        "mode": response.mode,
        "outcome_type": response.outcome_type,
        "citations": list(response.citations),
        "retrieved_sources": list(response.retrieved_sources),
        "fallback_used": bool(response.fallback_used),
        "user_notice": response.user_notice,
        "error_type": response.error_type,
        "latency_sec": float(response.latency_sec or 0.0),
        "safety_category": response.safety_category,
        "post_check_blocked": post_blocked,
        "post_check_violations": post_violations,
        "user_query": user_query,
    }


def _shorten_excerpt(text: str, max_chars: int = 160) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    trimmed = cleaned[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{trimmed}…" if trimmed else f"{cleaned[: max_chars - 1]}…"


def _collect_corpus_lookup(retriever: BM25CorpusRetriever | None) -> dict[str, dict[str, dict[str, str]]]:
    """Membangun indeks metadata sumber resmi (agency, title, page, url, excerpt) dari korpus & manifest."""
    lookup: dict[str, dict[str, dict[str, str]]] = {
        "by_chunk_id": {},
        "by_source_id": {},
        "by_citation": {},
    }
    if retriever is None:
        return lookup

    manifest_urls: dict[str, str] = {}
    manifest_path = getattr(retriever, "manifest_path", None)
    if isinstance(manifest_path, Path) and manifest_path.is_file():
        try:
            import json as _json

            m_data = _json.loads(manifest_path.read_text(encoding="utf-8"))
            for src in m_data.get("sources") or []:
                if not isinstance(src, dict):
                    continue
                sid = str(src.get("source_id") or "").strip()
                surl = src.get("source_url")
                if sid and isinstance(surl, str) and surl.strip().startswith(("http://", "https://")):
                    manifest_urls[sid] = surl.strip()
        except Exception:
            pass

    chunks = getattr(retriever, "_chunks", None)
    if (not isinstance(chunks, list) or not chunks) and callable(getattr(retriever, "_ensure_loaded", None)):
        try:
            retriever._ensure_loaded()
            chunks = getattr(retriever, "_chunks", None)
        except Exception:
            chunks = None
    if not isinstance(chunks, list):
        return lookup
    for chunk in chunks:
        if isinstance(chunk, dict):
            md = chunk.get("metadata")
            chunk_id = str(chunk.get("chunk_id") or "").strip()
            chunk_text = str(chunk.get("text") or "")
        else:
            md = getattr(chunk, "metadata", None)
            chunk_id = str(getattr(chunk, "chunk_id", "") or "").strip()
            chunk_text = str(getattr(chunk, "text", "") or "")
        if not isinstance(md, dict):
            continue
        src_id = str(md.get("source_id") or "").strip()
        url_raw = md.get("source_url")
        if isinstance(url_raw, str) and url_raw.strip().startswith(("http://", "https://")):
            clean_url = url_raw.strip()
        else:
            clean_url = manifest_urls.get(src_id, "")

        page_label = str(md.get("page_label") or "").strip()
        page_pdf_raw = md.get("page_pdf")
        page_pdf = "" if page_pdf_raw is None else str(page_pdf_raw).strip()
        if page_label and page_pdf:
            page_info = f"Hal. {page_label} (PDF {page_pdf})"
        elif page_label:
            page_info = f"Bagian {page_label}"
        elif page_pdf:
            page_info = f"Hal. PDF {page_pdf}"
        else:
            page_info = ""

        cite_txt = str(md.get("citation_text") or "").strip()
        entry = {
            "chunk_id": chunk_id,
            "source_id": src_id,
            "agency": str(md.get("publisher") or "").strip().upper(),
            "title": str(md.get("title") or "").strip(),
            "section": str(md.get("section_title") or "").strip(),
            "page_label": page_label,
            "page_pdf": page_pdf,
            "page_info": page_info,
            "source_url": clean_url,
            "citation_text": cite_txt,
            "excerpt": _shorten_excerpt(chunk_text, 160),
        }
        if chunk_id:
            lookup["by_chunk_id"][chunk_id] = entry
        if src_id and src_id not in lookup["by_source_id"]:
            lookup["by_source_id"][src_id] = entry
        if cite_txt and cite_txt not in lookup["by_citation"]:
            lookup["by_citation"][cite_txt] = entry
    return lookup


def _extract_citation_locators(body: str) -> dict[str, str]:
    """Mengekstrak pengenal sumber & lokasi langsung dari teks sitasi agar header selalu selaras."""
    text = (body or "").strip()
    m_sid = _SOURCE_ID_RE.search(text)
    source_id = m_sid.group(1) if m_sid else ""

    m_baris = _BARIS_LOCATOR_RE.search(text)
    baris_token = m_baris.group(1) if m_baris else ""

    page_label = baris_token
    page_pdf = ""
    page_info = ""

    m_cp = _HAL_CETAK_PDF_RE.search(text)
    if m_cp:
        page_label = m_cp.group(1).strip()
        page_pdf = m_cp.group(2).strip()
        page_info = f"Hal. {page_label} (PDF {page_pdf})"
    elif baris_token:
        page_info = f"Bagian {baris_token}"
    else:
        m_pdf = _HAL_PDF_RE.search(text)
        if m_pdf:
            page_pdf = m_pdf.group(1).strip()
            page_info = f"Hal. PDF {page_pdf}"

    return {
        "source_id": source_id,
        "baris_token": baris_token,
        "page_label": page_label,
        "page_pdf": page_pdf,
        "page_info": page_info,
    }


def _match_retrieved_source_for_citation(
    body: str,
    explicit_source_num: int | None,
    retrieved_sources: list[dict[str, Any]],
    corpus_lookup: dict[str, dict[str, dict[str, str]]],
) -> tuple[int | None, dict[str, Any], dict[str, str]]:
    """Mencocokkan teks sitasi ke chunk `retrieved_sources` via pengenal eksplisit (bukan indeks buta)."""
    by_chunk = corpus_lookup.get("by_chunk_id", {})
    by_citation = corpus_lookup.get("by_citation", {})
    loc = _extract_citation_locators(body)
    body_low = body.lower()

    # 1. Pencocokan eksak terhadap `citation_text` korpus
    exact_entry = by_citation.get(body)
    if exact_entry:
        exact_cid = exact_entry.get("chunk_id", "")
        if exact_cid:
            for r_idx, r_src in enumerate(retrieved_sources):
                if isinstance(r_src, dict) and str(r_src.get("chunk_id") or "").strip() == exact_cid:
                    return r_idx + 1, r_src, exact_entry
        return explicit_source_num, {}, exact_entry

    # 2. Pencocokan pengenal eksplisit terhadap setiap kandidat di `retrieved_sources`
    best_score = 0
    best_matches: list[tuple[int, dict[str, Any], dict[str, str]]] = []
    for r_idx, r_src in enumerate(retrieved_sources):
        if not isinstance(r_src, dict):
            continue
        r_cid = str(r_src.get("chunk_id") or "").strip()
        c_entry = by_chunk.get(r_cid) or {}

        c_cite = str(c_entry.get("citation_text") or "").strip()
        if c_cite and c_cite == body:
            return r_idx + 1, r_src, c_entry

        r_sid = str(r_src.get("source_id") or c_entry.get("source_id") or "").strip()
        r_plbl = str(r_src.get("page_label") or c_entry.get("page_label") or "").strip()
        r_ppdf_raw = r_src.get("page_pdf") if r_src.get("page_pdf") is not None else c_entry.get("page_pdf")
        r_ppdf = "" if r_ppdf_raw in (None, "") else str(r_ppdf_raw).strip()
        r_title = str(r_src.get("title") or c_entry.get("title") or "").strip()
        r_section = str(c_entry.get("section") or "").strip()

        # Tolak tegas jika pengenal lokasi eksplisit bertentangan
        if loc["baris_token"] and r_plbl and loc["baris_token"].lower() != r_plbl.lower():
            continue
        if loc["page_pdf"] and r_ppdf and loc["page_pdf"].lower() != r_ppdf.lower():
            continue
        if loc["source_id"] and r_sid and loc["source_id"].lower() != r_sid.lower():
            continue

        score = 0
        if r_plbl and r_plbl.lower() in body_low:
            score += 4
        if loc["page_pdf"] and r_ppdf and loc["page_pdf"].lower() == r_ppdf.lower():
            score += 3
        if r_section and len(r_section) >= 8 and r_section.lower() in body_low:
            score += 3
        if r_sid and r_sid.lower() in body_low:
            score += 2
        if r_title and len(r_title) >= 12 and r_title.lower() in body_low:
            score += 2

        if score > best_score:
            best_score = score
            best_matches = [(r_idx + 1, r_src, c_entry)]
        elif score > 0 and score == best_score:
            best_matches.append((r_idx + 1, r_src, c_entry))

    if best_score >= 2 and len(best_matches) == 1:
        return best_matches[0]

    # 3. Hanya bila string sitasi secara eksplisit berawalan `[SUMBER k]` dan tidak bertentangan lokasi
    if explicit_source_num is not None and 1 <= explicit_source_num <= len(retrieved_sources):
        cand = retrieved_sources[explicit_source_num - 1]
        if isinstance(cand, dict):
            c_cid = str(cand.get("chunk_id") or "").strip()
            c_entry = by_chunk.get(c_cid) or {}
            c_plbl = str(cand.get("page_label") or c_entry.get("page_label") or "").strip()
            c_ppdf_raw = cand.get("page_pdf") if cand.get("page_pdf") is not None else c_entry.get("page_pdf")
            c_ppdf = "" if c_ppdf_raw in (None, "") else str(c_ppdf_raw).strip()
            baris_conflict = bool(loc["baris_token"] and c_plbl and loc["baris_token"].lower() != c_plbl.lower())
            pdf_conflict = bool(loc["page_pdf"] and c_ppdf and loc["page_pdf"].lower() != c_ppdf.lower())
            if not baris_conflict and not pdf_conflict:
                return explicit_source_num, cand, c_entry

    return None, {}, {}


def _build_safe_source_link(url: str, pdf_page: str | int | None) -> tuple[str, str]:
    """Membangun tautan resmi aman; menambahkan `#page=N` hanya untuk URL `.pdf` valid."""
    clean_url = (url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        return "", ""

    parsed = urlsplit(clean_url)
    is_pdf = parsed.path.lower().endswith(".pdf")
    if is_pdf and pdf_page not in (None, ""):
        m_page = re.search(r"\d+", str(pdf_page))
        if m_page:
            page_num = int(m_page.group(0))
            if page_num > 0:
                if "page=" not in parsed.fragment.lower():
                    new_frag = f"{parsed.fragment}&page={page_num}" if parsed.fragment else f"page={page_num}"
                    final_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, new_frag))
                else:
                    final_url = clean_url
                return final_url, f"Buka dokumen resmi (Hal. PDF {page_num}) &#8599;"

    return clean_url, "Buka sumber resmi &#8599;"


def _strip_redundant_url_from_title(text: str) -> str:
    """Menghapus `(https://...)` atau URL mentah dari deskripsi kartu bila tautan sudah ditampilkan."""
    cleaned = _PAREN_URL_RE.sub("", text or "")
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned.rstrip(" -–—")


def _infer_agency_label(text: str, explicit_agency: str = "") -> str:
    if explicit_agency:
        low_ag = explicit_agency.lower()
        if "bnpb" in low_ag:
            return "BNPB"
        if "bmkg" in low_ag:
            return "BMKG"
        if "kemenkes" in low_ag or "kesehatan" in low_ag:
            return "KEMENKES"
        if "cdc" in low_ag:
            return "CDC"
        return explicit_agency[:14].upper()
    low = (text or "").lower()
    if "bnpb" in low:
        return "BNPB"
    if "bmkg" in low:
        return "BMKG"
    if "kemenkes" in low or "kementerian kesehatan" in low:
        return "KEMENKES"
    if "cdc" in low:
        return "CDC"
    return "SUMBER RESMI"


def build_dense_citation_map(
    raw_body: str,
    citations: list[str],
    retrieved_sources: list[dict[str, Any]],
    corpus_lookup: dict[str, dict[str, dict[str, str]]] | None = None,
) -> dict[int, int]:
    """Menyusun peta penomoran padat `1..N` deterministik untuk sitasi yang benar-benar dirujuk.

    Contoh: bila hanya `[SUMBER 2]` dan `[SUMBER 3]` yang dirujuk (atau `[SUMBER 1]` & `[SUMBER 3]`),
    menghasilkan `{2: 1, 3: 2}` atau `{1: 1, 3: 2}` dalam urutan menaik nomor sumber asli.
    """
    lookup = corpus_lookup or {}
    cited_orig_nums: set[int] = set()

    for idx_i, citation in enumerate(citations, start=1):
        raw = (citation or "").strip()
        m_num = _SOURCE_TAG_PREFIX_RE.match(raw)
        explicit_num = int(m_num.group(1)) if m_num else None
        body = raw[m_num.end() :].strip() if m_num else raw
        matched_num, _, _ = _match_retrieved_source_for_citation(
            body,
            explicit_num,
            retrieved_sources,
            lookup,
        )
        orig_num = matched_num if matched_num is not None else (explicit_num or idx_i)
        if orig_num > 0:
            cited_orig_nums.add(orig_num)

    for match in _INLINE_SUMBER_RE.finditer(raw_body or ""):
        for n_str in re.findall(r"\d+", match.group(1)):
            n = int(n_str)
            if n <= 0:
                continue
            if retrieved_sources and n > len(retrieved_sources):
                continue
            cited_orig_nums.add(n)

    return {orig: dense_idx for dense_idx, orig in enumerate(sorted(cited_orig_nums), start=1)}


def _build_source_card_record(
    citation: str,
    index_num: int,
    retrieved_sources: list[dict[str, Any]],
    corpus_lookup: dict[str, dict[str, dict[str, str]]],
    *,
    dense_map: dict[int, int] | None = None,
) -> tuple[int, str]:
    """Merakit `(badge_num, card_html)` `.source-card` selaras penuh dengan `html.escape()`."""
    raw = (citation or "").strip()
    m_num = _SOURCE_TAG_PREFIX_RE.match(raw)
    explicit_num = int(m_num.group(1)) if m_num else None
    body = raw[m_num.end() :].strip() if m_num else raw

    matched_num, src_meta, corpus_entry = _match_retrieved_source_for_citation(
        body,
        explicit_num,
        retrieved_sources,
        corpus_lookup,
    )
    orig_num = matched_num if matched_num is not None else (explicit_num or index_num)
    badge_num = dense_map.get(orig_num, orig_num) if dense_map else orig_num
    loc = _extract_citation_locators(body)

    source_id = (
        str(src_meta.get("source_id") or "").strip()
        or corpus_entry.get("source_id", "")
        or loc["source_id"]
    )
    agency = _infer_agency_label(body, corpus_entry.get("agency", ""))

    # Header halaman/bagian: pakai metadata chunk tercocok; bila tak cocok, turunkan dari body sitasi
    page_info = corpus_entry.get("page_info", "")
    if not page_info and src_meta:
        p_lbl = src_meta.get("page_label")
        p_pdf = src_meta.get("page_pdf")
        if p_lbl and p_pdf is not None:
            page_info = f"Hal. {p_lbl} (PDF {p_pdf})"
        elif p_lbl:
            page_info = f"Bagian {p_lbl}"
        elif p_pdf is not None:
            page_info = f"Hal. PDF {p_pdf}"
    if not page_info:
        page_info = loc["page_info"]

    pdf_page_val = (
        corpus_entry.get("page_pdf")
        or (src_meta.get("page_pdf") if src_meta else None)
        or loc["page_pdf"]
    )

    # Ekstrak URL resmi aman (hanya dari teks sitasi atau metadata korpus/manifest)
    url_match = _URL_RE.search(body)
    raw_url = ""
    if url_match:
        cand_url = url_match.group(1).strip().rstrip(".,;)")
        if cand_url.startswith(("http://", "https://")):
            raw_url = cand_url
    elif corpus_entry.get("source_url", "").startswith(("http://", "https://")):
        raw_url = corpus_entry["source_url"]

    safe_url, link_label = _build_safe_source_link(raw_url, pdf_page_val)
    title_text = (
        _strip_redundant_url_from_title(body) if safe_url else body
    ) or corpus_entry.get("title") or "Rujukan Resmi Korpus SiagaBanjir"
    excerpt_text = corpus_entry.get("excerpt", "")

    header_parts = [
        f'<span class="source-num">[{badge_num}]</span>',
        f'<span class="source-agency">{html.escape(agency)}</span>',
    ]
    if source_id:
        header_parts.append(f'<span class="source-id">{html.escape(source_id)}</span>')
    if page_info:
        header_parts.append(f'<span class="source-page">{html.escape(page_info)}</span>')

    snippet_html = (
        f'<div class="source-snippet">"{html.escape(excerpt_text)}"</div>'
        if excerpt_text
        else ""
    )
    link_html = (
        f'<a class="source-link" href="{html.escape(safe_url, quote=True)}" '
        f'target="_blank" rel="noopener noreferrer">{link_label}</a>'
        if safe_url
        else ""
    )

    card_html = (
        '<div class="source-card">'
        f'<div class="source-card-head">{"".join(header_parts)}</div>'
        f'<div class="source-title">{html.escape(title_text)}</div>'
        f"{snippet_html}"
        f"{link_html}"
        "</div>"
    )
    return badge_num, card_html


def build_source_card_html(
    citation: str,
    index_num: int,
    retrieved_sources: list[dict[str, Any]],
    corpus_lookup: dict[str, dict[str, dict[str, str]]],
    *,
    dense_map: dict[int, int] | None = None,
) -> str:
    """Merakit HTML `.source-card` NotebookLM-style dengan `html.escape()` penuh pada semua teks."""
    _, card_html = _build_source_card_record(
        citation,
        index_num,
        retrieved_sources,
        corpus_lookup,
        dense_map=dense_map,
    )
    return card_html


def build_source_cards_list_html(
    citations: list[str],
    retrieved_sources: list[dict[str, Any]],
    corpus_lookup: dict[str, dict[str, dict[str, str]]],
    *,
    dense_map: dict[int, int] | None = None,
) -> str:
    """Merakit seluruh `.source-card` bernomor padat `1..N` selaras dengan sitasi inline."""
    active_map = (
        dense_map
        if dense_map is not None
        else build_dense_citation_map("", citations, retrieved_sources, corpus_lookup)
    )
    records = [
        _build_source_card_record(
            c,
            i + 1,
            retrieved_sources,
            corpus_lookup,
            dense_map=active_map,
        )
        for i, c in enumerate(citations)
    ]
    records.sort(key=lambda pair: pair[0])
    cards_html = "".join(card for _, card in records)
    return f'<div class="source-cards-list">{cards_html}</div>'


def parse_assistant_display(
    raw_text: str,
    meta: dict[str, Any] | None = None,
    *,
    corpus_lookup: dict[str, dict[str, dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """Memisahkan tag metadata monospace, isi jawaban bersih (renumbering padat 1..N), sitasi, & notice."""
    text = (raw_text or "").strip()
    meta_dict = meta if isinstance(meta, dict) else {}

    inferred_mode = meta_dict.get("mode")
    mode_match = _MODE_BADGE_RE.match(text)
    if mode_match:
        if not inferred_mode:
            badge_inner = mode_match.group(1).lower()
            inferred_mode = "baseline" if "baseline" in badge_inner else "rag"
        text = text[mode_match.end() :].strip()

    parsed_citations: list[str] = []
    cite_match = _CITATIONS_BLOCK_RE.search(text)
    if cite_match:
        block = cite_match.group(1)
        for line in block.splitlines():
            cleaned = line.strip()
            if cleaned.startswith("-"):
                item = cleaned[1:].strip()
                if item:
                    parsed_citations.append(item)
        text = (text[: cite_match.start()] + "\n\n" + text[cite_match.end() :]).strip()

    citations = list(meta_dict.get("citations") or parsed_citations)
    retrieved_sources = list(meta_dict.get("retrieved_sources") or [])

    notice = meta_dict.get("user_notice")
    trailing_match = _TRAILING_ITALIC_NOTICE_RE.search(text)
    if trailing_match:
        candidate = trailing_match.group(1).strip()
        if notice and candidate == str(notice).strip():
            text = text[: trailing_match.start()].strip()
        elif not notice and (
            "cadangan" in candidate.lower()
            or "mode" in candidate.lower()
            or "post-check" in candidate.lower()
        ):
            notice = candidate
            text = text[: trailing_match.start()].strip()

    outcome_type = meta_dict.get("outcome_type")
    fallback_used = bool(meta_dict.get("fallback_used", False))
    post_blocked = bool(meta_dict.get("post_check_blocked")) or _extract_post_check_block(
        text, notice
    )[0]

    if outcome_type == "emergency_override":
        badge_label = "PROTOKOL DARURAT"
        badge_variant = "emergency"
    elif inferred_mode == "baseline":
        badge_label = ""
        badge_variant = "baseline"
    else:
        badge_label = ""
        badge_variant = "rag"

    secondary_tags: list[str] = []
    if post_blocked:
        secondary_tags.append("POST-CHECK KESELAMATAN")
    elif outcome_type in ("prediction_refused", "out_of_domain_refused"):
        secondary_tags.append("DI LUAR CAKUPAN")
    elif outcome_type == "clarification_requested":
        secondary_tags.append("KLARIFIKASI")
    elif outcome_type == "abstention_insufficient_evidence":
        secondary_tags.append("BUKTI TERBATAS")
    if fallback_used:
        secondary_tags.append("FALLBACK DEMO")

    dense_map = build_dense_citation_map(text, citations, retrieved_sources, corpus_lookup)

    return {
        "badge_label": badge_label,
        "badge_variant": badge_variant,
        "secondary_tags": secondary_tags,
        "body": format_inline_citations_for_display(text, dense_map=dense_map),
        "citations": citations,
        "retrieved_sources": retrieved_sources,
        "dense_map": dense_map,
        "notice": notice,
    }


class _NoopEmptySlot:
    """Fallback ringan untuk `st.empty()` saat diuji dengan stub tanpa `empty`."""

    def empty(self) -> None:
        pass

    def container(self):
        return nullcontext()


def _call_empty(st: Any) -> Any:
    empty_fn = getattr(st, "empty", None)
    if callable(empty_fn):
        return empty_fn()
    return _NoopEmptySlot()


def _call_container(st: Any, *, key: str | None = None):
    container_fn = getattr(st, "container", None)
    if not callable(container_fn):
        return nullcontext()
    try:
        return container_fn(key=key) if key is not None else container_fn()
    except TypeError:
        return container_fn()


def _call_columns(st: Any, spec: Any, *, vertical_alignment: str = "top"):
    columns_fn = getattr(st, "columns", None)
    if not callable(columns_fn):
        count = spec if isinstance(spec, int) else len(spec)
        return [nullcontext() for _ in range(count)]
    try:
        return columns_fn(spec, vertical_alignment=vertical_alignment)
    except TypeError:
        count = spec if isinstance(spec, int) else len(spec)
        return columns_fn(count)


def _call_chat_message(st: Any, role: str, *, avatar: str | None = None):
    if avatar is None:
        return st.chat_message(name=role)
    try:
        return st.chat_message(name=role, avatar=avatar)
    except TypeError:
        return st.chat_message(name=role)


def _normalize_mode(value: Any, fallback: ModeType = "rag") -> ModeType:
    """Menormalisasi nilai mode menjadi kanonis `'rag'` atau `'baseline'`."""
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("rag", "panduan resmi (rag)", "resmi (rag)"):
            return "rag"
        if low in ("baseline", "ai umum (baseline)", "ai umum"):
            return "baseline"
    return fallback


def _queue_mode_change(st: Any, target_mode: Any) -> ModeType:
    """Mengantrekan perubahan mode kanonis untuk disinkronkan sebelum widget dibuat pada rerun berikutnya."""
    current = _normalize_mode(st.session_state.get("active_mode"), fallback="rag")
    normalized = _normalize_mode(target_mode, fallback=current)
    st.session_state["active_mode"] = normalized
    st.session_state["_pending_mode_sync"] = normalized
    return normalized


def _apply_pending_mode_sync(
    st: Any,
    default_mode: ModeType | None = None,
) -> ModeType | None:
    """Menerapkan `_pending_mode_sync` secara atomik ke mode kanonis & seluruh kunci widget SEBELUM widget dibuat."""
    fallback: ModeType = default_mode if default_mode in ("rag", "baseline") else "rag"
    pending = st.session_state.pop("_pending_mode_sync", None)
    if pending is not None:
        canonical = _normalize_mode(pending, fallback=fallback)
        st.session_state["active_mode"] = canonical
        for wkey in MODE_WIDGET_KEYS:
            st.session_state[wkey] = canonical
        return canonical

    if default_mode is None:
        raw_active = st.session_state.get("active_mode")
        return _normalize_mode(raw_active) if raw_active is not None else None

    canonical = _normalize_mode(
        st.session_state.get("active_mode") or st.session_state.get("last_selected_mode"),
        fallback=default_mode,
    )
    st.session_state["active_mode"] = canonical
    for wkey in MODE_WIDGET_KEYS:
        if st.session_state.get(wkey) not in ("rag", "baseline"):
            st.session_state[wkey] = canonical
    return canonical


def _rerun_app(st: Any) -> None:
    """Menjalankan full app rerun (`scope='app'`) agar keluar dari fragment/dialog secara deterministik."""
    try:
        st.rerun(scope="app")
    except TypeError:
        st.rerun()


def _call_button(
    st: Any,
    label: str,
    *,
    key: str,
    full_width: bool = False,
    icon: str | None = None,
    help_text: str | None = None,
    btn_type: str | None = None,
) -> bool:
    """Memanggil `st.button` secara kompatibel baik pada Streamlit asli maupun mock test."""
    kwargs: dict[str, Any] = {"key": key, "use_container_width": full_width}
    if icon is not None:
        kwargs["icon"] = icon
    if help_text is not None:
        kwargs["help"] = help_text
    if btn_type is not None:
        kwargs["type"] = btn_type
    try:
        return bool(st.button(label, **kwargs))
    except TypeError:
        try:
            return bool(st.button(label, key=key, use_container_width=full_width))
        except TypeError:
            return bool(st.button(label))


def _call_link_button(
    st: Any,
    label: str,
    url: str,
    *,
    icon: str | None = None,
    btn_type: str = "secondary",
) -> None:
    link_fn = getattr(st, "link_button", None)
    if callable(link_fn):
        kwargs: dict[str, Any] = {"type": btn_type, "use_container_width": True}
        if icon is not None:
            kwargs["icon"] = icon
        try:
            link_fn(label, url, **kwargs)
            return
        except TypeError:
            link_fn(label, url)
            return
    st.markdown(f"- [{label}]({url})")


def _open_emergency_dialog(st: Any) -> None:
    """Membuka modal native `@st.dialog` berisi kontak darurat & tindakan cepat."""
    dialog_dec = getattr(st, "dialog", None)

    def _dialog_body() -> None:
        st.markdown(
            "Jika Anda atau orang di sekitar sedang menghadapi **bahaya banjir nyata**, "
            "jangan menunggu jawaban chatbot — segera hubungi otoritas darurat:"
        )
        c1, c2 = _call_columns(st, 2)
        with c1:
            _call_link_button(
                st,
                "Hubungi 112 (Darurat Nasional)",
                "tel:112",
                icon=":material/call:",
                btn_type="primary",
            )
            _call_link_button(
                st,
                "Portal Resmi BNPB",
                "https://bnpb.go.id",
                icon=":material/open_in_new:",
                btn_type="secondary",
            )
        with c2:
            _call_link_button(
                st,
                "Basarnas 115",
                "tel:115",
                icon=":material/support:",
                btn_type="primary",
            )
            _call_link_button(
                st,
                "Info Cuaca BMKG",
                "https://www.bmkg.go.id",
                icon=":material/open_in_new:",
                btn_type="secondary",
            )
        divider_fn = getattr(st, "divider", None)
        if callable(divider_fn):
            divider_fn()
        st.markdown(
            "**Tindakan Keselamatan Prioritas:**\n"
            "- **Evakuasi ke tempat lebih tinggi** atau titik kumpul resmi sebelum air naik.\n"
            "- **Matikan aliran listrik** dari panel utama hanya jika kondisi sekitar aman dan kering.\n"
            "- **Jangan menerjang arus banjir** baik dengan berjalan kaki maupun berkendara."
        )

    if callable(dialog_dec):
        wrapped = dialog_dec("Kontak & Tindakan Darurat")(_dialog_body)
        wrapped()
    else:
        _dialog_body()


def _open_settings_info_dialog(
    st: Any,
    *,
    config: AppConfig,
    selected_mode: ModeType,
    corpus_detail: str,
    on_mode_change: Any,
    on_reset: Any,
) -> None:
    """Membuka modal native `@st.dialog` untuk menu, pemilih mode, & info teknis."""
    dialog_dec = getattr(st, "dialog", None)

    def _dialog_body() -> None:
        dialog_radio_kwargs: dict[str, Any] = {
            "options": ["rag", "baseline"],
            "format_func": lambda m: MODE_DISPLAY_LABELS.get(m, m),
            "key": "sb_mode_dialog",
            "on_change": on_mode_change,
        }
        if "sb_mode_dialog" not in st.session_state:
            dialog_radio_kwargs["index"] = 0 if selected_mode == "rag" else 1
        try:
            dialog_mode = st.radio("Mode Jawaban", **dialog_radio_kwargs)
        except TypeError:
            dialog_mode = st.radio(
                "Mode Jawaban",
                options=["rag", "baseline"],
                index=0 if selected_mode == "rag" else 1,
                format_func=lambda m: MODE_DISPLAY_LABELS.get(m, m),
            )
        active_dialog_mode: ModeType = _normalize_mode(
            dialog_mode,
            fallback=_normalize_mode(st.session_state.get("active_mode"), fallback=selected_mode),
        )
        if active_dialog_mode != st.session_state.get("active_mode"):
            _queue_mode_change(st, active_dialog_mode)

        st.markdown(
            "- **Panduan Resmi (RAG):** Jawaban diambil dan dirujuk langsung dari dokumen resmi "
            "**BNPB**, **BMKG**, **Kemenkes**, dan **CDC**.\n"
            "- **AI Umum (Baseline):** Mode pembanding menggunakan pengetahuan umum AI tanpa "
            "rujukan dokumen resmi."
        )

        expander_fn = getattr(st, "expander", None)
        tech_ctx = (
            expander_fn("Info Teknis & Status Sistem", expanded=False)
            if callable(expander_fn)
            else nullcontext()
        )
        with tech_ctx:
            st.markdown(f"- **Korpus:** {corpus_detail}")
            st.markdown(
                f"- **Model Utama:** `{config.primary_provider}` / `{config.primary_model}`"
            )
            st.markdown(
                f"- **Cadangan Demo:** `{config.fallback_provider}` / `{config.fallback_model}`"
            )
            st.markdown(f"- **Prompt:** `{config.prompt_version}`")
            st.markdown(f"- **Evidence Gate:** `{config.evidence_min_score:.2f}`")
            st.markdown(
                f"- **Memori:** `{MAX_CONTEXT_HISTORY_MESSAGES // 2} giliran terakhir`"
            )

            issues = config.validate_for_runtime(
                require_corpus=(active_dialog_mode == "rag")
            )
            if issues:
                st.info(
                    "Catatan kesiapan:\n"
                    + "\n".join(f"- {item}" for item in issues)
                )

        divider_fn = getattr(st, "divider", None)
        if callable(divider_fn):
            divider_fn()

        c_clear, c_apply = _call_columns(st, 2)
        with c_clear:
            if _call_button(
                st,
                "Bersihkan Riwayat Chat",
                key="sb_clear_history",
                full_width=True,
                icon=":material/delete_sweep:",
            ):
                on_reset(active_dialog_mode)
        with c_apply:
            if _call_button(
                st,
                APPLY_MODE_BUTTON_LABEL,
                key="sb_apply_mode_dialog",
                full_width=True,
                btn_type="primary",
            ):
                _queue_mode_change(st, active_dialog_mode)
                _rerun_app(st)

    if callable(dialog_dec):
        try:
            wrapped = dialog_dec("Menu & Pengaturan", on_dismiss="rerun")(_dialog_body)
        except TypeError:
            wrapped = dialog_dec("Menu & Pengaturan")(_dialog_body)
        wrapped()
    else:
        _dialog_body()


def _render_followups_section(
    st: Any,
    user_query: str,
    meta: dict[str, Any] | None,
    *,
    active_phase: str,
    prior_user_queries: list[str] | tuple[str, ...] = (),
) -> None:
    suggestions = build_contextual_followups(
        user_query,
        meta,
        active_phase=active_phase,
        prior_user_queries=prior_user_queries,
    )
    if not suggestions:
        return
    with _call_container(st, key="followups"):
        st.markdown(
            body='<div class="followup-label">Lanjutkan topik ini</div>',
            unsafe_allow_html=True,
        )
        for idx, suggestion in enumerate(suggestions):
            if _call_button(
                st,
                suggestion,
                key=f"sb_followup_{idx}",
                full_width=True,
                icon=":material/subdirectory_arrow_right:",
            ):
                st.session_state["pending_starter_prompt"] = suggestion
                st.rerun()


_STREAM_TOKEN_RE = re.compile(
    r"`[^`\n]+`[.,;:!?]*[ \t]*|\*\*[^*\n]+\*\*[.,;:!?]*[ \t]*|[^\s`]+[ \t]*|`[ \t]*|[ \t]+|\n+"
)
_STREAM_LIST_PREFIX_RE = re.compile(r"^(?:[-*+]|\d+[.)]|#{1,6})[ \t]+$")


def _stream_answer_chunks(text: str, delay_sec: float = 0.022) -> Iterator[str]:
    """Memecah teks Markdown terformat menjadi potongan 2–3 kata untuk `st.write_stream()`.

    Menjaga baris baru, daftar bullet, cetak tebal, dan sitasi inline `` `[1]` `` tetap utuh.
    Otomatis memakai `delay_sec = 0.0` saat dijalankan di bawah `pytest`.
    """
    if not text:
        return

    effective_delay = 0.0 if os.environ.get("PYTEST_CURRENT_TEST") else max(0.0, delay_sec)
    tokens = _STREAM_TOKEN_RE.findall(text)
    chunks: list[str] = []
    buf: list[str] = []
    word_count = 0

    for tok in tokens:
        if "\n" in tok:
            buf.append(tok)
            chunks.append("".join(buf))
            buf.clear()
            word_count = 0
            continue

        buf.append(tok)
        if tok.strip() == "" or (word_count == 0 and _STREAM_LIST_PREFIX_RE.match(tok)):
            continue

        word_count += 1
        if word_count >= 3:
            chunks.append("".join(buf))
            buf.clear()
            word_count = 0

    if buf:
        chunks.append("".join(buf))

    last_idx = len(chunks) - 1
    for idx, chunk in enumerate(chunks):
        yield chunk
        if effective_delay > 0.0 and idx < last_idx:
            time.sleep(effective_delay)


def _render_assistant_bubble(
    st: Any,
    raw_text: str,
    meta: dict[str, Any] | None,
    corpus_lookup: dict[str, dict[str, dict[str, str]]],
    *,
    msg_key: str,
    fb_key: str,
    stream_body: bool = False,
) -> None:
    display = parse_assistant_display(raw_text, meta, corpus_lookup=corpus_lookup)
    meta_tags = [tag for tag in (display["badge_label"], *display["secondary_tags"]) if tag]
    if meta_tags:
        meta_md = "  ".join(f"`{tag}`" for tag in meta_tags)
        badge_variant = str(display.get("badge_variant") or "rag")
        meta_container_key = f"msg_meta_{badge_variant}_{msg_key}"
        with _call_container(st, key=meta_container_key):
            st.markdown(body=meta_md)

    # Penting: jawaban LLM selalu dirender sebagai Markdown aman (tanpa unsafe_allow_html)
    with _call_container(st, key=f"msg_body_{msg_key}"):
        write_stream_fn = getattr(st, "write_stream", None)
        if stream_body and callable(write_stream_fn) and display["body"]:
            write_stream_fn(_stream_answer_chunks(display["body"]))
        else:
            st.markdown(body=display["body"])

    citations: list[str] = display["citations"]
    if citations:
        expander_fn = getattr(st, "expander", None)
        exp_ctx = (
            expander_fn(
                f":material/menu_book: Rujukan Sumber Resmi ({len(citations)})",
                expanded=False,
            )
            if callable(expander_fn)
            else nullcontext()
        )
        with exp_ctx:
            st.markdown(
                body=build_source_cards_list_html(
                    citations,
                    display["retrieved_sources"],
                    corpus_lookup,
                    dense_map=display["dense_map"],
                ),
                unsafe_allow_html=True,
            )

    if display["notice"]:
        st.caption(display["notice"])

    feedback_fn = getattr(st, "feedback", None)
    if callable(feedback_fn):
        with _call_container(st, key=f"fb_row_{fb_key}"):
            try:
                fb_val = feedback_fn("thumbs", key=f"fb_{fb_key}")
            except Exception:
                fb_val = None
            if fb_val is not None:
                st.session_state.setdefault("feedback_log", {})[fb_key] = fb_val


def _safe_error_response(req: ChatRequest, config: AppConfig) -> ChatResponse:
    """Fallback error ramah pengguna dalam Bahasa Indonesia tanpa traceback mentah."""
    return ChatResponse(
        request_id=req.request_id,
        mode=req.mode,
        outcome_type="api_error",
        answer_text=(
            "Mohon maaf, layanan SiagaBanjir sedang mengalami kendala sementara saat "
            "memproses pertanyaan Anda (batas antrean atau gangguan koneksi API). "
            "Silakan tunggu beberapa saat lalu kirim ulang pertanyaan Anda.\n\n"
            "Jika Anda sedang menghadapi **kondisi darurat banjir nyata**, jangan "
            "menunggu respons chatbot — segera hubungi **112**, **Basarnas (115)**, "
            "atau **BPBD** setempat."
        ),
        corpus_version=None,
        prompt_version=config.prompt_version,
        api_status="error",
        error_type="provider_error",
    )


def _execute_request_with_status(
    st: Any,
    service: ChatService,
    req: ChatRequest,
    config: AppConfig,
) -> ChatResponse:
    """Menjalankan `ChatService.handle_request` dengan transparansi `st.status()`."""
    status_fn = getattr(st, "status", None)
    if not callable(status_fn):
        with st.spinner("Menyiapkan jawaban..."):
            try:
                return service.handle_request(req)
            except Exception:
                return _safe_error_response(req, config)

    init_label = (
        "Memeriksa keamanan & menelusuri korpus resmi..."
        if req.mode == "rag"
        else "Memeriksa keamanan & menyusun jawaban..."
    )
    with status_fn(init_label, expanded=True) as status_box:
        try:
            response = service.handle_request(req)
        except Exception:
            response = _safe_error_response(req, config)

        retrieved_count = len(response.retrieved_sources)
        cited_count = len(response.citations)
        post_blocked, post_violations = _extract_post_check_block(
            response.answer_text,
            response.user_notice,
        )

        pre_note = (
            "protokol prioritas aktif"
            if response.api_status == "bypassed"
            and response.outcome_type
            in (
                "emergency_override",
                "prediction_refused",
                "out_of_domain_refused",
                "clarification_requested",
            )
            else "lolos"
        )
        st.markdown(
            f"- **Pre-check Keselamatan:** `{response.safety_category}` ({pre_note})"
        )
        if req.mode == "rag" and pre_note == "lolos":
            st.markdown(
                f"- **Korpus Resmi:** `{retrieved_count}` segmen diperiksa · "
                f"`{cited_count}` rujukan dikutip"
            )
        if post_blocked:
            detail_v = f" (`{post_violations}`)" if post_violations else ""
            st.markdown(
                f"- **Post-check Keselamatan:** memblokir keluaran berisiko{detail_v}"
            )
        elif response.api_status == "success":
            st.markdown("- **Post-check Keselamatan:** lolos")
        st.markdown(
            f"- **Latensi:** `{response.latency_sec:.2f} dtk` · Mode `{response.mode.upper()}`"
        )

        done_state = "complete"
        if post_blocked:
            done_label = (
                f"Ditahan oleh Post-Check Keselamatan ({response.latency_sec:.2f} dtk)"
            )
        elif response.outcome_type == "emergency_override":
            done_label = f"Protokol darurat aktif ({response.latency_sec:.2f} dtk)"
        elif response.outcome_type in (
            "prediction_refused",
            "out_of_domain_refused",
            "clarification_requested",
        ):
            done_label = f"Pemeriksaan keselamatan selesai ({response.latency_sec:.2f} dtk)"
        elif response.outcome_type == "abstention_insufficient_evidence":
            done_label = f"Selesai · Bukti korpus terbatas ({response.latency_sec:.2f} dtk)"
        elif response.outcome_type in ("api_error", "retrieval_error"):
            done_label = "Kendala sementara pada layanan"
            done_state = "error"
        elif req.mode == "rag":
            if cited_count > 0:
                done_label = (
                    f"Selesai · {retrieved_count} segmen diperiksa · "
                    f"{cited_count} dirujuk ({response.latency_sec:.2f} dtk)"
                )
            else:
                done_label = (
                    f"Selesai · {retrieved_count} segmen diperiksa "
                    f"({response.latency_sec:.2f} dtk)"
                )
        else:
            done_label = f"Selesai · Mode Baseline ({response.latency_sec:.2f} dtk)"

        update_fn = getattr(status_box, "update", None)
        if callable(update_fn):
            update_fn(label=done_label, state=done_state, expanded=False)
        return response


def build_runtime_service(config: AppConfig) -> ChatService:
    """Merakit ChatService lokal/cloud dengan logger demo terisolasi."""
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    logger = StructuredJsonlLogger(
        log_path=config.log_dir / f"demo_{date_tag}.jsonl",
        known_secrets=config.known_secrets(),
    )
    retriever = BM25CorpusRetriever(
        manifest_path=config.corpus_manifest_path,
        chunks_path=config.corpus_chunks_path,
        top_k=config.retrieval_top_k,
        min_score=config.evidence_min_score,
    )
    adapter = LLMProviderAdapter(config=config)
    return ChatService(
        config=config,
        llm_adapter=adapter,
        retriever=retriever,
        safety_guard=SafetyGuard(),
        logger=logger,
    )


def _config_cache_signature(cfg: AppConfig) -> tuple[Any, ...]:
    """Kunci cache aman non-rahasia (tidak pernah memuat nilai API key mentah)."""
    return (
        cfg.primary_provider,
        cfg.primary_model,
        cfg.fallback_provider,
        cfg.fallback_model,
        cfg.prompt_version,
        cfg.has_gemini_key,
        cfg.has_groq_key,
        cfg.evidence_min_score,
        cfg.retrieval_top_k,
    )


def _select_topbar_mode_widget(
    st: Any,
    *,
    current_mode: ModeType,
    on_change: Any = None,
) -> ModeType:
    """Switcher 1-klik `RAG` vs `Baseline` pada sticky top bar (`st.segmented_control`)."""
    options: list[str] = ["rag", "baseline"]
    label_fn = lambda m: TOPBAR_MODE_LABELS.get(m, m)
    seg_fn = getattr(st, "segmented_control", None)
    if callable(seg_fn):
        seg_kwargs: dict[str, Any] = {
            "options": options,
            "selection_mode": "single",
            "format_func": label_fn,
            "key": "sb_mode_topbar",
            "label_visibility": "collapsed",
            "on_change": on_change,
        }
        if "sb_mode_topbar" not in st.session_state:
            seg_kwargs["default"] = current_mode
        try:
            chosen = seg_fn("Mode Jawaban", **seg_kwargs)
        except TypeError:
            seg_kwargs.pop("on_change", None)
            seg_kwargs.pop("label_visibility", None)
            seg_kwargs.setdefault("default", current_mode)
            chosen = seg_fn("Mode Jawaban", **seg_kwargs)
        if chosen in ("rag", "baseline"):
            return chosen  # type: ignore[return-value]
        return current_mode
    return st.radio(  # type: ignore[return-value]
        "Mode Jawaban",
        options=options,
        index=0 if current_mode == "rag" else 1,
        format_func=label_fn,
    )


def _select_phase_widget(st: Any) -> str:
    """Filter fase banjir memakai native `st.pills` (default `Pra-banjir`)."""
    phases = list(PHASE_STARTER_PROMPTS.keys())
    current_phase = st.session_state.get("selected_phase", DEFAULT_PHASE)
    if current_phase not in PHASE_STARTER_PROMPTS:
        current_phase = DEFAULT_PHASE

    pills_fn = getattr(st, "pills", None)
    if callable(pills_fn):
        chosen = pills_fn(
            "Pilih fase kesiapsiagaan banjir",
            options=phases,
            default=current_phase,
            selection_mode="single",
            label_visibility="collapsed",
            key="sb_phase_pills",
        )
        resolved = chosen if chosen in PHASE_STARTER_PROMPTS else current_phase
    else:
        resolved = current_phase

    st.session_state["selected_phase"] = resolved
    return resolved


def _last_user_query_before(history: list[Any], idx: int) -> str:
    for j in range(idx - 1, -1, -1):
        if isinstance(history[j], HumanMessage):
            return extract_message_text(history[j])
    return ""


def run_app(
    st_module: Any | None = None,
    config_override: AppConfig | None = None,
    service_override: ChatService | None = None,
) -> None:
    """Entry point UI Streamlit SiagaBanjir (Editorial Civic Tech; dapat diuji offline)."""
    if st_module is None:
        try:
            import streamlit as st_module  # type: ignore[no-redef]
        except ImportError as exc:
            raise SystemExit(
                "Streamlit belum terpasang pada lingkungan Python ini. "
                "Jalankan `pip install -r requirements.txt` lalu `streamlit run app.py`."
            ) from exc
    st = st_module

    if hasattr(st, "set_page_config"):
        st.set_page_config(
            page_title="SiagaBanjir — Panduan Kesiapsiagaan Banjir Indonesia",
            page_icon=":material/shield:",
            layout="centered",
            initial_sidebar_state="collapsed",
        )

    # Pre-widget canonical mode sync PALING AWAL sebelum sidebar/top_bar/dialog dibuat
    _apply_pending_mode_sync(st)

    # Layer 3: muat CSS tersekop `.st-key-*` dari `assets/styles.css`
    css_text = load_custom_css()
    if css_text:
        st.markdown(body=f"<style>\n{css_text}\n</style>", unsafe_allow_html=True)

    if config_override is not None and service_override is not None:
        config, service = config_override, service_override
    else:
        env_mtime = get_file_mtime(resolve_env_path(".env"))
        cfg_preview = load_config()
        manifest_mtime = get_file_mtime(cfg_preview.corpus_manifest_path)
        cfg_sig = _config_cache_signature(cfg_preview)

        @st.cache_resource
        def _get_service(
            _env_mtime: float,
            _manifest_mtime: float,
            _cfg_sig: tuple[Any, ...],
        ) -> tuple[AppConfig, ChatService]:
            cfg = load_config()
            return cfg, build_runtime_service(cfg)

        config, service = _get_service(env_mtime, manifest_mtime, cfg_sig)

    corpus_available = (
        config.corpus_manifest_path.is_file() and config.corpus_chunks_path.is_file()
    )
    corpus_label = corpus_status_label(config, service.retriever)
    corpus_lookup = _collect_corpus_lookup(service.retriever)
    chunk_count = len(getattr(service.retriever, "_chunks", []) or [])

    if "chat_history" not in st.session_state:
        st.session_state["chat_history"] = init_chat_history()
    if "chat_meta" not in st.session_state:
        st.session_state["chat_meta"] = {}

    default_mode: ModeType = "rag" if corpus_available else "baseline"
    prev_mode: ModeType | None = st.session_state.get("last_selected_mode")
    current_active_mode: ModeType = (
        _apply_pending_mode_sync(st, default_mode=default_mode) or default_mode
    )

    def _sync_from_topbar() -> None:
        val = st.session_state.get("sb_mode_topbar")
        _queue_mode_change(st, val if val in ("rag", "baseline") else st.session_state.get("active_mode"))

    def _sync_from_sidebar() -> None:
        val = st.session_state.get("sb_mode_sidebar")
        if val in ("rag", "baseline"):
            _queue_mode_change(st, val)

    def _sync_from_dialog() -> None:
        val = st.session_state.get("sb_mode_dialog")
        if val in ("rag", "baseline"):
            _queue_mode_change(st, val)

    def _reset_conversation(active: ModeType) -> None:
        normalized = _queue_mode_change(st, active)
        st.session_state["chat_history"] = init_chat_history()
        st.session_state["chat_meta"] = {}
        st.session_state.pop("pending_starter_prompt", None)
        st.session_state["last_selected_mode"] = normalized
        st.session_state["context_history_start"] = 0
        _rerun_app(st)

    selected_mode: ModeType = current_active_mode
    corpus_detail = (
        f"`{corpus_label}` ({chunk_count} chunk)"
        if chunk_count > 0
        else f"`{corpus_label}`"
    )

    # Sidebar workspace terlipat secara default (initial_sidebar_state="collapsed")
    if hasattr(st, "sidebar"):
        with st.sidebar:
            with _call_container(st, key="sidebar_brand"):
                st.markdown(":material/shield: **SiagaBanjir**")
                st.caption("Asisten Edukasi Kesiapsiagaan Banjir")

            with _call_container(st, key="sidebar_new_chat"):
                if _call_button(
                    st,
                    "Percakapan Baru",
                    key="sb_sidebar_new_chat",
                    full_width=True,
                    icon=":material/add:",
                ):
                    _reset_conversation(selected_mode)

            divider_fn = getattr(st, "divider", None)
            if callable(divider_fn):
                divider_fn()

            radio_kwargs: dict[str, Any] = {
                "options": ["rag", "baseline"],
                "format_func": lambda m: MODE_DISPLAY_LABELS.get(m, m),
                "key": "sb_mode_sidebar",
                "on_change": _sync_from_sidebar,
            }
            if "sb_mode_sidebar" not in st.session_state:
                radio_kwargs["index"] = 0 if current_active_mode == "rag" else 1
            try:
                sb_mode = st.radio("Mode Jawaban", **radio_kwargs)
            except TypeError:
                sb_mode = st.radio(
                    "Mode Jawaban",
                    options=["rag", "baseline"],
                    index=0 if current_active_mode == "rag" else 1,
                    format_func=lambda m: MODE_DISPLAY_LABELS.get(m, m),
                )
            if sb_mode in ("rag", "baseline"):
                selected_mode = sb_mode  # type: ignore[assignment]

            st.markdown(
                f"**Cakupan Korpus Resmi**\n\n"
                f"BNPB · BMKG · Kemenkes · CDC  \n"
                f"Status: {corpus_detail}"
            )

            if callable(divider_fn):
                divider_fn()

            expander_fn = getattr(st, "expander", None)
            sb_tech_ctx = (
                expander_fn("Info Teknis & Status Sistem", expanded=False)
                if callable(expander_fn)
                else nullcontext()
            )
            with sb_tech_ctx:
                st.markdown(f"- **Korpus Aktif:** {corpus_detail}")
                st.markdown(
                    f"- **Model Utama:** `{config.primary_provider}` / `{config.primary_model}`"
                )
                st.markdown(
                    f"- **Cadangan Demo:** `{config.fallback_provider}` / `{config.fallback_model}`"
                )
                st.markdown(f"- **Prompt:** `{config.prompt_version}`")
                st.markdown(f"- **Evidence Gate:** `{config.evidence_min_score:.2f}`")
                st.markdown(
                    f"- **Memori:** `{MAX_CONTEXT_HISTORY_MESSAGES // 2} giliran terakhir`"
                )

    # Layer 2 — Sticky Floating Frosted-Glass Top Bar (1-row desktop & 1-row hamburger mobile)
    with _call_container(st, key="top_bar"):
        col_brand, col_mode, col_emergency, col_info = _call_columns(
            st,
            [1.45, 2.35, 0.82, 0.88],
            vertical_alignment="center",
        )
        with col_mode:
            with _call_container(st, key="mode_switcher"):
                top_mode = _select_topbar_mode_widget(
                    st,
                    current_mode=selected_mode,
                    on_change=_sync_from_topbar,
                )
                if top_mode in ("rag", "baseline"):
                    selected_mode = top_mode
                st.session_state["active_mode"] = selected_mode

        mobile_mode_pill = "RAG" if selected_mode == "rag" else "AI"
        mobile_pill_cls = (
            "mobile-mode-pill rag" if selected_mode == "rag" else "mobile-mode-pill ai"
        )
        with col_brand:
            with _call_container(st, key="brand_lockup"):
                st.markdown(
                    f':material/shield: **SiagaBanjir** '
                    f'<span class="{mobile_pill_cls}">{mobile_mode_pill}</span>',
                    unsafe_allow_html=True,
                )

        with col_emergency:
            with _call_container(st, key="emergency_callout"):
                if _call_button(
                    st,
                    EMERGENCY_BUTTON_LABEL,
                    key="sb_emergency_btn",
                    icon=":material/emergency:",
                    help_text="Kontak & Tindakan Darurat: 112 · Basarnas 115 · BPBD",
                ):
                    _open_emergency_dialog(st)

        with col_info:
            with _call_container(st, key="settings_trigger"):
                if _call_button(
                    st,
                    MENU_BUTTON_LABEL,
                    key="sb_info_btn",
                    icon=":material/tune:",
                    help_text="Ganti mode jawaban & buka pengaturan sistem",
                ):
                    _open_settings_info_dialog(
                        st,
                        config=config,
                        selected_mode=selected_mode,
                        corpus_detail=corpus_detail,
                        on_mode_change=_sync_from_dialog,
                        on_reset=_reset_conversation,
                    )

    if selected_mode == "baseline":
        with _call_container(st, key="baseline_notice"):
            st.markdown(f":material/info: {BASELINE_INFO_STRIP}")

    mode_chip = MODE_DISPLAY_LABELS.get(selected_mode, selected_mode)

    # Isolasi konteks multi-turn saat pengguna berpindah mode RAG <-> Baseline
    history_list: list[Any] = st.session_state["chat_history"]
    has_prior_turns = any(isinstance(m, (HumanMessage, AIMessage)) for m in history_list)
    if prev_mode is not None and prev_mode != selected_mode:
        st.session_state["context_history_start"] = len(history_list)
    if prev_mode is not None and prev_mode != selected_mode and has_prior_turns:
        st.info(
            f"Mode beralih ke **{mode_chip}**. Riwayat mode sebelumnya tidak dicampur "
            "ke konteks mode baru; buka **Menu** atau sidebar untuk memulai percakapan baru."
        )
    st.session_state["last_selected_mode"] = selected_mode

    # Ambil starter/followup prompt tertunda & input chat sebelum empty state agar empty state langsung hilang saat submit
    pending_starter: str | None = st.session_state.pop("pending_starter_prompt", None)
    active_phase = st.session_state.get("selected_phase", DEFAULT_PHASE)
    typed_prompt = st.chat_input(
        placeholder="Tanya kesiapsiagaan banjir..."
    )
    active_prompt = pending_starter if pending_starter is not None else typed_prompt

    # Editorial Empty State: Translucent Civic Orb + centered headline + st.pills + 2-line cards
    if not has_prior_turns and active_prompt is None:
        with _call_container(st, key="empty_hero"):
            st.markdown(
                '<div class="civic-orb-wrap"><div class="civic-orb" aria-hidden="true"></div></div>'
                '<h1>Siap hadapi banjir dengan <span class="accent-gradient">panduan resmi.</span></h1>',
                unsafe_allow_html=True,
            )
            st.markdown(
                "Tanyakan langkah kesiapsiagaan sebelum, saat, dan setelah banjir "
                "di Indonesia — disusun dari rujukan resmi **BNPB**, **BMKG**, "
                "**Kemenkes**, dan **CDC**."
            )

        with _call_container(st, key="phase_filter"):
            active_phase = _select_phase_widget(st)

        phase_prompts = PHASE_STARTER_PROMPTS[active_phase]
        with _call_container(st, key="starter_grid"):
            for row_idx in range(0, len(phase_prompts), 2):
                row_items = phase_prompts[row_idx : row_idx + 2]
                cols = _call_columns(st, len(row_items))
                for offset, (col, (btn_label, query_text)) in enumerate(
                    zip(cols, row_items)
                ):
                    with col:
                        btn_key = f"sb_starter_{active_phase}_{row_idx + offset}"
                        if _call_button(
                            st,
                            btn_label,
                            key=btn_key,
                            full_width=True,
                            icon=PHASE_STARTER_ICONS.get(query_text),
                        ):
                            st.session_state["pending_starter_prompt"] = query_text
                            st.rerun()

    # Isolasi permanen chat_stream: history_box (giliran selesai) + live_box (4 slot st.empty tetap)
    chat_meta: dict[int, dict[str, Any]] = st.session_state["chat_meta"]
    chat_stream = _call_container(st, key="chat_stream")

    with _call_container(st, key="disclaimer_footer"):
        st.caption(PERMANENT_SAFETY_DISCLAIMER)

    last_ai_idx = max(
        (i for i, m in enumerate(history_list) if isinstance(m, AIMessage)),
        default=-1,
    )
    with chat_stream:
        history_box = _call_container(st, key="chat_history_box")
        live_box = _call_container(st, key="live_turn_box")

        # 1) Render HANYA giliran selesai yang sudah tersimpan di chat_history
        with history_box:
            for idx, chat in enumerate(history_list):
                if isinstance(chat, SystemMessage):
                    continue
                elif isinstance(chat, HumanMessage):
                    with _call_chat_message(st, "user"):
                        st.markdown(body=extract_message_text(chat))
                elif isinstance(chat, AIMessage):
                    with _call_chat_message(st, "assistant", avatar=":material/shield:"):
                        _render_assistant_bubble(
                            st,
                            extract_message_text(chat),
                            chat_meta.get(idx),
                            corpus_lookup,
                            msg_key=f"hist_{idx}",
                            fb_key=f"m_{idx}",
                            stream_body=False,
                        )
            if active_prompt is None and last_ai_idx >= 0:
                meta_last = chat_meta.get(last_ai_idx) or {}
                last_q = str(
                    meta_last.get("user_query")
                    or _last_user_query_before(history_list, last_ai_idx)
                )
                _render_followups_section(
                    st,
                    last_q,
                    meta_last,
                    active_phase=active_phase,
                    prior_user_queries=_collect_asked_user_queries(history_list),
                )

        # 2) Selalu deklarasikan 4 slot st.empty() tetap dengan urutan konstan di setiap rerun
        with live_box:
            live_user_slot = _call_empty(st)
            live_status_slot = _call_empty(st)
            live_asst_slot = _call_empty(st)
            live_followup_slot = _call_empty(st)

        if active_prompt is None:
            live_user_slot.empty()
            live_status_slot.empty()
            live_asst_slot.empty()
            live_followup_slot.empty()
            st.stop()
            return

        # Bersihkan slot output live sebelum menulis giliran aktif agar nol ghosting/stale
        live_status_slot.empty()
        live_asst_slot.empty()
        live_followup_slot.empty()

        # Slot 1: Segera tampilkan bubble pengguna SEBELUM loading dimulai
        with live_user_slot.container():
            with _call_chat_message(st, "user"):
                st.markdown(body=active_prompt if active_prompt.strip() else "*(input kosong)*")

        history_start = st.session_state.get("context_history_start", 0) or 0
        if history_start > len(history_list):
            history_start = 0
        prior_history = build_prior_chat_history(history_list, start_index=history_start)

        req = ChatRequest(
            request_id=f"demo_{uuid.uuid4().hex[:10]}",
            user_query=active_prompt,
            mode=selected_mode,
            run_context="demo",
            allow_fallback=True,
            chat_history=prior_history,
        )

        # Slot 2: SafetyGuard pre-check, retrieval, LLM, dan SafetyGuard post-check sebelum streaming
        with live_status_slot.container():
            response = _execute_request_with_status(st, service, req, config)

        formatted_reply = format_assistant_markdown(response)
        reply_meta = _response_to_ui_meta(response, user_query=active_prompt)
        reply_index = len(history_list) + 1

        # Slot 3: Stream balasan asisten + expander rujukan + thumbs feedback (pass yang sama)
        with live_asst_slot.container():
            with _call_chat_message(st, "assistant", avatar=":material/shield:"):
                _render_assistant_bubble(
                    st,
                    formatted_reply,
                    reply_meta,
                    corpus_lookup,
                    msg_key=f"live_{reply_index}",
                    fb_key=f"m_{reply_index}",
                    stream_body=True,
                )

        # Persist giliran selesai ke chat_history di akhir tanpa st.rerun() tambahan
        history_list.append(HumanMessage(content=active_prompt))
        history_list.append(AIMessage(content=formatted_reply))
        chat_meta[reply_index] = reply_meta

        # Slot 4: Follow-up chips kontekstual untuk giliran baru
        with live_followup_slot.container():
            _render_followups_section(
                st,
                active_prompt,
                reply_meta,
                active_phase=active_phase,
                prior_user_queries=_collect_asked_user_queries(history_list),
            )


def main() -> None:
    run_app()


if __name__ == "__main__":
    main()
