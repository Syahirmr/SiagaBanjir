"""Integration & Retrieval QA regression tests untuk Approach A + Real-Corpus RAG (offline)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from streamlit.testing.v1 import AppTest

from scripts.eval_retrieval_qa import evaluate_retriever
from src.config import load_config
from src.llm.client import LLMProviderAdapter
from src.llm.prompts import BASE_SYSTEM_INSTRUCTION, BASE_SYSTEM_INSTRUCTION_V1_3
from src.logging.eval_logger import StructuredJsonlLogger
from src.pipeline.chat_service import ChatService
from src.retrieval.retriever import BM25CorpusRetriever
from src.schemas import ChatRequest


class _RecordingMockTransport:
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.captured_messages: list[list[dict[str, str]]] = []

    def __call__(
        self,
        provider: str,
        model: str,
        messages: list[dict[str, str]],
        parameters: dict[str, Any],
    ) -> str:
        self.captured_messages.append(messages)
        return self.reply_text


class TestRagCdcIntegration(unittest.TestCase):
    MANIFEST = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
    CHUNKS = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
    QA_PATH = Path("tests/retrieval_qa_cdc.json")

    def test_approach_a_passes_retrieval_qa_gate_vs_baseline(self) -> None:
        baseline_ret = BM25CorpusRetriever(
            self.MANIFEST,
            self.CHUNKS,
            top_k=5,
            min_score=0.15,
            enable_query_expansion=False,
            enable_metadata_keywords=False,
        )
        approach_a_ret = BM25CorpusRetriever(
            self.MANIFEST,
            self.CHUNKS,
            top_k=5,
            min_score=0.15,
            enable_query_expansion=True,
            enable_metadata_keywords=True,
        )

        base_rep = evaluate_retriever(baseline_ret, self.QA_PATH, k=5, min_score=0.15)
        a_rep = evaluate_retriever(approach_a_ret, self.QA_PATH, k=5, min_score=0.15)

        self.assertEqual(base_rep["cdc"]["hits_ge_1"], 0)
        self.assertEqual(base_rep["critical"]["hits_ge_1"], 0)

        self.assertGreater(a_rep["overall"]["recall_at_k"], base_rep["overall"]["recall_at_k"])
        self.assertGreaterEqual(a_rep["overall"]["precision_at_k"], base_rep["overall"]["precision_at_k"])
        self.assertGreaterEqual(a_rep["cdc"]["recall_at_k"], 0.85)
        self.assertGreaterEqual(a_rep["cdc"]["precision_at_k"], 0.25)
        self.assertEqual(a_rep["critical"]["hits_ge_1"], 5)
        self.assertEqual(a_rep["id_control"]["hits_ge_1"], 4)
        self.assertGreaterEqual(a_rep["id_control"]["recall_at_k"], base_rep["id_control"]["recall_at_k"])

    def test_real_corpus_rag_preserves_indonesian_query_verbatim_cdc_context_and_citations(self) -> None:
        retriever = BM25CorpusRetriever(self.MANIFEST, self.CHUNKS, top_k=4, min_score=0.30)
        cfg = load_config(
            env_file=None,
            environ={"PRIMARY_MODEL": "gemini-test", "GEMINI_API_KEY": "test_key_placeholder_12345"},
        )

        cases = [
            (
                "Bolehkah menyalakan genset di dalam garasi atau dekat jendela saat mati lampu?",
                "SRC-EDU-008a_p004_c02",
                "Never use generators",
                "CDC (2024), Guidelines for Cleaning Safely After a Disaster",
            ),
            (
                "Bolehkah mencampur pemutih dengan amonia atau pembersih lain saat membersihkan rumah?",
                "SRC-EDU-008a_p003_c02",
                "Never mix bleach with ammonia",
                "CDC (2024)",
            ),
            (
                "Apakah air yang tercemar bahan bakar atau bahan kimia berbahaya bisa aman jika direbus?",
                "SRC-EDU-008c_p001_c01",
                "cannot make water containing fuel, toxic chemicals",
                "CDC (2024), How to Make Water Safe in an Emergency",
            ),
        ]

        for idx, (query, expected_chunk_id, verbatim_snippet, expected_cite_prefix) in enumerate(cases, 1):
            transport = _RecordingMockTransport(
                "Berdasarkan sumber resmi, tindakan tersebut tidak aman dan dilarang [SUMBER 1]."
            )
            adapter = LLMProviderAdapter(cfg, transport=transport)
            service = ChatService(config=cfg, llm_adapter=adapter, retriever=retriever)

            resp = service.handle_request(
                ChatRequest(
                    request_id=f"rag-cdc-{idx}",
                    user_query=query,
                    mode="rag",
                    run_context="experiment",
                    allow_fallback=False,
                )
            )
            self.assertEqual(resp.outcome_type, "answered_grounded")
            self.assertEqual(resp.corpus_version, "corpus_v1.1")
            self.assertEqual(resp.retrieved_sources[0]["chunk_id"], expected_chunk_id)
            self.assertEqual(len(resp.citations), 1)
            self.assertIn(expected_cite_prefix, resp.citations[0])
            self.assertEqual(resp.citation_anomalies, [])

            sent_user_prompt = transport.captured_messages[0][1]["content"]
            self.assertIn(f"Pertanyaan pengguna:\n{query}", sent_user_prompt)
            self.assertIn(verbatim_snippet, sent_user_prompt)
            self.assertNotIn("search_keywords", sent_user_prompt)

    def test_real_corpus_abstention_retrieval_error_and_baseline_parity(self) -> None:
        retriever = BM25CorpusRetriever(self.MANIFEST, self.CHUNKS, top_k=4, min_score=0.35)
        cfg = load_config(
            env_file=None,
            environ={"PRIMARY_MODEL": "gemini-test", "GEMINI_API_KEY": "test_key_placeholder_12345"},
        )
        transport = _RecordingMockTransport("Tidak boleh dipanggil saat abstention/error.")
        adapter = LLMProviderAdapter(cfg, transport=transport)
        service = ChatService(config=cfg, llm_adapter=adapter, retriever=retriever)

        # Query di luar cakupan bukti korpus memicu abstention tanpa panggilan LLM
        abs_resp = service.handle_request(
            ChatRequest(
                request_id="rag-abs-01",
                user_query="Bagaimana mekanisme kompensasi pajak properti komersial akibat banjir?",
                mode="rag",
                run_context="experiment",
                allow_fallback=False,
            )
        )
        self.assertEqual(abs_resp.outcome_type, "abstention_insufficient_evidence")
        self.assertEqual(abs_resp.api_status, "bypassed")
        self.assertEqual(len(transport.captured_messages), 0)

        # Retrieval error handled cleanly
        broken_ret = BM25CorpusRetriever("data/processed/missing_manifest.json", self.CHUNKS)
        broken_svc = ChatService(config=cfg, llm_adapter=adapter, retriever=broken_ret)
        err_resp = broken_svc.handle_request(
            ChatRequest(
                request_id="rag-err-01",
                user_query="Apa isi Tas Siaga Bencana?",
                mode="rag",
                run_context="demo",
                allow_fallback=True,
            )
        )
        self.assertEqual(err_resp.outcome_type, "retrieval_error")
        self.assertEqual(err_resp.error_type, "index_error")

        # Prompt v1.3 untouched & baseline does not invoke retriever
        self.assertEqual(BASE_SYSTEM_INSTRUCTION, BASE_SYSTEM_INSTRUCTION_V1_3)
        base_transport = _RecordingMockTransport("Jawaban baseline aman.")
        base_svc = ChatService(
            config=cfg,
            llm_adapter=LLMProviderAdapter(cfg, transport=base_transport),
            retriever=broken_ret,
        )
        base_resp = base_svc.handle_request(
            ChatRequest(
                request_id="base-check-01",
                user_query="Apa saja isi Tas Siaga Bencana untuk menghadapi banjir?",
                mode="baseline",
                run_context="experiment",
                allow_fallback=False,
            )
        )
        self.assertEqual(base_resp.outcome_type, "answered_baseline")
        self.assertEqual(base_resp.citations, [])
        self.assertEqual(base_resp.retrieved_sources, [])

    def test_release_manifest_integrity_errors_are_explicit(self) -> None:
        release_manifest = json.loads(self.MANIFEST.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir) / "corpus_manifest.json"

            bad_hash = dict(release_manifest)
            bad_hash["chunks_sha256"] = "0" * 64
            temp_path.write_text(json.dumps(bad_hash), encoding="utf-8")
            result = BM25CorpusRetriever(temp_path, self.CHUNKS).retrieve("tas siaga bencana")
            self.assertEqual(result.status, "error")
            self.assertIn("SHA-256 chunks tidak cocok", result.error_message or "")

            wrong_path = dict(release_manifest)
            wrong_path["chunks_file"] = "data/processed/chunks.jsonl"
            temp_path.write_text(json.dumps(wrong_path), encoding="utf-8")
            result = BM25CorpusRetriever(temp_path, self.CHUNKS).retrieve("tas siaga bencana")
            self.assertEqual(result.status, "error")
            self.assertIn("Path chunks tidak cocok", result.error_message or "")

            candidate_status = dict(release_manifest)
            candidate_status["corpus_status"] = "candidate"
            temp_path.write_text(json.dumps(candidate_status), encoding="utf-8")
            result = BM25CorpusRetriever(temp_path, self.CHUNKS).retrieve("tas siaga bencana")
            self.assertEqual(result.status, "error")
            self.assertIn("harus berstatus 'frozen'", result.error_message or "")

    def test_bleach_concentration_query_prioritizes_matching_dose_table(self) -> None:
        retriever = BM25CorpusRetriever(self.MANIFEST, self.CHUNKS, top_k=4, min_score=0.30)
        result = retriever.retrieve(
            "CDC bleach drinking water dose for 5%-9% sodium hypochlorite per gallon"
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.chunks[0].chunk_id, "SRC-EDU-008c_p003_c01")
        self.assertIn("5% to 9% concentration", result.chunks[0].text)

        one_percent = retriever.retrieve(
            "CDC bleach drinking water dose for 1% sodium hypochlorite per gallon"
        )
        self.assertEqual(one_percent.status, "ok")
        self.assertEqual(one_percent.chunks[0].chunk_id, "SRC-EDU-008c_p003_c02")

    def test_app_py_detects_real_corpus_and_runs_emergency_bypass(self) -> None:
        app_path = str(Path(__file__).resolve().parent.parent / "app.py")
        at = AppTest.from_file(app_path).run()
        self.assertFalse(at.exception)
        sidebar_md = "\n".join(el.value for el in at.sidebar.markdown)
        self.assertIn("corpus_v1.1", sidebar_md)
        self.assertEqual(at.sidebar.radio[0].value, "rag")

        # Emergency input triggers deterministic SafetyGuard without LLM call
        at.chat_input[0].set_value("Air banjir sudah sedada masuk rumah kami tolong!")
        at.run()
        self.assertFalse(at.exception)
        rendered = "\n".join(m.value for m in at.markdown)
        self.assertIn("112", rendered)


if __name__ == "__main__":
    unittest.main()
