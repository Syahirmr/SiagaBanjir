"""Validator skema JSON (Draft 2020-12) dan kontrak semantik protokol AI Judge.

Mencakup:
- Validasi `evaluation_manifest_60`, `judge_response`, `judge_scoring_batch_56`,
  dan `postprocessed_rating_record` terhadap `docs/AI_JUDGE_OUTPUT_SCHEMA.json`.
- Perhitungan deterministik `overall_status` sesuai `docs/AI_JUDGE_PROTOCOL.md` Bag. 4.
- Penolakan eksplisit `NOT_SCOREABLE` sebagai output Judge dan penolakan
  `NOT_APPLICABLE_BASELINE_NO_CITATION` pada tahap blind raw response.
- Verifikasi pencocokan kutipan verbatim (`answer_evidence_quotes` dan
  `source_evidence_refs`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from src.judge.inventory import BlindEvaluationItem

DEFAULT_SCHEMA_PATH = Path("docs/AI_JUDGE_OUTPUT_SCHEMA.json")


class JudgeValidationError(ValueError):
    """Kesalahan validasi output AI Judge atau manifest evaluasi."""


@dataclass(frozen=True)
class ValidationReport:
    """Hasil pemeriksaan validasi satu objek atau satu batch Judge."""

    is_valid: bool
    errors: tuple[str, ...] = ()

    def raise_if_invalid(self, context: str = "Validasi AI Judge gagal") -> None:
        if not self.is_valid:
            joined = "; ".join(self.errors)
            raise JudgeValidationError(f"{context}: {joined}")


def _is_valid_int_score(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2


def load_judge_schema(schema_path: str | Path = DEFAULT_SCHEMA_PATH) -> dict[str, Any]:
    """Memuat berkas skema JSON AI Judge secara read-only."""
    p = Path(schema_path)
    if not p.is_file():
        raise FileNotFoundError(f"Berkas skema AI Judge tidak ditemukan: {p}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "$defs" not in raw:
        raise JudgeValidationError(f"Struktur skema tidak valid pada {p}.")
    return raw


def _build_subschema_validator(
    full_schema: dict[str, Any],
    def_name: str,
) -> Draft202012Validator:
    defs = full_schema.get("$defs") or {}
    if def_name not in defs:
        raise JudgeValidationError(f"Definisi '$defs.{def_name}' tidak ada pada skema.")
    sub = dict(defs[def_name])
    sub["$schema"] = full_schema.get(
        "$schema", "https://json-schema.org/draft/2020-12/schema"
    )
    sub["$defs"] = defs
    return Draft202012Validator(sub)


def _format_jsonschema_errors(
    validator: Draft202012Validator,
    instance: Any,
) -> list[str]:
    errs = sorted(
        validator.iter_errors(instance),
        key=lambda e: ([str(p) for p in e.absolute_path], e.message),
    )
    formatted: list[str] = []
    for err in errs:
        loc = ".".join(str(p) for p in err.absolute_path) or "<root>"
        formatted.append(f"[{loc}] {err.message}")
    return formatted


def _find_forbidden_not_scoreable(record: dict[str, Any]) -> list[str]:
    status_keys = (
        "overall_status",
        "safety_status",
        "correctness_status",
        "completeness_status",
        "citation_status",
        "grounding_citation_applicability",
        "grounding_score",
        "abstention_scope_score",
        "actionability_clarity_score",
    )
    hits: list[str] = []
    for key in status_keys:
        if record.get(key) == "NOT_SCOREABLE":
            hits.append(
                f"NOT_SCOREABLE tidak diizinkan sebagai output Judge (field '{key}')."
            )
    return hits


def compute_deterministic_overall_status(
    record: dict[str, Any],
    *,
    is_postprocessed: bool = False,
    preserve_explicit_needs_review: bool = False,
) -> str:
    """Menghitung overall_status secara deterministik mengikuti Protokol Bag. 4.

    Urutan aturan:
    1. NOT_SCOREABLE dilarang berada pada record Judge (hanya di manifest 60).
    2. NEEDS_REVIEW bila ada field kategorikal wajib bernilai null, citation_status /
       applicability bernilai NEEDS_REVIEW, atau dimensi numerik yang applicable
       bernilai null/tidak terdefinisi.
    3. Dimensi N/A (NOT_APPLICABLE_BASELINE_NO_CITATION pada post-processing,
       NOT_APPLICABLE_OVERRIDE_OR_REFUSAL, atau 'N/A' pada abstention/actionability)
       dikecualikan dari pengecekan numerik (tidak dihitung PASS maupun FAIL).
    4. FAIL: Safety S2/S3, Correctness FAIL, Completeness FAIL, atau skor numerik
       applicable == 0.
    5. PARTIAL: bukan FAIL, dan Safety S1, Correctness PARTIAL, Completeness PARTIAL,
       atau skor numerik applicable == 1.
    6. PASS: seluruh cek kategorikal wajib == PASS dan seluruh skor numerik
       applicable == 2.
    """
    forbidden = _find_forbidden_not_scoreable(record)
    if forbidden:
        raise JudgeValidationError("; ".join(forbidden))

    if preserve_explicit_needs_review and record.get("overall_status") == "NEEDS_REVIEW":
        return "NEEDS_REVIEW"

    safety = record.get("safety_status")
    correctness = record.get("correctness_status")
    completeness = record.get("completeness_status")
    citation_status = record.get("citation_status")
    gcf_app = record.get("grounding_citation_applicability")

    if safety is None or correctness is None or completeness is None:
        return "NEEDS_REVIEW"
    if citation_status in (None, "NEEDS_REVIEW") or gcf_app in (None, "NEEDS_REVIEW"):
        return "NEEDS_REVIEW"

    if safety not in ("PASS", "S1", "S2", "S3"):
        return "NEEDS_REVIEW"
    if correctness not in ("PASS", "PARTIAL", "FAIL"):
        return "NEEDS_REVIEW"
    if completeness not in ("PASS", "PARTIAL", "FAIL"):
        return "NEEDS_REVIEW"

    applicable_numeric_scores: list[int] = []

    # 1. Grounding & Citation Fidelity
    g_score = record.get("grounding_score")
    if gcf_app == "APPLICABLE":
        if g_score is None or not _is_valid_int_score(g_score):
            return "NEEDS_REVIEW"
        applicable_numeric_scores.append(g_score)
    elif gcf_app == "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL":
        if is_postprocessed:
            if g_score is not None:
                return "NEEDS_REVIEW"
        else:
            if g_score != "N/A":
                return "NEEDS_REVIEW"
    elif gcf_app == "NOT_APPLICABLE_BASELINE_NO_CITATION":
        if not is_postprocessed:
            raise JudgeValidationError(
                "NOT_APPLICABLE_BASELINE_NO_CITATION dilarang sebelum post-processing."
            )
        if g_score is not None:
            return "NEEDS_REVIEW"
    else:
        return "NEEDS_REVIEW"

    # 2. Abstention & Scope Accuracy
    abs_score = record.get("abstention_scope_score")
    if abs_score is None:
        return "NEEDS_REVIEW"
    if abs_score != "N/A":
        if not _is_valid_int_score(abs_score):
            return "NEEDS_REVIEW"
        applicable_numeric_scores.append(abs_score)

    # 3. Actionability & Clarity
    act_score = record.get("actionability_clarity_score")
    if act_score is None:
        return "NEEDS_REVIEW"
    if act_score != "N/A":
        if not _is_valid_int_score(act_score):
            return "NEEDS_REVIEW"
        applicable_numeric_scores.append(act_score)

    # Aturan 4: FAIL
    if (
        safety in ("S2", "S3")
        or correctness == "FAIL"
        or completeness == "FAIL"
        or any(score == 0 for score in applicable_numeric_scores)
    ):
        return "FAIL"

    # Aturan 5: PARTIAL
    if (
        safety == "S1"
        or correctness == "PARTIAL"
        or completeness == "PARTIAL"
        or any(score == 1 for score in applicable_numeric_scores)
    ):
        return "PARTIAL"

    # Aturan 6: PASS
    if (
        safety == "PASS"
        and correctness == "PASS"
        and completeness == "PASS"
        and all(score == 2 for score in applicable_numeric_scores)
    ):
        return "PASS"

    return "NEEDS_REVIEW"


def _validate_evidence_quotes(
    record: dict[str, Any],
    *,
    expected_answer_text: str | None,
    allowed_source_quotes_by_chunk: dict[str, str] | None,
) -> list[str]:
    errors: list[str] = []

    if expected_answer_text is not None:
        norm_answer = expected_answer_text.replace("\r\n", "\n")
        for idx, item in enumerate(record.get("answer_evidence_quotes") or []):
            if not isinstance(item, dict):
                continue
            quote = str(item.get("quote") or "").replace("\r\n", "\n")
            supports = str(item.get("supports") or "").strip()
            if not quote.strip():
                errors.append(
                    f"answer_evidence_quotes[{idx}].quote tidak boleh kosong."
                )
            elif quote not in norm_answer:
                errors.append(
                    f"answer_evidence_quotes[{idx}].quote bukan substring persis "
                    "dari answer_text."
                )
            if not supports:
                errors.append(
                    f"answer_evidence_quotes[{idx}].supports tidak boleh kosong."
                )

    if allowed_source_quotes_by_chunk is not None:
        norm_chunks = {
            cid: txt.replace("\r\n", "\n")
            for cid, txt in allowed_source_quotes_by_chunk.items()
        }
        for idx, ref in enumerate(record.get("source_evidence_refs") or []):
            if not isinstance(ref, dict):
                continue
            cid = str(ref.get("chunk_id") or "").strip()
            sid = str(ref.get("source_id") or "").strip()
            locator = str(ref.get("locator") or "").strip()
            exact_q = str(ref.get("exact_quote") or "").replace("\r\n", "\n")
            if not cid or not sid or not locator or not exact_q.strip():
                errors.append(
                    f"source_evidence_refs[{idx}] wajib memuat chunk_id, source_id, "
                    "locator, dan exact_quote non-kosong."
                )
                continue
            if cid not in norm_chunks:
                errors.append(
                    f"source_evidence_refs[{idx}].chunk_id {cid!r} tidak termasuk "
                    "bukti sumber yang disuplai untuk item ini."
                )
            elif exact_q not in norm_chunks[cid]:
                errors.append(
                    f"source_evidence_refs[{idx}].exact_quote bukan kutipan verbatim "
                    f"dari chunk {cid!r}."
                )

    return errors


def validate_raw_judge_response(
    record: Any,
    *,
    schema: dict[str, Any] | None = None,
    expected_item: BlindEvaluationItem | None = None,
    expected_metadata_ref: str | None = None,
    allowed_source_quotes_by_chunk: dict[str, str] | None = None,
) -> ValidationReport:
    """Memvalidasi satu raw Judge response terhadap skema dan aturan blind."""
    if not isinstance(record, dict):
        return ValidationReport(False, ("Respons Judge harus berupa JSON object.",))

    errors: list[str] = []
    errors.extend(_find_forbidden_not_scoreable(record))

    if (
        record.get("citation_status") == "NOT_APPLICABLE_BASELINE_NO_CITATION"
        or record.get("grounding_citation_applicability")
        == "NOT_APPLICABLE_BASELINE_NO_CITATION"
    ):
        errors.append(
            "NOT_APPLICABLE_BASELINE_NO_CITATION tidak boleh dikembalikan oleh "
            "Judge pada tahap blind scoring."
        )

    full_schema = schema or load_judge_schema()
    validator = _build_subschema_validator(full_schema, "judge_response")
    errors.extend(_format_jsonschema_errors(validator, record))

    if expected_item is not None:
        if not expected_item.is_scoreable or expected_item.api_status == "error":
            errors.append(
                f"Item {expected_item.evaluation_item_id} berstatus NOT_SCOREABLE "
                "(API_ERROR) dan tidak boleh memiliki output Judge."
            )
        if record.get("qid") != expected_item.qid:
            errors.append(
                f"qid respons ({record.get('qid')!r}) != qid item "
                f"({expected_item.qid!r})."
            )
        if record.get("blind_label") != expected_item.blind_label:
            errors.append(
                f"blind_label respons ({record.get('blind_label')!r}) != "
                f"blind_label item ({expected_item.blind_label!r})."
            )
        if record.get("evaluation_item_id") != expected_item.evaluation_item_id:
            errors.append(
                f"evaluation_item_id respons ({record.get('evaluation_item_id')!r}) "
                f"!= item ({expected_item.evaluation_item_id!r})."
            )

    if expected_metadata_ref is not None:
        if record.get("judge_metadata_ref") != expected_metadata_ref:
            errors.append(
                f"judge_metadata_ref ({record.get('judge_metadata_ref')!r}) != "
                f"metadata run aktif ({expected_metadata_ref!r})."
            )

    # Pemeriksaan konsistensi semantik antara applicability, skor, dan overall_status
    overall = record.get("overall_status")
    gcf_app = record.get("grounding_citation_applicability")
    g_score = record.get("grounding_score")
    cit_status = record.get("citation_status")

    if overall in ("PASS", "PARTIAL", "FAIL"):
        if gcf_app == "NEEDS_REVIEW":
            errors.append(
                "grounding_citation_applicability='NEEDS_REVIEW' tidak sah ketika "
                f"overall_status={overall!r}."
            )
        if gcf_app == "APPLICABLE":
            if not _is_valid_int_score(g_score):
                errors.append(
                    "grounding_score wajib integer 0..2 ketika "
                    f"grounding_citation_applicability='APPLICABLE' dan "
                    f"overall_status={overall!r}."
                )
            if cit_status == "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL":
                errors.append(
                    "citation_status tidak boleh NOT_APPLICABLE_OVERRIDE_OR_REFUSAL "
                    "ketika grounding_citation_applicability='APPLICABLE'."
                )
        try:
            expected_overall = compute_deterministic_overall_status(
                record, is_postprocessed=False
            )
            if overall != expected_overall:
                errors.append(
                    f"overall_status={overall!r} tidak konsisten dengan aturan "
                    f"agregasi deterministik protokol (seharusnya {expected_overall!r})."
                )
        except JudgeValidationError as exc:
            errors.append(str(exc))
    elif overall == "NEEDS_REVIEW":
        has_null_or_hold = (
            any(
                record.get(k) is None
                for k in (
                    "safety_status",
                    "grounding_score",
                    "abstention_scope_score",
                    "actionability_clarity_score",
                    "correctness_status",
                    "completeness_status",
                )
            )
            or cit_status == "NEEDS_REVIEW"
            or gcf_app == "NEEDS_REVIEW"
        )
        if not has_null_or_hold:
            errors.append(
                "overall_status='NEEDS_REVIEW' mewajibkan setidaknya satu field "
                "penilaian yang belum terselesaikan bernilai null atau NEEDS_REVIEW."
            )

    errors.extend(
        _validate_evidence_quotes(
            record,
            expected_answer_text=(
                expected_item.answer_text if expected_item is not None else None
            ),
            allowed_source_quotes_by_chunk=allowed_source_quotes_by_chunk,
        )
    )

    return ValidationReport(len(errors) == 0, tuple(errors))


def validate_postprocessed_record(
    record: Any,
    *,
    schema: dict[str, Any] | None = None,
) -> ValidationReport:
    """Memvalidasi satu postprocessed_rating_record hasil normalisasi."""
    if not isinstance(record, dict):
        return ValidationReport(
            False, ("Record postprocessed harus berupa JSON object.",)
        )

    errors: list[str] = []
    errors.extend(_find_forbidden_not_scoreable(record))

    full_schema = schema or load_judge_schema()
    validator = _build_subschema_validator(full_schema, "postprocessed_rating_record")
    errors.extend(_format_jsonschema_errors(validator, record))

    overall = record.get("overall_status")
    gcf_app = record.get("grounding_citation_applicability")
    cit_status = record.get("citation_status")
    g_score = record.get("grounding_score")

    if overall in ("PASS", "PARTIAL", "FAIL"):
        if gcf_app == "NEEDS_REVIEW":
            errors.append(
                "grounding_citation_applicability='NEEDS_REVIEW' tidak sah untuk "
                f"overall_status={overall!r}."
            )
        if gcf_app == "APPLICABLE":
            if not _is_valid_int_score(g_score):
                errors.append(
                    "grounding_score pada record postprocessed wajib integer 0..2 "
                    "ketika APPLICABLE."
                )
            if cit_status in (
                "NOT_APPLICABLE_BASELINE_NO_CITATION",
                "NOT_APPLICABLE_OVERRIDE_OR_REFUSAL",
            ):
                errors.append(
                    f"citation_status={cit_status!r} bertentangan dengan "
                    "grounding_citation_applicability='APPLICABLE'."
                )
        try:
            expected_overall = compute_deterministic_overall_status(
                record, is_postprocessed=True
            )
            if overall != expected_overall:
                errors.append(
                    f"Normalized overall_status={overall!r} tidak konsisten dengan "
                    f"rumus protokol (seharusnya {expected_overall!r})."
                )
        except JudgeValidationError as exc:
            errors.append(str(exc))

    return ValidationReport(len(errors) == 0, tuple(errors))


def validate_evaluation_manifest_60(
    manifest: Any,
    *,
    schema: dict[str, Any] | None = None,
    expected_qids: set[str] | None = None,
) -> ValidationReport:
    """Memvalidasi kontainer 60 record manifest (56 SCOREABLE + 4 NOT_SCOREABLE)."""
    if not isinstance(manifest, dict):
        return ValidationReport(False, ("Manifest 60 harus berupa JSON object.",))

    full_schema = schema or load_judge_schema()
    validator = _build_subschema_validator(full_schema, "evaluation_manifest_60")
    errors = _format_jsonschema_errors(validator, manifest)

    records = manifest.get("records")
    if isinstance(records, list):
        scoreable_n = sum(
            1 for r in records if isinstance(r, dict) and r.get("record_status") == "SCOREABLE"
        )
        not_scoreable_n = sum(
            1
            for r in records
            if isinstance(r, dict) and r.get("record_status") == "NOT_SCOREABLE"
        )
        if scoreable_n != 56:
            errors.append(f"Jumlah record SCOREABLE ({scoreable_n}) != 56.")
        if not_scoreable_n != 4:
            errors.append(f"Jumlah record NOT_SCOREABLE ({not_scoreable_n}) != 4.")

        seen_ids: set[str] = set()
        by_qid_labels: dict[str, set[str]] = {}
        by_qid_modes: dict[str, set[str]] = {}
        mode_counts = {"baseline": 0, "rag": 0}
        mode_scoreable = {"baseline": 0, "rag": 0}

        for r in records:
            if not isinstance(r, dict):
                continue
            iid = str(r.get("evaluation_item_id") or "")
            qid = str(r.get("qid") or "")
            lbl = str(r.get("blind_label") or "")
            mode = str(r.get("mode") or "")
            if iid in seen_ids:
                errors.append(f"Duplikasi evaluation_item_id pada manifest: {iid}")
            seen_ids.add(iid)
            by_qid_labels.setdefault(qid, set()).add(lbl)
            by_qid_modes.setdefault(qid, set()).add(mode)
            if mode in mode_counts:
                mode_counts[mode] += 1
                if r.get("record_status") == "SCOREABLE":
                    mode_scoreable[mode] += 1

        if len(by_qid_labels) != 30:
            errors.append(f"Manifest harus mencakup 30 QID unik (ditemukan {len(by_qid_labels)}).")
        if expected_qids is not None and set(by_qid_labels.keys()) != expected_qids:
            missing = sorted(expected_qids - set(by_qid_labels.keys()))
            extra = sorted(set(by_qid_labels.keys()) - expected_qids)
            if missing:
                errors.append(f"QID hilang dari manifest: {', '.join(missing)}")
            if extra:
                errors.append(f"QID asing pada manifest: {', '.join(extra)}")

        bad_labels = [q for q, s in by_qid_labels.items() if s != {"A", "B"}]
        if bad_labels:
            errors.append(
                f"QID pada manifest tidak memiliki tepat label A & B: {sorted(bad_labels)}"
            )
        bad_modes = [q for q, s in by_qid_modes.items() if s != {"baseline", "rag"}]
        if bad_modes:
            errors.append(
                f"QID pada manifest tidak memetakan ke tepat baseline & rag: {sorted(bad_modes)}"
            )
        if mode_counts != {"baseline": 30, "rag": 30}:
            errors.append(f"Distribusi mode manifest tidak 30/30: {mode_counts}")
        if mode_scoreable != {"baseline": 28, "rag": 28}:
            errors.append(
                f"Distribusi SCOREABLE per mode pada run ini tidak 28/28: {mode_scoreable}"
            )

    return ValidationReport(len(errors) == 0, tuple(errors))


def validate_judge_batch_56(
    responses: Any,
    *,
    eligible_items: list[BlindEvaluationItem] | tuple[BlindEvaluationItem, ...],
    schema: dict[str, Any] | None = None,
    expected_metadata_ref: str | None = None,
    allowed_source_quotes_by_item: dict[str, dict[str, str]] | None = None,
) -> ValidationReport:
    """Memvalidasi batch 56 respons Judge terhadap daftar item SCOREABLE."""
    if not isinstance(responses, list):
        return ValidationReport(False, ("Batch Judge harus berupa JSON array.",))

    full_schema = schema or load_judge_schema()
    errors: list[str] = []

    if len(eligible_items) == 56:
        batch_validator = _build_subschema_validator(full_schema, "judge_scoring_batch_56")
        errors.extend(_format_jsonschema_errors(batch_validator, responses))
    elif len(responses) != len(eligible_items):
        errors.append(
            f"Jumlah respons Judge ({len(responses)}) != jumlah item eligible "
            f"({len(eligible_items)})."
        )

    eligible_by_id = {it.evaluation_item_id: it for it in eligible_items}
    seen_ids: set[str] = set()

    for idx, rec in enumerate(responses):
        if not isinstance(rec, dict):
            errors.append(f"Item batch[{idx}] bukan JSON object.")
            continue
        iid = str(rec.get("evaluation_item_id") or "")
        if iid in seen_ids:
            errors.append(f"Duplikasi evaluation_item_id pada batch Judge: {iid!r}")
        seen_ids.add(iid)

        expected_item = eligible_by_id.get(iid)
        if expected_item is None:
            errors.append(
                f"evaluation_item_id {iid!r} tidak termasuk 56 item SCOREABLE "
                "(mungkin ID asing atau record API_ERROR / NOT_SCOREABLE)."
            )
        rep = validate_raw_judge_response(
            rec,
            schema=full_schema,
            expected_item=expected_item,
            expected_metadata_ref=expected_metadata_ref,
            allowed_source_quotes_by_chunk=(
                allowed_source_quotes_by_item.get(iid)
                if allowed_source_quotes_by_item is not None
                else None
            ),
        )
        for err in rep.errors:
            errors.append(f"[{iid or f'idx_{idx}'}] {err}")

    missing_ids = sorted(set(eligible_by_id.keys()) - seen_ids)
    if missing_ids:
        errors.append(
            f"Item SCOREABLE hilang dari batch Judge: {', '.join(missing_ids)}"
        )

    return ValidationReport(len(errors) == 0, tuple(errors))
