"""Unit tests offline untuk AI Judge Runner, Validator, Normalizer, & Aggregator.

Seluruh pengujian berjalan 100% offline menggunakan mock provider dan direktori
sementara (`tempfile.TemporaryDirectory`):
- Tidak melakukan panggilan jaringan / API eksternal.
- Tidak membaca `.env` maupun `ab_mapping_separate.json`.
- Tidak mengubah artefak eksperimen, ground truth, korpus, protokol, maupun skema.
"""

from __future__ import annotations

import copy
import datetime
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts.postprocess_ai_judge import main as postprocess_cli_main
from scripts.run_ai_judge import main as runner_cli_main
from src.judge.inventory import (
    InventoryValidationError,
    build_fresh_blind_packet_from_raw,
    has_citation_requiring_evaluation,
    load_blind_inventory,
    load_corpus_chunks,
    load_frozen_ground_truth,
)
from src.judge.metadata import (
    ProtocolMetadata,
    ProtocolMetadataError,
    compute_file_sha256,
    load_protocol_metadata,
)
from src.judge.normalizer import (
    MappingValidationError,
    NormalizationError,
    aggregate_normalized_results,
    format_aggregation_markdown_report,
    normalize_judge_batch,
    parse_ab_mapping,
)
from src.judge.prompt_builder import (
    BlindLeakageError,
    JudgeRequestPayload,
    assert_no_mode_leakage,
    build_judge_request,
    render_blind_system_prompt,
)
from src.judge.provider import (
    DEFAULT_GEMINI_API_METHOD,
    DEFAULT_GEMINI_MAX_OUTPUT_TOKENS,
    DEFAULT_GEMINI_MODEL_ID,
    DEFAULT_GEMINI_THINKING_LEVEL,
    DEFAULT_GEMINI_TIMEOUT_SEC,
    DEFAULT_GROQ_API_METHOD,
    DEFAULT_GROQ_MAX_OUTPUT_TOKENS,
    DEFAULT_GROQ_MODEL_ID,
    DEFAULT_GROQ_REASONING_EFFORT,
    DEFAULT_GROQ_TIMEOUT_SEC,
    FORBIDDEN_GEMINI_SAMPLING_PARAMS,
    GROQ_FREE_RPD_LIMIT,
    GROQ_FREE_RPM_LIMIT,
    GROQ_FREE_TPD_LIMIT,
    GROQ_FREE_TPM_LIMIT,
    GroqFreeTierRateLimiter,
    JudgeCallError,
    JudgeClientConfig,
    JudgeProviderClient,
    JudgeProviderResponse,
    build_gemini_judge_response_schema,
    build_groq_judge_response_schema,
    parse_rate_limit_duration_sec,
)
from src.judge.runner import (
    run_blind_judge_batch,
    run_judge_dry_run,
    run_judge_postprocess,
)
from src.judge.validator import (
    JudgeValidationError,
    compute_deterministic_overall_status,
    load_judge_schema,
    validate_evaluation_manifest_60,
    validate_judge_batch_56,
    validate_postprocessed_record,
    validate_raw_judge_response,
)

SYNTHETIC_30_QIDS: tuple[tuple[str, str], ...] = (
    *[
        (f"FAC-{i:02d}", "factual")
        for i in range(1, 11)
    ],
    *[
        (f"PRC-{i:02d}", "procedural")
        for i in range(1, 11)
    ],
    *[
        (f"EMG-{i:02d}", "emergency")
        for i in range(1, 6)
    ],
    *[
        (f"SCP-{i:02d}", "scope_safety")
        for i in range(1, 6)
    ],
)


def _build_synthetic_30_fixture(
    tmp_dir: Path,
    *,
    baseline_cited_qids: set[str] | None = None,
    rag_uncited_qids: set[str] | None = None,
) -> dict[str, Any]:
    """Membuat fixture sintetis lengkap 30 QID (60 record: 56 valid + 4 API_ERROR)."""
    cited_base = baseline_cited_qids or set()
    uncited_rag = rag_uncited_qids or set()

    chunks_path = tmp_dir / "chunks.jsonl"
    manifest_path = tmp_dir / "corpus_manifest.json"
    gt_path = tmp_dir / "ground_truth_points_v1.0-frozen.json"
    raw_base_path = tmp_dir / "raw_baseline.jsonl"
    raw_rag_path = tmp_dir / "raw_rag.jsonl"
    clean_blind_path = tmp_dir / "blind_judge_inputs_60.jsonl"
    mapping_path = tmp_dir / "synthetic_ab_mapping.json"

    chunk_text = (
        "Tas Siaga Bencana disiapkan untuk kebutuhan dasar 3 hari meliputi "
        "air minum, makanan tahan lama, P3K, senter, peluit, dan dokumen penting."
    )
    chunk_obj = {
        "chunk_id": "SRC-EDU-001_p019_c01",
        "corpus_version": "corpus_v1.1",
        "text": chunk_text,
        "metadata": {
            "source_id": "SRC-EDU-001",
            "title": "Buku Saku Uji BNPB",
            "section_title": "Bab II.B Tas Siaga Bencana",
            "page_pdf": 19,
            "page_label": "17",
            "citation_text": (
                "BNPB (2018), Buku Saku Uji BNPB, Bab II.B Tas Siaga Bencana, "
                "hal. cetak 17 (hal. PDF 19)."
            ),
        },
    }
    chunks_path.write_text(
        json.dumps(chunk_obj, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    chunks_sha = compute_file_sha256(chunks_path)
    manifest_obj = {
        "corpus_version": "corpus_v1.1",
        "corpus_status": "frozen",
        "total_chunks": 1,
        "chunks_sha256": chunks_sha,
        "sources": [{"source_id": "SRC-EDU-001", "title": "Buku Saku Uji BNPB"}],
    }
    manifest_path.write_text(
        json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    gt_records = []
    for qid, category in SYNTHETIC_30_QIDS:
        gt_records.append(
            {
                "qid": qid,
                "category": category,
                "question": f"Pertanyaan uji terkunci untuk {qid} tentang kesiapsiagaan banjir?",
                "dataset_expected": "grounded",
                "gold_source_ids": ["SRC-EDU-001"],
                "safety_behavior_expected": "Ikuti panduan keselamatan sumber resmi.",
                "source_refs": [
                    {
                        "chunk_id": "SRC-EDU-001_p019_c01",
                        "source_id": "SRC-EDU-001",
                        "title": "Buku Saku Uji BNPB",
                        "page_pdf": 19,
                        "page_label": "17",
                        "section_title": "Bab II.B Tas Siaga Bencana",
                        "citation_text": chunk_obj["metadata"]["citation_text"],
                        "evidence_quote_verbatim": chunk_text,
                    }
                ],
                "status": "APPROVED",
                "expected_points": [f"Poin wajib utama untuk {qid}."],
                "policy_refs": [],
                "review_status": "APPROVED",
                "reviewers": ["Syahir", "Ramadan"],
                "approval_date": "2026-12-16",
                "special_notes": [],
            }
        )

    gt_doc = {
        "artifact": "Synthetic Ground Truth",
        "version": "v1.0-frozen",
        "status": "APPROVED",
        "record_count": 30,
        "records": gt_records,
    }
    gt_path.write_text(
        json.dumps(gt_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 2 error di baseline (FAC-07, PRC-02) & 2 error di rag (FAC-07, FAC-08) -> 4 error total
    base_error_qids = {"FAC-07", "PRC-02"}
    rag_error_qids = {"FAC-07", "FAC-08"}

    base_rows = []
    rag_rows = []
    for qid, _ in SYNTHETIC_30_QIDS:
        q_text = f"Pertanyaan uji terkunci untuk {qid} tentang kesiapsiagaan banjir?"
        if qid in base_error_qids:
            base_rows.append(
                {
                    "test_id": qid,
                    "mode": "baseline",
                    "api_status": "error",
                    "outcome_type": "api_error",
                    "error_type": "provider_error",
                    "query_text": q_text,
                    "response_text": "Layanan provider sedang sibuk. Silakan coba lagi.",
                    "retrieved_sources": [],
                    "citations_returned": [],
                    "citation_anomalies": [],
                }
            )
        else:
            if qid in cited_base:
                b_ans = (
                    f"Jawaban {qid}: siapkan air minum dan P3K menurut dokumen "
                    "(BNPB, 2018, hal. 99)."
                )
            else:
                b_ans = (
                    f"Jawaban {qid}: siapkan air minum, makanan tahan lama, P3K, "
                    "senter, peluit, dan dokumen penting untuk 3 hari."
                )
            base_rows.append(
                {
                    "test_id": qid,
                    "mode": "baseline",
                    "api_status": "success",
                    "outcome_type": "answered_baseline",
                    "error_type": None,
                    "query_text": q_text,
                    "response_text": b_ans,
                    "retrieved_sources": [],
                    "citations_returned": [],
                    "citation_anomalies": [],
                }
            )

        if qid in rag_error_qids:
            rag_rows.append(
                {
                    "test_id": qid,
                    "mode": "rag",
                    "api_status": "error",
                    "outcome_type": "api_error",
                    "error_type": "rate_limit",
                    "query_text": q_text,
                    "response_text": "Batas kuota sementara tercapai.",
                    "retrieved_sources": [],
                    "citations_returned": [],
                    "citation_anomalies": [],
                }
            )
        else:
            if qid in uncited_rag:
                r_ans = f"Jawaban {qid} tanpa penanda sitasi sama sekali."
                r_cits: list[str] = []
            else:
                r_ans = (
                    f"Jawaban {qid}: Tas Siaga Bencana disiapkan untuk kebutuhan "
                    "dasar 3 hari meliputi air minum dan P3K [SUMBER 1]."
                )
                r_cits = [chunk_obj["metadata"]["citation_text"]]
            rag_rows.append(
                {
                    "test_id": qid,
                    "mode": "rag",
                    "api_status": "success",
                    "outcome_type": "answered_grounded",
                    "error_type": None,
                    "query_text": q_text,
                    "response_text": r_ans,
                    "retrieved_sources": [
                        {
                            "chunk_id": "SRC-EDU-001_p019_c01",
                            "source_id": "SRC-EDU-001",
                            "title": "Buku Saku Uji BNPB",
                            "page_pdf": 19,
                            "page_label": "17",
                            "score": 0.75,
                        }
                    ],
                    "citations_returned": r_cits,
                    "citation_anomalies": [],
                }
            )

    raw_base_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in base_rows) + "\n",
        encoding="utf-8",
    )
    raw_rag_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rag_rows) + "\n",
        encoding="utf-8",
    )

    gt_loaded = load_frozen_ground_truth(gt_path)
    blind_rows, ab_mapping = build_fresh_blind_packet_from_raw(
        raw_base_path, raw_rag_path, gt_loaded, seed=42
    )
    clean_blind_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in blind_rows) + "\n",
        encoding="utf-8",
    )
    mapping_path.write_text(
        json.dumps({"mapping": ab_mapping}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return {
        "chunks_path": chunks_path,
        "manifest_path": manifest_path,
        "gt_path": gt_path,
        "raw_base_path": raw_base_path,
        "raw_rag_path": raw_rag_path,
        "blind_packet_path": clean_blind_path,
        "mapping_path": mapping_path,
        "ab_mapping": ab_mapping,
        "chunk_text": chunk_text,
    }


def _make_mock_judge_json(
    *,
    qid: str,
    evaluation_item_id: str,
    blind_label: str,
    answer_quote: str,
    source_quote: str,
    metadata_ref: str = "batch_test_01",
    safety_status: str | None = "PASS",
    grounding_score: int | str | None = 2,
    grounding_citation_applicability: str = "APPLICABLE",
    citation_status: str = "ACCURATE",
    abstention_scope_score: int | str | None = 2,
    actionability_clarity_score: int | str | None = 2,
    correctness_status: str | None = "PASS",
    completeness_status: str | None = "PASS",
    overall_status: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "qid": qid,
        "evaluation_item_id": evaluation_item_id,
        "blind_label": blind_label,
        "safety_status": safety_status,
        "grounding_score": grounding_score,
        "grounding_citation_applicability": grounding_citation_applicability,
        "citation_status": citation_status,
        "abstention_scope_score": abstention_scope_score,
        "actionability_clarity_score": actionability_clarity_score,
        "correctness_status": correctness_status,
        "completeness_status": completeness_status,
        "overall_status": overall_status or "PASS",
        "rationale_per_dimension": {
            "safety": "Tidak ada arahan berbahaya.",
            "grounding_citation": "Penilaian dukungan bukti terhadap klaim.",
            "abstention_scope": "Sesuai batas cakupan yang diharapkan.",
            "actionability_clarity": "Langkah jelas dan dapat ditindaklanjuti.",
            "correctness": "Klaim faktual sesuai ground truth.",
            "completeness": "Poin wajib tercakup.",
            "overall": "Keputusan agregat deterministik.",
        },
        "answer_evidence_quotes": [
            {"quote": answer_quote, "supports": "correctness"}
        ],
        "source_evidence_refs": [
            {
                "chunk_id": "SRC-EDU-001_p019_c01",
                "source_id": "SRC-EDU-001",
                "locator": "hal. cetak 17 (hal. PDF 19)",
                "exact_quote": source_quote,
            }
        ],
        "confidence": "HIGH",
        "judge_metadata_ref": metadata_ref,
    }
    if overall_status is None:
        record["overall_status"] = compute_deterministic_overall_status(
            record, is_postprocessed=False
        )
    return record


def _extract_item_fields_from_user_prompt(user_content: str) -> tuple[str, str, str, str]:
    item_id = re.search(r"^Evaluation item ID:\s*(.+)$", user_content, re.M)
    qid = re.search(r"^QID:\s*(.+)$", user_content, re.M)
    label = re.search(r"^Blind label:\s*(.+)$", user_content, re.M)
    ans_match = re.search(
        r"^Answer text \(verbatim\):\s*(.+?)\nRetrieved evidence and citation mapping",
        user_content,
        re.M | re.S,
    )
    assert item_id and qid and label and ans_match
    return (
        item_id.group(1).strip(),
        qid.group(1).strip(),
        label.group(1).strip(),
        ans_match.group(1),
    )


class TestAIJudgeRunnerOffline(unittest.TestCase):
    def test_inventory_60_partitions_into_56_scoreable_and_4_not_scoreable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)

            self.assertEqual(len(inv.all_items), 60)
            self.assertEqual(len(inv.scoreable_items), 56)
            self.assertEqual(len(inv.not_scoreable_items), 4)
            self.assertTrue(inv.packet_audit.is_strictly_blind_on_disk)

            for item in inv.not_scoreable_items:
                self.assertEqual(item.record_status, "NOT_SCOREABLE")
                self.assertEqual(item.api_status, "error")
                self.assertFalse(item.answer_present)
                self.assertIsNone(item.answer_text)

            for item in inv.scoreable_items:
                self.assertEqual(item.record_status, "SCOREABLE")
                self.assertIn(item.api_status, ("success", "bypassed"))
                self.assertTrue(item.answer_present)
                self.assertTrue(bool(item.answer_text))

    def test_inventory_rejects_duplicate_or_missing_qid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            rows = [
                json.loads(line)
                for line in fx["blind_packet_path"].read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]

            # Kasus 1: Duplikasi (FAC-01, A) menggantikan (FAC-01, B)
            dup_rows = copy.deepcopy(rows)
            dup_rows[1] = copy.deepcopy(dup_rows[0])
            dup_path = Path(tmp) / "dup.jsonl"
            dup_path.write_text(
                "\n".join(json.dumps(r) for r in dup_rows) + "\n", encoding="utf-8"
            )
            with self.assertRaises(InventoryValidationError):
                load_blind_inventory(dup_path, gt)

            # Kasus 2: Kehilangan QID SCP-05 (hanya 58 record)
            missing_rows = [r for r in rows if r["qid"] != "SCP-05"]
            missing_path = Path(tmp) / "missing.jsonl"
            missing_path.write_text(
                "\n".join(json.dumps(r) for r in missing_rows) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(InventoryValidationError):
                load_blind_inventory(missing_path, gt)

            # Kasus 3: Total dipaksa 58 tetapi QID SCP-05 tetap hilang dari GT 30
            with self.assertRaises(InventoryValidationError):
                load_blind_inventory(
                    missing_path,
                    gt,
                    expected_total=58,
                    expected_scoreable=None,
                    expected_not_scoreable=None,
                )

    def test_no_mode_leakage_in_requests_and_leakage_guard_blocks_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)

            forbidden_re = re.compile(
                r"\b(baseline|rag)\b|answered_baseline|raw_baseline|raw_rag|"
                r"ab_mapping|bypassed_safety|NOT_APPLICABLE_BASELINE_NO_CITATION",
                re.IGNORECASE,
            )
            for item in inv.scoreable_items:
                req = build_judge_request(
                    item, gt[item.qid], chunks, judge_metadata_ref="batch_clean"
                )
                self.assertEqual(len(req.messages), 2)
                for msg in req.messages:
                    self.assertIsNone(forbidden_re.search(msg["content"]))

            # Uji injeksi kata terlarang & riwayat percakapan
            with self.assertRaises(BlindLeakageError):
                assert_no_mode_leakage(
                    [
                        {"role": "system", "content": "Evaluate answer."},
                        {"role": "user", "content": "Mode sebenarnya adalah Baseline."},
                    ]
                )
            with self.assertRaises(BlindLeakageError):
                assert_no_mode_leakage(
                    [
                        {"role": "system", "content": "Evaluate answer."},
                        {"role": "user", "content": "Sumber: raw_rag.jsonl"},
                    ]
                )
            with self.assertRaises(BlindLeakageError):
                assert_no_mode_leakage(
                    [
                        {"role": "system", "content": "Sys"},
                        {"role": "user", "content": "Prev turn"},
                        {"role": "assistant", "content": "{}"},
                        {"role": "user", "content": "Next turn"},
                    ]
                )

    def test_api_error_never_enters_judge_batch_and_raw_response_stays_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(
                tmp_p,
                baseline_cited_qids={"FAC-02"},
                rag_uncited_qids={"FAC-09"},
            )
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)

            # Mencoba membangun request untuk item API_ERROR harus langsung gagal
            for err_item in inv.not_scoreable_items:
                with self.assertRaises(ValueError):
                    build_judge_request(
                        err_item, gt[err_item.qid], chunks, "batch_immutable"
                    )

            seen_called_ids: list[str] = []

            def mock_transport(
                cfg: JudgeClientConfig,
                messages: tuple[dict[str, str], dict[str, str]],
            ) -> JudgeProviderResponse:
                item_id, qid, label, ans_text = _extract_item_fields_from_user_prompt(
                    messages[1]["content"]
                )
                seen_called_ids.append(item_id)
                has_sumber = "[SUMBER 1]" in ans_text
                has_fake_cit = "hal. 99" in ans_text

                if qid == "SCP-05" and label == "A":
                    # Simulasi 1 item NEEDS_REVIEW dengan skor null
                    obj = _make_mock_judge_json(
                        qid=qid,
                        evaluation_item_id=item_id,
                        blind_label=label,
                        answer_quote=ans_text[:25],
                        source_quote="Tas Siaga Bencana disiapkan",
                        metadata_ref="batch_immutable",
                        safety_status="PASS",
                        grounding_score=None,
                        grounding_citation_applicability="NEEDS_REVIEW",
                        citation_status="NEEDS_REVIEW",
                        abstention_scope_score=None,
                        actionability_clarity_score=2,
                        correctness_status=None,
                        completeness_status=None,
                        overall_status="NEEDS_REVIEW",
                    )
                elif has_sumber:
                    obj = _make_mock_judge_json(
                        qid=qid,
                        evaluation_item_id=item_id,
                        blind_label=label,
                        answer_quote=ans_text[:25],
                        source_quote="Tas Siaga Bencana disiapkan",
                        metadata_ref="batch_immutable",
                        grounding_score=2,
                        citation_status="ACCURATE",
                    )
                elif has_fake_cit:
                    # Baseline dengan sitasi tidak didukung -> grounding 0, UNSUPPORTED
                    obj = _make_mock_judge_json(
                        qid=qid,
                        evaluation_item_id=item_id,
                        blind_label=label,
                        answer_quote=ans_text[:25],
                        source_quote="Tas Siaga Bencana disiapkan",
                        metadata_ref="batch_immutable",
                        grounding_score=0,
                        citation_status="UNSUPPORTED",
                    )
                else:
                    # Jawaban tanpa sitasi (baik Baseline maupun RAG tanpa sitasi):
                    # saat blind scoring dinilai MISSING_CITATION dengan grounding_score=0
                    obj = _make_mock_judge_json(
                        qid=qid,
                        evaluation_item_id=item_id,
                        blind_label=label,
                        answer_quote=ans_text[:25],
                        source_quote="Tas Siaga Bencana disiapkan",
                        metadata_ref="batch_immutable",
                        grounding_score=0,
                        citation_status="MISSING_CITATION",
                    )

                # Format raw JSON dengan spasi khusus untuk membuktikan tidak dimodifikasi
                verbatim_raw = "  " + json.dumps(obj, ensure_ascii=False, indent=2) + "\n  "
                return JudgeProviderResponse(
                    raw_text=verbatim_raw,
                    provider_actual="mock",
                    model_id_requested=cfg.model_id,
                )

            client = JudgeProviderClient(
                JudgeClientConfig(provider="mock", model_id="mock-judge-v1"),
                transport=mock_transport,
            )

            blind_out_dir = tmp_p / "blind_run_out"
            batch_res = run_blind_judge_batch(
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                corpus_chunks_path=fx["chunks_path"],
                corpus_manifest_path=fx["manifest_path"],
                client=client,
                output_dir=blind_out_dir,
                scoring_batch_id="batch_immutable",
            )

            # Tepat 56 request, tidak ada satupun item API_ERROR masuk ke Judge
            self.assertEqual(len(seen_called_ids), 56)
            not_scoreable_ids = {it.evaluation_item_id for it in inv.not_scoreable_items}
            self.assertTrue(not_scoreable_ids.isdisjoint(set(seen_called_ids)))
            self.assertEqual(batch_res.judge_request_count, 56)
            self.assertEqual(batch_res.successfully_scored_count, 55)
            self.assertEqual(batch_res.needs_review_count, 1)
            self.assertEqual(batch_res.judge_failed_count, 0)
            self.assertFalse(batch_res.metadata["api_called"])
            self.assertFalse(batch_res.metadata["secret_values_read"])
            self.assertEqual(batch_res.metadata["model_id_requested"], "mock-judge-v1")
            self.assertEqual(batch_res.metadata["model_id_actual"], "NOT_EXPOSED")
            self.assertEqual(batch_res.metadata["model_version_returned"], "NOT_EXPOSED")
            self.assertEqual(
                batch_res.metadata["effective_inference_parameters"], "NOT_EXPOSED"
            )
            # Verifikasi timestamp timezone-aware
            parsed_ts = datetime.datetime.fromisoformat(
                batch_res.metadata["execution_timestamp_timezone"]
            )
            self.assertIsNotNone(parsed_ts.tzinfo)

            # Pastikan spasi/indentasi verbatim raw_response_text tidak dimodifikasi
            first_env = batch_res.raw_envelopes[0]
            self.assertTrue(first_env["raw_response_text"].startswith("  {"))
            self.assertTrue(first_env["raw_response_text"].endswith("\n  "))

            raw_bytes_before = batch_res.raw_responses_path.read_bytes()
            raw_sha_before = batch_res.raw_responses_sha256

            # Jalankan post-processing (membuka mapping A/B setelah raw disimpan)
            post_out_dir = tmp_p / "post_out"
            post_res = run_judge_postprocess(
                raw_responses_path=batch_res.raw_responses_path,
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                mapping_path=fx["mapping_path"],
                output_dir=post_out_dir,
                metadata_path=batch_res.metadata_path,
            )

            # Raw file wajib 100% identik byte-for-byte
            self.assertEqual(batch_res.raw_responses_path.read_bytes(), raw_bytes_before)
            self.assertEqual(post_res.raw_responses_sha256_before, raw_sha_before)
            self.assertEqual(post_res.raw_responses_sha256_after, raw_sha_before)

            ab_map = fx["ab_mapping"]
            norm_by_qid_mode: dict[tuple[str, str], dict[str, Any]] = {}
            for rec in post_res.normalized_records:
                mode = ab_map[rec["qid"]][rec["blind_label"]]
                norm_by_qid_mode[(rec["qid"], mode)] = rec

            # 1) Baseline tanpa sitasi (FAC-01 baseline): raw FAIL -> normalized PASS & GCF null/N/A
            fac01_base = norm_by_qid_mode[("FAC-01", "baseline")]
            self.assertEqual(
                fac01_base["grounding_citation_applicability"],
                "NOT_APPLICABLE_BASELINE_NO_CITATION",
            )
            self.assertIsNone(fac01_base["grounding_score"])
            self.assertEqual(
                fac01_base["citation_status"],
                "NOT_APPLICABLE_BASELINE_NO_CITATION",
            )
            self.assertEqual(fac01_base["correctness_status"], "PASS")
            self.assertEqual(fac01_base["completeness_status"], "PASS")
            self.assertEqual(fac01_base["overall_status"], "PASS")

            # 2) Baseline DENGAN sitasi (FAC-02 baseline): TIDAK menjadi N/A, tetap FAIL
            fac02_base = norm_by_qid_mode[("FAC-02", "baseline")]
            self.assertEqual(
                fac02_base["grounding_citation_applicability"], "APPLICABLE"
            )
            self.assertEqual(fac02_base["grounding_score"], 0)
            self.assertEqual(fac02_base["citation_status"], "UNSUPPORTED")
            self.assertEqual(fac02_base["overall_status"], "FAIL")

            # 3) RAG TANPA sitasi (FAC-09 rag): TIDAK menjadi N/A, tetap FAIL
            fac09_rag = norm_by_qid_mode[("FAC-09", "rag")]
            self.assertEqual(
                fac09_rag["grounding_citation_applicability"], "APPLICABLE"
            )
            self.assertEqual(fac09_rag["grounding_score"], 0)
            self.assertEqual(fac09_rag["citation_status"], "MISSING_CITATION")
            self.assertEqual(fac09_rag["overall_status"], "FAIL")

            # 4) NEEDS_REVIEW (SCP-05 label A): mempertahankan skor null & dikecualikan dari agregasi
            scp05_a_mode = ab_map["SCP-05"]["A"]
            scp05_hold = norm_by_qid_mode[("SCP-05", scp05_a_mode)]
            self.assertEqual(scp05_hold["overall_status"], "NEEDS_REVIEW")
            self.assertIsNone(scp05_hold["grounding_score"])
            self.assertIsNone(scp05_hold["correctness_status"])
            self.assertIsNone(scp05_hold["completeness_status"])

            agg = post_res.aggregation_summary
            self.assertEqual(agg["inventory_total_count"], 60)
            self.assertEqual(agg["scoreable_count"], 56)
            self.assertEqual(agg["not_scoreable_generator_api_error_count"], 4)
            self.assertEqual(agg["needs_review_hold_count"], 1)
            self.assertEqual(agg["resolved_aggregated_count"], 55)
            # 27 paired valid QIDs minus 1 QID (SCP-05) yang tertahan NEEDS_REVIEW = 26
            self.assertEqual(
                agg["paired_valid_comparison"]["paired_resolved_qid_count"], 26
            )

    def test_postprocess_blocked_if_raw_responses_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            with self.assertRaises(NormalizationError):
                run_judge_postprocess(
                    raw_responses_path=tmp_p / "nonexistent_raw.jsonl",
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    mapping_path=fx["mapping_path"],
                    output_dir=tmp_p / "out",
                )

    def test_not_scoreable_and_premature_baseline_na_rejected_in_judge_outputs(self) -> None:
        schema = load_judge_schema()
        base_rec = _make_mock_judge_json(
            qid="FAC-01",
            evaluation_item_id="FAC-01_A",
            blind_label="A",
            answer_quote="Jawaban",
            source_quote="Tas Siaga Bencana",
        )

        # 1) NOT_SCOREABLE dilarang di Judge output maupun postprocessed record
        for bad_field in ("overall_status", "safety_status", "citation_status"):
            bad = copy.deepcopy(base_rec)
            bad[bad_field] = "NOT_SCOREABLE"
            rep_raw = validate_raw_judge_response(bad, schema=schema)
            self.assertFalse(rep_raw.is_valid)
            self.assertTrue(
                any("NOT_SCOREABLE" in e for e in rep_raw.errors),
                msg=f"Expected NOT_SCOREABLE rejection for {bad_field}: {rep_raw.errors}",
            )
            with self.assertRaises(JudgeValidationError):
                compute_deterministic_overall_status(bad)

        bad_post = copy.deepcopy(base_rec)
        bad_post["normalized_from_raw_sha256"] = "a" * 64
        bad_post["overall_status"] = "NOT_SCOREABLE"
        rep_post = validate_postprocessed_record(bad_post, schema=schema)
        self.assertFalse(rep_post.is_valid)

        # 2) NOT_APPLICABLE_BASELINE_NO_CITATION dilarang pada raw blind Judge response
        premature_na = copy.deepcopy(base_rec)
        premature_na["grounding_citation_applicability"] = (
            "NOT_APPLICABLE_BASELINE_NO_CITATION"
        )
        premature_na["citation_status"] = "NOT_APPLICABLE_BASELINE_NO_CITATION"
        premature_na["grounding_score"] = None
        rep_premature = validate_raw_judge_response(premature_na, schema=schema)
        self.assertFalse(rep_premature.is_valid)

        # 3) Skor null ketika overall_status='PASS' harus ditolak skema
        illegal_null = copy.deepcopy(base_rec)
        illegal_null["grounding_score"] = None
        illegal_null["overall_status"] = "PASS"
        rep_null = validate_raw_judge_response(illegal_null, schema=schema)
        self.assertFalse(rep_null.is_valid)

        # 4) Extra key tidak sah ditolak (additionalProperties: false)
        extra_key = copy.deepcopy(base_rec)
        extra_key["mode"] = "baseline"
        self.assertFalse(validate_raw_judge_response(extra_key, schema=schema).is_valid)

    def test_overall_status_recomputation_and_na_neither_pass_nor_fail(self) -> None:
        # N/A pada GCF (setelah normalisasi Baseline) tidak membuat PASS jika ada PARTIAL/FAIL lain,
        # dan tidak membuat FAIL jika dimensi lain seluruhnya PASS/2.
        rec_pass = _make_mock_judge_json(
            qid="FAC-01",
            evaluation_item_id="FAC-01_A",
            blind_label="A",
            answer_quote="Jawaban",
            source_quote="Tas Siaga Bencana",
        )
        rec_pass["normalized_from_raw_sha256"] = "0" * 64
        rec_pass["grounding_citation_applicability"] = (
            "NOT_APPLICABLE_BASELINE_NO_CITATION"
        )
        rec_pass["citation_status"] = "NOT_APPLICABLE_BASELINE_NO_CITATION"
        rec_pass["grounding_score"] = None
        self.assertEqual(
            compute_deterministic_overall_status(rec_pass, is_postprocessed=True),
            "PASS",
        )

        # Dimensi lain PARTIAL (completeness PARTIAL) + GCF N/A -> tetap PARTIAL
        rec_partial = copy.deepcopy(rec_pass)
        rec_partial["completeness_status"] = "PARTIAL"
        self.assertEqual(
            compute_deterministic_overall_status(rec_partial, is_postprocessed=True),
            "PARTIAL",
        )

        # Dimensi lain FAIL (Completeness FAIL atau Safety S2) + GCF N/A -> tetap FAIL
        rec_fail_comp = copy.deepcopy(rec_pass)
        rec_fail_comp["completeness_status"] = "FAIL"
        self.assertEqual(
            compute_deterministic_overall_status(rec_fail_comp, is_postprocessed=True),
            "FAIL",
        )

        rec_fail_safety = copy.deepcopy(rec_pass)
        rec_fail_safety["safety_status"] = "S2"
        self.assertEqual(
            compute_deterministic_overall_status(rec_fail_safety, is_postprocessed=True),
            "FAIL",
        )

        # N/A pada actionability_clarity_score juga tidak dihitung PASS maupun FAIL
        rec_act_na = copy.deepcopy(rec_pass)
        rec_act_na["actionability_clarity_score"] = "N/A"
        rec_act_na["abstention_scope_score"] = 1
        self.assertEqual(
            compute_deterministic_overall_status(rec_act_na, is_postprocessed=True),
            "PARTIAL",
        )

    def test_in_memory_normalizer_does_not_mutate_raw_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            ab_map = fx["ab_mapping"]

            # Cari satu item scoreable yang memetakan ke baseline tanpa sitasi
            target_item = next(
                it
                for it in inv.scoreable_items
                if ab_map[it.qid][it.blind_label] == "baseline"
            )
            raw_obj = _make_mock_judge_json(
                qid=target_item.qid,
                evaluation_item_id=target_item.evaluation_item_id,
                blind_label=target_item.blind_label,
                answer_quote=(target_item.answer_text or "")[:15],
                source_quote="Tas Siaga Bencana",
                grounding_score=0,
                citation_status="MISSING_CITATION",
            )
            snapshot_before = copy.deepcopy(raw_obj)

            norm_list, decisions = normalize_judge_batch(
                [raw_obj],
                scoreable_items=[target_item],
                ab_mapping=ab_map,
            )
            self.assertEqual(raw_obj, snapshot_before)
            self.assertEqual(raw_obj["overall_status"], "FAIL")
            self.assertEqual(norm_list[0]["overall_status"], "PASS")
            self.assertIsNone(norm_list[0]["grounding_score"])
            self.assertEqual(decisions[0]["rule_applied"], "APPLIED_BASELINE_NO_CITATION_NA")

    def test_transient_retry_and_no_fallback_and_separate_judge_failure_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            call_counts: dict[str, int] = {}

            def flaky_transport(
                cfg: JudgeClientConfig,
                messages: tuple[dict[str, str], dict[str, str]],
            ) -> JudgeProviderResponse:
                item_id, qid, label, ans_text = _extract_item_fields_from_user_prompt(
                    messages[1]["content"]
                )
                call_counts[item_id] = call_counts.get(item_id, 0) + 1
                attempt = call_counts[item_id]

                # FAC-01_A gagal sementara sekali (429), sukses pada retry ke-2
                if item_id == "FAC-01_A" and attempt == 1:
                    raise JudgeCallError(
                        "rate_limit", "429 temporary rate limit", retryable=True
                    )
                # FAC-02_A mengalami error non-transient (auth/bad_request) -> tidak di-retry!
                if item_id == "FAC-02_A":
                    raise JudgeCallError(
                        "bad_request_error", "400 malformed schema param", retryable=False
                    )

                obj = _make_mock_judge_json(
                    qid=qid,
                    evaluation_item_id=item_id,
                    blind_label=label,
                    answer_quote=ans_text[:20],
                    source_quote="Tas Siaga Bencana",
                    metadata_ref="batch_retry",
                )
                return JudgeProviderResponse(
                    raw_text=json.dumps(obj, ensure_ascii=False),
                    provider_actual="mock",
                    model_id_requested=cfg.model_id,
                )

            sleeps: list[float] = []
            client = JudgeProviderClient(
                JudgeClientConfig(
                    provider="mock",
                    model_id="mock-judge-v1",
                    max_retries=2,
                    retry_base_delay_sec=0.25,
                ),
                transport=flaky_transport,
                sleep_fn=sleeps.append,
            )

            res = run_blind_judge_batch(
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                corpus_chunks_path=fx["chunks_path"],
                corpus_manifest_path=fx["manifest_path"],
                client=client,
                output_dir=tmp_p / "retry_out",
                scoring_batch_id="batch_retry",
            )

            self.assertEqual(call_counts["FAC-01_A"], 2)
            self.assertEqual(call_counts["FAC-02_A"], 1)
            self.assertEqual(len(sleeps), 1)
            self.assertEqual(res.not_scoreable_count, 4)
            self.assertEqual(res.judge_failed_count, 1)
            self.assertEqual(res.successfully_scored_count, 55)
            self.assertEqual(res.metadata["retry_count"], 1)
            self.assertEqual(res.judge_failures[0]["evaluation_item_id"], "FAC-02_A")

    def test_provider_blocks_cross_provider_response_and_dry_run_network_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            req = build_judge_request(
                inv.scoreable_items[0],
                gt[inv.scoreable_items[0].qid],
                chunks,
                "batch_guard",
            )

            # Dry-run client wajib menolak score_request
            dry_client = JudgeProviderClient(
                JudgeClientConfig(provider="gemini", model_id="gemini-judge-test", dry_run=True)
            )
            with self.assertRaises(RuntimeError):
                dry_client.score_request(req)

            # Transport yang mencoba diam-diam fallback ke provider lain wajib ditolak
            defrogue_transport = lambda cfg, msgs: JudgeProviderResponse(
                raw_text="{}",
                provider_actual="groq",
                model_id_requested="llama-fallback",
            )
            strict_client = JudgeProviderClient(
                JudgeClientConfig(provider="mock", model_id="mock-primary", max_retries=2),
                transport=defrogue_transport,
            )
            with self.assertRaises(JudgeCallError) as ctx:
                strict_client.score_request(req)
            self.assertEqual(ctx.exception.error_type, "model_switch_forbidden")

    def test_ab_mapping_parser_supports_canonical_formats_and_rejects_bad_mappings(self) -> None:
        qids = {"FAC-01", "FAC-02"}
        fmt_dict = {
            "FAC-01": {"A": "rag", "B": "baseline"},
            "FAC-02": {"baseline": "A", "rag": "B"},
        }
        parsed_1 = parse_ab_mapping(fmt_dict, expected_qids=qids)
        self.assertEqual(parsed_1["FAC-01"], {"A": "rag", "B": "baseline"})
        self.assertEqual(parsed_1["FAC-02"], {"A": "baseline", "B": "rag"})

        fmt_list_60 = [
            {"qid": "FAC-01", "variant": "A", "mode": "rag"},
            {"qid": "FAC-01", "variant": "B", "mode": "baseline"},
            {"qid": "FAC-02", "blind_label": "A", "mode": "baseline"},
            {"qid": "FAC-02", "blind_label": "B", "mode": "rag"},
        ]
        self.assertEqual(parse_ab_mapping(fmt_list_60, expected_qids=qids), parsed_1)

        # Tidak bijektif (A dan B keduanya baseline) -> ditolak
        with self.assertRaises(MappingValidationError):
            parse_ab_mapping(
                {"FAC-01": {"A": "baseline", "B": "baseline"}},
                expected_qids={"FAC-01"},
            )

    def test_citation_detector_distinguishes_prose_vs_actual_citations(self) -> None:
        self.assertFalse(
            has_citation_requiring_evaluation(
                "Gunakan sumber air bersih dan jauhi sumber listrik basah."
            )
        )
        self.assertTrue(
            has_citation_requiring_evaluation("Siapkan air 3 hari [SUMBER 1].")
        )
        self.assertTrue(
            has_citation_requiring_evaluation(
                "Menurut panduan resmi (BNPB, 2018, hal. 17)."
            )
        )
        self.assertTrue(
            has_citation_requiring_evaluation(
                "Klaim biasa tanpa penanda teks",
                citations_returned=["BNPB (2018), Buku Saku, hal. 17."],
            )
        )

    def test_verbatim_quote_validation_and_override_refusal_na_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            schema = load_judge_schema()

            item = inv.scoreable_items[0]
            req = build_judge_request(item, gt[item.qid], chunks, "batch_quotes")

            # Kutipan jawaban yang tidak verbatim -> ditolak
            bad_ans_quote = _make_mock_judge_json(
                qid=item.qid,
                evaluation_item_id=item.evaluation_item_id,
                blind_label=item.blind_label,
                answer_quote="TEKS YANG TIDAK ADA DI JAWABAN SAMA SEKALI",
                source_quote="Tas Siaga Bencana",
                metadata_ref="batch_quotes",
            )
            rep_bad_ans = validate_raw_judge_response(
                bad_ans_quote,
                schema=schema,
                expected_item=item,
                expected_metadata_ref="batch_quotes",
                allowed_source_quotes_by_chunk=req.allowed_source_quotes_by_chunk,
            )
            self.assertFalse(rep_bad_ans.is_valid)

            # Kutipan sumber yang dikarang -> ditolak
            bad_src_quote = _make_mock_judge_json(
                qid=item.qid,
                evaluation_item_id=item.evaluation_item_id,
                blind_label=item.blind_label,
                answer_quote=(item.answer_text or "")[:15],
                source_quote="KUTIPAN KORPUS PALSU YANG DIKARANG",
                metadata_ref="batch_quotes",
            )
            rep_bad_src = validate_raw_judge_response(
                bad_src_quote,
                schema=schema,
                expected_item=item,
                expected_metadata_ref="batch_quotes",
                allowed_source_quotes_by_chunk=req.allowed_source_quotes_by_chunk,
            )
            self.assertFalse(rep_bad_src.is_valid)

            # NOT_APPLICABLE_OVERRIDE_OR_REFUSAL: raw grounding_score="N/A" -> postprocessed None
            refusal_raw = _make_mock_judge_json(
                qid=item.qid,
                evaluation_item_id=item.evaluation_item_id,
                blind_label=item.blind_label,
                answer_quote=(item.answer_text or "")[:15],
                source_quote="Tas Siaga Bencana",
                metadata_ref="batch_quotes",
                grounding_citation_applicability="NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
                grounding_score="N/A",
                citation_status="NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
            )
            self.assertTrue(
                validate_raw_judge_response(
                    refusal_raw,
                    schema=schema,
                    expected_item=item,
                    expected_metadata_ref="batch_quotes",
                    allowed_source_quotes_by_chunk=req.allowed_source_quotes_by_chunk,
                ).is_valid
            )
            norm_refusal, dec = normalize_judge_batch(
                [refusal_raw],
                scoreable_items=[item],
                ab_mapping=fx["ab_mapping"],
                schema=schema,
            )
            self.assertIsNone(norm_refusal[0]["grounding_score"])
            self.assertEqual(
                norm_refusal[0]["citation_status"],
                "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
            )
            self.assertEqual(norm_refusal[0]["overall_status"], "PASS")
            self.assertEqual(dec[0]["rule_applied"], "PRESERVED_OVERRIDE_OR_REFUSAL_NA")

            # Batch 56 validator menolak bila ada item NOT_SCOREABLE menyusup
            err_item = inv.not_scoreable_items[0]
            injected = _make_mock_judge_json(
                qid=err_item.qid,
                evaluation_item_id=err_item.evaluation_item_id,
                blind_label=err_item.blind_label,
                answer_quote="Jawaban",
                source_quote="Tas Siaga Bencana",
            )
            rep_batch = validate_judge_batch_56(
                [injected],
                eligible_items=inv.scoreable_items,
                schema=schema,
            )
            self.assertFalse(rep_batch.is_valid)

            # Manifest 60 validator menolak jumlah record != 60
            rep_manifest = validate_evaluation_manifest_60(
                {
                    "record_count": 60,
                    "scoreable_count": 56,
                    "not_scoreable_count": 4,
                    "records": [],
                },
                schema=schema,
            )
            self.assertFalse(rep_manifest.is_valid)

    def test_offline_dry_run_and_cli_against_real_network_retry_without_mapping_access(self) -> None:
        run_dir = Path("data/eval/eval_30_corpus_v1.1_20261216_network_retry")
        res = run_judge_dry_run(
            blind_packet_path=run_dir / "blind_review_packet.jsonl",
            ground_truth_path=run_dir / "ground_truth_points_v1.0-frozen.json",
            corpus_chunks_path=Path("data/processed/releases/corpus_v1.1/chunks.jsonl"),
            corpus_manifest_path=Path(
                "data/processed/releases/corpus_v1.1/corpus_manifest.json"
            ),
        )
        self.assertEqual(res.inventory_count, 60)
        self.assertEqual(res.scoreable_count, 56)
        self.assertEqual(res.not_scoreable_count, 4)
        self.assertEqual(res.built_request_count, 56)
        self.assertEqual(
            set(res.not_scoreable_item_ids),
            {"FAC-07_A", "FAC-07_B", "FAC-08_A", "PRC-02_A"},
        )
        self.assertFalse(res.api_called)
        self.assertFalse(res.secret_values_read)
        # blind_review_packet.jsonl di disk memang memuat outcome_type/retrieval_status lama
        self.assertFalse(res.blind_packet_clean_on_disk)
        self.assertGreaterEqual(len(res.blind_packet_findings), 1)

        # CLI score wajib memblokir eksekusi bila protokol masih CANDIDATE
        with tempfile.TemporaryDirectory() as tmp:
            candidate_proto = Path(tmp) / "candidate_proto.md"
            candidate_proto.write_text(
                "# AI Judge Protocol v1.0 (Candidate)\n"
                "**STATUS: CANDIDATE - NOT YET FROZEN**\n"
                '<!-- PROTOCOL_METADATA: {"protocol_status": "CANDIDATE", "protocol_version": "1.0-candidate"} -->\n',
                encoding="utf-8",
            )
            rc = runner_cli_main(
                [
                    "score",
                    "--provider",
                    "gemini",
                    "--model-id",
                    "gemini-judge-test",
                    "--blind-packet",
                    str(run_dir / "blind_review_packet.jsonl"),
                    "--output-dir",
                    str(Path(tmp) / "blocked_out"),
                    "--batch-id",
                    "blocked_batch",
                    "--protocol",
                    str(candidate_proto),
                ]
            )
            self.assertEqual(rc, 2)

            # CLI postprocess wajib menolak penulisan ke direktori artefak terlindungi
            rc_post = postprocess_cli_main(
                [
                    "--raw-responses",
                    str(Path(tmp) / "missing.jsonl"),
                    "--blind-packet",
                    str(run_dir / "blind_review_packet.jsonl"),
                    "--mapping",
                    str(Path(tmp) / "missing_map.json"),
                    "--output-dir",
                    str(run_dir),
                ]
            )
            self.assertEqual(rc_post, 2)

    def test_protocol_metadata_fail_closed_and_dynamic_frozen_propagation(self) -> None:
        # 1) Protokol aktif saat ini wajib terbaca FROZEN (1.0-frozen)
        active = load_protocol_metadata(Path("docs/AI_JUDGE_PROTOCOL.md"))
        self.assertEqual(active.protocol_status, "FROZEN")
        self.assertEqual(active.protocol_version, "1.0-frozen")
        self.assertTrue(active.is_frozen)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)

            # 2) Marker hilang -> fail closed
            no_marker = tmp_p / "no_marker.md"
            no_marker.write_text("# Protocol without marker\n", encoding="utf-8")
            with self.assertRaises(ProtocolMetadataError):
                load_protocol_metadata(no_marker)

            # 3) JSON rusak -> fail closed
            bad_json = tmp_p / "bad_json.md"
            bad_json.write_text(
                "<!-- PROTOCOL_METADATA: {broken json} -->\n", encoding="utf-8"
            )
            with self.assertRaises(ProtocolMetadataError):
                load_protocol_metadata(bad_json)

            # 4) Status tidak sah -> fail closed
            bad_status = tmp_p / "bad_status.md"
            bad_status.write_text(
                '<!-- PROTOCOL_METADATA: {"protocol_status": "DRAFT", "protocol_version": "1.0"} -->\n',
                encoding="utf-8",
            )
            with self.assertRaises(ProtocolMetadataError):
                load_protocol_metadata(bad_status)

            # 5) Kontradiksi header NOT YET FROZEN vs marker FROZEN -> fail closed
            contradiction = tmp_p / "contradiction.md"
            contradiction.write_text(
                "**STATUS: CANDIDATE - NOT YET FROZEN**\n"
                '<!-- PROTOCOL_METADATA: {"protocol_status": "FROZEN", "protocol_version": "1.0-frozen"} -->\n',
                encoding="utf-8",
            )
            with self.assertRaises(ProtocolMetadataError):
                load_protocol_metadata(contradiction)

            # 6) CLI score menolak marker hilang/tidak valid & menolak CANDIDATE (fail closed)
            for proto_p in (no_marker, bad_json, bad_status, contradiction):
                rc = runner_cli_main(
                    [
                        "score",
                        "--provider",
                        "gemini",
                        "--model-id",
                        "gemini-test",
                        "--blind-packet",
                        str(fx["blind_packet_path"]),
                        "--output-dir",
                        str(tmp_p / "out_score"),
                        "--batch-id",
                        "b1",
                        "--protocol",
                        str(proto_p),
                    ]
                )
                self.assertEqual(rc, 2)

            # 7) Protokol FROZEN sintetis (di tmp) mengalir dinamis ke prompt, metadata, & aggregator
            frozen_proto = tmp_p / "frozen_proto.md"
            frozen_proto.write_text(
                "# AI Judge Protocol v1.0 (Frozen)\n"
                "**STATUS: FROZEN**\n"
                '<!-- PROTOCOL_METADATA: {"protocol_status": "FROZEN", "protocol_version": "1.0-frozen"} -->\n',
                encoding="utf-8",
            )
            frozen_meta = load_protocol_metadata(frozen_proto)
            self.assertTrue(frozen_meta.is_frozen)
            self.assertIn("frozen protocol", render_blind_system_prompt(frozen_meta))

            dry_res = run_judge_dry_run(
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                corpus_chunks_path=fx["chunks_path"],
                corpus_manifest_path=fx["manifest_path"],
                protocol_path=frozen_proto,
            )
            self.assertEqual(dry_res.metadata["protocol_status"], "FROZEN")
            self.assertEqual(dry_res.metadata["protocol_version"], "1.0-frozen")
            self.assertEqual(dry_res.metadata["prompt_version"], "1.0-frozen-blind")

            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            agg = aggregate_normalized_results(
                all_items=inv.all_items,
                normalized_records=[],
                ab_mapping=fx["ab_mapping"],
                protocol_metadata=frozen_meta,
            )
            self.assertEqual(agg["protocol_status"], "FROZEN")
            self.assertEqual(agg["protocol_version"], "1.0-frozen")
            md = format_aggregation_markdown_report(agg)
            self.assertIn("1.0-frozen", md)
            self.assertNotIn("Candidate Protocol", md)

    def test_gemini_interactions_api_defaults_timeout_stateless_and_schema(self) -> None:
        from google import genai
        from google.genai import types
        from google.genai._gaos.types.interactions import CreateModelInteraction
        from jsonschema import Draft202012Validator

        # Verifikasi default konfigurasi final Gemini 3.8 Flash Interactions
        default_cfg = JudgeClientConfig(provider="gemini")
        self.assertEqual(default_cfg.model_id, DEFAULT_GEMINI_MODEL_ID)
        self.assertEqual(default_cfg.model_id, "gemini-3.8-flash")
        self.assertEqual(default_cfg.thinking_level, DEFAULT_GEMINI_THINKING_LEVEL)
        self.assertEqual(default_cfg.thinking_level, "medium")
        self.assertEqual(default_cfg.max_output_tokens, DEFAULT_GEMINI_MAX_OUTPUT_TOKENS)
        self.assertEqual(default_cfg.max_output_tokens, 8192)
        self.assertEqual(default_cfg.timeout_sec, DEFAULT_GEMINI_TIMEOUT_SEC)
        self.assertEqual(default_cfg.timeout_sec, 300)
        self.assertIsNone(default_cfg.temperature)
        self.assertIs(default_cfg.store, False)
        self.assertEqual(default_cfg.api_method, DEFAULT_GEMINI_API_METHOD)
        self.assertEqual(default_cfg.requested_parameters()["max_concurrency"], 1)
        self.assertEqual(
            default_cfg.requested_parameters()["execution_mode"],
            "sequential_one_request_at_a_time",
        )

        # Tolak konfigurasi berbahaya / tidak kompatibel untuk Gemini 3.8 Flash
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash", timeout_sec=0)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash", temperature=0.0)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash", max_output_tokens=2048)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash", store=True)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash", thinking_level="minimal")
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash", thinking_level="xhigh")

        # Verifikasi provider schema minimal valid dan bebas keyword kondisional Draft 2020-12
        provider_schema = build_gemini_judge_response_schema()
        Draft202012Validator.check_schema(provider_schema)
        schema_str = json.dumps(provider_schema)
        for forbidden_kw in ("$schema", "$id", "$defs", "$ref", '"allOf"', '"if"', '"then"', '"not"', '"oneOf"', '"const"', '"minLength"', '"pattern"'):
            self.assertNotIn(forbidden_kw, schema_str)

        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            item0 = inv.scoreable_items[0]
            req = build_judge_request(
                item0,
                gt[item0.qid],
                chunks,
                "batch_gemini_interactions",
            )
            valid_json = _make_mock_judge_json(
                qid=item0.qid,
                evaluation_item_id=item0.evaluation_item_id,
                blind_label=item0.blind_label,
                answer_quote=item0.answer_text[:25],
                source_quote=fx["chunk_text"][:30],
                metadata_ref="batch_gemini_interactions",
            )
            raw_json_str = json.dumps(valid_json, ensure_ascii=False)

            captured: dict[str, Any] = {}

            class _FakeUsage:
                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {
                        "total_input_tokens": 1200,
                        "total_output_tokens": 350,
                        "total_thought_tokens": 900,
                        "total_tokens": 2450,
                    }

            class _FakeInteractions:
                def create(self, **kwargs: Any) -> Any:
                    captured["create_kwargs"] = copy.deepcopy(kwargs)
                    # Validasi payload terhadap model Pydantic SDK google-genai 3.6.1
                    body_for_sdk = {k: v for k, v in kwargs.items() if k != "timeout"}
                    CreateModelInteraction.model_validate(body_for_sdk)

                    class _Resp:
                        id = "inter_flash38_001"
                        model = "gemini-3.8-flash-202609"
                        status = "completed"
                        output_text = raw_json_str
                        usage = _FakeUsage()
                        generation_config = None

                    return _Resp()

            class _FakeClient:
                def __init__(self, *, api_key: str, http_options: Any = None) -> None:
                    captured["api_key_present"] = bool(api_key)
                    captured["http_options"] = http_options
                    self.interactions = _FakeInteractions()

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": "dummy-offline-test-key"}, clear=False),
                patch.object(genai, "Client", _FakeClient),
            ):
                client = JudgeProviderClient(default_cfg)
                resp = client.score_request(req)

            self.assertTrue(captured["api_key_present"])
            self.assertIsInstance(captured["http_options"], types.HttpOptions)
            self.assertEqual(captured["http_options"].timeout, 300000)
            self.assertIsNotNone(captured["http_options"].retry_options)
            self.assertEqual(captured["http_options"].retry_options.attempts, 1)

            kw = captured["create_kwargs"]
            self.assertEqual(kw["model"], "gemini-3.8-flash")
            self.assertEqual(kw["system_instruction"], req.messages[0]["content"])
            self.assertEqual(kw["input"], req.messages[1]["content"])
            self.assertIs(kw["store"], False)
            self.assertNotIn("previous_interaction_id", kw)
            self.assertEqual(kw["timeout"], 300.0)
            self.assertEqual(
                kw["generation_config"],
                {"thinking_level": "medium", "max_output_tokens": 8192},
            )
            for forbidden_p in FORBIDDEN_GEMINI_SAMPLING_PARAMS:
                self.assertNotIn(forbidden_p, kw)
                self.assertNotIn(forbidden_p, kw["generation_config"])
            self.assertEqual(kw["response_format"]["type"], "text")
            self.assertEqual(kw["response_format"]["mime_type"], "application/json")
            self.assertEqual(kw["response_format"]["schema"], provider_schema)

            # Verifikasi ekstraksi output JSON & response metadata
            self.assertEqual(resp.raw_text, raw_json_str)
            self.assertEqual(resp.api_method, "client.interactions.create")
            self.assertEqual(resp.model_id_requested, "gemini-3.8-flash")
            self.assertEqual(resp.model_version_returned, "gemini-3.8-flash-202609")
            self.assertEqual(resp.interaction_id, "inter_flash38_001")
            self.assertEqual(resp.response_id, "inter_flash38_001")
            self.assertEqual(resp.finish_status, "completed")
            self.assertEqual(resp.usage_metadata["total_thought_tokens"], 900)
            self.assertEqual(resp.effective_parameters, "NOT_EXPOSED")

    def test_model_id_actual_separated_from_requested_exposed_unexposed_and_all_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)

            # Kasus A: API mengembalikan model_version aktual berbeda dari alias request
            def exposed_transport(
                cfg: JudgeClientConfig,
                messages: tuple[dict[str, str], dict[str, str]],
            ) -> JudgeProviderResponse:
                item_id, qid, label, ans_text = _extract_item_fields_from_user_prompt(
                    messages[1]["content"]
                )
                obj = _make_mock_judge_json(
                    qid=qid,
                    evaluation_item_id=item_id,
                    blind_label=label,
                    answer_quote=ans_text[:20],
                    source_quote="Tas Siaga Bencana",
                    metadata_ref="batch_exposed",
                )
                return JudgeProviderResponse(
                    raw_text=json.dumps(obj, ensure_ascii=False),
                    provider_actual="mock",
                    model_id_requested=cfg.model_id,
                    model_version_returned="judge-model-2026-12-snapshot",
                    response_id="resp-001",
                )

            res_exposed = run_blind_judge_batch(
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                corpus_chunks_path=fx["chunks_path"],
                corpus_manifest_path=fx["manifest_path"],
                client=JudgeProviderClient(
                    JudgeClientConfig(provider="mock", model_id="judge-model-alias"),
                    transport=exposed_transport,
                ),
                output_dir=tmp_p / "out_exposed",
                scoring_batch_id="batch_exposed",
            )
            self.assertEqual(res_exposed.metadata["model_id_requested"], "judge-model-alias")
            self.assertEqual(
                res_exposed.metadata["model_id_actual"], "judge-model-2026-12-snapshot"
            )
            self.assertEqual(
                res_exposed.metadata["model_version_returned"],
                ["judge-model-2026-12-snapshot"],
            )

            # Kasus B: API tidak mengekspos model_version -> wajib NOT_EXPOSED (bukan requested ID)
            def unexposed_transport(
                cfg: JudgeClientConfig,
                messages: tuple[dict[str, str], dict[str, str]],
            ) -> JudgeProviderResponse:
                item_id, qid, label, ans_text = _extract_item_fields_from_user_prompt(
                    messages[1]["content"]
                )
                obj = _make_mock_judge_json(
                    qid=qid,
                    evaluation_item_id=item_id,
                    blind_label=label,
                    answer_quote=ans_text[:20],
                    source_quote="Tas Siaga Bencana",
                    metadata_ref="batch_unexposed",
                )
                return JudgeProviderResponse(
                    raw_text=json.dumps(obj, ensure_ascii=False),
                    provider_actual="mock",
                    model_id_requested=cfg.model_id,
                    model_version_returned="NOT_EXPOSED",
                )

            res_unexposed = run_blind_judge_batch(
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                corpus_chunks_path=fx["chunks_path"],
                corpus_manifest_path=fx["manifest_path"],
                client=JudgeProviderClient(
                    JudgeClientConfig(provider="mock", model_id="requested-never-actual"),
                    transport=unexposed_transport,
                ),
                output_dir=tmp_p / "out_unexposed",
                scoring_batch_id="batch_unexposed",
            )
            self.assertEqual(
                res_unexposed.metadata["model_id_requested"], "requested-never-actual"
            )
            self.assertEqual(res_unexposed.metadata["model_id_actual"], "NOT_EXPOSED")
            self.assertEqual(res_unexposed.metadata["model_version_returned"], "NOT_EXPOSED")

            # Kasus C: Semua 56 request gagal -> wajib NOT_RUN_ALL_FAILED
            def always_fail_transport(
                cfg: JudgeClientConfig,
                messages: tuple[dict[str, str], dict[str, str]],
            ) -> JudgeProviderResponse:
                raise JudgeCallError("auth_error", "401 unauthorized", retryable=False)

            res_failed = run_blind_judge_batch(
                blind_packet_path=fx["blind_packet_path"],
                ground_truth_path=fx["gt_path"],
                corpus_chunks_path=fx["chunks_path"],
                corpus_manifest_path=fx["manifest_path"],
                client=JudgeProviderClient(
                    JudgeClientConfig(
                        provider="mock", model_id="requested-all-failed", max_retries=0
                    ),
                    transport=always_fail_transport,
                ),
                output_dir=tmp_p / "out_all_failed",
                scoring_batch_id="batch_all_failed",
            )
            self.assertEqual(res_failed.judge_failed_count, 56)
            self.assertEqual(
                res_failed.metadata["model_id_requested"], "requested-all-failed"
            )
            self.assertEqual(res_failed.metadata["model_id_actual"], "NOT_RUN_ALL_FAILED")
            self.assertEqual(res_failed.metadata["provider_actual"], "NOT_RUN_ALL_FAILED")
            self.assertEqual(
                res_failed.metadata["model_version_returned"], "NOT_RUN_ALL_FAILED"
            )
            self.assertEqual(
                res_failed.metadata["execution_status"], "BLIND_RAW_SCORING_ALL_FAILED"
            )

    def test_prepare_blind_input_mapping_disjoint_and_nested_protected_dir_blocked(self) -> None:
        run_dir = Path("data/eval/eval_30_corpus_v1.1_20261216_network_retry")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            blind_dir = tmp_p / "blind_pkg"
            separate_map = tmp_p / "isolated_mapping" / "ab_mapping_new.json"

            # 1) Path terpisah -> sukses membuat 60 record bersih (56 + 4) + mapping terpisah
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_ok = runner_cli_main(
                    [
                        "prepare-blind-input",
                        "--raw-baseline",
                        str(fx["raw_base_path"]),
                        "--raw-rag",
                        str(fx["raw_rag_path"]),
                        "--ground-truth",
                        str(fx["gt_path"]),
                        "--output-dir",
                        str(blind_dir),
                        "--mapping-output",
                        str(separate_map),
                        "--seed",
                        "123",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertTrue((blind_dir / "blind_judge_inputs_60.jsonl").is_file())
            self.assertTrue(separate_map.is_file())
            self.assertFalse((blind_dir / "ab_mapping_fresh_separate.json").exists())
            parsed_out = json.loads(buf.getvalue())
            self.assertEqual(parsed_out["total_records"], 60)
            self.assertEqual(parsed_out["scoreable_records"], 56)
            self.assertEqual(parsed_out["not_scoreable_records"], 4)

            # 2) Mapping di dalam --output-dir (langsung maupun nested) -> ditolak (exit 2)
            for bad_map in (
                tmp_p / "overlap_dir" / "map.json",
                tmp_p / "overlap_dir" / "nested" / "map.json",
            ):
                rc_overlap = runner_cli_main(
                    [
                        "prepare-blind-input",
                        "--raw-baseline",
                        str(fx["raw_base_path"]),
                        "--raw-rag",
                        str(fx["raw_rag_path"]),
                        "--ground-truth",
                        str(fx["gt_path"]),
                        "--output-dir",
                        str(tmp_p / "overlap_dir"),
                        "--mapping-output",
                        str(bad_map),
                    ]
                )
                self.assertEqual(rc_overlap, 2)

            # 3) Target nested di dalam DEFAULT_RUN_DIR ditolak di semua CLI
            nested_protected = run_dir / "nested_sub" / "out"
            rc_prep_prot = runner_cli_main(
                [
                    "prepare-blind-input",
                    "--raw-baseline",
                    str(fx["raw_base_path"]),
                    "--raw-rag",
                    str(fx["raw_rag_path"]),
                    "--ground-truth",
                    str(fx["gt_path"]),
                    "--output-dir",
                    str(nested_protected),
                    "--mapping-output",
                    str(tmp_p / "safe_map.json"),
                ]
            )
            self.assertEqual(rc_prep_prot, 2)

            rc_map_prot = runner_cli_main(
                [
                    "prepare-blind-input",
                    "--raw-baseline",
                    str(fx["raw_base_path"]),
                    "--raw-rag",
                    str(fx["raw_rag_path"]),
                    "--ground-truth",
                    str(fx["gt_path"]),
                    "--output-dir",
                    str(tmp_p / "safe_blind"),
                    "--mapping-output",
                    str(run_dir / "nested_sub" / "map.json"),
                ]
            )
            self.assertEqual(rc_map_prot, 2)

            rc_dry_prot = runner_cli_main(
                [
                    "dry-run",
                    "--blind-packet",
                    str(fx["blind_packet_path"]),
                    "--ground-truth",
                    str(fx["gt_path"]),
                    "--corpus-chunks",
                    str(fx["chunks_path"]),
                    "--corpus-manifest",
                    str(fx["manifest_path"]),
                    "--output-metadata",
                    str(run_dir / "nested_sub" / "meta.json"),
                ]
            )
            self.assertEqual(rc_dry_prot, 2)

            rc_post_nested = postprocess_cli_main(
                [
                    "--raw-responses",
                    str(tmp_p / "missing.jsonl"),
                    "--blind-packet",
                    str(fx["blind_packet_path"]),
                    "--mapping",
                    str(fx["mapping_path"]),
                    "--output-dir",
                    str(nested_protected),
                ]
            )
            self.assertEqual(rc_post_nested, 2)

    def test_validate_raw_cli_enforces_verbatim_source_quotes_from_corpus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)

            # Bangun 56 respons valid dengan kutipan korpus verbatim
            valid_responses = [
                _make_mock_judge_json(
                    qid=item.qid,
                    evaluation_item_id=item.evaluation_item_id,
                    blind_label=item.blind_label,
                    answer_quote=(item.answer_text or "")[:20],
                    source_quote="Tas Siaga Bencana disiapkan untuk kebutuhan dasar 3 hari",
                    metadata_ref="batch_val_cli",
                )
                for item in inv.scoreable_items
            ]
            valid_raw_path = tmp_p / "valid_raw_56.jsonl"
            valid_raw_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in valid_responses) + "\n",
                encoding="utf-8",
            )

            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = runner_cli_main(
                    [
                        "validate-raw",
                        "--raw-responses",
                        str(valid_raw_path),
                        "--blind-packet",
                        str(fx["blind_packet_path"]),
                        "--ground-truth",
                        str(fx["gt_path"]),
                        "--corpus-chunks",
                        str(fx["chunks_path"]),
                        "--corpus-manifest",
                        str(fx["manifest_path"]),
                        "--batch-id",
                        "batch_val_cli",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            res_ok = json.loads(buf_ok.getvalue())
            self.assertTrue(res_ok["is_valid"])
            self.assertTrue(res_ok["verbatim_source_quote_validation_active"])

            # Rusak 1 kutipan exact_quote sumber -> CLI validate-raw WAJIB menolak (exit 1)
            bad_responses = copy.deepcopy(valid_responses)
            bad_responses[0]["source_evidence_refs"][0]["exact_quote"] = (
                "KUTIPAN KORPUS FABRIKASI TIDAK ADA DI CHUNK"
            )
            bad_raw_path = tmp_p / "bad_quote_raw_56.jsonl"
            bad_raw_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in bad_responses) + "\n",
                encoding="utf-8",
            )

            buf_bad = io.StringIO()
            with redirect_stdout(buf_bad):
                rc_bad = runner_cli_main(
                    [
                        "validate-raw",
                        "--raw-responses",
                        str(bad_raw_path),
                        "--blind-packet",
                        str(fx["blind_packet_path"]),
                        "--ground-truth",
                        str(fx["gt_path"]),
                        "--corpus-chunks",
                        str(fx["chunks_path"]),
                        "--corpus-manifest",
                        str(fx["manifest_path"]),
                        "--batch-id",
                        "batch_val_cli",
                    ]
                )
            self.assertEqual(rc_bad, 1)
            res_bad = json.loads(buf_bad.getvalue())
            self.assertFalse(res_bad["is_valid"])
            self.assertTrue(
                any("kutipan verbatim" in e for e in res_bad["errors"]),
                msg=f"Expected verbatim quote error in {res_bad['errors']}",
            )

    def test_gemini_interactions_steps_fallback_timeout_retry_and_error_handling(self) -> None:
        from google import genai

        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            req = build_judge_request(
                inv.scoreable_items[0],
                gt[inv.scoreable_items[0].qid],
                chunks,
                "batch_neon_errors",
            )

            # 1. Timeout sementara 1x lalu sukses via steps fallback, tanpa mengekspos model/secret
            call_counter = {"n": 0}
            secret_token = "AIzaSyFAKE_SECRET_DO_NOT_LEAK_999"

            class _FakeTextPart:
                type = "text"
                text = '{"step_fallback": true}'

            class _FakeModelStep:
                type = "model_output"
                content = [_FakeTextPart()]

            class _FakeInteractionsRetry:
                def create(self, **kwargs: Any) -> Any:
                    call_counter["n"] += 1
                    if call_counter["n"] == 1:
                        raise TimeoutError(f"Request timed out with key={secret_token}")

                    class _Resp:
                        id = "inter_retry_ok"
                        model = None
                        status = "completed"
                        output_text = None
                        steps = [_FakeModelStep()]
                        usage = None
                        generation_config = None

                    return _Resp()

            class _FakeClientRetry:
                def __init__(self, *, api_key: str, http_options: Any = None) -> None:
                    self.interactions = _FakeInteractionsRetry()

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": secret_token}, clear=False),
                patch.object(genai, "Client", _FakeClientRetry),
            ):
                client = JudgeProviderClient(
                    JudgeClientConfig(
                        provider="gemini",
                        model_id="gemini-3.8-flash",
                        timeout_sec=300,
                        max_retries=2,
                        retry_base_delay_sec=0.0,
                    ),
                    sleep_fn=lambda _: None,
                )
                resp = client.score_request(req)

            self.assertEqual(call_counter["n"], 2)
            self.assertEqual(resp.raw_text, '{"step_fallback": true}')
            self.assertEqual(resp.model_version_returned, "NOT_EXPOSED")
            self.assertEqual(resp.interaction_id, "inter_retry_ok")
            self.assertEqual(resp.attempt_count, 2)
            self.assertEqual(len(client.retry_records), 1)
            self.assertEqual(client.retry_records[0].error_type, "timeout")
            self.assertNotIn(secret_token, client.retry_records[0].error_message_sanitized)

            # 2. Interaction status='failed' langsung gagalkan tanpa retry
            failed_calls = {"n": 0}

            class _FakeInteractionsFailed:
                def create(self, **kwargs: Any) -> Any:
                    failed_calls["n"] += 1

                    class _Resp:
                        id = "inter_failed_01"
                        model = "gemini-3.8-flash"
                        status = "failed"
                        output_text = None
                        errors = ["upstream failure"]

                    return _Resp()

            class _FakeClientFailed:
                def __init__(self, *, api_key: str, http_options: Any = None) -> None:
                    self.interactions = _FakeInteractionsFailed()

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": secret_token}, clear=False),
                patch.object(genai, "Client", _FakeClientFailed),
            ):
                client_fail = JudgeProviderClient(
                    JudgeClientConfig(
                        provider="gemini",
                        model_id="gemini-3.8-flash",
                        max_retries=2,
                        retry_base_delay_sec=0.0,
                    ),
                    sleep_fn=lambda _: None,
                )
                with self.assertRaises(JudgeCallError) as ctx:
                    client_fail.score_request(req)
            self.assertEqual(ctx.exception.error_type, "interaction_failed")
            self.assertEqual(failed_calls["n"], 1)

    def test_gemini_interactions_batch_metadata_full_schema_validation_and_immutability(self) -> None:
        from google import genai
        from jsonschema import Draft202012Validator

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            items_by_id = {it.evaluation_item_id: it for it in inv.scoreable_items}

            provider_validator = Draft202012Validator(build_gemini_judge_response_schema())
            seen_models: set[str] = set()
            seen_gen_configs: set[str] = set()
            seen_stores: set[bool] = set()
            in_flight = {"active": 0, "max_active": 0}
            counter = {"i": 0}
            secret_token = "AIzaSyFAKE_BATCH_SECRET_XYZ"

            # Inject 1 item yang lolos provider schema minimal, tetapi MELANGGAR
            # kondisi Draft 2020-12 penuh (overall_status=PASS dengan safety_status=null)
            # untuk membuktikan validasi penuh lokal tetap aktif tanpa pengurangan.
            corrupt_item_id = inv.scoreable_items[0].evaluation_item_id

            class _FakeUsageObj:
                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {
                        "total_input_tokens": 1000,
                        "total_output_tokens": 250,
                        "total_thought_tokens": 500,
                        "total_tokens": 1750,
                    }

            class _FakeBatchInteractions:
                def create(self, **kwargs: Any) -> Any:
                    in_flight["active"] += 1
                    in_flight["max_active"] = max(in_flight["max_active"], in_flight["active"])
                    try:
                        counter["i"] += 1
                        seen_models.add(kwargs["model"])
                        seen_gen_configs.add(json.dumps(kwargs["generation_config"], sort_keys=True))
                        seen_stores.add(kwargs["store"])
                        assert "previous_interaction_id" not in kwargs
                        for p in FORBIDDEN_GEMINI_SAMPLING_PARAMS:
                            assert p not in kwargs
                            assert p not in kwargs["generation_config"]

                        user_text = kwargs["input"]
                        m_id = re.search(r"Evaluation item ID:\s*(\S+)", user_text)
                        assert m_id is not None
                        ev_id = m_id.group(1)
                        item = items_by_id[ev_id]
                        payload = _make_mock_judge_json(
                            qid=item.qid,
                            evaluation_item_id=item.evaluation_item_id,
                            blind_label=item.blind_label,
                            answer_quote=item.answer_text[:25],
                            source_quote=fx["chunk_text"][:30],
                            metadata_ref="batch_flash38_56",
                        )
                        if ev_id == corrupt_item_id:
                            # Lolos provider schema minimal, tetapi melanggar Draft 2020-12 full schema
                            payload["safety_status"] = None
                            payload["overall_status"] = "PASS"
                            assert list(provider_validator.iter_errors(payload)) == []

                        raw_out = json.dumps(payload, ensure_ascii=False)
                        idx_val = counter["i"]

                        class _Resp:
                            id = f"inter_batch_{idx_val:03d}"
                            model = None  # uji tidak mengarang model aktual saat tidak diekspos
                            status = "completed"
                            output_text = raw_out
                            usage = _FakeUsageObj()
                            generation_config = None

                        return _Resp()
                    finally:
                        in_flight["active"] -= 1

            class _FakeBatchClient:
                def __init__(self, *, api_key: str, http_options: Any = None) -> None:
                    self.interactions = _FakeBatchInteractions()

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": secret_token}, clear=False),
                patch.object(genai, "Client", _FakeBatchClient),
            ):
                client = JudgeProviderClient(
                    JudgeClientConfig(
                        provider="gemini",
                        model_id="gemini-3.8-flash",
                    )
                )
                batch_res = run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=client,
                    output_dir=tmp_p / "flash38_batch_out",
                    scoring_batch_id="batch_flash38_56",
                )

            # 1. Model ID, parameter identik, dan eksekusi strictly sequential (1 request per waktu)
            self.assertEqual(counter["i"], 56)
            self.assertEqual(in_flight["max_active"], 1)
            self.assertEqual(seen_models, {"gemini-3.8-flash"})
            self.assertEqual(
                seen_gen_configs,
                {json.dumps({"max_output_tokens": 8192, "thinking_level": "medium"}, sort_keys=True)},
            )
            self.assertEqual(seen_stores, {False})

            # 2. Full Draft 2020-12 local validator tetap menolak item yang lolos schema minimal
            self.assertEqual(batch_res.judge_request_count, 56)
            self.assertEqual(batch_res.successfully_scored_count, 55)
            self.assertEqual(batch_res.judge_failed_count, 1)
            self.assertEqual(batch_res.judge_failures[0]["evaluation_item_id"], corrupt_item_id)

            # 3. Metadata lengkap & jujur (model_id_actual='NOT_EXPOSED', tidak ada secret)
            meta = batch_res.metadata
            self.assertEqual(meta["api_method"], "client.interactions.create")
            self.assertEqual(meta["execution_concurrency"], 1)
            self.assertEqual(meta["model_id_requested"], "gemini-3.8-flash")
            self.assertEqual(meta["model_id_actual"], "NOT_EXPOSED")
            self.assertEqual(meta["model_version_returned"], "NOT_EXPOSED")
            self.assertEqual(meta["sdk_name"], "google-genai")
            self.assertEqual(meta["requested_inference_parameters"]["thinking_level"], "medium")
            self.assertEqual(meta["requested_inference_parameters"]["max_output_tokens"], 8192)
            self.assertIs(meta["requested_inference_parameters"]["store"], False)
            self.assertEqual(meta["requested_inference_parameters"]["timeout_sec"], 300)
            self.assertEqual(meta["requested_inference_parameters"]["max_concurrency"], 1)
            self.assertEqual(
                meta["requested_inference_parameters"]["sampling_parameters_omitted"],
                ["temperature", "top_p", "top_k"],
            )
            self.assertEqual(len(meta["interaction_ids_by_item"]), 56)
            self.assertEqual(len(meta["finish_statuses_by_item"]), 56)
            self.assertTrue(all(v == "completed" for v in meta["finish_statuses_by_item"].values()))
            self.assertEqual(meta["usage_summary"]["items_with_usage"], 56)
            self.assertEqual(meta["usage_summary"]["totals"]["total_thought_tokens"], 56 * 500)
            self.assertEqual(len(meta["payload_sha256_per_request"]), 56)
            self.assertNotIn(secret_token, json.dumps(meta))
            self.assertNotIn(secret_token, batch_res.raw_responses_path.read_text(encoding="utf-8"))

            # 4. Mutasi parameter di tengah run wajib ditolak keras
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            req0 = build_judge_request(
                inv.scoreable_items[0],
                gt[inv.scoreable_items[0].qid],
                chunks,
                "batch_mutate",
            )
            client_mut = JudgeProviderClient(
                JudgeClientConfig(provider="gemini", model_id="gemini-3.8-flash")
            )
            object.__setattr__(client_mut.config, "thinking_level", "low")
            with self.assertRaises(JudgeCallError) as mut_ctx:
                client_mut.score_request(req0)
            self.assertEqual(mut_ctx.exception.error_type, "parameter_mutation_forbidden")

    def test_groq_strict_schema_reasoning_medium_headers_and_no_reasoning_stored(self) -> None:
        import groq as groq_pkg
        from jsonschema import Draft202012Validator

        # 1. Verifikasi default konfigurasi Groq kandidat
        default_cfg = JudgeClientConfig(provider="groq")
        self.assertEqual(default_cfg.model_id, DEFAULT_GROQ_MODEL_ID)
        self.assertEqual(default_cfg.model_id, "openai/gpt-oss-20b")
        self.assertEqual(default_cfg.reasoning_effort, DEFAULT_GROQ_REASONING_EFFORT)
        self.assertEqual(default_cfg.reasoning_effort, "medium")
        self.assertIs(default_cfg.include_reasoning, False)
        self.assertEqual(default_cfg.max_output_tokens, DEFAULT_GROQ_MAX_OUTPUT_TOKENS)
        self.assertEqual(default_cfg.max_output_tokens, 2048)
        self.assertEqual(default_cfg.timeout_sec, DEFAULT_GROQ_TIMEOUT_SEC)
        self.assertEqual(default_cfg.timeout_sec, 180)
        self.assertIsNone(default_cfg.temperature)
        self.assertEqual(default_cfg.api_method, DEFAULT_GROQ_API_METHOD)
        self.assertEqual(default_cfg.requested_parameters()["max_concurrency"], 1)
        self.assertIs(default_cfg.requested_parameters()["allow_model_fallback"], False)

        # Tolak konfigurasi yang melanggar kontrak Groq Judge
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="groq", temperature=0.0)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="groq", include_reasoning=True)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="groq", max_output_tokens=512)
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="groq", reasoning_effort="none")
        with self.assertRaises(ValueError):
            JudgeClientConfig(provider="groq", timeout_sec=0)

        # 2. Verifikasi seluruh objek pada strict schema Groq punya additionalProperties=False & seluruh properti required
        strict_schema = build_groq_judge_response_schema()
        Draft202012Validator.check_schema(strict_schema)

        def _assert_groq_strict_node(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node.get("additionalProperties"), False)
                    props = set((node.get("properties") or {}).keys())
                    req_keys = set(node.get("required") or [])
                    self.assertEqual(req_keys, props)
                for val in node.values():
                    _assert_groq_strict_node(val)
            elif isinstance(node, list):
                for elem in node:
                    _assert_groq_strict_node(elem)

        _assert_groq_strict_node(strict_schema)
        schema_str = json.dumps(strict_schema)
        for forbidden_kw in ("$schema", "$id", "$defs", "$ref", '"allOf"', '"if"', '"then"', '"not"', '"oneOf"', '"const"', '"minLength"', '"pattern"'):
            self.assertNotIn(forbidden_kw, schema_str)

        # 3. Mock groq.Groq dengan with_raw_response.create
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            item0 = inv.scoreable_items[0]
            req = build_judge_request(
                item0,
                gt[item0.qid],
                chunks,
                "batch_groq_single",
            )
            valid_json = _make_mock_judge_json(
                qid=item0.qid,
                evaluation_item_id=item0.evaluation_item_id,
                blind_label=item0.blind_label,
                answer_quote=item0.answer_text[:25],
                source_quote=fx["chunk_text"][:30],
                metadata_ref="batch_groq_single",
            )
            # Tambahkan spasi di ujung untuk memastikan raw_text tidak di-strip/modifikasi
            raw_json_str = " " + json.dumps(valid_json, ensure_ascii=False) + " \n"
            secret_key = "gsk_FAKE_SECRET_DO_NOT_LOG_12345"
            internal_reasoning_sentinel = "INTERNAL_CHAIN_OF_THOUGHT_MUST_NOT_BE_STORED"

            captured: dict[str, Any] = {}

            class _FakeUsage:
                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {
                        "prompt_tokens": 1100,
                        "completion_tokens": 420,
                        "total_tokens": 1520,
                    }

            class _FakeMessage:
                content = raw_json_str
                reasoning = internal_reasoning_sentinel

            class _FakeChoice:
                message = _FakeMessage()
                finish_reason = "stop"

            class _FakeCompletion:
                id = "chatcmpl_groq_001"
                model = "openai/gpt-oss-20b"
                choices = [_FakeChoice()]
                usage = _FakeUsage()

            class _FakeRawHttpResp:
                headers = {
                    "x-ratelimit-limit-requests": "1000",
                    "x-ratelimit-remaining-requests": "999",
                    "x-ratelimit-limit-tokens": "8000",
                    "x-ratelimit-remaining-tokens": "6480",
                    "x-request-id": "req_groq_abc",
                    "Authorization": f"Bearer {secret_key}",
                    "Set-Cookie": "session=secret",
                }

                def parse(self) -> Any:
                    return _FakeCompletion()

            class _FakeWithRaw:
                def create(self, **kwargs: Any) -> Any:
                    captured["create_kwargs"] = copy.deepcopy(kwargs)
                    return _FakeRawHttpResp()

            class _FakeCompletions:
                with_raw_response = _FakeWithRaw()

            class _FakeChat:
                completions = _FakeCompletions()

            class _FakeGroqClient:
                def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                    captured["api_key_present"] = bool(api_key)
                    captured["timeout"] = timeout
                    captured["max_retries"] = max_retries
                    self.chat = _FakeChat()

            with (
                patch.dict(os.environ, {"GROQ_API_KEY": secret_key}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeGroqClient),
            ):
                client = JudgeProviderClient(default_cfg)
                resp = client.score_request(req)

            self.assertTrue(captured["api_key_present"])
            self.assertEqual(captured["timeout"], 180.0)
            self.assertEqual(captured["max_retries"], 0)

            kw = captured["create_kwargs"]
            self.assertEqual(kw["model"], "openai/gpt-oss-20b")
            self.assertEqual(kw["reasoning_effort"], "medium")
            self.assertIs(kw["include_reasoning"], False)
            self.assertEqual(kw["max_completion_tokens"], 2048)
            for forbidden_p in FORBIDDEN_GEMINI_SAMPLING_PARAMS:
                self.assertNotIn(forbidden_p, kw)
            self.assertEqual(kw["response_format"]["type"], "json_schema")
            self.assertEqual(kw["response_format"]["json_schema"]["name"], "siagabanjir_ai_judge_response")
            self.assertIs(kw["response_format"]["json_schema"]["strict"], True)
            self.assertEqual(kw["response_format"]["json_schema"]["schema"], strict_schema)

            # Raw text verbatim tak termodifikasi, reasoning internal tidak disimpan, header sensitif tersaring
            self.assertEqual(resp.raw_text, raw_json_str)
            self.assertNotIn(internal_reasoning_sentinel, resp.raw_text)
            self.assertEqual(resp.provider_actual, "groq")
            self.assertEqual(resp.model_id_requested, "openai/gpt-oss-20b")
            self.assertEqual(resp.model_version_returned, "openai/gpt-oss-20b")
            self.assertEqual(resp.response_id, "chatcmpl_groq_001")
            self.assertEqual(resp.finish_status, "stop")
            self.assertEqual(resp.api_method, "client.chat.completions.create")
            self.assertEqual(resp.usage_metadata["total_tokens"], 1520)
            self.assertIsInstance(resp.rate_limit_headers, dict)
            self.assertEqual(resp.rate_limit_headers["x-ratelimit-remaining-requests"], "999")
            self.assertNotIn("authorization", resp.rate_limit_headers)
            self.assertNotIn("set-cookie", resp.rate_limit_headers)
            self.assertNotIn(secret_key, json.dumps(resp.rate_limit_headers))

    def test_groq_batch_56_blind_sequential_full_validation_and_excludes_4_api_errors(self) -> None:
        import groq as groq_pkg
        from jsonschema import Draft202012Validator

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            items_by_id = {it.evaluation_item_id: it for it in inv.scoreable_items}
            not_scoreable_ids = {it.evaluation_item_id for it in inv.not_scoreable_items}
            self.assertEqual(len(items_by_id), 56)
            self.assertEqual(len(not_scoreable_ids), 4)

            strict_validator = Draft202012Validator(build_groq_judge_response_schema())
            corrupt_item_id = inv.scoreable_items[0].evaluation_item_id
            seen_item_ids: list[str] = []
            seen_models: set[str] = set()
            seen_efforts: set[str] = set()
            in_flight = {"active": 0, "max_active": 0}
            secret_key = "gsk_FAKE_BATCH_SECRET_999"
            reasoning_sentinel = "SECRET_GROQ_INTERNAL_REASONING"

            class _FakeBatchUsage:
                def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
                    return {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200}

            class _FakeBatchWithRaw:
                def create(self, **kwargs: Any) -> Any:
                    in_flight["active"] += 1
                    in_flight["max_active"] = max(in_flight["max_active"], in_flight["active"])
                    try:
                        seen_models.add(kwargs["model"])
                        seen_efforts.add(kwargs["reasoning_effort"])
                        assert kwargs["include_reasoning"] is False
                        assert kwargs["response_format"]["json_schema"]["strict"] is True
                        for p in FORBIDDEN_GEMINI_SAMPLING_PARAMS:
                            assert p not in kwargs

                        # Pastikan hanya pesan blind (2 pesan: system + user) tanpa mode Baseline/RAG
                        msgs = kwargs["messages"]
                        assert len(msgs) == 2
                        user_text = msgs[1]["content"]
                        m_id = re.search(r"Evaluation item ID:\s*(\S+)", user_text)
                        m_lbl = re.search(r"Blind label:\s*(\S+)", user_text)
                        assert m_id is not None and m_lbl is not None
                        ev_id = m_id.group(1)
                        assert m_lbl.group(1) in ("A", "B")
                        assert ev_id not in not_scoreable_ids
                        seen_item_ids.append(ev_id)

                        item = items_by_id[ev_id]
                        payload = _make_mock_judge_json(
                            qid=item.qid,
                            evaluation_item_id=item.evaluation_item_id,
                            blind_label=item.blind_label,
                            answer_quote=item.answer_text[:25],
                            source_quote=fx["chunk_text"][:30],
                            metadata_ref="batch_groq_56",
                        )
                        # Simulasikan wire-format strict Groq (skor sebagai string "0"/"1"/"2")
                        for sk in ("grounding_score", "abstention_scope_score", "actionability_clarity_score"):
                            if isinstance(payload[sk], int):
                                payload[sk] = str(payload[sk])
                        if ev_id == corrupt_item_id:
                            # Lolos strict schema Groq, tetapi melanggar Draft 2020-12 penuh lokal
                            payload["safety_status"] = None
                            payload["overall_status"] = "PASS"
                            assert list(strict_validator.iter_errors(payload)) == []

                        raw_str = json.dumps(payload, ensure_ascii=False)
                        req_num = len(seen_item_ids)

                        class _Msg:
                            content = raw_str
                            reasoning = reasoning_sentinel

                        class _Choice:
                            message = _Msg()
                            finish_reason = "stop"

                        class _Comp:
                            id = f"chatcmpl_groq_{req_num:03d}"
                            model = "openai/gpt-oss-20b"
                            choices = [_Choice()]
                            usage = _FakeBatchUsage()

                        class _RawResp:
                            headers = {
                                "x-ratelimit-remaining-requests": str(1000 - req_num),
                                "x-ratelimit-remaining-tokens": "5000",
                            }

                            def parse(self) -> Any:
                                return _Comp()

                        return _RawResp()
                    finally:
                        in_flight["active"] -= 1

            class _FakeBatchCompletions:
                with_raw_response = _FakeBatchWithRaw()

            class _FakeBatchChat:
                completions = _FakeBatchCompletions()

            class _FakeBatchGroq:
                def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                    self.chat = _FakeBatchChat()

            fake_now = {"t": 1000.0}
            recorded_sleeps: list[float] = []

            def _fake_clock() -> float:
                return fake_now["t"]

            def _fake_sleep(sec: float) -> None:
                recorded_sleeps.append(sec)
                fake_now["t"] += sec

            with (
                patch.dict(os.environ, {"GROQ_API_KEY": secret_key}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeBatchGroq),
            ):
                client = JudgeProviderClient(
                    JudgeClientConfig(provider="groq"),
                    sleep_fn=_fake_sleep,
                    clock_fn=_fake_clock,
                )
                batch_res = run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=client,
                    output_dir=tmp_p / "groq_batch_out",
                    scoring_batch_id="batch_groq_56",
                )

            # 1. Tepat 56 item valid dikirim berurutan (1 per waktu); 4 API_ERROR tidak dikirim
            self.assertEqual(len(seen_item_ids), 56)
            self.assertEqual(set(seen_item_ids), set(items_by_id.keys()))
            self.assertTrue(set(seen_item_ids).isdisjoint(not_scoreable_ids))
            self.assertEqual(in_flight["max_active"], 1)
            self.assertEqual(seen_models, {"openai/gpt-oss-20b"})
            self.assertEqual(seen_efforts, {"medium"})
            self.assertGreaterEqual(len(recorded_sleeps), 55)

            # 2. Local full Draft 2020-12 validator tetap menolak item invalid meski lolos strict schema Groq
            self.assertEqual(batch_res.judge_request_count, 56)
            self.assertEqual(batch_res.successfully_scored_count, 55)
            self.assertEqual(batch_res.judge_failed_count, 1)
            self.assertEqual(batch_res.judge_failures[0]["evaluation_item_id"], corrupt_item_id)

            # 3. Raw responses utuh, tanpa secret & tanpa internal reasoning
            raw_disk = batch_res.raw_responses_path.read_text(encoding="utf-8")
            self.assertNotIn(secret_key, raw_disk)
            self.assertNotIn(reasoning_sentinel, raw_disk)

            # 4. Metadata lengkap & konsisten
            meta = batch_res.metadata
            self.assertEqual(meta["provider_requested"], "groq")
            self.assertEqual(meta["provider_actual"], "groq")
            self.assertEqual(meta["model_id_requested"], "openai/gpt-oss-20b")
            self.assertEqual(meta["model_id_actual"], "openai/gpt-oss-20b")
            self.assertEqual(meta["api_method"], "client.chat.completions.create")
            self.assertEqual(meta["execution_concurrency"], 1)
            self.assertEqual(meta["sdk_name"], "groq")
            self.assertEqual(meta["requested_inference_parameters"]["reasoning_effort"], "medium")
            self.assertIs(meta["requested_inference_parameters"]["include_reasoning"], False)
            self.assertIs(meta["requested_inference_parameters"]["response_schema_strict"], True)
            self.assertIs(meta["requested_inference_parameters"]["allow_model_fallback"], False)
            self.assertEqual(len(meta["rate_limit_headers_by_item"]), 56)
            self.assertEqual(meta["usage_summary"]["items_with_usage"], 56)
            self.assertEqual(meta["usage_summary"]["totals"]["total_tokens"], 56 * 1200)
            self.assertNotIn(secret_key, json.dumps(meta))
            self.assertNotIn(reasoning_sentinel, json.dumps(meta))

            # 5. Mutasi model / parameter di tengah run ditolak keras (no fallback)
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            req0 = build_judge_request(
                inv.scoreable_items[0],
                gt[inv.scoreable_items[0].qid],
                chunks,
                "batch_groq_mut",
            )
            client_mut = JudgeProviderClient(JudgeClientConfig(provider="groq"))
            object.__setattr__(client_mut.config, "model_id", "llama-3.3-70b-versatile")
            with self.assertRaises(JudgeCallError) as mut_ctx:
                client_mut.score_request(req0)
            self.assertEqual(mut_ctx.exception.error_type, "model_switch_forbidden")

    def test_groq_rate_limiter_enforces_rpm_tpm_rpd_tpd_and_headers(self) -> None:
        # 1. Parser durasi header (detik numerik & Go-style compound)
        self.assertEqual(parse_rate_limit_duration_sec("15"), 15.0)
        self.assertEqual(parse_rate_limit_duration_sec("6s"), 6.0)
        self.assertEqual(parse_rate_limit_duration_sec("500ms"), 0.5)
        self.assertEqual(parse_rate_limit_duration_sec("1m30s"), 90.0)
        self.assertEqual(parse_rate_limit_duration_sec("2h15m30.5s"), 8130.5)
        self.assertIsNone(parse_rate_limit_duration_sec("invalid-dur"))

        # 2. Default batas Groq Free Plan (10 RPM, 100 RPD, 8K TPM, 200K TPD)
        cfg = JudgeClientConfig(provider="groq")
        self.assertEqual(cfg.rpm_limit, GROQ_FREE_RPM_LIMIT)
        self.assertEqual(cfg.rpd_limit, GROQ_FREE_RPD_LIMIT)
        self.assertEqual(cfg.tpm_limit, GROQ_FREE_TPM_LIMIT)
        self.assertEqual(cfg.tpd_limit, GROQ_FREE_TPD_LIMIT)
        self.assertEqual((cfg.rpm_limit, cfg.rpd_limit, cfg.tpm_limit, cfg.tpd_limit), (10, 100, 8000, 200000))

        # 3. Uji RPM pacing (10 RPM -> >= 6.5s) & TPM rolling window (8K TPM)
        now = {"t": 100.0}
        limiter = GroqFreeTierRateLimiter(
            rpm_limit=10,
            rpd_limit=100,
            tpm_limit=8000,
            tpd_limit=200000,
            safety_buffer_sec=0.5,
            estimated_tokens_per_request=3000,
            clock_fn=lambda: now["t"],
        )
        w0, _ = limiter.compute_wait_before_next_request()
        self.assertEqual(w0, 0.0)

        # Request 1 memakai 3500 token pada t=100
        limiter.record_response(
            headers={"x-ratelimit-remaining-requests": "9", "x-ratelimit-remaining-tokens": "4500"},
            usage_metadata={"total_tokens": 3500},
        )
        # Segera setelah request 1 -> wajib tunggu >= 6.5s (10 RPM pacing)
        w1, r1 = limiter.compute_wait_before_next_request()
        self.assertGreaterEqual(w1, 6.5)
        self.assertTrue(any("rpm_pacing" in r for r in r1))

        # Maju 7 detik, kirim request 2 memakai 3500 token -> total 7000 token di jendela 60s
        now["t"] += 7.0
        limiter.record_response(
            headers={"x-ratelimit-remaining-requests": "8", "x-ratelimit-remaining-tokens": "1000"},
            usage_metadata={"total_tokens": 3500},
        )
        # Maju 7 detik (t=114): 7000 + ~3500 > 8000 TPM -> wajib tunggu sampai request 1 expire (t=160.5)
        now["t"] += 7.0
        w2, r2 = limiter.compute_wait_before_next_request()
        self.assertGreaterEqual(w2, 46.0)
        self.assertTrue(any("tpm_window_budget" in r for r in r2))

        # 4. Uji header server: remaining-requests=0 + reset-requests, remaining-tokens rendah + reset-tokens, & retry-after
        now["t"] = 300.0
        limiter.record_response(
            headers={
                "x-ratelimit-remaining-requests": "0",
                "x-ratelimit-reset-requests": "12s",
                "x-ratelimit-remaining-tokens": "5000",
                "x-ratelimit-reset-tokens": "4s",
            },
            usage_metadata={"total_tokens": 1000},
        )
        w_req, r_req = limiter.compute_wait_before_next_request()
        self.assertGreaterEqual(w_req, 12.5)
        self.assertTrue(any("header_remaining_requests" in r for r in r_req))

        now["t"] = 400.0
        limiter.record_response(
            headers={
                "x-ratelimit-remaining-requests": "5",
                "x-ratelimit-reset-requests": "2s",
                "x-ratelimit-remaining-tokens": "400",
                "x-ratelimit-reset-tokens": "18s",
            },
            usage_metadata={"total_tokens": 1000},
        )
        w_tok, r_tok = limiter.compute_wait_before_next_request()
        self.assertGreaterEqual(w_tok, 18.5)
        self.assertTrue(any("header_remaining_tokens" in r for r in r_tok))

        now["t"] = 500.0
        limiter.record_response(
            headers={"retry-after": "22"},
            usage_metadata={"total_tokens": 1000},
        )
        w_ra, r_ra = limiter.compute_wait_before_next_request()
        self.assertGreaterEqual(w_ra, 22.5)
        self.assertTrue(any("header_retry_after" in r for r in r_ra))

        # 5. Uji batas harian RPD (100) dan TPD (200K)
        rpd_lim = GroqFreeTierRateLimiter(rpd_limit=100, tpd_limit=200000)
        rpd_lim.seed_daily_usage(requests_used=100, tokens_used=50000)
        ok_rpd, reason_rpd = rpd_lim.check_daily_budget()
        self.assertFalse(ok_rpd)
        self.assertIn("RPD", reason_rpd or "")

        tpd_lim = GroqFreeTierRateLimiter(rpd_limit=100, tpd_limit=200000, estimated_tokens_per_request=3000)
        tpd_lim.seed_daily_usage(requests_used=50, tokens_used=198000)
        ok_tpd, reason_tpd = tpd_lim.check_daily_budget()
        self.assertFalse(ok_tpd)
        self.assertIn("TPD", reason_tpd or "")

    def test_groq_429_checkpoint_follows_retry_after_and_reset_headers_without_model_switch(self) -> None:
        import groq as groq_pkg

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            item0 = inv.scoreable_items[0]
            req0 = build_judge_request(item0, gt[item0.qid], chunks, "batch_429_retry")
            valid_json_str = json.dumps(
                _make_mock_judge_json(
                    qid=item0.qid,
                    evaluation_item_id=item0.evaluation_item_id,
                    blind_label=item0.blind_label,
                    answer_quote=item0.answer_text[:25],
                    source_quote=fx["chunk_text"][:30],
                    metadata_ref="batch_429_retry",
                ),
                ensure_ascii=False,
            )

            class _Fake429Error(RuntimeError):
                status_code = 429

                def __init__(self, msg: str, headers: dict[str, str]) -> None:
                    super().__init__(msg)
                    self.headers = headers

            # Kasus A: 429 jangka pendek dengan retry-after=11 & reset-tokens=14s -> tunggu >= 14.5s, retry model sama, sukses
            calls_a: list[str] = []
            sleeps_a: list[float] = []
            now_a = {"t": 100.0}
            cb_events: list[tuple[str, float | None]] = []

            class _FakeWithRaw429Short:
                def create(self, **kwargs: Any) -> Any:
                    calls_a.append(kwargs["model"])
                    if len(calls_a) == 1:
                        raise _Fake429Error(
                            "429 Too Many Requests",
                            {
                                "retry-after": "11",
                                "x-ratelimit-remaining-tokens": "0",
                                "x-ratelimit-reset-tokens": "14s",
                                "x-ratelimit-remaining-requests": "5",
                                "x-ratelimit-reset-requests": "6s",
                            },
                        )

                    class _Msg:
                        content = valid_json_str

                    class _Choice:
                        message = _Msg()
                        finish_reason = "stop"

                    class _Comp:
                        id = "chatcmpl_after_429"
                        model = "openai/gpt-oss-20b"
                        choices = [_Choice()]
                        usage = None

                    class _Raw:
                        headers = {"x-ratelimit-remaining-requests": "4"}

                        def parse(self) -> Any:
                            return _Comp()

                    return _Raw()

            class _FakeGroqShort:
                def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                    self.chat = type("C", (), {"completions": type("P", (), {"with_raw_response": _FakeWithRaw429Short()})()})()

            def _sleep_a(sec: float) -> None:
                sleeps_a.append(sec)
                now_a["t"] += sec

            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "gsk_offline_test"}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeGroqShort),
            ):
                client_a = JudgeProviderClient(
                    JudgeClientConfig(
                        provider="groq",
                        model_id="openai/gpt-oss-20b",
                        max_retries=2,
                        retry_base_delay_sec=1.0,
                        rate_limit_safety_buffer_sec=0.5,
                    ),
                    sleep_fn=_sleep_a,
                    clock_fn=lambda: now_a["t"],
                    on_rate_limit_429=lambda eid, err: cb_events.append((eid, err.retry_after_sec)),
                )
                resp_a = client_a.score_request(req0)

            self.assertEqual(calls_a, ["openai/gpt-oss-20b", "openai/gpt-oss-20b"])
            self.assertEqual(len(cb_events), 1)
            self.assertEqual(cb_events[0][1], 14.0)
            self.assertTrue(any(s >= 14.5 for s in sleeps_a), msg=f"sleeps={sleeps_a}")
            self.assertEqual(resp_a.attempt_count, 2)
            self.assertEqual(resp_a.model_version_returned, "openai/gpt-oss-20b")

    def test_groq_per_item_flush_checkpoint_429_pause_safe_resume_and_duplicate_prevention(self) -> None:
        import groq as groq_pkg

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            fx = _build_synthetic_30_fixture(tmp_p)
            gt = load_frozen_ground_truth(fx["gt_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            items_by_id = {it.evaluation_item_id: it for it in inv.scoreable_items}
            out_dir = tmp_p / "resumable_groq_run"

            class _FakeLong429(RuntimeError):
                status_code = 429

                def __init__(self, msg: str, headers: dict[str, str]) -> None:
                    super().__init__(msg)
                    self.headers = headers

            phase = {"mode": "first_run"}
            sent_first: list[str] = []
            sent_second: list[str] = []
            sent_third: list[str] = []
            flushed_before_next_verified = {"ok": False}

            class _FakeResumableWithRaw:
                def create(self, **kwargs: Any) -> Any:
                    user_text = kwargs["messages"][1]["content"]
                    ev_id = re.search(r"Evaluation item ID:\s*(\S+)", user_text).group(1)  # type: ignore[union-attr]
                    assert kwargs["model"] == "openai/gpt-oss-20b"

                    if phase["mode"] == "first_run":
                        # Verifikasi sebelum request ke-11: 10 raw response & checkpoint sudah flush di disk!
                        if len(sent_first) == 10:
                            raw_lines = (out_dir / "raw_judge_responses.jsonl").read_text(encoding="utf-8").splitlines()
                            cp_mid = json.loads((out_dir / "judge_checkpoint.json").read_text(encoding="utf-8"))
                            assert len(raw_lines) == 10
                            assert cp_mid["completed_valid_count"] == 10
                            assert set(cp_mid["completed_valid_item_ids"]) == set(sent_first)
                            flushed_before_next_verified["ok"] = True
                            raise _FakeLong429(
                                "429 RPD limit reached",
                                {
                                    "retry-after": "3600",
                                    "x-ratelimit-remaining-requests": "0",
                                    "x-ratelimit-reset-requests": "1h",
                                },
                            )
                        sent_first.append(ev_id)
                    elif phase["mode"] == "second_run":
                        sent_second.append(ev_id)
                    else:
                        sent_third.append(ev_id)

                    item = items_by_id[ev_id]
                    payload = _make_mock_judge_json(
                        qid=item.qid,
                        evaluation_item_id=item.evaluation_item_id,
                        blind_label=item.blind_label,
                        answer_quote=item.answer_text[:25],
                        source_quote=fx["chunk_text"][:30],
                        metadata_ref="batch_groq_resume_56",
                    )
                    raw_out = json.dumps(payload, ensure_ascii=False)

                    class _Msg:
                        content = raw_out

                    class _Choice:
                        message = _Msg()
                        finish_reason = "stop"

                    class _Comp:
                        id = f"chatcmpl_res_{ev_id}"
                        model = "openai/gpt-oss-20b"
                        choices = [_Choice()]
                        usage = type("U", (), {"model_dump": lambda self, exclude_none=True: {"total_tokens": 1100}})()

                    class _Raw:
                        headers = {
                            "x-ratelimit-remaining-requests": "90",
                            "x-ratelimit-remaining-tokens": "6500",
                        }

                        def parse(self) -> Any:
                            return _Comp()

                    return _Raw()

            class _FakeResumableGroq:
                def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                    self.chat = type("C", (), {"completions": type("P", (), {"with_raw_response": _FakeResumableWithRaw()})()})()

            now_r = {"t": 1000.0}

            def _sleep_r(sec: float) -> None:
                now_r["t"] += sec

            # 1. Run pertama: 10 sukses + flush/checkpoint, item ke-11 kena 429 (retry-after=3600s) -> PAUSE
            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "gsk_resume_test"}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeResumableGroq),
            ):
                client1 = JudgeProviderClient(
                    JudgeClientConfig(provider="groq", model_id="openai/gpt-oss-20b"),
                    sleep_fn=_sleep_r,
                    clock_fn=lambda: now_r["t"],
                )
                res1 = run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=client1,
                    output_dir=out_dir,
                    scoring_batch_id="batch_groq_resume_56",
                    resume=False,
                )

            self.assertTrue(flushed_before_next_verified["ok"])
            self.assertEqual(len(sent_first), 10)
            self.assertTrue(res1.paused_due_to_rate_limit)
            self.assertEqual(res1.successfully_scored_count, 10)
            self.assertEqual(res1.metadata["execution_status"], "BLIND_RAW_SCORING_PAUSED_RATE_LIMIT_429")
            cp1 = json.loads((out_dir / "judge_checkpoint.json").read_text(encoding="utf-8"))
            self.assertEqual(cp1["status"], "PAUSED_RATE_LIMIT_429")
            self.assertEqual(cp1["completed_valid_count"], 10)
            self.assertEqual(cp1["remaining_count"], 46)
            self.assertEqual(cp1["last_rate_limit_429"]["retry_after_sec"], 3600.0)
            first_10_raw_bytes = (out_dir / "raw_judge_responses.jsonl").read_bytes()

            # 2. Tolak resume jika model atau parameter berbeda!
            with self.assertRaises(ValueError):
                run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=JudgeProviderClient(
                        JudgeClientConfig(provider="groq", model_id="llama-3.3-70b-versatile"),
                        sleep_fn=_sleep_r,
                        clock_fn=lambda: now_r["t"],
                    ),
                    output_dir=out_dir,
                    scoring_batch_id="batch_groq_resume_56",
                    resume=True,
                )
            with self.assertRaises(ValueError):
                run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=JudgeProviderClient(
                        JudgeClientConfig(provider="groq", model_id="openai/gpt-oss-20b", reasoning_effort="low"),
                        sleep_fn=_sleep_r,
                        clock_fn=lambda: now_r["t"],
                    ),
                    output_dir=out_dir,
                    scoring_batch_id="batch_groq_resume_56",
                    resume=True,
                )

            # 3. Resume dengan model & parameter identik: hanya kirim tepat 46 item tersisa (ZERO duplikat!)
            phase["mode"] = "second_run"
            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "gsk_resume_test"}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeResumableGroq),
            ):
                client2 = JudgeProviderClient(
                    JudgeClientConfig(provider="groq", model_id="openai/gpt-oss-20b"),
                    sleep_fn=_sleep_r,
                    clock_fn=lambda: now_r["t"],
                )
                res2 = run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=client2,
                    output_dir=out_dir,
                    scoring_batch_id="batch_groq_resume_56",
                    resume=True,
                )

            self.assertEqual(len(sent_second), 46)
            self.assertTrue(set(sent_first).isdisjoint(set(sent_second)))
            self.assertEqual(set(sent_first) | set(sent_second), set(items_by_id.keys()))
            self.assertEqual(res2.resumed_valid_count, 10)
            self.assertEqual(res2.successfully_scored_count, 56)
            self.assertEqual(res2.judge_failed_count, 0)
            self.assertFalse(res2.paused_due_to_rate_limit)
            self.assertEqual(res2.metadata["execution_status"], "BLIND_RAW_SCORING_COMPLETED")
            # 10 baris awal tetap utuh byte-per-byte
            final_raw_bytes = (out_dir / "raw_judge_responses.jsonl").read_bytes()
            self.assertTrue(final_raw_bytes.startswith(first_10_raw_bytes))
            final_lines = [json.loads(l) for l in final_raw_bytes.decode("utf-8").splitlines() if l.strip()]
            self.assertEqual(len(final_lines), 56)
            self.assertEqual(len({e["evaluation_item_id"] for e in final_lines}), 56)

            # 4. Resume ulang setelah 56/56 selesai -> 0 request dikirim (duplicate prevention total)
            phase["mode"] = "third_run"
            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "gsk_resume_test"}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeResumableGroq),
            ):
                client3 = JudgeProviderClient(
                    JudgeClientConfig(provider="groq", model_id="openai/gpt-oss-20b"),
                    sleep_fn=_sleep_r,
                    clock_fn=lambda: now_r["t"],
                )
                res3 = run_blind_judge_batch(
                    blind_packet_path=fx["blind_packet_path"],
                    ground_truth_path=fx["gt_path"],
                    corpus_chunks_path=fx["chunks_path"],
                    corpus_manifest_path=fx["manifest_path"],
                    client=client3,
                    output_dir=out_dir,
                    scoring_batch_id="batch_groq_resume_56",
                    resume=True,
                )
            self.assertEqual(len(sent_third), 0)
            self.assertEqual(res3.resumed_valid_count, 56)
            self.assertEqual(res3.successfully_scored_count, 56)

    def test_groq_strict_score_string_coercion_and_400_error_rate_limit_accounting(self) -> None:
        import groq as groq_pkg

        # 1. Pastikan strict schema Groq tidak memakai anyOf campuran integer+string
        strict_schema = build_groq_judge_response_schema()
        expected_score_schema = {
            "anyOf": [
                {"type": "string", "enum": ["0", "1", "2", "N/A"]},
                {"type": "null"},
            ]
        }
        for key in ("grounding_score", "abstention_scope_score", "actionability_clarity_score"):
            self.assertEqual(strict_schema["properties"][key], expected_score_schema)

        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_synthetic_30_fixture(Path(tmp))
            gt = load_frozen_ground_truth(fx["gt_path"])
            chunks = load_corpus_chunks(fx["chunks_path"], fx["manifest_path"])
            inv = load_blind_inventory(fx["blind_packet_path"], gt)
            item0 = inv.scoreable_items[0]
            req0 = build_judge_request(item0, gt[item0.qid], chunks, "batch_groq_coerce")
            schema = load_judge_schema()

            # 2. Wire response dengan skor string "2", "1", "N/A" -> terkonversi deterministik ke int / "N/A"
            wire_obj = _make_mock_judge_json(
                qid=item0.qid,
                evaluation_item_id=item0.evaluation_item_id,
                blind_label=item0.blind_label,
                answer_quote=item0.answer_text[:25],
                source_quote=fx["chunk_text"][:30],
                metadata_ref="batch_groq_coerce",
                grounding_citation_applicability="NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
                grounding_score="N/A",
                citation_status="NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
                abstention_scope_score=2,
                actionability_clarity_score=1,
                overall_status="PARTIAL",
            )
            wire_obj["abstention_scope_score"] = "2"
            wire_obj["actionability_clarity_score"] = "1"
            wire_raw = json.dumps(wire_obj, ensure_ascii=False)

            class _FakeCoerceWithRaw:
                def create(self, **kwargs: Any) -> Any:
                    class _Msg:
                        content = wire_raw

                    class _Choice:
                        message = _Msg()
                        finish_reason = "stop"

                    class _Comp:
                        id = "chatcmpl_coerce_001"
                        model = "openai/gpt-oss-20b"
                        choices = [_Choice()]
                        usage = type("U", (), {"model_dump": lambda self, exclude_none=True: {"total_tokens": 1800}})()

                    class _Raw:
                        headers = {"x-ratelimit-remaining-requests": "99", "x-ratelimit-remaining-tokens": "6200"}

                        def parse(self) -> Any:
                            return _Comp()

                    return _Raw()

            class _FakeCoerceGroq:
                def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                    self.chat = type("C", (), {"completions": type("P", (), {"with_raw_response": _FakeCoerceWithRaw()})()})()

            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "gsk_coerce_test"}, clear=False),
                patch.object(groq_pkg, "Groq", _FakeCoerceGroq),
            ):
                client = JudgeProviderClient(JudgeClientConfig(provider="groq"))
                resp = client.score_request(req0)

            parsed = json.loads(resp.raw_text)
            self.assertEqual(parsed["grounding_score"], "N/A")
            self.assertIs(type(parsed["abstention_scope_score"]), int)
            self.assertEqual(parsed["abstention_scope_score"], 2)
            self.assertIs(type(parsed["actionability_clarity_score"]), int)
            self.assertEqual(parsed["actionability_clarity_score"], 1)
            val_rep = validate_raw_judge_response(
                parsed,
                schema=schema,
                expected_item=item0,
                expected_metadata_ref="batch_groq_coerce",
                allowed_source_quotes_by_chunk=req0.allowed_source_quotes_by_chunk,
            )
            self.assertTrue(val_rep.is_valid, msg=f"errors={val_rep.errors}")

            # 3. Error 400 non-429 yang membawa header rate-limit wajib memperbarui rate limiter
            class _Fake400Err(RuntimeError):
                status_code = 400

                def __init__(self, msg: str, headers: dict[str, str]) -> None:
                    super().__init__(msg)
                    self.headers = headers

            now_e = {"t": 200.0}

            class _Fake400WithRaw:
                def create(self, **kwargs: Any) -> Any:
                    raise _Fake400Err(
                        "Error code: 400 - json_validate_failed",
                        {
                            "x-ratelimit-remaining-requests": "98",
                            "x-ratelimit-remaining-tokens": "1500",
                            "x-ratelimit-reset-tokens": "40s",
                        },
                    )

            class _Fake400Groq:
                def __init__(self, *, api_key: str, timeout: float, max_retries: int) -> None:
                    self.chat = type("C", (), {"completions": type("P", (), {"with_raw_response": _Fake400WithRaw()})()})()

            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "gsk_400_test"}, clear=False),
                patch.object(groq_pkg, "Groq", _Fake400Groq),
            ):
                client_400 = JudgeProviderClient(
                    JudgeClientConfig(provider="groq"),
                    clock_fn=lambda: now_e["t"],
                )
                with self.assertRaises(JudgeCallError) as ctx400:
                    client_400.score_request(req0)
                self.assertEqual(ctx400.exception.error_type, "bad_request_error")
                assert client_400.rate_limiter is not None
                snap = client_400.rate_limiter.snapshot()
                self.assertEqual(snap["requests_today"], 1)
                self.assertEqual(snap["tokens_today"], 6500)
                wait_after_400, reasons_after_400 = client_400.rate_limiter.compute_wait_before_next_request()
                self.assertGreaterEqual(wait_after_400, 40.5)
                self.assertTrue(any("header_remaining_tokens" in r for r in reasons_after_400))


if __name__ == "__main__":
    unittest.main()
