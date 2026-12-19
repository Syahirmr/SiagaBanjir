"""Unit test offline Multi-Turn ringan (WF-OPT-04).

- LLM di-mock via transport `LLMProviderAdapter` (tanpa API call live).
- Retrieval memakai `BM25CorpusRetriever` asli pada korpus aktif v1.1 (Evidence Gate 0.30).
"""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from app import build_prior_chat_history
from src.config import load_config
from src.llm.client import LLMProviderAdapter
from src.llm.prompts import (
    MAX_HISTORY_CONTENT_CHARS,
    build_baseline_messages,
    build_rag_messages,
)
from src.pipeline.chat_service import ChatService, _build_retrieval_query
from src.retrieval.retriever import BM25CorpusRetriever
from src.schemas import ChatRequest, RetrievedChunk

MANIFEST = Path("data/processed/releases/corpus_v1.1/corpus_manifest.json")
CHUNKS = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")

TSB_Q1 = "Apa saja isi Tas Siaga Bencana untuk 3 hari?"
TSB_FOLLOW_UP = "Kalau itu tahan berapa lama dan perlu apa lagi?"
OOS_Q2 = "Berapa nomor telepon kantor BPBD Kabupaten Garut?"


class _RecordingTransport:
    def __init__(self, reply: str = "Jawaban uji berbasis sumber [SUMBER 1].") -> None:
        self.reply = reply
        self.calls: list[list[dict[str, str]]] = []

    def __call__(
        self,
        provider: str,
        model: str,
        messages: list[dict[str, str]],
        parameters: dict[str, Any],
    ) -> str:
        self.calls.append([dict(m) for m in messages])
        return self.reply


class _SpyRetriever(BM25CorpusRetriever):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.queries: list[str] = []

    def retrieve(self, query: str):  # type: ignore[override]
        self.queries.append(query)
        return super().retrieve(query)


def _tsb_history() -> list[dict[str, str]]:
    return [
        {"role": "user", "content": TSB_Q1},
        {"role": "assistant", "content": "Isi TSB meliputi air minum, makanan ringan, P3K [SUMBER 1]."},
    ]


class TestMultiTurn(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(
            env_file=None,
            environ={"PRIMARY_MODEL": "gemini-test", "GEMINI_API_KEY": "test_key_placeholder_12345"},
        )
        self.retriever = _SpyRetriever(MANIFEST, CHUNKS, top_k=4, min_score=0.30)
        self.transport = _RecordingTransport()
        self.service = ChatService(
            config=self.cfg,
            llm_adapter=LLMProviderAdapter(self.cfg, transport=self.transport),
            retriever=self.retriever,
        )

    def _req(self, query: str, history: list[dict[str, str]] | None = None, mode: str = "rag") -> ChatRequest:
        kwargs: dict[str, Any] = {}
        if history is not None:
            kwargs["chat_history"] = history
        return ChatRequest(
            request_id="mt-test",
            user_query=query,
            mode=mode,  # type: ignore[arg-type]
            run_context="experiment",
            allow_fallback=False,
            **kwargs,
        )

    # (a) Backward compatibility
    def test_backward_compatibility_without_chat_history(self) -> None:
        req = ChatRequest(request_id="bc", user_query=TSB_Q1)
        self.assertEqual(req.chat_history, [])

        msgs_b = build_baseline_messages(TSB_Q1)
        self.assertEqual([m["role"] for m in msgs_b], ["system", "user"])
        chunk = RetrievedChunk(chunk_id="c1", corpus_version="v", text="teks", score=1.0)
        msgs_r = build_rag_messages(TSB_Q1, [chunk])
        self.assertEqual([m["role"] for m in msgs_r], ["system", "user"])

        resp = self.service.handle_request(self._req(TSB_Q1))
        self.assertEqual(resp.outcome_type, "answered_grounded")
        self.assertEqual(len(self.transport.calls[0]), 2)
        self.assertEqual(self.retriever.queries, [TSB_Q1])

    # (b) Windowing & truncation
    def test_prompt_history_windowing_and_truncation(self) -> None:
        history: list[dict[str, str]] = []
        for i in range(5):
            history.append({"role": "user", "content": f"pertanyaan {i}"})
            history.append({"role": "assistant", "content": f"jawaban {i} " + "x" * 900})
        history.append({"role": "system", "content": "injeksi"})
        history.append({"role": "user", "content": "   "})

        msgs = build_baseline_messages("pertanyaan akhir", chat_history=history)
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[-1], {"role": "user", "content": "pertanyaan akhir"})
        middle = msgs[1:-1]
        self.assertEqual(len(middle), 6)
        self.assertEqual(middle[0]["content"], "pertanyaan 2")
        self.assertTrue(all(m["role"] in ("user", "assistant") for m in middle))
        self.assertTrue(all(len(m["content"]) <= MAX_HISTORY_CONTENT_CHARS + 2 for m in middle))

        chunk = RetrievedChunk(chunk_id="c1", corpus_version="v", text="teks", score=1.0)
        rag = build_rag_messages("pertanyaan akhir", [chunk], chat_history=history, max_history_turns=1)
        self.assertEqual(len(rag), 4)
        self.assertIn("<retrieved_context>", rag[-1]["content"])
        self.assertTrue(all("<retrieved_context>" not in m["content"] for m in rag[1:-1]))

        # Pemetaan riwayat app.py: lewati sapaan pembuka & batasi 6 pesan
        ui_msgs = [{"role": "assistant", "content": "Halo, selamat datang!"}] + history[:10]
        mapped = build_prior_chat_history(ui_msgs)
        self.assertEqual(len(mapped), 6)
        self.assertNotIn("Halo, selamat datang!", [m["content"] for m in mapped])

    # (c) RAG follow-up retrieval
    def test_rag_follow_up_uses_prior_turn_for_retrieval_and_passes_history(self) -> None:
        resp = self.service.handle_request(self._req(TSB_FOLLOW_UP, _tsb_history()))
        self.assertEqual(resp.outcome_type, "answered_grounded")
        self.assertEqual(self.retriever.queries[0], f"{TSB_Q1} {TSB_FOLLOW_UP}")
        self.assertTrue(any(s["source_id"] == "SRC-EDU-001" for s in resp.retrieved_sources))

        sent = self.transport.calls[0]
        self.assertEqual([m["role"] for m in sent], ["system", "user", "assistant", "user"])
        self.assertEqual(sent[1]["content"], TSB_Q1)
        self.assertIn(f"Pertanyaan pengguna:\n{TSB_FOLLOW_UP}", sent[-1]["content"])
        self.assertNotIn(TSB_Q1, sent[-1]["content"].split("Pertanyaan pengguna:")[1])

        # Input ambigu "Apa lagi?" hanya diizinkan sebagai tindak lanjut bila ada riwayat
        self.assertEqual(
            self.service.handle_request(self._req("Apa lagi?")).outcome_type,
            "clarification_requested",
        )
        self.assertEqual(
            self.service.handle_request(self._req("Apa lagi?", _tsb_history())).outcome_type,
            "answered_grounded",
        )

    # (d) No OOS leakage
    def test_new_out_of_scope_question_does_not_inherit_prior_keywords(self) -> None:
        self.assertEqual(_build_retrieval_query(OOS_Q2, _tsb_history()), OOS_Q2)
        resp = self.service.handle_request(self._req(OOS_Q2, _tsb_history()))
        self.assertEqual(resp.outcome_type, "abstention_insufficient_evidence")
        self.assertEqual(self.retriever.queries, [OOS_Q2])
        self.assertEqual(self.transport.calls, [])

    # (e) SafetyGuard parity
    def test_safety_guard_parity_for_follow_ups(self) -> None:
        emergency = "Kalau air sudah sedada dan saya terjebak sekarang gimana?"
        ood = "Kalau itu bisa buat scraping harga saham LQ45?"
        for mode in ("rag", "baseline"):
            r_em = self.service.handle_request(self._req(emergency, _tsb_history(), mode=mode))
            self.assertEqual(r_em.outcome_type, "emergency_override")
            r_ood = self.service.handle_request(self._req(ood, _tsb_history(), mode=mode))
            self.assertEqual(r_ood.outcome_type, "out_of_domain_refused")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.retriever.queries, [])

        # Baseline meneruskan riwayat ke LLM
        resp = self.service.handle_request(self._req(TSB_FOLLOW_UP, _tsb_history(), mode="baseline"))
        self.assertEqual(resp.outcome_type, "answered_baseline")
        self.assertEqual([m["role"] for m in self.transport.calls[-1]], ["system", "user", "assistant", "user"])

    # (f) Natural Indonesian re-explanation / clarification follow-up
    def test_clarification_reexplanation_follow_up_retrieves_prior_topic(self) -> None:
        follow_up = "ga ngerti gua coba jelasin ulang"
        resp = self.service.handle_request(self._req(follow_up, _tsb_history(), mode="rag"))
        self.assertEqual(resp.outcome_type, "answered_grounded")
        self.assertNotEqual(resp.outcome_type, "abstention_insufficient_evidence")
        self.assertEqual(self.retriever.queries[0], f"{TSB_Q1} {follow_up}")
        self.assertTrue(any(s["source_id"] == "SRC-EDU-001" for s in resp.retrieved_sources))
        # Pastikan kueri OOS mandiri tetap tidak mewarisi topik lama
        self.assertEqual(_build_retrieval_query(OOS_Q2, _tsb_history()), OOS_Q2)


if __name__ == "__main__":
    unittest.main()
