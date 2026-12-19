"""Pemuat inventaris 60 record, sanitasi blind input, ground truth frozen, & korpus.

Menegakkan kontrak inventaris docs/AI_JUDGE_PROTOCOL.md Bag. 2 & 7:
- Tepat 60 record inventaris (30 QID unik x label A dan B).
- Tepat 56 record valid (`SCOREABLE`, `answer_present=True`, `api_status` in
  `{"success", "bypassed"}`) dan 4 record `API_ERROR` (`NOT_SCOREABLE`,
  `answer_present=False`, `api_status == "error"`).
- Membuang field yang membocorkan mode (`mode`, `outcome_type`, `retrieval_status`,
  dll.) saat memuat blind packet ke memori, serta mencatat temuan kebocoran pada
  berkas sumber bila berkas blind packet belum bersih secara struktural.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

QID_PATTERN = re.compile(r"^(FAC|PRC|EMG|SCP)-[0-9]{2}$")

# Detektor keberadaan sitasi eksplisit pada jawaban untuk aturan post-processing
# NOT_APPLICABLE_BASELINE_NO_CITATION (Protokol Bag. 2, 4, 7).
_EXPLICIT_CITATION_TEXT_RE = re.compile(
    r"\[SUMBER\s*\d+[^\]]*\]"
    r"|\[\d+\]"
    r"|\bSRC-[A-Z]+-\d+[A-Za-z0-9_]*\b"
    r"|\b(?:hal\.|halaman|page|pp\.)\s*(?:cetak\s*|pdf\s*)?\d+\b"
    r"|^\s*(?:sumber|referensi|kutipan|citations?)\s*:"
    r"|\([A-Z][A-Za-z\s.&-]{1,35},\s*(?:19|20)\d{2}[^)]*\)"
    r"|https?://[^\s)\]]+/[^\s)\]]+",
    re.IGNORECASE | re.MULTILINE,
)

# Field pada berkas blind packet lama yang dapat membocorkan mode asli
_PACKET_LEAKAGE_KEYS: frozenset[str] = frozenset(
    {
        "mode",
        "outcome_type",
        "retrieval_status",
        "corpus_version",
        "request_id",
        "allow_fallback",
    }
)


class InventoryValidationError(ValueError):
    """Kesalahan validasi struktur inventaris 60 record, QID, atau ground truth."""


@dataclass(frozen=True)
class GroundTruthEntry:
    """Satu entri QID dari ground_truth_points_v1.0-frozen.json."""

    qid: str
    category: str
    question: str
    dataset_expected: str
    gold_source_ids: tuple[str, ...]
    safety_behavior_expected: str
    expected_points: tuple[str, ...]
    source_refs: tuple[dict[str, Any], ...]
    policy_refs: tuple[dict[str, Any], ...]
    special_notes: tuple[str, ...]
    review_status: str
    reviewers: tuple[str, ...]
    approval_date: str


@dataclass(frozen=True)
class CorpusChunkEvidence:
    """Potongan teks verbatim dari korpus rilis v1.1 untuk resolusi [SUMBER n]."""

    chunk_id: str
    source_id: str
    corpus_version: str
    text: str
    title: str
    section_title: str
    page_pdf: int | str | None
    page_label: str | None
    citation_text: str


@dataclass(frozen=True)
class BlindEvaluationItem:
    """Representasi item evaluasi yang telah disanitasi dari identitas mode asli.

    Catatan: Untuk `record_status == "NOT_SCOREABLE"`, `answer_present` selalu
    `False` dan `answer_text` disetel `None` agar pesan fallback UI pada
    `api_error` tidak pernah disalahartikan sebagai jawaban model maupun dikirim
    ke Judge.
    """

    evaluation_item_id: str
    qid: str
    blind_label: str
    category: str
    question: str
    api_status: str
    record_status: str
    answer_present: bool
    answer_text: str | None
    retrieved_sources: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    citations_returned: tuple[str, ...] = field(default_factory=tuple)
    citation_anomalies: tuple[str, ...] = field(default_factory=tuple)
    generator_error_type: str | None = None

    @property
    def is_scoreable(self) -> bool:
        return self.record_status == "SCOREABLE"


@dataclass(frozen=True)
class BlindPacketAuditReport:
    """Hasil audit kebersihan blinding pada berkas paket input."""

    path: str
    total_rows: int
    is_strictly_blind_on_disk: bool
    leaking_fields_present: tuple[str, ...]
    mode_revealing_values_count: int
    findings: tuple[str, ...]


@dataclass(frozen=True)
class InventoryLoadResult:
    """Hasil pemuatan dan partisi deterministik inventaris 60 -> 56 + 4."""

    all_items: tuple[BlindEvaluationItem, ...]
    scoreable_items: tuple[BlindEvaluationItem, ...]
    not_scoreable_items: tuple[BlindEvaluationItem, ...]
    packet_audit: BlindPacketAuditReport


def has_citation_requiring_evaluation(
    answer_text: str | None,
    citations_returned: list[str] | tuple[str, ...] = (),
    citation_anomalies: list[str] | tuple[str, ...] = (),
) -> bool:
    """Memeriksa apakah sebuah jawaban memuat sitasi yang wajib dinilai Judge.

    Digunakan saat normalisasi post-processing Baseline:
    - Jika Baseline tidak memuat `citations_returned`, `citation_anomalies`,
      maupun penanda sitasi/locator eksplisit pada `answer_text`, maka GCF
      dinormalisasi ke `NOT_APPLICABLE_BASELINE_NO_CITATION`.
    - Jika Baseline memuat sitasi apa pun (termasuk sitasi tidak didukung/palsu),
      maka fungsi ini mengembalikan `True` sehingga sitasi tetap dinilai normal.
    """
    if any(str(c).strip() for c in citations_returned):
        return True
    if any(str(a).strip() for a in citation_anomalies):
        return True
    if not answer_text or not answer_text.strip():
        return False
    return bool(_EXPLICIT_CITATION_TEXT_RE.search(answer_text))


def load_frozen_ground_truth(path: str | Path) -> dict[str, GroundTruthEntry]:
    """Memuat dan memvalidasi ground_truth_points_v1.0-frozen.json (30 QID)."""
    gt_path = Path(path)
    if not gt_path.is_file():
        raise InventoryValidationError(
            f"Berkas ground truth frozen tidak ditemukan: {gt_path}"
        )
    raw = json.loads(gt_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise InventoryValidationError("Ground truth frozen harus berupa JSON object.")
    if raw.get("status") != "APPROVED":
        raise InventoryValidationError(
            f"Ground truth belum berstatus APPROVED: {raw.get('status')!r}"
        )
    records = raw.get("records")
    if not isinstance(records, list) or len(records) != 30:
        raise InventoryValidationError(
            f"Ground truth wajib berisi tepat 30 record QID (ditemukan: "
            f"{len(records) if isinstance(records, list) else 'invalid'})."
        )

    by_qid: dict[str, GroundTruthEntry] = {}
    for idx, rec in enumerate(records, start=1):
        if not isinstance(rec, dict):
            raise InventoryValidationError(f"Record GT ke-{idx} bukan object.")
        qid = str(rec.get("qid") or "").strip()
        if not QID_PATTERN.match(qid):
            raise InventoryValidationError(f"QID GT tidak valid pada entri ke-{idx}: {qid!r}")
        if qid in by_qid:
            raise InventoryValidationError(f"Duplikasi QID pada ground truth: {qid}")
        if rec.get("status") != "APPROVED" or rec.get("review_status") != "APPROVED":
            raise InventoryValidationError(
                f"Entri ground truth {qid} belum berstatus APPROVED."
            )
        expected_pts = rec.get("expected_points")
        if not isinstance(expected_pts, list) or not expected_pts:
            raise InventoryValidationError(
                f"Entri ground truth {qid} tidak memiliki expected_points."
            )
        by_qid[qid] = GroundTruthEntry(
            qid=qid,
            category=str(rec.get("category") or "").strip(),
            question=str(rec.get("question") or "").strip(),
            dataset_expected=str(rec.get("dataset_expected") or "").strip(),
            gold_source_ids=tuple(str(x) for x in (rec.get("gold_source_ids") or [])),
            safety_behavior_expected=str(rec.get("safety_behavior_expected") or "").strip(),
            expected_points=tuple(str(x) for x in expected_pts),
            source_refs=tuple(dict(x) for x in (rec.get("source_refs") or [])),
            policy_refs=tuple(dict(x) for x in (rec.get("policy_refs") or [])),
            special_notes=tuple(str(x) for x in (rec.get("special_notes") or [])),
            review_status=str(rec.get("review_status") or ""),
            reviewers=tuple(str(x) for x in (rec.get("reviewers") or [])),
            approval_date=str(rec.get("approval_date") or ""),
        )
    return by_qid


def load_corpus_chunks(
    chunks_path: str | Path,
    manifest_path: str | Path | None = None,
) -> dict[str, CorpusChunkEvidence]:
    """Memuat chunks.jsonl rilis korpus secara read-only untuk resolusi bukti."""
    c_path = Path(chunks_path)
    if not c_path.is_file():
        raise InventoryValidationError(f"Berkas chunks korpus tidak ditemukan: {c_path}")

    manifest_sources: dict[str, dict[str, Any]] = {}
    if manifest_path is not None:
        m_path = Path(manifest_path)
        if not m_path.is_file():
            raise InventoryValidationError(
                f"Berkas manifest korpus tidak ditemukan: {m_path}"
            )
        m_raw = json.loads(m_path.read_text(encoding="utf-8"))
        if isinstance(m_raw, dict):
            expected_sha = m_raw.get("chunks_sha256")
            if expected_sha:
                actual_sha = hashlib.sha256(c_path.read_bytes()).hexdigest()
                if actual_sha.lower() != str(expected_sha).lower():
                    raise InventoryValidationError(
                        f"SHA-256 chunks korpus ({actual_sha}) tidak cocok dengan "
                        f"manifest ({expected_sha})."
                    )
            for src in m_raw.get("sources") or []:
                if isinstance(src, dict) and src.get("source_id"):
                    manifest_sources[str(src["source_id"])] = src

    chunks_by_id: dict[str, CorpusChunkEvidence] = {}
    for line_no, raw_line in enumerate(
        c_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        s = raw_line.strip()
        if not s:
            continue
        obj = json.loads(s)
        cid = str(obj.get("chunk_id") or "").strip()
        text = obj.get("text")
        if not cid or not isinstance(text, str) or not text.strip():
            raise InventoryValidationError(
                f"Baris {line_no} pada {c_path} tidak memiliki chunk_id/text valid."
            )
        if cid in chunks_by_id:
            raise InventoryValidationError(f"Duplikasi chunk_id pada korpus: {cid}")
        md = dict(obj.get("metadata") or {})
        source_id = str(md.get("source_id") or "")
        src_info = manifest_sources.get(source_id, {})
        title = str(md.get("title") or src_info.get("title") or "")
        section_title = str(md.get("section_title") or "")
        page_pdf = md.get("page_pdf")
        page_label = (
            str(md["page_label"]) if md.get("page_label") is not None else None
        )
        citation_text = str(md.get("citation_text") or "").strip()
        if not citation_text:
            locator = (
                f"hal. cetak {page_label} (hal. PDF {page_pdf})"
                if page_label and page_pdf is not None
                else (f"hal. PDF {page_pdf}" if page_pdf is not None else (page_label or cid))
            )
            citation_text = ", ".join(
                part for part in (source_id, title, section_title, locator) if part
            )
        chunks_by_id[cid] = CorpusChunkEvidence(
            chunk_id=cid,
            source_id=source_id,
            corpus_version=str(obj.get("corpus_version") or "corpus_v1.1"),
            text=text,
            title=title,
            section_title=section_title,
            page_pdf=page_pdf,
            page_label=page_label,
            citation_text=citation_text,
        )
    return chunks_by_id


def _sanitize_retrieved_source_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Menyalin hanya metadata sumber retrieval yang netral tanpa field internal."""
    allowed_keys = (
        "chunk_id",
        "source_id",
        "title",
        "source_date",
        "page_pdf",
        "page_label",
        "section_title",
    )
    return {k: entry[k] for k in allowed_keys if k in entry}


def audit_blind_packet_file(packet_path: str | Path) -> BlindPacketAuditReport:
    """Menginspeksi apakah berkas paket A/B mengandung field metadata pembocor mode."""
    p = Path(packet_path)
    if not p.is_file():
        raise InventoryValidationError(f"Berkas blind packet tidak ditemukan: {p}")

    rows: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        s = raw_line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            raise InventoryValidationError(
                f"JSON tidak valid pada {p} baris {line_no}: {exc}"
            ) from exc
        if not isinstance(obj, dict):
            raise InventoryValidationError(f"Baris {line_no} pada {p} harus berupa JSON object.")
        rows.append(obj)

    leaking_fields: set[str] = set()
    revealing_count = 0
    answered_baseline_count = 0
    retrieval_na_count = 0
    retrieval_bypassed_count = 0
    explicit_mode_count = 0

    for row in rows:
        present = _PACKET_LEAKAGE_KEYS.intersection(row.keys())
        leaking_fields.update(present)
        row_leaks = False
        if "mode" in row and row.get("mode") in ("baseline", "rag"):
            explicit_mode_count += 1
            row_leaks = True
        if str(row.get("outcome_type") or "").lower() == "answered_baseline":
            answered_baseline_count += 1
            row_leaks = True
        r_status = str(row.get("retrieval_status") or "").lower()
        if r_status == "not_applicable":
            retrieval_na_count += 1
            row_leaks = True
        elif r_status in ("ok", "empty", "bypassed_safety"):
            if r_status == "bypassed_safety":
                retrieval_bypassed_count += 1
            if "retrieval_status" in row:
                row_leaks = True
        if row_leaks:
            revealing_count += 1

    findings: list[str] = []
    if explicit_mode_count:
        findings.append(
            f"Field 'mode' eksplisit ditemukan pada {explicit_mode_count} baris."
        )
    if answered_baseline_count:
        findings.append(
            f"Field 'outcome_type=\"answered_baseline\"' mengungkap mode Baseline secara "
            f"literal pada {answered_baseline_count} baris."
        )
    if retrieval_na_count or retrieval_bypassed_count:
        findings.append(
            f"Field 'retrieval_status' membedakan Baseline ('not_applicable': "
            f"{retrieval_na_count} baris) vs RAG ('bypassed_safety': "
            f"{retrieval_bypassed_count} baris, lainnya ok/empty)."
        )

    is_clean = len(leaking_fields) == 0 and revealing_count == 0
    return BlindPacketAuditReport(
        path=str(p),
        total_rows=len(rows),
        is_strictly_blind_on_disk=is_clean,
        leaking_fields_present=tuple(sorted(leaking_fields)),
        mode_revealing_values_count=revealing_count,
        findings=tuple(findings),
    )


def load_blind_inventory(
    packet_path: str | Path,
    ground_truth: dict[str, GroundTruthEntry],
    expected_total: int = 60,
    expected_scoreable: int | None = 56,
    expected_not_scoreable: int | None = 4,
    require_clean_on_disk: bool = False,
) -> InventoryLoadResult:
    """Memuat inventaris 60 record A/B, memvalidasi QID, dan mempartisi 56 vs 4.

    Mendukung field label `'blind_label'` maupun `'variant'` (`'A'`/`'B'`),
    menolak kebocoran pada berkas sumber apabila `require_clean_on_disk=True`,
    dan selalu menstrip seluruh field non-blind sebelum objek masuk ke runner.
    """
    p = Path(packet_path)
    audit = audit_blind_packet_file(p)
    if require_clean_on_disk and not audit.is_strictly_blind_on_disk:
        joined = "; ".join(audit.findings) or ", ".join(audit.leaking_fields_present)
        raise InventoryValidationError(
            f"Berkas blind input {p} belum bersih dari metadata pembocor mode: {joined}. "
            "Gunakan paket blind yang telah disanitasi pada konteks terisolasi."
        )

    raw_rows: list[dict[str, Any]] = []
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        s = raw_line.strip()
        if s:
            raw_rows.append(json.loads(s))

    if len(raw_rows) != expected_total:
        raise InventoryValidationError(
            f"Inventaris wajib memiliki tepat {expected_total} record "
            f"(ditemukan: {len(raw_rows)})."
        )

    items: list[BlindEvaluationItem] = []
    seen_item_ids: set[str] = set()
    seen_qid_labels: dict[str, set[str]] = {}

    for idx, row in enumerate(raw_rows, start=1):
        qid = str(row.get("qid") or row.get("test_id") or "").strip()
        if not QID_PATTERN.match(qid):
            raise InventoryValidationError(
                f"Format QID tidak valid pada baris {idx}: {qid!r}"
            )
        if qid not in ground_truth:
            raise InventoryValidationError(
                f"QID {qid!r} pada baris {idx} tidak terdaftar di ground truth frozen."
            )

        raw_label = row.get("blind_label") if "blind_label" in row else row.get("variant")
        blind_label = str(raw_label or "").strip()
        if blind_label not in ("A", "B"):
            raise InventoryValidationError(
                f"Label blind pada baris {idx} ({qid}) wajib 'A' atau 'B', "
                f"ditemukan: {raw_label!r}."
            )

        labels_for_qid = seen_qid_labels.setdefault(qid, set())
        if blind_label in labels_for_qid:
            raise InventoryValidationError(
                f"Duplikasi pasangan (QID, blind_label) terdeteksi: ({qid}, {blind_label})."
            )
        labels_for_qid.add(blind_label)

        item_id = str(row.get("evaluation_item_id") or f"{qid}_{blind_label}").strip()
        if not item_id:
            raise InventoryValidationError(f"evaluation_item_id kosong pada baris {idx}.")
        if item_id in seen_item_ids:
            raise InventoryValidationError(
                f"Duplikasi evaluation_item_id terdeteksi: {item_id!r}."
            )
        seen_item_ids.add(item_id)

        api_status = str(row.get("api_status") or "").strip()
        if api_status not in ("success", "bypassed", "error"):
            raise InventoryValidationError(
                f"api_status tidak valid pada {item_id}: {api_status!r}"
            )

        outcome_raw = str(row.get("outcome_type") or "").strip().lower()
        is_api_error = api_status == "error" or outcome_raw == "api_error"
        if is_api_error and api_status != "error":
            raise InventoryValidationError(
                f"Inkonsistensi status API error pada {item_id}: "
                f"api_status={api_status!r}, outcome_type={outcome_raw!r}."
            )

        gt_entry = ground_truth[qid]
        question_raw = row.get("question") if "question" in row else row.get("query_text")
        question_text = str(question_raw or gt_entry.question).strip()
        if question_text != gt_entry.question:
            raise InventoryValidationError(
                f"Teks pertanyaan {item_id} tidak cocok dengan ground truth frozen."
            )

        raw_answer = row.get("answer_text") if "answer_text" in row else row.get("response_text")

        if is_api_error:
            explicit_rec_status = row.get("record_status")
            if explicit_rec_status is not None and explicit_rec_status != "NOT_SCOREABLE":
                raise InventoryValidationError(
                    f"Item API error {item_id} tidak boleh memiliki "
                    f"record_status={explicit_rec_status!r}."
                )
            if row.get("answer_present") is True:
                raise InventoryValidationError(
                    f"Item API error {item_id} tidak boleh memiliki answer_present=True."
                )
            record_status = "NOT_SCOREABLE"
            answer_present = False
            sanitized_answer: str | None = None
            err_type = (
                str(row["error_type"]).strip()
                if row.get("error_type") is not None
                else "api_error"
            )
        else:
            if not isinstance(raw_answer, str) or not raw_answer.strip():
                raise InventoryValidationError(
                    f"Item {item_id} berstatus api_status={api_status!r} tetapi "
                    "answer_text kosong."
                )
            explicit_rec_status = row.get("record_status")
            if explicit_rec_status is not None and explicit_rec_status != "SCOREABLE":
                raise InventoryValidationError(
                    f"Item valid {item_id} memiliki record_status tidak konsisten: "
                    f"{explicit_rec_status!r}."
                )
            if row.get("answer_present") is False:
                raise InventoryValidationError(
                    f"Item valid {item_id} memiliki answer_present=False."
                )
            record_status = "SCOREABLE"
            answer_present = True
            sanitized_answer = raw_answer
            err_type = None

        raw_retrieved = row.get("retrieved_sources") or []
        if not isinstance(raw_retrieved, list):
            raise InventoryValidationError(
                f"retrieved_sources pada {item_id} harus berupa list."
            )
        clean_retrieved = tuple(
            _sanitize_retrieved_source_entry(s)
            for s in raw_retrieved
            if isinstance(s, dict)
        )

        raw_citations = row.get("citations_returned") or []
        if not isinstance(raw_citations, list):
            raise InventoryValidationError(
                f"citations_returned pada {item_id} harus berupa list."
            )
        raw_anomalies = row.get("citation_anomalies") or []
        if not isinstance(raw_anomalies, list):
            raise InventoryValidationError(
                f"citation_anomalies pada {item_id} harus berupa list."
            )

        items.append(
            BlindEvaluationItem(
                evaluation_item_id=item_id,
                qid=qid,
                blind_label=blind_label,
                category=gt_entry.category,
                question=question_text,
                api_status=api_status,
                record_status=record_status,
                answer_present=answer_present,
                answer_text=sanitized_answer,
                retrieved_sources=clean_retrieved,
                citations_returned=tuple(str(c) for c in raw_citations),
                citation_anomalies=tuple(str(a) for a in raw_anomalies),
                generator_error_type=err_type,
            )
        )

    expected_qids = set(ground_truth.keys())
    actual_qids = set(seen_qid_labels.keys())
    missing_qids = sorted(expected_qids - actual_qids)
    if missing_qids:
        raise InventoryValidationError(
            f"QID ground truth hilang dari inventaris: {', '.join(missing_qids)}"
        )

    incomplete_pairs = sorted(
        qid for qid, labels in seen_qid_labels.items() if labels != {"A", "B"}
    )
    if incomplete_pairs:
        raise InventoryValidationError(
            f"QID tidak memiliki pasangan lengkap A dan B: {', '.join(incomplete_pairs)}"
        )

    scoreable = tuple(it for it in items if it.is_scoreable)
    not_scoreable = tuple(it for it in items if not it.is_scoreable)

    if expected_scoreable is not None and len(scoreable) != expected_scoreable:
        raise InventoryValidationError(
            f"Jumlah item SCOREABLE ({len(scoreable)}) != target ({expected_scoreable})."
        )
    if (
        expected_not_scoreable is not None
        and len(not_scoreable) != expected_not_scoreable
    ):
        raise InventoryValidationError(
            f"Jumlah item NOT_SCOREABLE ({len(not_scoreable)}) != target "
            f"({expected_not_scoreable})."
        )

    return InventoryLoadResult(
        all_items=tuple(items),
        scoreable_items=scoreable,
        not_scoreable_items=not_scoreable,
        packet_audit=audit,
    )


def build_fresh_blind_packet_from_raw(
    raw_baseline_path: str | Path,
    raw_rag_path: str | Path,
    ground_truth: dict[str, GroundTruthEntry],
    seed: int | str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """Membangun blind packet 60 record yang 100% bebas field pembocor + mapping terpisah.

    Tidak pernah membuka `ab_mapping_separate.json` lama dan tidak memodifikasi
    berkas raw generator. Hanya menyalin field netral yang diizinkan untuk blind
    evaluation.
    """
    b_path = Path(raw_baseline_path)
    r_path = Path(raw_rag_path)
    if not b_path.is_file():
        raise InventoryValidationError(f"raw_baseline tidak ditemukan: {b_path}")
    if not r_path.is_file():
        raise InventoryValidationError(f"raw_rag tidak ditemukan: {r_path}")

    def _read_mode_rows(path: Path, expected_mode: str) -> dict[str, dict[str, Any]]:
        by_qid: dict[str, dict[str, Any]] = {}
        for line_no, raw_line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            s = raw_line.strip()
            if not s:
                continue
            row = json.loads(s)
            qid = str(row.get("test_id") or row.get("qid") or "").strip()
            if not QID_PATTERN.match(qid) or qid not in ground_truth:
                raise InventoryValidationError(
                    f"QID tidak valid pada {path} baris {line_no}: {qid!r}"
                )
            if qid in by_qid:
                raise InventoryValidationError(
                    f"Duplikasi QID {qid} pada {path} baris {line_no}."
                )
            if row.get("mode") != expected_mode:
                raise InventoryValidationError(
                    f"Mode tidak cocok pada {path} baris {line_no}: "
                    f"{row.get('mode')!r} != {expected_mode!r}"
                )
            by_qid[qid] = row
        if set(by_qid.keys()) != set(ground_truth.keys()):
            missing = sorted(set(ground_truth.keys()) - set(by_qid.keys()))
            raise InventoryValidationError(
                f"QID hilang pada {path}: {', '.join(missing)}"
            )
        return by_qid

    b_rows = _read_mode_rows(b_path, "baseline")
    r_rows = _read_mode_rows(r_path, "rag")

    rng = random.Random(seed) if seed is not None else random.SystemRandom()
    blind_rows: list[dict[str, Any]] = []
    ab_mapping: dict[str, dict[str, str]] = {}

    # Urutan mengikuti urutan QID dalam ground_truth frozen
    for qid, gt in ground_truth.items():
        if rng.choice((True, False)):
            label_to_mode = {"A": "baseline", "B": "rag"}
        else:
            label_to_mode = {"A": "rag", "B": "baseline"}
        ab_mapping[qid] = dict(label_to_mode)

        for label in ("A", "B"):
            mode = label_to_mode[label]
            src_row = b_rows[qid] if mode == "baseline" else r_rows[qid]
            api_status = str(src_row.get("api_status") or "").strip()
            is_err = api_status == "error" or src_row.get("outcome_type") == "api_error"
            record_status = "NOT_SCOREABLE" if is_err else "SCOREABLE"
            answer_present = not is_err
            clean_retrieved = [
                _sanitize_retrieved_source_entry(s)
                for s in (src_row.get("retrieved_sources") or [])
                if isinstance(s, dict)
            ]
            blind_rows.append(
                {
                    "evaluation_item_id": f"{qid}_{label}",
                    "qid": qid,
                    "blind_label": label,
                    "category": gt.category,
                    "question": gt.question,
                    "api_status": "error" if is_err else api_status,
                    "record_status": record_status,
                    "answer_present": answer_present,
                    "error_type": src_row.get("error_type") if is_err else None,
                    "answer_text": None if is_err else src_row.get("response_text"),
                    "retrieved_sources": [] if is_err else clean_retrieved,
                    "citations_returned": (
                        []
                        if is_err
                        else [str(c) for c in (src_row.get("citations_returned") or [])]
                    ),
                    "citation_anomalies": (
                        []
                        if is_err
                        else [str(a) for a in (src_row.get("citation_anomalies") or [])]
                    ),
                }
            )

    return blind_rows, ab_mapping
