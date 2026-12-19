import json
import pathlib
import sys
import time
from dataclasses import fields, is_dataclass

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

def make_request(req_id: str, query: str, mode: str) -> ChatRequest:
    payload = {
        "request_id": req_id,
        "mode": mode,
        "user_query": query,
        "allow_fallback": True,
    }
    if is_dataclass(ChatRequest):
        valid = {f.name for f in fields(ChatRequest)}
        payload = {k: v for k, v in payload.items() if k in valid}
    return ChatRequest(**payload)

def main() -> None:
    results_path = pathlib.Path("logs/eval_30_comparison_results.json")
    records = json.loads(results_path.read_text(encoding="utf-8"))

    cfg = load_config(env_file=".env")
    retriever = BM25CorpusRetriever(
        manifest_path="data/processed/corpus_manifest.json",
        chunks_path="data/processed/chunks.jsonl",
        top_k=4,
        min_score=0.30,
    )
    service = ChatService(
        config=cfg,
        llm_adapter=LLMProviderAdapter(config=cfg),
        retriever=retriever,
        safety_guard=SafetyGuard(),
        logger=StructuredJsonlLogger("logs/eval_30_events.jsonl"),
    )

    retried = 0
    for idx, rec in enumerate(records):
        if rec["outcome_type"] != "api_error":
            continue
        retried += 1
        print(f"Retrying [{rec['mode']:8s} | {rec['qid']}]...")
        req = make_request(f"{rec['mode'].upper()}-{rec['qid']}-RETRY", rec["query"], mode=rec["mode"])
        resp = service.handle_request(req)
        retrieved_ids = [s.get("source_id", "") for s in (resp.retrieved_sources or [])]
        gold_hit = (
            any(sid in rec["gold_sources"] for sid in retrieved_ids)
            if rec["gold_sources"]
            else None
        )
        records[idx].update({
            "outcome_type": resp.outcome_type,
            "provider_actual": resp.provider_actual,
            "model_actual": resp.model_actual,
            "fallback_used": resp.fallback_used,
            "citations_count": len(resp.citations),
            "citations": resp.citations,
            "citation_anomalies": resp.citation_anomalies,
            "retrieved_source_ids": retrieved_ids,
            "retrieval_gold_hit": gold_hit,
            "latency_sec": resp.latency_sec,
            "answer_text": resp.answer_text,
        })
        print(f"  -> outcome={resp.outcome_type} | prov={resp.provider_actual} | cit={len(resp.citations)} | {resp.latency_sec:.2f}s")
        time.sleep(4.0)

    results_path.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[OK] Selesai retry {retried} baris api_error. Total sisa api_error: {sum(1 for r in records if r['outcome_type'] == 'api_error')}")

if __name__ == "__main__":
    main()
