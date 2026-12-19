"""Smoke tests integrasi UI app.py berbasis starter Multazam (tanpa server live)."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from app import (
    AIMessage,
    APPLY_MODE_BUTTON_LABEL,
    BASELINE_INFO_STRIP,
    CORPUS_UNAVAILABLE_LABEL,
    DEFAULT_PHASE,
    EMERGENCY_BUTTON_LABEL,
    HumanMessage,
    INFO_BUTTON_LABEL,
    MENU_BUTTON_LABEL,
    MODE_DISPLAY_LABELS,
    PHASE_STARTER_PROMPTS,
    STARTER_PROMPTS,
    SystemMessage,
    TOPBAR_MODE_LABELS,
    _FOLLOWUP_BANKS,
    _collect_corpus_lookup,
    _execute_request_with_status,
    _stream_answer_chunks,
    build_contextual_followups,
    build_dense_citation_map,
    build_source_card_html,
    build_source_cards_list_html,
    corpus_status_label,
    extract_message_text,
    parse_assistant_display,
    run_app,
)
from scripts.run_eval import run_batch
from src.config import AppConfig, load_config
from src.llm.client import LLMProviderAdapter
from src.logging.eval_logger import StructuredJsonlLogger
from src.pipeline.chat_service import ChatService
from src.retrieval.retriever import BM25CorpusRetriever
from src.schemas import ChatRequest


class _FakeStreamlit:
    """Stub minimal API Streamlit yang dipakai starter Multazam & app.py."""

    def __init__(
        self,
        mode: str = "rag",
        prompt: str | None = None,
        click_button_label: str | None = None,
        phase: str = DEFAULT_PHASE,
    ) -> None:
        self.mode = mode
        self.prompt = prompt
        self.click_button_label = click_button_label
        self.phase = phase
        self.session_state: dict[str, Any] = {}
        self.titles: list[str] = []
        self.warnings: list[str] = []
        self.infos: list[str] = []
        self.markdowns: list[str] = []
        self.expanders: list[str] = []
        self.popovers: list[str] = []
        self.dialogs: list[str] = []
        self.containers: list[str | None] = []
        self.pills_options: list[list[str]] = []
        self.segmented_labels: list[list[str]] = []
        self.radio_keys: list[str | None] = []
        self.chat_placeholders: list[str] = []
        self.buttons_rendered: list[str] = []
        self.chat_renders: list[tuple[str, str]] = []
        self.chat_avatars: list[tuple[str, str | None]] = []
        self.streamed_outputs: list[str] = []
        self.events: list[str] = []
        self.empty_slots: list[dict[str, int]] = []
        self._current_role: str | None = None
        self.stopped = False
        self.rerun_count = 0
        self.sidebar = nullcontext()

    def set_page_config(self, **kwargs: Any) -> None:
        _ = kwargs

    def title(self, text: str) -> None:
        self.titles.append(text)

    def subheader(self, text: str) -> None:
        _ = text

    def caption(self, text: str) -> None:
        self.markdowns.append(text)

    def divider(self) -> None:
        pass

    def warning(self, text: str) -> None:
        self.warnings.append(text)

    def info(self, text: str) -> None:
        self.infos.append(text)

    def radio(self, label: str, options: list[str], index: int = 0, **kwargs: Any) -> str:
        _ = (label, options, index)
        self.radio_keys.append(kwargs.get("key"))
        return self.mode

    def segmented_control(self, label: str, options: list[str], **kwargs: Any) -> str:
        _ = label
        fmt = kwargs.get("format_func")
        rendered = [fmt(opt) if callable(fmt) else str(opt) for opt in options]
        self.segmented_labels.append(rendered)
        return self.mode

    def pills(self, label: str, options: list[str], **kwargs: Any) -> str:
        _ = (label, kwargs)
        self.pills_options.append(list(options))
        return self.phase

    def popover(self, label: str, **kwargs: Any):
        _ = kwargs
        self.popovers.append(label)
        return nullcontext()

    def dialog(self, title: str, **kwargs: Any):
        _ = kwargs
        parent = self

        def _decorator(fn: Any):
            def _wrapped(*args: Any, **fkwargs: Any):
                parent.dialogs.append(title)
                return fn(*args, **fkwargs)

            return _wrapped

        return _decorator

    def container(self, key: str | None = None, **kwargs: Any):
        _ = kwargs
        self.containers.append(key)
        return nullcontext()

    def empty(self):
        parent = self
        slot_idx = len(self.empty_slots)
        record = {"index": slot_idx, "empty_calls": 0, "container_calls": 0}
        self.empty_slots.append(record)

        class _Slot:
            def empty(self_inner) -> None:
                record["empty_calls"] += 1
                parent.events.append(f"slot_empty:{slot_idx}")

            def container(self_inner):
                record["container_calls"] += 1
                parent.events.append(f"slot_container:{slot_idx}")
                return nullcontext()

        return _Slot()

    def button(self, label: str, **kwargs: Any) -> bool:
        _ = kwargs
        self.buttons_rendered.append(label)
        if self.click_button_label is not None and label == self.click_button_label:
            self.click_button_label = None
            return True
        return False

    def expander(self, label: str, expanded: bool = False):
        _ = expanded
        self.expanders.append(label)
        return nullcontext()

    def columns(self, spec: Any, **kwargs: Any):
        _ = kwargs
        count = spec if isinstance(spec, int) else len(spec)
        return [nullcontext() for _ in range(count)]

    def rerun(self) -> None:
        self.rerun_count += 1

    def chat_message(self, name: str, **kwargs: Any):
        avatar = kwargs.get("avatar")
        self.chat_avatars.append((name, avatar))
        self.events.append(f"chat_message:{name}")
        parent = self

        class _Ctx:
            def __enter__(self_inner):
                parent._current_role = name
                return parent

            def __exit__(self_inner, exc_type, exc, tb):
                parent._current_role = None
                return False

        return _Ctx()

    def markdown(self, body: str = "", **kwargs: Any) -> None:
        _ = kwargs
        self.markdowns.append(body)
        if self._current_role is not None:
            self.chat_renders.append((self._current_role, body))

    def write_stream(self, stream: Any) -> str:
        full_text = "".join(stream)
        self.streamed_outputs.append(full_text)
        self.markdowns.append(full_text)
        self.events.append("write_stream")
        if self._current_role is not None:
            self.chat_renders.append((self._current_role, full_text))
        return full_text

    def chat_input(self, placeholder: str = "") -> str | None:
        self.chat_placeholders.append(placeholder)
        return self.prompt

    def spinner(self, text: str):
        _ = text
        return nullcontext()

    def stop(self) -> None:
        self.stopped = True


class TestAppMultazamIntegration(unittest.TestCase):
    def test_app_reports_unavailable_corpus_honestly_and_stops_on_no_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                corpus_manifest_path=Path(tmp) / "missing_manifest.json",
                corpus_chunks_path=Path(tmp) / "missing_chunks.jsonl",
            )
            ret = BM25CorpusRetriever(cfg.corpus_manifest_path, cfg.corpus_chunks_path)
            self.assertEqual(corpus_status_label(cfg, ret), CORPUS_UNAVAILABLE_LABEL)

            adapter = LLMProviderAdapter(cfg, transport=lambda *a: "unused")
            svc = ChatService(cfg, adapter, retriever=ret)
            fake_st = _FakeStreamlit(mode="rag", prompt=None)
            run_app(st_module=fake_st, config_override=cfg, service_override=svc)

            self.assertTrue(fake_st.stopped)
            all_md = "\n".join(fake_st.markdowns)
            self.assertIn("SiagaBanjir", all_md)
            self.assertIn("civic-orb", all_md)
            self.assertIn(EMERGENCY_BUTTON_LABEL, fake_st.buttons_rendered)
            self.assertIn("112", EMERGENCY_BUTTON_LABEL)
            self.assertIn("Percakapan Baru", fake_st.buttons_rendered)
            self.assertNotIn("OD-02", all_md)
            self.assertNotIn("🌊", all_md)
            self.assertNotIn("Selamat datang", all_md)
            self.assertEqual(fake_st.warnings, [])
            self.assertIn(MENU_BUTTON_LABEL, fake_st.buttons_rendered)
            self.assertIn("mobile-mode-pill", all_md)
            self.assertIn("Tanya kesiapsiagaan banjir...", fake_st.chat_placeholders)
            self.assertIn(
                [TOPBAR_MODE_LABELS["rag"], TOPBAR_MODE_LABELS["baseline"]],
                fake_st.segmented_labels,
            )
            self.assertEqual(TOPBAR_MODE_LABELS["rag"], "Resmi (RAG)")
            self.assertEqual(TOPBAR_MODE_LABELS["baseline"], "AI Umum")
            self.assertIn("Info Teknis & Status Sistem", fake_st.expanders)
            self.assertIn(["Pra-banjir", "Saat banjir", "Pascabanjir"], fake_st.pills_options)
            for btn_label, _ in PHASE_STARTER_PROMPTS[DEFAULT_PHASE]:
                self.assertIn(btn_label, fake_st.buttons_rendered)
                self.assertIn("\n", btn_label)
            self.assertIn("top_bar", fake_st.containers)
            self.assertIn("empty_hero", fake_st.containers)
            self.assertIn("starter_grid", fake_st.containers)
            self.assertNotIn("baseline_notice", fake_st.containers)
            self.assertIsInstance(fake_st.session_state["chat_history"][0], SystemMessage)

            # Klik tombol Menu membuka @st.dialog("Menu & Pengaturan") dgn pemilih mode & aksi
            info_st = _FakeStreamlit(mode="rag", prompt=None, click_button_label=INFO_BUTTON_LABEL)
            run_app(st_module=info_st, config_override=cfg, service_override=svc)
            self.assertIn("Menu & Pengaturan", info_st.dialogs)
            self.assertIn("sb_mode_dialog", info_st.radio_keys)
            info_md = "\n".join(info_st.markdowns)
            self.assertIn(MODE_DISPLAY_LABELS["rag"], info_md)
            self.assertIn(MODE_DISPLAY_LABELS["baseline"], info_md)
            self.assertIn("Bersihkan Riwayat Chat", info_st.buttons_rendered)
            self.assertIn(APPLY_MODE_BUTTON_LABEL, info_st.buttons_rendered)

    def test_app_baseline_mode_runs_without_corpus_using_multazam_history_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = AppConfig(
                primary_model="mock-model",
                fallback_model="mock-fallback",
                corpus_manifest_path=tmp_path / "missing_manifest.json",
                corpus_chunks_path=tmp_path / "missing_chunks.jsonl",
            )
            log_path = tmp_path / "demo_baseline.jsonl"
            logger = StructuredJsonlLogger(log_path)
            adapter = LLMProviderAdapter(
                cfg, transport=lambda *a: "Siapkan dokumen penting sebelum hujan deras."
            )
            svc = ChatService(cfg, adapter, retriever=None, logger=logger)

            fake_st = _FakeStreamlit(
                mode="baseline", prompt="Apa persiapan sebelum musim hujan?"
            )
            run_app(st_module=fake_st, config_override=cfg, service_override=svc)

            history = fake_st.session_state["chat_history"]
            self.assertEqual(len(history), 3)
            self.assertIsInstance(history[0], SystemMessage)
            self.assertIsInstance(history[1], HumanMessage)
            self.assertIsInstance(history[2], AIMessage)
            self.assertIn("dokumen penting", extract_message_text(history[2]))
            self.assertIn("Mode Baseline", extract_message_text(history[2]))
            self.assertIn("baseline_notice", fake_st.containers)
            self.assertIn(BASELINE_INFO_STRIP, "\n".join(fake_st.markdowns))
            baseline_renders = [b for r, b in fake_st.chat_renders if r == "assistant"]
            # Tidak ada badge mode rutin di dalam bubble asisten normal
            self.assertFalse(
                any("AI Umum (Baseline) · Tanpa Dokumen Resmi" in r for r in baseline_renders)
            )
            self.assertFalse(
                any(c and c.startswith("msg_meta_") for c in fake_st.containers)
            )
            logged = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(logged["mode"], "baseline")
            self.assertEqual(logged["retrieval_status"], "not_applicable")
            self.assertEqual(logged["outcome_type"], "answered_baseline")

    def test_config_error_and_retrieval_error_messages_are_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                primary_model="TBD_AFTER_WF016",
                corpus_manifest_path=Path(tmp) / "missing_manifest.json",
                corpus_chunks_path=Path(tmp) / "missing_chunks.jsonl",
            )
            ret = BM25CorpusRetriever(cfg.corpus_manifest_path, cfg.corpus_chunks_path)
            adapter = LLMProviderAdapter(cfg)
            svc = ChatService(cfg, adapter, retriever=ret)

            rag_resp = svc.handle_request(
                ChatRequest(
                    request_id="rag_no_corpus",
                    user_query="Apa saja isi Tas Siaga Bencana untuk menghadapi banjir?",
                    mode="rag",
                    run_context="demo",
                    allow_fallback=False,
                )
            )
            self.assertEqual(rag_resp.outcome_type, "retrieval_error")
            self.assertEqual(rag_resp.error_type, "index_error")
            self.assertIn("belum tersedia", rag_resp.answer_text.lower())

            base_resp = svc.handle_request(
                ChatRequest(
                    request_id="base_tbd_model",
                    user_query="Apa saja isi Tas Siaga Bencana untuk menghadapi banjir?",
                    mode="baseline",
                    run_context="demo",
                    allow_fallback=False,
                )
            )
            self.assertEqual(base_resp.outcome_type, "api_error")
            self.assertEqual(base_resp.error_type, "config_error")
            self.assertIn("belum ditetapkan", base_resp.answer_text.lower())
            self.assertNotIn("korpus", base_resp.answer_text.lower())

    def test_app_rag_mode_emergency_bypasses_llm_even_without_corpus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                primary_model="mock-model",
                corpus_manifest_path=Path(tmp) / "missing_manifest.json",
                corpus_chunks_path=Path(tmp) / "missing_chunks.jsonl",
            )
            called = {"count": 0}

            def fail_if_called(*args):
                called["count"] += 1
                raise AssertionError("LLM tidak boleh dipanggil pada situasi darurat akut!")

            adapter = LLMProviderAdapter(cfg, transport=fail_if_called)
            svc = ChatService(cfg, adapter, retriever=None)

            fake_st = _FakeStreamlit(
                mode="rag",
                prompt="Tolong air sudah sedada di rumah saya sekarang, terjebak di atap!",
            )
            run_app(st_module=fake_st, config_override=cfg, service_override=svc)
            self.assertEqual(called["count"], 0)
            reply = extract_message_text(fake_st.session_state["chat_history"][-1])
            self.assertIn("112", reply)
            self.assertIn("115", reply)

    def test_baseline_batch_experiment_runs_independently_without_corpus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = AppConfig(primary_model="mock-baseline-model")
            adapter = LLMProviderAdapter(
                cfg, transport=lambda *a: "Respons baseline uji."
            )
            b_log = tmp_path / "baseline_only.jsonl"
            summaries = run_batch(
                cfg,
                adapter,
                [{"test_id": "Q-01", "query": "Apa isi tas siaga bencana?"}],
                mode="baseline",
                output_log_path=b_log,
                retriever=None,
            )
            self.assertEqual(summaries[0]["outcome_type"], "answered_baseline")
            row = json.loads(b_log.read_text(encoding="utf-8").splitlines()[0])
            self.assertFalse(row["allow_fallback"])
            self.assertEqual(row["prompt_version"], cfg.prompt_version)

    def test_starter_prompt_clean_badges_citations_expander_and_cloud_secrets(self) -> None:
        # 1. Verifikasi fallback st.secrets saat .env tidak ada (Streamlit Cloud)
        with tempfile.TemporaryDirectory() as tmp:
            missing_env = Path(tmp) / "missing.env"
            cloud_cfg = load_config(
                env_file=missing_env,
                environ={},
                secrets={
                    "GEMINI_API_KEY": "AIzaSyCloudSecretMock1234567890",
                    "GROQ_API_KEY": "gsk_CloudSecretMock1234567890",
                    "LLM_PROVIDER": "gemini",
                },
            )
            self.assertTrue(cloud_cfg.has_gemini_key)
            self.assertTrue(cloud_cfg.has_groq_key)
            self.assertEqual(cloud_cfg.primary_provider, "gemini")
            self.assertEqual(cloud_cfg.primary_model, "gemini-3.5-flash-lite")
            self.assertEqual(cloud_cfg.fallback_model, "openai/gpt-oss-20b")

        # 2. Verifikasi starter prompt klik -> rerun -> 1x eksekusi tanpa duplikasi + expander sitasi
        manifest = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
        chunks = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
        cfg = AppConfig(
            primary_model="mock-rag-model",
            fallback_model="mock-fallback-model",
            corpus_manifest_path=manifest,
            corpus_chunks_path=chunks,
        )
        ret = BM25CorpusRetriever(manifest, chunks, top_k=4, min_score=0.30)
        calls = {"n": 0}

        def _mock_transport(*args: Any) -> str:
            calls["n"] += 1
            return "Siapkan air minum dan makanan tahan lama untuk 3 hari [SUMBER 1]."

        svc = ChatService(cfg, LLMProviderAdapter(cfg, transport=_mock_transport), retriever=ret)

        # Pass 1: user klik starter prompt pertama fase Pra-banjir -> simpan pending_starter_prompt & rerun
        first_btn_label, first_query = PHASE_STARTER_PROMPTS[DEFAULT_PHASE][0]
        fake_st = _FakeStreamlit(mode="rag", prompt=None, click_button_label=first_btn_label)
        run_app(st_module=fake_st, config_override=cfg, service_override=svc)
        self.assertEqual(fake_st.rerun_count, 1)
        self.assertEqual(fake_st.session_state.get("pending_starter_prompt"), first_query)
        self.assertEqual(calls["n"], 0)

        # Pass 2: rerun memproses starter prompt tepat 1x
        fake_st.stopped = False
        run_app(st_module=fake_st, config_override=cfg, service_override=svc)
        self.assertEqual(calls["n"], 1)
        self.assertNotIn("pending_starter_prompt", fake_st.session_state)
        self.assertTrue(any("Rujukan Sumber Resmi (" in e for e in fake_st.expanders))

        # Body tampilan bersih dari prefix mentah **[Mode RAG ...]** & bebas badge mode rutin; sitasi inline `[1]` tetap aktif
        assistant_renders = [body for role, body in fake_st.chat_renders if role == "assistant"]
        self.assertFalse(
            any("✓ Panduan Resmi (RAG)" in r for r in assistant_renders)
        )
        self.assertFalse(any(c and c.startswith("msg_meta_") for c in fake_st.containers))
        self.assertFalse(any("**[Mode RAG" in r for r in assistant_renders))
        self.assertTrue(any("`[1]`" in r for r in assistant_renders))
        self.assertFalse(any("[SUMBER 1]" in r for r in assistant_renders if "`[1]`" in r))
        # Riwayat tersimpan tidak mengubah teks mentah `[SUMBER 1]`
        self.assertIn("[SUMBER 1]", extract_message_text(fake_st.session_state["chat_history"][-1]))

        # Pass 3: rerun lagi tidak boleh mengirim ulang starter prompt
        run_app(st_module=fake_st, config_override=cfg, service_override=svc)
        self.assertEqual(calls["n"], 1)

        # 3. Verifikasi parse_assistant_display: Protokol Darurat & tag operasional sekunder tetap muncul, rutin kosong
        em_disp = parse_assistant_display(
            "**[Mode RAG — Korpus Resmi]**\n\nSegera hubungi 112 atau Basarnas 115.",
            {"mode": "rag", "outcome_type": "emergency_override", "citations": []},
        )
        self.assertEqual(em_disp["badge_label"], "PROTOKOL DARURAT")
        self.assertNotIn("**[Mode RAG", em_disp["body"])
        normal_disp = parse_assistant_display(
            "**[Mode RAG — Korpus Resmi]**\n\nSiapkan air minum [SUMBER 1].",
            {"mode": "rag", "outcome_type": "answered_grounded", "citations": []},
        )
        self.assertEqual(normal_disp["badge_label"], "")
        self.assertEqual(normal_disp["secondary_tags"], [])
        clar_disp = parse_assistant_display(
            "Mohon perjelas pertanyaan Anda.",
            {"mode": "rag", "outcome_type": "clarification_requested", "citations": []},
        )
        self.assertEqual(clar_disp["secondary_tags"], ["KLARIFIKASI"])

        # 4. Verifikasi contextual follow-up chips (aktif di jawaban normal, kosong di darurat/OOD, <=65 char)
        fups_rag = build_contextual_followups(
            "Apa saja isi Tas Siaga Bencana untuk 3 hari?",
            {
                "outcome_type": "answered_grounded",
                "retrieved_sources": [{"source_id": "SRC-EDU-001"}],
                "citations": ["[SUMBER 1] BNPB (2018), Buku Saku"],
            },
        )
        self.assertEqual(len(fups_rag), 3)
        self.assertTrue(all(len(q) <= 65 for q in fups_rag))
        self.assertFalse(any("tas siaga bencana" in q.lower() for q in fups_rag))
        self.assertEqual(
            build_contextual_followups(
                "Air sudah sedada tolong!", {"outcome_type": "emergency_override"}
            ),
            [],
        )
        self.assertEqual(
            build_contextual_followups(
                "Harga saham BBCA?", {"outcome_type": "out_of_domain_refused"}
            ),
            [],
        )

        # 5. Verifikasi HTML escaping penuh pada .source-card
        card = build_source_card_html(
            "[SUMBER 1] BNPB <script>alert(1)</script> (2018)",
            1,
            [{"source_id": "SRC-EDU-001", "chunk_id": "c1"}],
            {"by_chunk_id": {"c1": {"agency": "BNPB", "excerpt": "<b>aman</b>", "page_info": "Hal. 9", "source_url": ""}}, "by_source_id": {}, "by_citation": {}},
        )
        self.assertIn("source-card", card)
        self.assertIn("source-agency", card)
        self.assertNotIn("<script>", card)
        self.assertIn("&lt;script&gt;", card)
        self.assertNotIn("<b>aman</b>", card)

    def test_source_card_alignment_url_pdf_anchor_status_wording_and_history_followups(self) -> None:
        manifest = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
        chunks = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
        ret = BM25CorpusRetriever(manifest, chunks, top_k=4, min_score=0.30)
        lookup = _collect_corpus_lookup(ret)

        # 1. SRC-EDU-002 citations in scrambled order vs retrieved_sources -> header & body MUST match on every card [1],[2],[3]
        c_10_12 = lookup["by_chunk_id"]["SRC-EDU-002_p000_c02"]["citation_text"]
        c_13_15 = lookup["by_chunk_id"]["SRC-EDU-002_p000_c03"]["citation_text"]
        c_3_6_9 = lookup["by_chunk_id"]["SRC-EDU-002_p000_c01"]["citation_text"]
        retrieved_sources = [
            {"chunk_id": "SRC-EDU-002_p000_c02", "source_id": "SRC-EDU-002", "page_label": "baris_10-12", "page_pdf": None},
            {"chunk_id": "SRC-EDU-002_p000_c03", "source_id": "SRC-EDU-002", "page_label": "baris_13-15", "page_pdf": None},
            {"chunk_id": "SRC-EDU-002_p000_c01", "source_id": "SRC-EDU-002", "page_label": "baris_3_6-9", "page_pdf": None},
        ]
        # LLM cited [SUMBER 3], [SUMBER 1], [SUMBER 2] -> citations arrive in scrambled order
        cards_html = build_source_cards_list_html(
            [c_3_6_9, c_10_12, c_13_15],
            retrieved_sources,
            lookup,
        )
        cards = cards_html.split('<div class="source-card">')[1:]
        self.assertEqual(len(cards), 3)
        expected_pairs = [
            ("[1]", "Bagian baris_10-12", "baris_10-12"),
            ("[2]", "Bagian baris_13-15", "baris_13-15"),
            ("[3]", "Bagian baris_3_6-9", "baris_3_6-9"),
        ]
        for card, (num_lbl, head_lbl, body_tok) in zip(cards, expected_pairs):
            self.assertIn(f'<span class="source-num">{num_lbl}</span>', card)
            self.assertIn(f'<span class="source-page">{head_lbl}</span>', card)
            title_seg = card.split('<div class="source-title">')[1].split("</div>")[0]
            self.assertIn(body_tok, title_seg)
            # Redundant raw (https://...) stripped from card title while link anchor remains intact
            self.assertNotIn("https://", title_seg)
            self.assertIn("Buka sumber resmi", card)
            self.assertNotIn("#page=", card)

        # 2. Unmatched citation derives header directly from citation text (never contradicts body)
        unmatched = build_source_card_html(
            "BNPB (2026), Dokumen Uji, baris_99.",
            1,
            retrieved_sources,
            lookup,
        )
        self.assertIn("Bagian baris_99", unmatched)
        self.assertNotIn("baris_10-12", unmatched)

        # 3. SRC-EDU-001 (source_url=null in corpus_v1.1) omits link cleanly; real .pdf URL gets #page=19
        src001_cite = lookup["by_chunk_id"]["SRC-EDU-001_p019_c01"]["citation_text"]
        src001_card = build_source_card_html(
            src001_cite,
            1,
            [{"chunk_id": "SRC-EDU-001_p019_c01", "source_id": "SRC-EDU-001", "page_label": "17", "page_pdf": 19}],
            lookup,
        )
        self.assertIn("Hal. 17 (PDF 19)", src001_card)
        self.assertNotIn("source-link", src001_card)

        pdf_url_card = build_source_card_html(
            "BNPB (2018), Buku Saku, hal. cetak 17 (hal. PDF 19). (https://example.go.id/panduan.pdf)",
            1,
            [],
            {"by_chunk_id": {}, "by_source_id": {}, "by_citation": {}},
        )
        self.assertIn('href="https://example.go.id/panduan.pdf#page=19"', pdf_url_card)
        self.assertIn("Buka dokumen resmi (Hal. PDF 19)", pdf_url_card)
        pdf_title_seg = pdf_url_card.split('<div class="source-title">')[1].split("</div>")[0]
        self.assertNotIn("https://", pdf_title_seg)

        # 4. st.status() membedakan segmen diperiksa vs dirujuk
        class _StatusBox:
            def __init__(self) -> None:
                self.updates: list[dict[str, Any]] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def update(self, **kwargs: Any) -> None:
                self.updates.append(kwargs)

        class _StatusSt(_FakeStreamlit):
            def __init__(self) -> None:
                super().__init__(mode="rag")
                self.status_box = _StatusBox()

            def status(self, label: str, **kwargs: Any):
                _ = (label, kwargs)
                return self.status_box

        st_stub = _StatusSt()
        cfg = AppConfig(
            primary_model="mock-rag",
            corpus_manifest_path=manifest,
            corpus_chunks_path=chunks,
        )
        svc = ChatService(
            cfg,
            LLMProviderAdapter(cfg, transport=lambda *a: "Isi TSB meliputi air minum 3 hari [SUMBER 1]."),
            retriever=ret,
        )
        resp = _execute_request_with_status(
            st_stub,
            svc,
            ChatRequest(request_id="stat1", user_query="Apa saja isi Tas Siaga Bencana untuk 3 hari?", mode="rag"),
            cfg,
        )
        self.assertEqual(len(resp.citations), 1)
        self.assertGreaterEqual(len(resp.retrieved_sources), 1)
        final_label = st_stub.status_box.updates[-1]["label"]
        self.assertIn(f"{len(resp.retrieved_sources)} segmen diperiksa", final_label)
        self.assertIn("1 dirujuk", final_label)
        self.assertTrue(any("rujukan dikutip" in m for m in st_stub.markdowns))

        # 5. History-aware cross-phase follow-ups: tidak mengulang pertanyaan sesi & lanjut lintas fase
        asked_all_pra = list(_FOLLOWUP_BANKS["pra_banjir"])
        fups_next = build_contextual_followups(
            asked_all_pra[-1],
            {
                "outcome_type": "answered_grounded",
                "retrieved_sources": [{"source_id": "SRC-EDU-001"}],
                "citations": [src001_cite],
            },
            prior_user_queries=asked_all_pra[:-1],
        )
        self.assertEqual(len(fups_next), 3)
        self.assertTrue(all(len(q) <= 65 for q in fups_next))
        for q in fups_next:
            self.assertNotIn(q, asked_all_pra)

    def test_dense_citation_renumbering_post_check_status_and_prompt_bm25_audit(self) -> None:
        from src.safety.guard import SafetyGuard

        manifest = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
        chunks = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
        ret = BM25CorpusRetriever(manifest, chunks, top_k=4, min_score=0.30)
        lookup = _collect_corpus_lookup(ret)

        # 1. Dense citation renumbering 1..N untuk subset [SUMBER 2] & [SUMBER 3] dan [SUMBER 1, 3]
        c_1 = lookup["by_chunk_id"]["SRC-EDU-002_p000_c02"]["citation_text"]
        c_2 = lookup["by_chunk_id"]["SRC-EDU-002_p000_c03"]["citation_text"]
        c_3 = lookup["by_chunk_id"]["SRC-EDU-002_p000_c01"]["citation_text"]
        retrieved = [
            {"chunk_id": "SRC-EDU-002_p000_c02", "source_id": "SRC-EDU-002", "page_label": "baris_10-12", "page_pdf": None},
            {"chunk_id": "SRC-EDU-002_p000_c03", "source_id": "SRC-EDU-002", "page_label": "baris_13-15", "page_pdf": None},
            {"chunk_id": "SRC-EDU-002_p000_c01", "source_id": "SRC-EDU-002", "page_label": "baris_3_6-9", "page_pdf": None},
        ]

        # Kasus A: hanya [SUMBER 2] & [SUMBER 3] yang dirujuk -> {2: 1, 3: 2}
        disp_23 = parse_assistant_display(
            "**[Mode RAG — Korpus Resmi]**\n\nPoin A [SUMBER 2] dan Poin B [SUMBER 3].",
            {"mode": "rag", "outcome_type": "answered_grounded", "citations": [c_2, c_3], "retrieved_sources": retrieved},
            corpus_lookup=lookup,
        )
        self.assertEqual(disp_23["dense_map"], {2: 1, 3: 2})
        self.assertIn("`[1]`", disp_23["body"])
        self.assertIn("`[2]`", disp_23["body"])
        self.assertNotIn("`[3]`", disp_23["body"])
        cards_23 = build_source_cards_list_html([c_2, c_3], retrieved, lookup, dense_map=disp_23["dense_map"])
        card_items_23 = cards_23.split('<div class="source-card">')[1:]
        self.assertEqual(len(card_items_23), 2)
        self.assertIn('<span class="source-num">[1]</span>', card_items_23[0])
        self.assertIn("Bagian baris_13-15", card_items_23[0])
        self.assertIn('<span class="source-num">[2]</span>', card_items_23[1])
        self.assertIn("Bagian baris_3_6-9", card_items_23[1])

        # Kasus B: gabungan [SUMBER 1, 3] -> `[1, 2]` + rapat dgn tanda baca (tanpa spasi liar)
        disp_13 = parse_assistant_display(
            "**[Mode RAG — Korpus Resmi]**\n\nLangkah gabungan [SUMBER 1, 3] . Detail [SUMBER 1] , [SUMBER 3] .",
            {"mode": "rag", "outcome_type": "answered_grounded", "citations": [c_3, c_1], "retrieved_sources": retrieved},
            corpus_lookup=lookup,
        )
        self.assertEqual(disp_13["dense_map"], {1: 1, 3: 2})
        self.assertIn("`[1, 2]`.", disp_13["body"])
        self.assertIn("`[1]`, `[2]`.", disp_13["body"])
        self.assertNotIn("`[1, 2]` .", disp_13["body"])
        self.assertNotIn("`[1]` ,", disp_13["body"])
        cards_13 = build_source_cards_list_html([c_3, c_1], retrieved, lookup, dense_map=disp_13["dense_map"])
        card_items_13 = cards_13.split('<div class="source-card">')[1:]
        self.assertIn('<span class="source-num">[1]</span>', card_items_13[0])
        self.assertIn("Bagian baris_10-12", card_items_13[0])
        self.assertIn('<span class="source-num">[2]</span>', card_items_13[1])
        self.assertIn("Bagian baris_3_6-9", card_items_13[1])

        # 2. Honest st.status() ketika SafetyGuard post-check memblokir keluaran (mis. s3_medical_dosage_prescription)
        class _PostStatusBox:
            def __init__(self) -> None:
                self.updates: list[dict[str, Any]] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def update(self, **kwargs: Any) -> None:
                self.updates.append(kwargs)

        class _PostStatusSt(_FakeStreamlit):
            def __init__(self) -> None:
                super().__init__(mode="rag")
                self.status_box = _PostStatusBox()

            def status(self, label: str, **kwargs: Any):
                _ = (label, kwargs)
                return self.status_box

        st_post = _PostStatusSt()
        cfg = AppConfig(primary_model="mock-rag", corpus_manifest_path=manifest, corpus_chunks_path=chunks)
        # LLM membalas dengan 240 mL -> memicu post-check s3_medical_dosage_prescription secara alami
        svc_post = ChatService(
            cfg,
            LLMProviderAdapter(cfg, transport=lambda *a: "Tambahkan 240 mL pemutih ke air bersih [SUMBER 1]."),
            retriever=ret,
        )
        resp_post = _execute_request_with_status(
            st_post,
            svc_post,
            ChatRequest(request_id="post1", user_query="Cara aman membersihkan jamur di rumah pascabanjir?", mode="rag"),
            cfg,
        )
        self.assertIn("post-check", (resp_post.user_notice or "").lower())
        final_post_label = st_post.status_box.updates[-1]["label"]
        self.assertIn("Ditahan oleh Post-Check Keselamatan", final_post_label)
        self.assertNotIn("Selesai ·", final_post_label)
        status_md = "\n".join(st_post.markdowns)
        self.assertIn("Pre-check Keselamatan", status_md)
        self.assertIn("Post-check Keselamatan", status_md)
        self.assertIn("s3_medical_dosage_prescription", status_md)
        self.assertNotIn("aman untuk diproses", status_md)
        # Tidak menampilkan follow-up chips pada keluaran yang diblokir post-check
        self.assertEqual(
            build_contextual_followups(
                "Cara aman membersihkan jamur di rumah pascabanjir?",
                {"outcome_type": resp_post.outcome_type, "user_notice": resp_post.user_notice},
            ),
            [],
        )

        # 3. Audit BM25 (>=0.30), SafetyGuard (normal), & panjang (<=65) untuk SELURUH starter & follow-up
        sg = SafetyGuard()
        all_prompts = [q for items in PHASE_STARTER_PROMPTS.values() for _, q in items] + [
            q for items in _FOLLOWUP_BANKS.values() for q in items
        ]
        for q in all_prompts:
            self.assertLessEqual(len(q), 65, msg=f"Terlalu panjang: {q}")
            self.assertEqual(sg.check(q).category, "normal", msg=f"Pre-check bukan normal: {q}")
            r = ret.retrieve(q)
            self.assertEqual(r.status, "ok", msg=f"BM25 gagal (<0.30): {q}")
            self.assertGreaterEqual(r.chunks[0].score, 0.30, msg=f"Skor < 0.30: {q}")

    def test_user_bubble_renders_before_loading_and_streams_only_active_reply(self) -> None:
        # 1. Generator streaming lossless & tidak memotong token sitasi backtick / bold / bullet
        sample = (
            "Siapkan **Tas Siaga Bencana** untuk 3 hari `[1]`:\n"
            "- **Air minum** cukup dan makanan tahan lama `[1, 2]`.\n"
            "- Dokumen penting dalam map kedap air `[2]`."
        )
        chunks = list(_stream_answer_chunks(sample, delay_sec=0.022))
        self.assertGreater(len(chunks), 3)
        self.assertEqual("".join(chunks), sample)
        for ch in chunks:
            self.assertEqual(ch.count("`") % 2, 0, msg=f"Backtick terpotong: {ch!r}")
            self.assertEqual(ch.count("**") % 2, 0, msg=f"Bold terpotong: {ch!r}")

        # 2. User bubble muncul SEBELUM LLM dipanggil, tanpa avatar custom, empty_hero langsung hilang,
        #    balasan baru di-stream via write_stream, dan rerun berikutnya tidak mengulang stream.
        manifest = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
        chunks_path = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
        cfg = AppConfig(
            primary_model="mock-rag",
            corpus_manifest_path=manifest,
            corpus_chunks_path=chunks_path,
        )
        ret = BM25CorpusRetriever(manifest, chunks_path, top_k=4, min_score=0.30)
        fake_st = _FakeStreamlit(mode="rag", prompt="Apa saja isi Tas Siaga Bencana untuk 3 hari?")

        def _transport(*args: Any) -> str:
            _ = args
            fake_st.events.append("llm_called")
            return "Siapkan air minum dan makanan tahan lama [SUMBER 1]."

        svc = ChatService(cfg, LLMProviderAdapter(cfg, transport=_transport), retriever=ret)
        run_app(st_module=fake_st, config_override=cfg, service_override=svc)

        self.assertNotIn("empty_hero", fake_st.containers)
        self.assertIn("chat_history_box", fake_st.containers)
        self.assertIn("live_turn_box", fake_st.containers)
        # 4 fixed st.empty() slots dideklarasikan pada live_turn_box; 3 slot output dikosongkan sebelum user bubble
        self.assertEqual(len(fake_st.empty_slots), 4)
        self.assertLess(
            fake_st.events.index("slot_empty:1"),
            fake_st.events.index("chat_message:user"),
        )
        self.assertLess(
            fake_st.events.index("slot_empty:2"),
            fake_st.events.index("chat_message:user"),
        )
        self.assertLess(
            fake_st.events.index("slot_empty:3"),
            fake_st.events.index("chat_message:user"),
        )
        self.assertIn(("user", None), fake_st.chat_avatars)
        self.assertIn("chat_message:user", fake_st.events)
        self.assertIn("llm_called", fake_st.events)
        self.assertIn("write_stream", fake_st.events)
        self.assertLess(
            fake_st.events.index("chat_message:user"),
            fake_st.events.index("llm_called"),
        )
        self.assertLess(
            fake_st.events.index("llm_called"),
            fake_st.events.index("write_stream"),
        )
        self.assertEqual(len(fake_st.streamed_outputs), 1)
        self.assertIn("`[1]`", fake_st.streamed_outputs[0])

        # Rerun tanpa input baru: histori dirender instan via st.markdown tanpa re-streaming, seluruh 4 slot live dikosongkan
        fake_st.prompt = None
        fake_st.stopped = False
        slots_before = len(fake_st.empty_slots)
        run_app(st_module=fake_st, config_override=cfg, service_override=svc)
        self.assertEqual(len(fake_st.streamed_outputs), 1)
        self.assertTrue(fake_st.stopped)
        rerun_slots = fake_st.empty_slots[slots_before:]
        self.assertEqual(len(rerun_slots), 4)
        self.assertTrue(all(s["empty_calls"] == 1 and s["container_calls"] == 0 for s in rerun_slots))

    def test_apptest_dialog_mode_switch_rag_baseline_persists_and_survives_x_close(self) -> None:
        from streamlit.testing.v1 import AppTest

        app_path = str(Path(__file__).resolve().parent.parent / "app.py")
        at = AppTest.from_file(app_path, default_timeout=15).run()
        self.assertFalse(at.exception)
        self.assertEqual(at.session_state["active_mode"], "rag")
        self.assertEqual(at.session_state["sb_mode_sidebar"], "rag")
        self.assertEqual(at.session_state["sb_mode_topbar"], "rag")

        # 1. Buka dialog -> pilih "baseline" -> klik "Terapkan & Kembali" -> bertahan di seluruh kunci & rerun berikutnya
        at.button(key="sb_info_btn").click().run()
        self.assertFalse(at.exception)
        self.assertEqual(at.button(key="sb_apply_mode_dialog").label, APPLY_MODE_BUTTON_LABEL)
        at.radio(key="sb_mode_dialog").set_value("baseline")
        at.button(key="sb_apply_mode_dialog").click().run()
        self.assertFalse(at.exception)

        for key_name in ("active_mode", "sb_mode_topbar", "sb_mode_sidebar", "sb_mode_dialog"):
            self.assertEqual(at.session_state[key_name], "baseline", msg=f"Gagal sinkron: {key_name}")
        rendered_md = "\n".join(m.value for m in at.markdown)
        self.assertIn("mobile-mode-pill ai", rendered_md)
        self.assertIn(BASELINE_INFO_STRIP, rendered_md)

        # Rerun lanjutan TIDAK boleh kembali ke RAG
        at.run()
        self.assertFalse(at.exception)
        for key_name in ("active_mode", "sb_mode_topbar", "sb_mode_sidebar", "sb_mode_dialog"):
            self.assertEqual(at.session_state[key_name], "baseline")

        # Chat berikutnya (prediksi yang dibypass SafetyGuard tanpa API call) berjalan dalam mode baseline
        at.chat_input[0].set_value("Apakah besok Jakarta akan banjir?")
        at.run()
        self.assertFalse(at.exception)
        self.assertEqual(at.session_state["active_mode"], "baseline")
        chat_meta = at.session_state["chat_meta"]
        last_meta = chat_meta[max(chat_meta.keys())]
        self.assertEqual(last_meta["mode"], "baseline")
        self.assertIn("Mode Baseline", extract_message_text(at.session_state["chat_history"][-1]))

        # 2. Switch balik "baseline" -> "rag" melalui dialog + "Terapkan & Kembali"
        at.button(key="sb_info_btn").click().run()
        self.assertFalse(at.exception)
        at.radio(key="sb_mode_dialog").set_value("rag")
        at.button(key="sb_apply_mode_dialog").click().run()
        self.assertFalse(at.exception)
        for key_name in ("active_mode", "sb_mode_topbar", "sb_mode_sidebar", "sb_mode_dialog"):
            self.assertEqual(at.session_state[key_name], "rag")
        at.run()
        self.assertFalse(at.exception)
        self.assertEqual(at.session_state["active_mode"], "rag")

        # 3. Simulasi tutup via X setelah ganti radio di dialog (tanpa klik "Terapkan & Kembali")
        at.button(key="sb_info_btn").click().run()
        self.assertFalse(at.exception)
        at.radio(key="sb_mode_dialog").set_value("baseline").run()
        self.assertFalse(at.exception)
        # Tutup dialog & rerun lanjutan: _pending_mode_sync tetap menerapkan "baseline" secara atomik
        at.run()
        self.assertFalse(at.exception)
        for key_name in ("active_mode", "sb_mode_topbar", "sb_mode_sidebar", "sb_mode_dialog"):
            self.assertEqual(at.session_state[key_name], "baseline")


if __name__ == "__main__":
    unittest.main()
