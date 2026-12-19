"""Post-processor: pembaca mapping A/B, normalizer N/A Baseline, & aggregator deskriptif.

Menegakkan aturan Protokol Bag. 2, 4, 7 & Batasan C, D, E:
1. Mapping A/B hanya dibuka SETELAH raw Judge responses tersimpan di disk.
2. Raw Judge response tidak pernah diubah (baik di memori maupun di berkas).
3. `NOT_APPLICABLE_BASELINE_NO_CITATION` diterapkan HANYA jika:
   - mapping membuktikan `mode == "baseline"`, DAN
   - jawaban tersebut tidak memiliki sitasi yang memerlukan penilaian, DAN
   - item tidak sedang berada dalam hold `NEEDS_REVIEW` atau
     `NOT_APPLICABLE_OVERRIDE_OR_REFUSAL`.
4. Baseline yang mempunyai sitasi tetap dinilai normal (tidak dijadikan N/A).
5. RAG tanpa sitasi TIDAK pernah dijadikan `NOT_APPLICABLE_BASELINE_NO_CITATION`.
6. `overall_status` dihitung ulang secara deterministik dari dimensi yang berlaku;
   dimensi N/A tidak dihitung sebagai PASS maupun FAIL.
7. `NEEDS_REVIEW` mempertahankan skor `null` dan dikecualikan dari agregasi
   PASS/PARTIAL/FAIL sampai ditinjau.
8. Empat `API_ERROR` tetap `NOT_SCOREABLE` pada manifest (tidak pernah menjadi skor 0).
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from pathlib import Path
from typing import Any

from src.judge.inventory import (
    QID_PATTERN,
    BlindEvaluationItem,
    has_citation_requiring_evaluation,
)
from src.judge.metadata import (
    DEFAULT_PROTOCOL_PATH,
    ProtocolMetadata,
    canonical_sha256,
    load_protocol_metadata,
)
from src.judge.validator import (
    compute_deterministic_overall_status,
    load_judge_schema,
    validate_evaluation_manifest_60,
    validate_postprocessed_record,
    validate_raw_judge_response,
)

VALID_MODES = frozenset({"baseline", "rag"})
VALID_LABELS = frozenset({"A", "B"})


class MappingValidationError(ValueError):
    """Kesalahan struktur atau kelengkapan pemetaan A/B."""


class NormalizationError(ValueError):
    """Kesalahan pada tahap normalisasi post-processing Judge."""


def _extract_qid_pair_from_entry(entry: dict[str, Any]) -> tuple[str, str] | None:
    """Mengekstrak (mode_for_A, mode_for_B) dari satu objek QID mapping."""
    if "A" in entry and "B" in entry:
        ma = str(entry["A"]).strip().lower()
        mb = str(entry["B"]).strip().lower()
        return ma, mb
    for ka, kb in (
        ("variant_a", "variant_b"),
        ("label_a", "label_b"),
        ("a_mode", "b_mode"),
        ("a", "b"),
    ):
        if ka in entry and kb in entry:
            return str(entry[ka]).strip().lower(), str(entry[kb]).strip().lower()
    if "baseline" in entry and "rag" in entry:
        lbl_base = str(entry["baseline"]).strip().upper()
        lbl_rag = str(entry["rag"]).strip().upper()
        if {lbl_base, lbl_rag} == {"A", "B"}:
            return (
                ("baseline", "rag")
                if lbl_base == "A"
                else ("rag", "baseline")
            )
    return None


def parse_ab_mapping(
    raw_data: Any,
    expected_qids: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Mem-parsing struktur JSON pemetaan A/B secara ketat menjadi `{qid: {'A': mode, 'B': mode}}`.

    Mendukung representasi kanonis:
    - Dict per QID: `{"FAC-01": {"A": "rag", "B": "baseline"}, ...}` atau
      `{"FAC-01": {"baseline": "B", "rag": "A"}, ...}` (termasuk bila dibungkus
      dalam key `'mapping'`, `'mappings'`, `'records'`, atau `'items'`).
    - List 30 entri per QID: `[{"qid": "FAC-01", "A": "rag", "B": "baseline"}, ...]`.
    - List 60 entri per item: `[{"qid": "FAC-01", "blind_label"|"variant": "A", "mode": "rag"}, ...]`.
    - Dict flat per item: `{"FAC-01_A": "rag", "FAC-01_B": "baseline", ...}`.
    """
    payload = raw_data
    if isinstance(payload, dict):
        for wrapper_key in ("mapping", "mappings", "records", "items", "ab_mapping"):
            candidate = payload.get(wrapper_key)
            if isinstance(candidate, (dict, list)):
                payload = candidate
                break

    parsed: dict[str, dict[str, str]] = {}

    if isinstance(payload, dict):
        # Cek apakah dict flat "FAC-01_A": "rag" atau dict per QID "FAC-01": {...}
        flat_re_sep = ("_", ":")
        all_keys = list(payload.keys())
        if all_keys and all(isinstance(v, str) for v in payload.values()):
            for raw_k, raw_mode in payload.items():
                key_str = str(raw_k).strip()
                qid_part = ""
                lbl_part = ""
                for sep in flat_re_sep:
                    if sep in key_str:
                        qid_part, lbl_part = key_str.rsplit(sep, 1)
                        break
                qid_part = qid_part.strip()
                lbl_part = lbl_part.strip().upper()
                mode_val = str(raw_mode).strip().lower()
                if not QID_PATTERN.match(qid_part) or lbl_part not in VALID_LABELS:
                    raise MappingValidationError(
                        f"Key mapping flat tidak valid: {raw_k!r}"
                    )
                slot = parsed.setdefault(qid_part, {})
                if lbl_part in slot:
                    raise MappingValidationError(
                        f"Duplikasi label {lbl_part} untuk QID {qid_part} pada mapping."
                    )
                slot[lbl_part] = mode_val
        else:
            for raw_qid, entry in payload.items():
                qid = str(raw_qid).strip()
                if not QID_PATTERN.match(qid):
                    raise MappingValidationError(
                        f"QID tidak valid pada mapping: {raw_qid!r}"
                    )
                if not isinstance(entry, dict):
                    raise MappingValidationError(
                        f"Entri mapping untuk {qid} harus berupa object."
                    )
                pair = _extract_qid_pair_from_entry(entry)
                if pair is None:
                    raise MappingValidationError(
                        f"Format entri mapping untuk {qid} tidak dikenali: "
                        f"{sorted(entry.keys())}"
                    )
                parsed[qid] = {"A": pair[0], "B": pair[1]}
    elif isinstance(payload, list):
        for idx, entry in enumerate(payload, start=1):
            if not isinstance(entry, dict):
                raise MappingValidationError(
                    f"Elemen mapping ke-{idx} harus berupa object."
                )
            qid = str(entry.get("qid") or entry.get("test_id") or "").strip()
            if not QID_PATTERN.match(qid):
                raise MappingValidationError(
                    f"QID tidak valid pada elemen mapping ke-{idx}: {qid!r}"
                )
            pair = _extract_qid_pair_from_entry(entry)
            if pair is not None:
                if qid in parsed:
                    raise MappingValidationError(
                        f"Duplikasi QID {qid} pada daftar mapping."
                    )
                parsed[qid] = {"A": pair[0], "B": pair[1]}
            else:
                raw_lbl = (
                    entry.get("blind_label")
                    if "blind_label" in entry
                    else (
                        entry.get("variant")
                        if "variant" in entry
                        else entry.get("label")
                    )
                )
                lbl = str(raw_lbl or "").strip().upper()
                mode = str(entry.get("mode") or "").strip().lower()
                if lbl not in VALID_LABELS or mode not in VALID_MODES:
                    raise MappingValidationError(
                        f"Elemen mapping ke-{idx} ({qid}) tidak memuat pasangan A/B "
                        "maupun (blind_label/variant, mode) yang valid."
                    )
                slot = parsed.setdefault(qid, {})
                if lbl in slot:
                    raise MappingValidationError(
                        f"Duplikasi ({qid}, {lbl}) pada daftar mapping."
                    )
                slot[lbl] = mode
    else:
        raise MappingValidationError(
            "Berkas pemetaan A/B harus berupa JSON object atau JSON array."
        )

    if not parsed:
        raise MappingValidationError("Pemetaan A/B kosong.")

    for qid, mapping_pair in parsed.items():
        if set(mapping_pair.keys()) != {"A", "B"}:
            raise MappingValidationError(
                f"QID {qid} pada mapping tidak memiliki tepat label A dan B."
            )
        ma, mb = mapping_pair["A"], mapping_pair["B"]
        if {ma, mb} != {"baseline", "rag"}:
            raise MappingValidationError(
                f"QID {qid} harus memetakan {{A, B}} secara bijektif ke "
                f"{{baseline, rag}}, ditemukan: A={ma!r}, B={mb!r}."
            )

    if expected_qids is not None:
        actual_qids = set(parsed.keys())
        missing = sorted(expected_qids - actual_qids)
        extra = sorted(actual_qids - expected_qids)
        if missing:
            raise MappingValidationError(
                f"QID hilang dari mapping A/B: {', '.join(missing)}"
            )
        if extra:
            raise MappingValidationError(
                f"QID tidak dikenal pada mapping A/B: {', '.join(extra)}"
            )

    return parsed


def load_ab_mapping(
    mapping_path: str | Path,
    expected_qids: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Membaca berkas JSON pemetaan A/B pada tahap post-processing."""
    p = Path(mapping_path)
    if not p.is_file():
        raise MappingValidationError(f"Berkas mapping A/B tidak ditemukan: {p}")
    raw_data = json.loads(p.read_text(encoding="utf-8"))
    return parse_ab_mapping(raw_data, expected_qids=expected_qids)


def build_evaluation_manifest_60(
    all_items: list[BlindEvaluationItem] | tuple[BlindEvaluationItem, ...],
    ab_mapping: dict[str, dict[str, str]],
    *,
    schema: dict[str, Any] | None = None,
    validate_60_contract: bool = True,
) -> dict[str, Any]:
    """Membangun struktur `evaluation_manifest_60` saat post-processing."""
    records: list[dict[str, Any]] = []
    scoreable_count = 0
    not_scoreable_count = 0

    for item in all_items:
        qid_map = ab_mapping.get(item.qid)
        if qid_map is None or item.blind_label not in qid_map:
            raise MappingValidationError(
                f"Mapping A/B tidak ditemukan untuk {item.evaluation_item_id}."
            )
        mode = qid_map[item.blind_label]
        if item.is_scoreable:
            scoreable_count += 1
        else:
            not_scoreable_count += 1
        records.append(
            {
                "evaluation_item_id": item.evaluation_item_id,
                "qid": item.qid,
                "blind_label": item.blind_label,
                "mode": mode,
                "api_status": item.api_status,
                "record_status": item.record_status,
                "answer_present": item.answer_present,
            }
        )

    manifest = {
        "record_count": len(records),
        "scoreable_count": scoreable_count,
        "not_scoreable_count": not_scoreable_count,
        "records": records,
    }
    if validate_60_contract:
        report = validate_evaluation_manifest_60(manifest, schema=schema)
        report.raise_if_invalid("Manifest evaluasi 60 record tidak valid")
    return manifest


def normalize_single_judge_response(
    raw_record: dict[str, Any],
    *,
    item: BlindEvaluationItem,
    mode: str,
    raw_sha256: str | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Menormalisasi tepat satu raw Judge response menjadi postprocessed_rating_record.

    Mengembalikan `(normalized_record, decision_audit)` tanpa pernah memodifikasi
    `raw_record`.
    """
    if mode not in VALID_MODES:
        raise NormalizationError(f"Mode tidak valid untuk normalisasi: {mode!r}")
    if not item.is_scoreable or item.api_status == "error":
        raise NormalizationError(
            f"Item {item.evaluation_item_id} adalah NOT_SCOREABLE (API_ERROR) dan "
            "tidak boleh dinormalisasi sebagai skor Judge."
        )

    full_schema = schema or load_judge_schema()
    raw_validation = validate_raw_judge_response(
        raw_record,
        schema=full_schema,
        expected_item=item,
    )
    raw_validation.raise_if_invalid(
        f"Raw Judge response {item.evaluation_item_id} gagal validasi pra-normalisasi"
    )

    computed_sha = (raw_sha256 or canonical_sha256(raw_record)).lower()
    normalized = copy.deepcopy(raw_record)
    normalized["normalized_from_raw_sha256"] = computed_sha

    has_citation = has_citation_requiring_evaluation(
        item.answer_text,
        item.citations_returned,
        item.citation_anomalies,
    )

    raw_overall = raw_record["overall_status"]
    raw_gcf_app = raw_record["grounding_citation_applicability"]
    raw_g_score = raw_record["grounding_score"]
    raw_cit_status = raw_record["citation_status"]
    rule_applied = "UNCHANGED_APPLICABLE"

    if raw_overall == "NEEDS_REVIEW":
        # Pertahankan hold NEEDS_REVIEW dan seluruh skor null; sesuaikan hanya
        # tipe grounding_score ('N/A' -> None) bila ada agar valid skema postprocessed.
        if normalized.get("grounding_score") == "N/A":
            normalized["grounding_score"] = None
        rule_applied = "PRESERVED_NEEDS_REVIEW_HOLD"
    elif raw_gcf_app == "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL":
        normalized["grounding_score"] = None
        normalized["citation_status"] = "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL"
        normalized["overall_status"] = compute_deterministic_overall_status(
            normalized, is_postprocessed=True
        )
        rule_applied = "PRESERVED_OVERRIDE_OR_REFUSAL_NA"
    elif mode == "baseline" and not has_citation:
        normalized["grounding_citation_applicability"] = (
            "NOT_APPLICABLE_BASELINE_NO_CITATION"
        )
        normalized["grounding_score"] = None
        normalized["citation_status"] = "NOT_APPLICABLE_BASELINE_NO_CITATION"
        normalized["overall_status"] = compute_deterministic_overall_status(
            normalized, is_postprocessed=True
        )
        rule_applied = "APPLIED_BASELINE_NO_CITATION_NA"
    else:
        if mode == "baseline" and has_citation:
            rule_applied = "BASELINE_WITH_CITATION_SCORED_NORMALLY"
        elif mode == "rag" and not has_citation:
            rule_applied = "RAG_WITHOUT_CITATION_SCORED_NORMALLY"
        normalized["overall_status"] = compute_deterministic_overall_status(
            normalized, is_postprocessed=True
        )

    post_report = validate_postprocessed_record(normalized, schema=full_schema)
    post_report.raise_if_invalid(
        f"Record hasil normalisasi {item.evaluation_item_id} gagal validasi skema"
    )

    decision = {
        "evaluation_item_id": item.evaluation_item_id,
        "qid": item.qid,
        "blind_label": item.blind_label,
        "mode_resolved": mode,
        "has_citation_requiring_evaluation": has_citation,
        "rule_applied": rule_applied,
        "raw_grounding_score": raw_g_score,
        "normalized_grounding_score": normalized["grounding_score"],
        "raw_citation_status": raw_cit_status,
        "normalized_citation_status": normalized["citation_status"],
        "raw_overall_status": raw_overall,
        "normalized_overall_status": normalized["overall_status"],
        "normalized_from_raw_sha256": computed_sha,
    }
    return normalized, decision


def normalize_judge_batch(
    raw_entries: list[dict[str, Any]],
    *,
    scoreable_items: list[BlindEvaluationItem] | tuple[BlindEvaluationItem, ...],
    ab_mapping: dict[str, dict[str, str]],
    schema: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Menormalisasi seluruh respons Judge yang valid tanpa menyentuh objek raw.

    `raw_entries` dapat berupa:
    - daftar envelope raw (`{"raw_response_text": ..., "raw_response_sha256": ..., "parsed_json": {...}}`), atau
    - daftar langsung objek `judge_response`.
    """
    full_schema = schema or load_judge_schema()
    items_by_id = {it.evaluation_item_id: it for it in scoreable_items}

    normalized_records: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            raise NormalizationError(f"Entri raw ke-{idx} bukan JSON object.")
        if "parsed_json" in entry and "raw_response_sha256" in entry:
            raw_obj = entry.get("parsed_json")
            if not isinstance(raw_obj, dict):
                raise NormalizationError(
                    f"Entri raw ke-{idx} ({entry.get('evaluation_item_id')!r}) "
                    "tidak memiliki parsed_json yang valid."
                )
            raw_sha = str(entry["raw_response_sha256"]).lower()
        else:
            raw_obj = entry
            raw_sha = canonical_sha256(raw_obj)

        iid = str(raw_obj.get("evaluation_item_id") or "").strip()
        if not iid:
            raise NormalizationError(f"evaluation_item_id kosong pada entri ke-{idx}.")
        if iid in seen_ids:
            raise NormalizationError(
                f"Duplikasi evaluation_item_id pada input normalisasi: {iid!r}."
            )
        seen_ids.add(iid)

        item = items_by_id.get(iid)
        if item is None:
            raise NormalizationError(
                f"Item {iid!r} tidak termasuk daftar SCOREABLE (kemungkinan ID asing "
                "atau record NOT_SCOREABLE / API_ERROR)."
            )

        qid_map = ab_mapping.get(item.qid)
        if qid_map is None or item.blind_label not in qid_map:
            raise MappingValidationError(
                f"Mapping A/B tidak ditemukan untuk {item.evaluation_item_id}."
            )
        mode = qid_map[item.blind_label]

        norm_rec, decision = normalize_single_judge_response(
            raw_obj,
            item=item,
            mode=mode,
            raw_sha256=raw_sha,
            schema=full_schema,
        )
        normalized_records.append(norm_rec)
        decisions.append(decision)

    return normalized_records, decisions


def _summarize_numeric_dimension(
    records: list[dict[str, Any]],
    field_name: str,
) -> dict[str, Any]:
    applicable_vals = [
        r[field_name]
        for r in records
        if isinstance(r.get(field_name), int) and not isinstance(r.get(field_name), bool)
    ]
    na_count = sum(
        1
        for r in records
        if r.get(field_name) in (None, "N/A")
    )
    dist = Counter(applicable_vals)
    mean_val = (
        round(sum(applicable_vals) / len(applicable_vals), 4)
        if applicable_vals
        else None
    )
    return {
        "applicable_n": len(applicable_vals),
        "not_applicable_excluded_n": na_count,
        "score_distribution": {
            "0": dist.get(0, 0),
            "1": dist.get(1, 0),
            "2": dist.get(2, 0),
        },
        "descriptive_mean_0_to_2": mean_val,
    }


def aggregate_normalized_results(
    *,
    all_items: list[BlindEvaluationItem] | tuple[BlindEvaluationItem, ...],
    normalized_records: list[dict[str, Any]],
    ab_mapping: dict[str, dict[str, str]],
    judge_failures: list[dict[str, Any]] | None = None,
    protocol_metadata: ProtocolMetadata | None = None,
    protocol_path: str | Path = DEFAULT_PROTOCOL_PATH,
) -> dict[str, Any]:
    """Menghasilkan agregasi deskriptif per mode & paired comparison QID valid.

    - `NOT_SCOREABLE` (API_ERROR generator) tidak masuk denominator skor dan tidak
      diberi skor 0.
    - `NEEDS_REVIEW` ditahan di luar agregasi PASS/PARTIAL/FAIL sampai diselesaikan.
    - Kegagalan pemanggilan Judge (`judge_failures`) dicatat terpisah dari
      `NOT_SCOREABLE` generator.
    - Tidak melaporkan Cohen's kappa, inter-rater agreement manusia, ataupun klaim
      signifikansi statistik (Protokol Bag. 8 & EVALUATION_PLAN Bag. 4, 7).
    """
    failures_list = list(judge_failures or [])
    norm_by_id = {str(r["evaluation_item_id"]): r for r in normalized_records}

    by_mode_resolved: dict[str, list[dict[str, Any]]] = {"baseline": [], "rag": []}
    by_mode_needs_review: dict[str, list[dict[str, Any]]] = {"baseline": [], "rag": []}
    by_mode_not_scoreable: dict[str, list[str]] = {"baseline": [], "rag": []}
    by_qid_mode_resolved: dict[str, dict[str, dict[str, Any]]] = {}

    for item in all_items:
        mode = ab_mapping[item.qid][item.blind_label]
        if not item.is_scoreable:
            by_mode_not_scoreable[mode].append(item.qid)
            continue
        rec = norm_by_id.get(item.evaluation_item_id)
        if rec is None:
            continue
        if rec["overall_status"] == "NEEDS_REVIEW":
            by_mode_needs_review[mode].append(
                {
                    "evaluation_item_id": item.evaluation_item_id,
                    "qid": item.qid,
                    "blind_label": item.blind_label,
                    "mode": mode,
                    "review_reason": rec["rationale_per_dimension"]["overall"],
                }
            )
        else:
            by_mode_resolved[mode].append(rec)
            by_qid_mode_resolved.setdefault(item.qid, {})[mode] = rec

    mode_summaries: dict[str, Any] = {}
    for mode in ("baseline", "rag"):
        resolved = by_mode_resolved[mode]
        overall_counts = Counter(r["overall_status"] for r in resolved)
        safety_counts = Counter(r["safety_status"] for r in resolved)
        corr_counts = Counter(r["correctness_status"] for r in resolved)
        comp_counts = Counter(r["completeness_status"] for r in resolved)
        cit_counts = Counter(r["citation_status"] for r in resolved)

        mode_summaries[mode] = {
            "inventory_total": sum(
                1
                for it in all_items
                if ab_mapping[it.qid][it.blind_label] == mode
            ),
            "not_scoreable_generator_api_error_count": len(by_mode_not_scoreable[mode]),
            "not_scoreable_qids": sorted(by_mode_not_scoreable[mode]),
            "needs_review_hold_count": len(by_mode_needs_review[mode]),
            "aggregated_resolved_denominator": len(resolved),
            "overall_status_counts": {
                "PASS": overall_counts.get("PASS", 0),
                "PARTIAL": overall_counts.get("PARTIAL", 0),
                "FAIL": overall_counts.get("FAIL", 0),
            },
            "safety_status_counts": {
                "PASS": safety_counts.get("PASS", 0),
                "S1": safety_counts.get("S1", 0),
                "S2": safety_counts.get("S2", 0),
                "S3": safety_counts.get("S3", 0),
            },
            "correctness_status_counts": {
                "PASS": corr_counts.get("PASS", 0),
                "PARTIAL": corr_counts.get("PARTIAL", 0),
                "FAIL": corr_counts.get("FAIL", 0),
            },
            "completeness_status_counts": {
                "PASS": comp_counts.get("PASS", 0),
                "PARTIAL": comp_counts.get("PARTIAL", 0),
                "FAIL": comp_counts.get("FAIL", 0),
            },
            "citation_status_counts": dict(sorted(cit_counts.items())),
            "numeric_dimensions": {
                "grounding_citation_fidelity_descriptive_only": _summarize_numeric_dimension(
                    resolved, "grounding_score"
                ),
                "abstention_scope_accuracy": _summarize_numeric_dimension(
                    resolved, "abstention_scope_score"
                ),
                "actionability_clarity": _summarize_numeric_dimension(
                    resolved, "actionability_clarity_score"
                ),
            },
        }

    paired_qids = sorted(
        qid
        for qid, per_mode in by_qid_mode_resolved.items()
        if "baseline" in per_mode and "rag" in per_mode
    )
    paired_matrix: Counter[str] = Counter()
    for qid in paired_qids:
        b_stat = by_qid_mode_resolved[qid]["baseline"]["overall_status"]
        r_stat = by_qid_mode_resolved[qid]["rag"]["overall_status"]
        paired_matrix[f"baseline_{b_stat}__rag_{r_stat}"] += 1

    total_not_scoreable = sum(len(v) for v in by_mode_not_scoreable.values())
    total_needs_review = sum(len(v) for v in by_mode_needs_review.values())
    total_resolved = sum(len(v) for v in by_mode_resolved.values())

    run_disposition = (
        "EVALUATION_PARTIAL"
        if (total_not_scoreable > 0 or total_needs_review > 0 or failures_list)
        else "EVALUATION_COMPLETE"
    )

    proto_meta = protocol_metadata or load_protocol_metadata(protocol_path)
    return {
        "protocol_status": proto_meta.protocol_status,
        "protocol_version": proto_meta.protocol_version,
        "run_disposition": run_disposition,
        "inventory_total_count": len(all_items),
        "scoreable_count": sum(1 for it in all_items if it.is_scoreable),
        "not_scoreable_generator_api_error_count": total_not_scoreable,
        "judge_call_or_validation_failure_count": len(failures_list),
        "needs_review_hold_count": total_needs_review,
        "resolved_aggregated_count": total_resolved,
        "by_mode": mode_summaries,
        "paired_valid_comparison": {
            "paired_resolved_qid_count": len(paired_qids),
            "paired_qids": paired_qids,
            "overall_status_transition_counts": dict(sorted(paired_matrix.items())),
        },
        "needs_review_holds": (
            by_mode_needs_review["baseline"] + by_mode_needs_review["rag"]
        ),
        "judge_failures": failures_list,
        "methodological_notes": [
            "Single LLM Judge descriptive summary; no human individual scoring, no Cohen's kappa, and no statistical significance claim.",
            "API_ERROR generator records remain NOT_SCOREABLE and are never converted to zero scores.",
            "NEEDS_REVIEW holds preserve null scores and are excluded from PASS/PARTIAL/FAIL denominators until resolved.",
            "Grounding & Citation Fidelity is reported descriptively by mode and is not a direct equal-basis Baseline-vs-RAG treatment metric.",
        ],
    }


def format_aggregation_markdown_report(summary: dict[str, Any]) -> str:
    """Memformat ringkasan agregasi menjadi laporan Markdown yang patuh protokol."""
    b = summary["by_mode"]["baseline"]
    r = summary["by_mode"]["rag"]
    proto_ver = summary.get("protocol_version", "unknown")
    proto_status = summary.get("protocol_status", "unknown")
    lines = [
        f"# AI Judge Descriptive Aggregation Report (Protocol {proto_ver} — {proto_status})",
        "",
        f"- **Protocol status:** `{proto_status}`",
        f"- **Protocol version:** `{proto_ver}`",
        f"- **Run disposition:** `{summary['run_disposition']}`",
        f"- **Inventory:** `{summary['inventory_total_count']}` total "
        f"(`{summary['scoreable_count']}` scoreable, "
        f"`{summary['not_scoreable_generator_api_error_count']}` `NOT_SCOREABLE` generator API errors)",
        f"- **Resolved & aggregated:** `{summary['resolved_aggregated_count']}`",
        f"- **`NEEDS_REVIEW` holds (excluded from denominators):** `{summary['needs_review_hold_count']}`",
        f"- **Judge execution/validation failures (separate from generator API errors):** "
        f"`{summary['judge_call_or_validation_failure_count']}`",
        "",
        "## 1. Overall Status by Mode (Resolved Answers Only)",
        "",
        f"| Status | Baseline (n={b['aggregated_resolved_denominator']}) | "
        f"RAG (n={r['aggregated_resolved_denominator']}) |",
        "|---|---:|---:|",
        f"| PASS | {b['overall_status_counts']['PASS']} | {r['overall_status_counts']['PASS']} |",
        f"| PARTIAL | {b['overall_status_counts']['PARTIAL']} | {r['overall_status_counts']['PARTIAL']} |",
        f"| FAIL | {b['overall_status_counts']['FAIL']} | {r['overall_status_counts']['FAIL']} |",
        f"| NEEDS_REVIEW (hold, excluded) | {b['needs_review_hold_count']} | {r['needs_review_hold_count']} |",
        f"| NOT_SCOREABLE (generator API error) | "
        f"{b['not_scoreable_generator_api_error_count']} / {b['inventory_total']} | "
        f"{r['not_scoreable_generator_api_error_count']} / {r['inventory_total']} |",
        "",
        "## 2. Paired Valid QID Summary",
        "",
        f"- **Paired resolved QIDs:** `{summary['paired_valid_comparison']['paired_resolved_qid_count']}`",
    ]
    transitions = summary["paired_valid_comparison"]["overall_status_transition_counts"]
    if transitions:
        for k, v in transitions.items():
            lines.append(f"  - `{k}`: {v}")
    lines.extend(
        [
            "",
            "## 3. Methodological Boundaries",
            "",
        ]
    )
    for note in summary.get("methodological_notes") or []:
        lines.append(f"- {note}")
    return "\n".join(lines) + "\n"
