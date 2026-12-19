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
    CORPUS_UNAVAILABLE_LABEL,
    DEFAULT_PHASE,
    HumanMessage,
    PHASE_STARTER_PROMPTS,
    STARTER_PROMPTS,
    SystemMessage,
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
        self.containers: list[str | None] = []
        self.pills_options: list[list[str]] = []
        self.buttons_rendered: list[str] = []
        self.chat_renders: list[tuple[str, str]] = []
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
        _ = (label, options, index, kwargs)
        return self.mode

    def segmented_control(self, label: str, options: list[str], **kwargs: Any) -> str:
        _ = (label, options, kwargs)
        return self.mode

    def pills(self, label: str, options: list[str], **kwargs: Any) -> str:
        _ = (label, kwargs)
        self.pills_options.append(list(options))
        return self.phase

    def popover(self, label: str, **kwargs: Any):
        _ = kwargs
        self.popovers.append(label)
        return nullcontext()

    def container(self, key: str | None = None, **kwargs: Any):
        _ = kwargs
        self.containers.append(key)
        return nullcontext()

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
        _ = kwargs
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

    def chat_input(self, placeholder: str = "") -> str | None:
        _ = placeholder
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
            self.assertIn("112", all_md)
            self.assertIn("Basarnas 115", all_md)
            self.assertIn("BPBD", all_md)
            self.assertNotIn("OD-02", all_md)
            self.assertNotIn("🌊", all_md)
            self.assertNotIn("Selamat datang", all_md)
            self.assertEqual(fake_st.warnings, [])
            self.assertIn(":material/tune: Mode & Info", fake_st.popovers)
            self.assertIn(["Pra-banjir", "Saat banjir", "Pascabanjir"], fake_st.pills_options)
            for btn_label, _ in PHASE_STARTER_PROMPTS[DEFAULT_PHASE]:
                self.assertIn(btn_label, fake_st.buttons_rendered)
            self.assertIn("top_bar", fake_st.containers)
            self.assertIn("empty_hero", fake_st.containers)
            self.assertIn("starter_grid", fake_st.containers)
            self.assertIsInstance(fake_st.session_state["chat_history"][0], SystemMessage)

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

        # Body tampilan bersih dari prefix mentah **[Mode RAG ...]** dan memuat tag monospace + sitasi inline `[1]`
        assistant_renders = [body for role, body in fake_st.chat_renders if role == "assistant"]
        self.assertTrue(any("RAG · KORPUS RESMI" in r for r in assistant_renders))
        self.assertFalse(any("**[Mode RAG" in r for r in assistant_renders))
        self.assertTrue(any("`[1]`" in r for r in assistant_renders))
        self.assertFalse(any("[SUMBER 1]" in r for r in assistant_renders if "`[1]`" in r))
        # Riwayat tersimpan tidak mengubah teks mentah `[SUMBER 1]`
        self.assertIn("[SUMBER 1]", extract_message_text(fake_st.session_state["chat_history"][-1]))

        # Pass 3: rerun lagi tidak boleh mengirim ulang starter prompt
        run_app(st_module=fake_st, config_override=cfg, service_override=svc)
        self.assertEqual(calls["n"], 1)

        # 3. Verifikasi parse_assistant_display untuk Protokol Darurat
        em_disp = parse_assistant_display(
            "**[Mode RAG — Korpus Resmi]**\n\nSegera hubungi 112 atau Basarnas 115.",
            {"mode": "rag", "outcome_type": "emergency_override", "citations": []},
        )
        self.assertEqual(em_disp["badge_label"], "PROTOKOL DARURAT")
        self.assertNotIn("**[Mode RAG", em_disp["body"])


if __name__ == "__main__":
    unittest.main()
