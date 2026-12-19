"""Antarmuka web Streamlit SiagaBanjir — Editorial Civic Tech (3-Layer Styling).

Menjalankan secara lokal:
    streamlit run app.py

Arsitektur 3 lapis:
1. Layer 1 (`.streamlit/config.toml`): palet warm paper (`#FAF9F6`), terracotta
   BNPB/SAR (`#C2410C`), tipografi `Plus Jakarta Sans` + `JetBrains Mono`.
2. Layer 2 (`app.py`): 100% widget native Streamlit (`st.container(key=...)`,
   `st.popover`, `st.segmented_control`, `st.pills`, `st.expander`,
   `st.chat_message`) dengan ikon Material Symbols tanpa OS emoji.
3. Layer 3 (`assets/styles.css`): aturan CSS tersekop `.st-key-*` untuk layout
   editorial, starter card penuh tanpa ellipsis, dan hierarki sitasi yang bersih.
"""

from __future__ import annotations

import re
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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

PERMANENT_SAFETY_DISCLAIMER = (
    "Prototipe edukasi kesiapsiagaan banjir — bukan sistem peringatan dini "
    "atau layanan darurat resmi."
)

DEFAULT_PHASE = "Pra-banjir"

# 3 fase × 4 starter prompt ringkas berbasis korpus resmi (label tombol, query aktual)
PHASE_STARTER_PROMPTS: dict[str, tuple[tuple[str, str], ...]] = {
    "Pra-banjir": (
        (
            ":material/inventory_2: Isi Tas Siaga Bencana untuk 3 hari (BNPB)",
            "Apa saja isi Tas Siaga Bencana untuk 3 hari?",
        ),
        (
            ":material/family_restroom: 7 komponen rencana darurat keluarga",
            "Apa saja 7 komponen rencana darurat keluarga untuk menghadapi banjir?",
        ),
        (
            ":material/landslide: Tanda awal tanah longsor menurut BMKG",
            "Apa tanda-tanda awal tanah longsor menurut BMKG?",
        ),
        (
            ":material/rainy: Langkah persiapan sebelum musim hujan (BNPB)",
            "Apa langkah persiapan utama sebelum musim hujan menurut BNPB?",
        ),
    ),
    "Saat banjir": (
        (
            ":material/directions_car: Prosedur aman mengemudi & melewati underpass",
            "Bagaimana prosedur aman saat mengemudi dan menghadapi underpass atau jalan tergenang saat banjir?",
        ),
        (
            ":material/local_fire_department: Bahaya bau gas bocor saat banjir",
            "Apa yang harus dilakukan jika mencium bau gas bocor saat banjir?",
        ),
        (
            ":material/bolt: Bolehkah menyalakan genset di garasi?",
            "Bolehkah menyalakan genset di garasi yang pintunya dibuka sedikit?",
        ),
        (
            ":material/flood: Mengapa dilarang berjalan di arus banjir?",
            "Mengapa kita dilarang berjalan atau menerobos arus banjir?",
        ),
    ),
    "Pascabanjir": (
        (
            ":material/water_drop: Cara merebus air keruh agar aman diminum",
            "Bagaimana cara merebus air keruh saat darurat banjir agar aman diminum?",
        ),
        (
            ":material/science: Takaran pemutih 5-9% untuk air & jamur",
            "Berapa takaran pemutih 5-9% untuk desinfeksi air dan membersihkan jamur pascabanjir?",
        ),
        (
            ":material/restaurant: Cara bersihkan kaleng makanan terkena banjir",
            "Bagaimana cara membersihkan kaleng makanan yang sempat terkena air banjir?",
        ),
        (
            ":material/medical_services: Gejala awal leptospirosis & Halo Kemenkes",
            "Apa gejala awal leptospirosis pascabanjir dan nomor layanan Halo Kemenkes?",
        ),
    ),
}

# Daftar query datar fase default (kompatibilitas pengujian & referensi cepat)
STARTER_PROMPTS: tuple[str, ...] = tuple(
    query for _, query in PHASE_STARTER_PROMPTS[DEFAULT_PHASE]
)

MAX_CONTEXT_HISTORY_MESSAGES = 6
_MODE_BADGE_RE = re.compile(r"^\s*\*\*\[Mode ([^\]]*)\]\*\*\s*", re.IGNORECASE)
_CITATIONS_BLOCK_RE = re.compile(
    r"\n*\*\*Rujukan Sumber Resmi:\*\*\s*\n((?:[ \t]*-[^\n]*(?:\n|$))+)",
    re.IGNORECASE,
)
_TRAILING_ITALIC_NOTICE_RE = re.compile(r"\n+\*([^*\n]+)\*\s*$")
_URL_RE = re.compile(r"(https?://[^\s)\]>]+)")
_SOURCE_TAG_PREFIX_RE = re.compile(r"^(\[SUMBER\s+\d+\])\s*", re.IGNORECASE)
_INLINE_SUMBER_RE = re.compile(
    r"\[SUMBER\s+(\d+(?:\s*(?:,|dan|&)\s*(?:SUMBER\s+)?\d+)*)\]",
    re.IGNORECASE,
)


def format_inline_citations_for_display(text: str) -> str:
    """Memformat penanda inline `[SUMBER 1]` / `[SUMBER 1, 2]` menjadi `` `[1]` `` / `` `[1, 2]` `` (lapisan tampilan saja)."""

    def _repl(match: re.Match[str]) -> str:
        nums = re.findall(r"\d+", match.group(1))
        return f"`[{', '.join(nums)}]`" if nums else match.group(0)

    return _INLINE_SUMBER_RE.sub(_repl, text or "")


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


def _response_to_ui_meta(response: ChatResponse) -> dict[str, Any]:
    return {
        "mode": response.mode,
        "outcome_type": response.outcome_type,
        "citations": list(response.citations),
        "retrieved_sources": list(response.retrieved_sources),
        "fallback_used": bool(response.fallback_used),
        "user_notice": response.user_notice,
        "error_type": response.error_type,
    }


def _collect_source_url_lookup(
    retriever: BM25CorpusRetriever | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Membangun indeks URL resmi (per source_id dan teks sitasi) dari korpus termuat."""
    by_source_id: dict[str, str] = {}
    by_citation: dict[str, str] = {}
    if retriever is None:
        return by_source_id, by_citation
    chunks = getattr(retriever, "_chunks", None)
    if not isinstance(chunks, list):
        return by_source_id, by_citation
    for chunk in chunks:
        md = getattr(chunk, "metadata", None)
        if not isinstance(md, dict):
            continue
        url = md.get("source_url")
        if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
            continue
        clean_url = url.strip()
        src_id = md.get("source_id")
        if isinstance(src_id, str) and src_id.strip():
            by_source_id[src_id.strip()] = clean_url
        cite_txt = md.get("citation_text")
        if isinstance(cite_txt, str) and cite_txt.strip():
            by_citation[cite_txt.strip()] = clean_url
    return by_source_id, by_citation


def _format_citation_item(
    citation: str,
    retrieved_sources: list[dict[str, Any]],
    url_by_source_id: dict[str, str],
    url_by_citation: dict[str, str],
) -> str:
    """Memformat satu butir rujukan dengan tag monospace instansi/chunk & tautan resmi."""
    text = citation.strip()
    source_tag: str | None = None
    body = text

    m_tag = _SOURCE_TAG_PREFIX_RE.match(text)
    if m_tag:
        source_tag = m_tag.group(1).upper()
        body = text[m_tag.end() :].strip()

    matched_url: str | None = url_by_citation.get(text) or url_by_citation.get(body)
    chunk_code: str | None = None
    if retrieved_sources:
        m_num = re.match(r"^\[SUMBER\s+(\d+)\]", text, flags=re.IGNORECASE)
        if m_num:
            idx = int(m_num.group(1)) - 1
            if 0 <= idx < len(retrieved_sources):
                src_info = retrieved_sources[idx]
                src_id = src_info.get("source_id")
                if isinstance(src_id, str) and src_id.strip():
                    chunk_code = src_id.strip()
                    if matched_url is None:
                        matched_url = url_by_source_id.get(chunk_code)

    if _URL_RE.search(body):
        body = _URL_RE.sub(r"[\1](\1)", body)
        url_suffix = ""
    elif matched_url:
        url_suffix = f" — [Buka sumber resmi]({matched_url})"
    else:
        url_suffix = ""

    prefix_parts: list[str] = []
    if source_tag:
        prefix_parts.append(f"`{source_tag}`")
    if chunk_code:
        prefix_parts.append(f"`{chunk_code}`")
    prefix = (" ".join(prefix_parts) + " ") if prefix_parts else ""
    return f"{prefix}{body}{url_suffix}"


def parse_assistant_display(
    raw_text: str,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Memisahkan tag metadata monospace, isi jawaban bersih, daftar sitasi, dan notice."""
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

    notice = meta_dict.get("user_notice")
    trailing_match = _TRAILING_ITALIC_NOTICE_RE.search(text)
    if trailing_match:
        candidate = trailing_match.group(1).strip()
        if notice and candidate == str(notice).strip():
            text = text[: trailing_match.start()].strip()
        elif not notice and ("cadangan" in candidate.lower() or "mode" in candidate.lower()):
            notice = candidate
            text = text[: trailing_match.start()].strip()

    outcome_type = meta_dict.get("outcome_type")
    fallback_used = bool(meta_dict.get("fallback_used", False))

    if outcome_type == "emergency_override":
        badge_label = "PROTOKOL DARURAT"
        badge_variant = "emergency"
    elif inferred_mode == "baseline":
        badge_label = "BASELINE"
        badge_variant = "baseline"
    else:
        badge_label = "RAG · KORPUS RESMI"
        badge_variant = "rag"

    secondary_tags: list[str] = []
    if outcome_type in ("prediction_refused", "out_of_domain_refused"):
        secondary_tags.append("DI LUAR CAKUPAN")
    elif outcome_type == "clarification_requested":
        secondary_tags.append("KLARIFIKASI")
    elif outcome_type == "abstention_insufficient_evidence":
        secondary_tags.append("BUKTI TERBATAS")
    if fallback_used:
        secondary_tags.append("FALLBACK DEMO")

    return {
        "badge_label": badge_label,
        "badge_variant": badge_variant,
        "secondary_tags": secondary_tags,
        "body": format_inline_citations_for_display(text),
        "citations": citations,
        "retrieved_sources": list(meta_dict.get("retrieved_sources") or []),
        "notice": notice,
    }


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


def _call_chat_message(st: Any, role: str, *, avatar: str):
    try:
        return st.chat_message(name=role, avatar=avatar)
    except TypeError:
        return st.chat_message(name=role)


def _call_button(st: Any, label: str, *, key: str, full_width: bool = False) -> bool:
    """Memanggil `st.button` secara kompatibel baik pada Streamlit asli maupun mock test."""
    try:
        return bool(st.button(label, key=key, use_container_width=full_width))
    except TypeError:
        return bool(st.button(label))


def _render_assistant_bubble(
    st: Any,
    raw_text: str,
    meta: dict[str, Any] | None,
    url_by_source_id: dict[str, str],
    url_by_citation: dict[str, str],
    *,
    msg_key: str,
) -> None:
    display = parse_assistant_display(raw_text, meta)
    meta_tags = [display["badge_label"], *display["secondary_tags"]]
    meta_md = "  ".join(f"`{tag}`" for tag in meta_tags)
    meta_container_key = (
        f"msg_meta_emergency_{msg_key}"
        if display["badge_variant"] == "emergency"
        else f"msg_meta_{msg_key}"
    )
    with _call_container(st, key=meta_container_key):
        st.markdown(body=meta_md)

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
            formatted_lines = [
                "- "
                + _format_citation_item(
                    c,
                    display["retrieved_sources"],
                    url_by_source_id,
                    url_by_citation,
                )
                for c in citations
            ]
            st.markdown(body="\n".join(formatted_lines))

    if display["notice"]:
        st.caption(display["notice"])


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


def _select_mode_widget(
    st: Any,
    *,
    current_mode: ModeType,
    on_change: Any = None,
) -> ModeType:
    """Memilih mode RAG vs Baseline memakai `st.segmented_control` (fallback `st.radio`)."""
    options: list[str] = ["rag", "baseline"]
    label_fn = lambda m: (
        "RAG (Korpus Resmi)" if m == "rag" else "Baseline (Tanpa Retrieval)"
    )
    seg_fn = getattr(st, "segmented_control", None)
    if callable(seg_fn):
        try:
            chosen = seg_fn(
                "Mode Jawaban",
                options=options,
                default=current_mode,
                selection_mode="single",
                format_func=label_fn,
                key="sb_mode_popover",
                on_change=on_change,
            )
        except TypeError:
            chosen = seg_fn(
                "Mode Jawaban",
                options=options,
                default=current_mode,
                selection_mode="single",
                format_func=label_fn,
                key="sb_mode_popover",
            )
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
    url_by_source_id, url_by_citation = _collect_source_url_lookup(service.retriever)
    chunk_count = len(getattr(service.retriever, "_chunks", []) or [])

    if "chat_history" not in st.session_state:
        st.session_state["chat_history"] = init_chat_history()
    if "chat_meta" not in st.session_state:
        st.session_state["chat_meta"] = {}

    default_mode: ModeType = "rag" if corpus_available else "baseline"
    prev_mode: ModeType | None = st.session_state.get("last_selected_mode")
    if "active_mode" not in st.session_state:
        st.session_state["active_mode"] = prev_mode or default_mode

    def _sync_from_popover() -> None:
        val = st.session_state.get("sb_mode_popover")
        if val in ("rag", "baseline"):
            st.session_state["active_mode"] = val
            st.session_state["sb_mode_sidebar"] = val

    def _sync_from_sidebar() -> None:
        val = st.session_state.get("sb_mode_sidebar")
        if val in ("rag", "baseline"):
            st.session_state["active_mode"] = val
            st.session_state["sb_mode_popover"] = val

    current_active_mode: ModeType = (
        st.session_state["active_mode"]
        if st.session_state.get("active_mode") in ("rag", "baseline")
        else default_mode
    )
    selected_mode: ModeType = current_active_mode

    # Sidebar tetap collapsed by default; hanya menyimpan panel teknis ringkas bila dibuka evaluator
    if hasattr(st, "sidebar"):
        with st.sidebar:
            st.caption("Panel Teknis (Terlipat)")
            try:
                sb_mode = st.radio(
                    "Mode Eksekusi",
                    options=["rag", "baseline"],
                    index=0 if current_active_mode == "rag" else 1,
                    format_func=lambda m: (
                        "RAG (Korpus Resmi)" if m == "rag" else "Baseline (Tanpa Retrieval)"
                    ),
                    key="sb_mode_sidebar",
                    on_change=_sync_from_sidebar,
                )
            except TypeError:
                sb_mode = st.radio(
                    "Mode Eksekusi",
                    options=["rag", "baseline"],
                    index=0 if current_active_mode == "rag" else 1,
                    format_func=lambda m: (
                        "RAG (Korpus Resmi)" if m == "rag" else "Baseline (Tanpa Retrieval)"
                    ),
                )
            if sb_mode in ("rag", "baseline"):
                selected_mode = sb_mode  # type: ignore[assignment]
            st.markdown(f"- **Korpus Aktif:** `{corpus_label}`")
            st.markdown(f"- **Prompt:** `{config.prompt_version}`")
            st.markdown(f"- **Evidence Gate:** `{config.evidence_min_score:.2f}`")

    # Layer 2 — Compact Top Bar (wordmark + darurat callout + popover Mode & Info)
    with _call_container(st, key="top_bar"):
        col_brand, col_emergency, col_settings = _call_columns(
            st,
            [2.0, 2.6, 1.5],
            vertical_alignment="center",
        )
        with col_settings:
            with _call_container(st, key="settings_trigger"):
                popover_fn = getattr(st, "popover", None)
                pop_ctx = (
                    popover_fn(":material/tune: Mode & Info")
                    if callable(popover_fn)
                    else nullcontext()
                )
                with pop_ctx:
                    pop_mode = _select_mode_widget(
                        st,
                        current_mode=selected_mode,
                        on_change=_sync_from_popover,
                    )
                    if pop_mode in ("rag", "baseline"):
                        selected_mode = pop_mode
                    st.session_state["active_mode"] = selected_mode
                    clear_clicked = _call_button(
                        st,
                        ":material/delete_sweep: Bersihkan Riwayat Chat",
                        key="sb_clear_history",
                        full_width=True,
                    )
                    if clear_clicked:
                        st.session_state["chat_history"] = init_chat_history()
                        st.session_state["chat_meta"] = {}
                        st.session_state.pop("pending_starter_prompt", None)
                        st.session_state["last_selected_mode"] = selected_mode
                        st.session_state["active_mode"] = selected_mode
                        st.session_state["context_history_start"] = 0
                        st.rerun()

                    divider_fn = getattr(st, "divider", None)
                    if callable(divider_fn):
                        divider_fn()

                    st.caption("Status & Konfigurasi Teknis")
                    corpus_detail = (
                        f"`{corpus_label}` ({chunk_count} chunk)"
                        if chunk_count > 0
                        else f"`{corpus_label}`"
                    )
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
                        require_corpus=(selected_mode == "rag")
                    )
                    if issues:
                        st.info(
                            "Catatan kesiapan:\n"
                            + "\n".join(f"- {item}" for item in issues)
                        )

        mode_chip = "RAG" if selected_mode == "rag" else "Baseline"
        with col_brand:
            with _call_container(st, key="brand_lockup"):
                st.markdown(f":material/shield: **SiagaBanjir** `{mode_chip}`")

        with col_emergency:
            with _call_container(st, key="emergency_callout"):
                st.markdown(
                    ":material/emergency: **Darurat:** 112 · Basarnas 115 · BPBD"
                )

    # Isolasi konteks multi-turn saat pengguna berpindah mode RAG <-> Baseline
    has_prior_turns = any(
        isinstance(m, (HumanMessage, AIMessage)) for m in st.session_state["chat_history"]
    )
    if prev_mode is not None and prev_mode != selected_mode:
        st.session_state["context_history_start"] = len(st.session_state["chat_history"])
    if prev_mode is not None and prev_mode != selected_mode and has_prior_turns:
        st.info(
            f"Mode beralih ke **{mode_chip}**. Riwayat mode sebelumnya tidak dicampur "
            "ke konteks mode baru; buka **Mode & Info** bila ingin membersihkan riwayat."
        )
    st.session_state["last_selected_mode"] = selected_mode

    # Ambil starter prompt yang diklik sebelum render (mencegah duplikasi pada rerun)
    pending_starter: str | None = st.session_state.pop("pending_starter_prompt", None)

    # Editorial Empty State: tipografi terbuka + st.pills fase + 4 starter card 2x2
    if not has_prior_turns and pending_starter is None:
        with _call_container(st, key="empty_hero"):
            st.markdown(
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
                        ):
                            st.session_state["pending_starter_prompt"] = query_text
                            st.rerun()

    # Chat Stream tunggal: seluruh riwayat lama & giliran baru dirender kronologis di sini
    chat_meta: dict[int, dict[str, Any]] = st.session_state["chat_meta"]
    chat_stream = _call_container(st, key="chat_stream")
    with chat_stream:
        for idx, chat in enumerate(st.session_state["chat_history"]):
            if isinstance(chat, SystemMessage):
                continue
            elif isinstance(chat, HumanMessage):
                with _call_chat_message(st, "user", avatar=":material/person:"):
                    st.markdown(body=extract_message_text(chat))
            elif isinstance(chat, AIMessage):
                with _call_chat_message(st, "assistant", avatar=":material/shield:"):
                    _render_assistant_bubble(
                        st,
                        extract_message_text(chat),
                        chat_meta.get(idx),
                        url_by_source_id,
                        url_by_citation,
                        msg_key=f"hist_{idx}",
                    )

    # Satu caption disclaimer ringkas tepat di bawah chat_stream (di atas kolom input, tidak pernah di antara giliran)
    with _call_container(st, key="disclaimer_footer"):
        st.caption(PERMANENT_SAFETY_DISCLAIMER)

    # Terima input dari chat box atau starter prompt tertunda
    typed_prompt = st.chat_input(
        placeholder="Tanyakan persiapan sebelum, saat, atau setelah banjir di Indonesia..."
    )
    user_prompt = pending_starter if pending_starter is not None else typed_prompt
    if user_prompt is None:
        st.stop()
        return

    with chat_stream:
        with _call_chat_message(st, "user", avatar=":material/person:"):
            st.markdown(body=user_prompt if user_prompt.strip() else "*(input kosong)*")

        history_start = st.session_state.get("context_history_start", 0) or 0
        if history_start > len(st.session_state["chat_history"]):
            history_start = 0
        prior_history = build_prior_chat_history(
            st.session_state["chat_history"], start_index=history_start
        )

        st.session_state["chat_history"].append(HumanMessage(content=user_prompt))

        req = ChatRequest(
            request_id=f"demo_{uuid.uuid4().hex[:10]}",
            user_query=user_prompt,
            mode=selected_mode,
            run_context="demo",
            allow_fallback=True,
            chat_history=prior_history,
        )
        with st.spinner("Menyiapkan jawaban..."):
            try:
                response = service.handle_request(req)
            except Exception:
                response = _safe_error_response(req, config)

        formatted_reply = format_assistant_markdown(response)
        reply_meta = _response_to_ui_meta(response)
        reply_index = len(st.session_state["chat_history"])
        st.session_state["chat_history"].append(AIMessage(content=formatted_reply))
        st.session_state["chat_meta"][reply_index] = reply_meta

        with _call_chat_message(st, "assistant", avatar=":material/shield:"):
            _render_assistant_bubble(
                st,
                formatted_reply,
                reply_meta,
                url_by_source_id,
                url_by_citation,
                msg_key=f"live_{reply_index}",
            )


def main() -> None:
    run_app()


if __name__ == "__main__":
    main()
