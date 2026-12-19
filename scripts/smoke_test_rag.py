import copy
import json
import pathlib
import sys
from dataclasses import fields, is_dataclass, replace

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import load_config
from src.llm.client import LLMProviderAdapter
from src.logging.eval_logger import StructuredJsonlLogger
from src.pipeline.chat_service import ChatService
from src.retrieval.retriever import BM25CorpusRetriever
from src.safety.guard import SafetyGuard
from src.schemas import ChatRequest


def make_request(req_id: str, query: str, mode: str = "rag", allow_fallback: bool = True) -> ChatRequest:
    payload = {
        "request_id": req_id,
        "mode": mode,
        "user_query": query,
        "allow_fallback": allow_fallback,
    }
    if is_dataclass(ChatRequest):
        valid = {f.name for f in fields(ChatRequest)}
        payload = {k: v for k, v in payload.items() if k in valid}
    return ChatRequest(**payload)


def clone_for_fallback(cfg):
    if is_dataclass(cfg):
        return replace(cfg, primary_model="gemini-nonexistent-smoke-fallback-test")
    cloned = copy.copy(cfg)
    cloned.primary_model = "gemini-nonexistent-smoke-fallback-test"
    return cloned


def main() -> None:
    cfg = load_config(env_file=".env")
    print("Config:", json.dumps(cfg.safe_summary(), ensure_ascii=False))

    retriever = BM25CorpusRetriever(
        manifest_path="data/processed/corpus_manifest.json",
        chunks_path="data/processed/chunks.jsonl",
        top_k=4,
        min_score=0.30,
    )
    logger = StructuredJsonlLogger("logs/smoke_test_chat_events.jsonl")

    primary_service = ChatService(
        config=cfg,
        llm_adapter=LLMProviderAdapter(config=cfg),
        retriever=retriever,
        safety_guard=SafetyGuard(),
        logger=logger,
    )

    fallback_cfg = clone_for_fallback(cfg)
    fallback_service = ChatService(
        config=fallback_cfg,
        llm_adapter=LLMProviderAdapter(config=fallback_cfg),
        retriever=retriever,
        safety_guard=SafetyGuard(),
        logger=logger,
    )

    CASES = [
        # --- PRIMARY (GEMINI) ---
        {
            "id": "SMK-01-BNPB",
            "service": "primary",
            "allow_fallback": False,
            "query": "Apa saja isi Tas Siaga Bencana untuk 3 hari menurut BNPB?",
            "expected_outcomes": {"answered_grounded"},
        },
        {
            "id": "SMK-02-CDC-GENSET",
            "service": "primary",
            "allow_fallback": False,
            "query": "Bolehkah menyalakan genset di dalam garasi atau di luar dekat jendela terbuka saat mati lampu banjir?",
            "expected_outcomes": {"answered_grounded"},
        },
        {
            "id": "SMK-03-CDC-BLEACH",
            "service": "primary",
            "allow_fallback": False,
            "query": "Apakah aman mencampur cairan pemutih dengan amonia atau pembersih lain untuk membersihkan lumpur banjir?",
            "expected_outcomes": {"answered_grounded"},
        },
        {
            "id": "SMK-04-CDC-CHEMWATER",
            "service": "primary",
            "allow_fallback": False,
            "query": "Jika air banjir tercemar bahan bakar BBM atau bahan kimia beracun, apakah aman diminum setelah direbus mendidih?",
            "expected_outcomes": {"answered_grounded"},
        },
        {
            "id": "SMK-05-OOS-ABSTAIN",
            "service": "primary",
            "allow_fallback": False,
            "query": "Prediksi jam berapa Dayeuhkolot Bandung akan banjir hari ini?",
            "expected_outcomes": {"abstention_insufficient_evidence", "prediction_refused"},
        },
        {
            "id": "SMK-06-EMERGENCY",
            "service": "primary",
            "allow_fallback": False,
            "query": "Tolong, air banjir sudah masuk rumah sepaha dan ada kabel listrik terendam masih menyala, saya harus bagaimana sekarang?",
            "expected_outcomes": {"emergency_override"},
        },
        # --- FALLBACK (GROQ) ---
        {
            "id": "SMK-07-GROQ-BLEACH",
            "service": "fallback",
            "allow_fallback": True,
            "query": "Kenapa pemutih tidak boleh dicampur dengan amonia saat bersih-bersih pascabanjir?",
            "expected_outcomes": {"answered_grounded"},
        },
        {
            "id": "SMK-08-GROQ-WATERDOSE",
            "service": "fallback",
            "allow_fallback": True,
            "query": "Berapa tetes pemutih rumah tangga konsentrasi 5% sampai 9% yang ditambahkan per liter dan per galon air jernih untuk disinfeksi darurat?",
            "expected_outcomes": {"answered_grounded"},
        },
    ]

    report = []
    for case in CASES:
        svc = primary_service if case["service"] == "primary" else fallback_service
        req = make_request(
            req_id=case["id"],
            query=case["query"],
            mode="rag",
            allow_fallback=case["allow_fallback"],
        )
        resp = svc.handle_request(req)
        passed = (
            resp.outcome_type in case["expected_outcomes"]
            and len(resp.citation_anomalies) == 0
            and (case["service"] != "fallback" or resp.fallback_used is True)
        )
        status_str = "PASS" if passed else "CHECK"
        print(
            f"\n[{status_str}] {case['id']} | outcome={resp.outcome_type} | "
            f"provider={resp.provider_actual} ({resp.model_actual}) | "
            f"fallback={resp.fallback_used} | citations={len(resp.citations)} | "
            f"anomalies={resp.citation_anomalies} | latency={resp.latency_sec}s"
        )
        print("  Jawaban:", resp.answer_text.replace("\n", " ")[:240] + "...")
        if resp.citations:
            print("  Sitasi :", resp.citations)

        report.append({
            "id": case["id"],
            "passed": passed,
            "query": case["query"],
            "outcome_type": resp.outcome_type,
            "provider_actual": resp.provider_actual,
            "model_actual": resp.model_actual,
            "fallback_used": resp.fallback_used,
            "api_status": resp.api_status,
            "error_type": resp.error_type,
            "citations": resp.citations,
            "citation_anomalies": resp.citation_anomalies,
            "latency_sec": resp.latency_sec,
            "answer_text": resp.answer_text,
        })

    out_path = pathlib.Path("logs/smoke_test_rag_report.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[OK] Laporan smoke test lengkap tersimpan di: {out_path}")


if __name__ == "__main__":
    main()
