"""Evaluasi metrik Recall@k, Precision@k & Critical Hit Rate untuk Retrieval QA SiagaBanjir."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.retrieval.retriever import BM25CorpusRetriever


def evaluate_retriever(
    retriever: BM25CorpusRetriever,
    qa_path: Path = Path("tests/retrieval_qa_cdc.json"),
    k: int = 5,
    min_score: float = 0.15,
) -> dict[str, Any]:
    qa_data = json.loads(qa_path.read_text(encoding="utf-8"))
    queries = qa_data["queries"]

    rows: list[dict[str, Any]] = []
    for item in queries:
        res = retriever.retrieve(item["query"], top_k=k, min_score=min_score)
        got_ids = [c.chunk_id for c in res.chunks]
        rel = set(item["relevant_chunks"])
        hits = [cid for cid in got_ids if cid in rel]
        recall_k = len(hits) / len(rel) if rel else 0.0
        # Precision@k standar terhadap k slot evaluasi (atau min/actual? menggunakan len(hits)/k)
        precision_k = len(hits) / k
        rows.append(
            {
                "query_id": item["query_id"],
                "group": item["group"],
                "critical": bool(item["critical"]),
                "query": item["query"],
                "status": res.status,
                "relevant_chunks": item["relevant_chunks"],
                "retrieved_top_k": [(c.chunk_id, c.score) for c in res.chunks],
                "hit_count": len(hits),
                "has_hit": len(hits) > 0,
                "recall_at_k": round(recall_k, 4),
                "precision_at_k": round(precision_k, 4),
            }
        )

    def _agg(subset: list[dict[str, Any]]) -> dict[str, Any]:
        if not subset:
            return {"count": 0, "recall_at_k": 0.0, "precision_at_k": 0.0, "hit_rate": 0.0}
        return {
            "count": len(subset),
            "recall_at_k": round(sum(r["recall_at_k"] for r in subset) / len(subset), 4),
            "precision_at_k": round(sum(r["precision_at_k"] for r in subset) / len(subset), 4),
            "hits_ge_1": sum(1 for r in subset if r["has_hit"]),
        }

    cdc_rows = [r for r in rows if r["group"] == "cdc"]
    crit_rows = [r for r in rows if r["critical"]]
    ctrl_rows = [r for r in rows if r["group"] == "id_control"]
    return {
        "k": k,
        "min_score": min_score,
        "overall": _agg(rows),
        "cdc": _agg(cdc_rows),
        "critical": _agg(crit_rows),
        "id_control": _agg(ctrl_rows),
        "details": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate BM25CorpusRetriever on CDC + Control QA set.")
    parser.add_argument("--manifest", default="data/processed/corpus_manifest.json")
    parser.add_argument("--chunks", default="data/processed/chunks.jsonl")
    parser.add_argument("--qa", default="tests/retrieval_qa_cdc.json")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--min-score", type=float, default=0.15)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    ret = BM25CorpusRetriever(args.manifest, args.chunks, top_k=args.k, min_score=args.min_score)
    report = evaluate_retriever(ret, Path(args.qa), k=args.k, min_score=args.min_score)
    print("OVERALL:", report["overall"])
    print("CDC    :", report["cdc"])
    print("CRIT   :", report["critical"])
    print("CTRL   :", report["id_control"])
    for r in report["details"]:
        print(f"  {r['query_id']} [{r['group']}{'*' if r['critical'] else ' '}] R@{args.k}={r['recall_at_k']} P@{args.k}={r['precision_at_k']} got={r['retrieved_top_k']}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
