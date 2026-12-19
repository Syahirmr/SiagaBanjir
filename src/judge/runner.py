"""Orkestrator AI Judge: Dry-Run Offline, Blind Batch Runner, dan Post-Processor.

Memisahkan secara fisik dan prosedural:
1. `run_judge_dry_run`: Memvalidasi inventaris 60 -> 56 SCOREABLE + 4 NOT_SCOREABLE,
   membangun 56 request blind tanpa kebocoran mode, memverifikasi hash artefak,
   tanpa pernah membuka `ab_mapping_separate.json` dan tanpa API call.
2. `run_blind_judge_batch`: Menjalankan 56 request melalui satu provider/model
   yang dikonfigurasi (atau mock), menyimpan raw response tanpa modifikasi ke disk
   terlebih dahulu, memvalidasi skema raw response, dan merekam metadata eksekusi
   tanpa pernah menyentuh berkas mapping A/B.
3. `run_judge_postprocess`: Hanya dapat berjalan setelah berkas raw response ada
   dan ter-hash di disk; membuka mapping A/B, menerapkan normalisasi
   `NOT_APPLICABLE_BASELINE_NO_CITATION`, menghitung ulang `overall_status`,
   memvalidasi `postprocessed_rating_record`, serta menulis agregasi & laporan
   tanpa mengubah berkas raw response.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.judge.inventory import (
    InventoryLoadResult,
    load_blind_inventory,
    load_corpus_chunks,
    load_frozen_ground_truth,
)
from src.judge.metadata import (
    DEFAULT_PROTOCOL_PATH,
    ProtocolMetadata,
    build_execution_metadata,
    canonical_sha256,
    compute_file_sha256,
    current_timezone_timestamp,
    extract_schema_version,
    load_protocol_metadata,
)
from src.judge.normalizer import (
    NormalizationError,
    aggregate_normalized_results,
    build_evaluation_manifest_60,
    format_aggregation_markdown_report,
    load_ab_mapping,
    normalize_judge_batch,
)
from src.judge.prompt_builder import (
    JudgeRequestPayload,
    build_judge_request,
    compute_prompt_template_sha256,
)
from src.judge.provider import (
    JudgeCallError,
    JudgeClientConfig,
    JudgeProviderClient,
)
from src.judge.validator import (
    DEFAULT_SCHEMA_PATH,
    load_judge_schema,
    validate_raw_judge_response,
)


@dataclass(frozen=True)
class DryRunResult:
    """Hasil pemeriksaan dry-run offline tanpa panggilan jaringan."""

    scoring_batch_id: str
    inventory_count: int
    scoreable_count: int
    not_scoreable_count: int
    scoreable_item_ids: tuple[str, ...]
    not_scoreable_item_ids: tuple[str, ...]
    built_request_count: int
    prompt_sha256: str
    payload_sha256_per_request: dict[str, str]
    blind_packet_clean_on_disk: bool
    blind_packet_findings: tuple[str, ...]
    api_called: bool
    secret_values_read: bool
    metadata: dict[str, Any]


@dataclass(frozen=True)
class JudgeBatchRunResult:
    """Hasil eksekusi tahap blind Judge sebelum mapping dibuka."""

    scoring_batch_id: str
    raw_responses_path: Path
    raw_responses_sha256: str
    metadata_path: Path
    inventory_count: int
    scoreable_count: int
    not_scoreable_count: int
    judge_request_count: int
    successfully_scored_count: int
    needs_review_count: int
    judge_failed_count: int
    raw_envelopes: tuple[dict[str, Any], ...]
    judge_failures: tuple[dict[str, Any], ...]
    metadata: dict[str, Any]
    checkpoint_path: Path | None = None
    resumed_valid_count: int = 0
    paused_due_to_rate_limit: bool = False


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _load_valid_envelopes_for_resume(
    *,
    raw_out_path: Path,
    full_schema: dict[str, Any],
    scoreable_by_id: dict[str, Any],
    requests_by_id: dict[str, JudgeRequestPayload],
    scoring_batch_id: str,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Memuat raw responses yang sudah tersimpan dan memverifikasi ulang item valid."""
    if not raw_out_path.is_file():
        return [], set()

    valid_envelopes: list[dict[str, Any]] = []
    valid_ids: set[str] = set()
    for line_no, raw_line in enumerate(
        raw_out_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            env = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Berkas resume {raw_out_path} rusak pada baris {line_no}: {exc}"
            ) from exc
        if not isinstance(env, dict):
            continue
        ev_id = str(env.get("evaluation_item_id") or "")
        if ev_id not in scoreable_by_id or ev_id not in requests_by_id:
            raise ValueError(
                f"Berkas resume {raw_out_path} memuat evaluation_item_id tak dikenal: {ev_id!r}."
            )
        parsed_obj = env.get("parsed_json")
        if not env.get("schema_valid") or not isinstance(parsed_obj, dict):
            # Item gagal/invalid sebelumnya tetap eligible untuk diulang saat resume
            continue
        val_report = validate_raw_judge_response(
            parsed_obj,
            schema=full_schema,
            expected_item=scoreable_by_id[ev_id],
            expected_metadata_ref=scoring_batch_id,
            allowed_source_quotes_by_chunk=requests_by_id[ev_id].allowed_source_quotes_by_chunk,
        )
        if not val_report.is_valid:
            continue
        if ev_id in valid_ids:
            raise ValueError(
                f"Duplikasi raw response valid ditemukan di {raw_out_path} untuk {ev_id!r}; "
                "resume ditolak (fail closed)."
            )
        valid_ids.add(ev_id)
        valid_envelopes.append(env)

    return valid_envelopes, valid_ids


@dataclass(frozen=True)
class PostprocessRunResult:
    """Hasil normalisasi post-processing dan agregasi setelah mapping dibuka."""

    raw_responses_path: Path
    raw_responses_sha256_before: str
    raw_responses_sha256_after: str
    normalized_ratings_path: Path
    normalized_ratings_sha256: str
    manifest_60_path: Path
    aggregation_json_path: Path
    report_markdown_path: Path
    normalized_records: tuple[dict[str, Any], ...]
    decisions: tuple[dict[str, Any], ...]
    aggregation_summary: dict[str, Any]


def _collect_input_file_hashes(paths: list[Path]) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for p in paths:
        if p.is_file():
            records.append(
                {
                    "path": p.as_posix(),
                    "sha256": compute_file_sha256(p),
                }
            )
    return records


def _prepare_blind_requests(
    *,
    blind_packet_path: Path,
    ground_truth_path: Path,
    corpus_chunks_path: Path,
    corpus_manifest_path: Path | None,
    scoring_batch_id: str,
    protocol_metadata: ProtocolMetadata,
    expected_total: int = 60,
    expected_scoreable: int | None = 56,
    expected_not_scoreable: int | None = 4,
    require_clean_blind_packet_on_disk: bool = False,
) -> tuple[InventoryLoadResult, list[JudgeRequestPayload]]:
    gt_by_qid = load_frozen_ground_truth(ground_truth_path)
    corpus_chunks = load_corpus_chunks(corpus_chunks_path, corpus_manifest_path)
    inv = load_blind_inventory(
        blind_packet_path,
        gt_by_qid,
        expected_total=expected_total,
        expected_scoreable=expected_scoreable,
        expected_not_scoreable=expected_not_scoreable,
        require_clean_on_disk=require_clean_blind_packet_on_disk,
    )

    requests: list[JudgeRequestPayload] = []
    for item in inv.scoreable_items:
        req = build_judge_request(
            item=item,
            ground_truth=gt_by_qid[item.qid],
            corpus_chunks=corpus_chunks,
            judge_metadata_ref=scoring_batch_id,
            protocol_metadata=protocol_metadata,
        )
        requests.append(req)

    return inv, requests


def run_judge_dry_run(
    *,
    blind_packet_path: str | Path,
    ground_truth_path: str | Path,
    corpus_chunks_path: str | Path,
    corpus_manifest_path: str | Path | None = None,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH,
    protocol_path: str | Path = DEFAULT_PROTOCOL_PATH,
    scoring_batch_id: str = "dry_run_offline_batch",
    provider_label: str = "NOT_CONFIGURED_DRY_RUN",
    model_label: str = "NOT_CONFIGURED_DRY_RUN",
    output_metadata_path: str | Path | None = None,
    expected_total: int = 60,
    expected_scoreable: int | None = 56,
    expected_not_scoreable: int | None = 4,
) -> DryRunResult:
    """Menjalankan verifikasi offline penuh tanpa pemanggilan API dan tanpa membuka mapping."""
    bp_path = Path(blind_packet_path)
    gt_path = Path(ground_truth_path)
    ch_path = Path(corpus_chunks_path)
    cm_path = Path(corpus_manifest_path) if corpus_manifest_path is not None else None
    sc_path = Path(schema_path)
    pr_path = Path(protocol_path)

    # Fail-closed: baca metadata protokol dan muat skema sebelum memproses item
    proto_meta = load_protocol_metadata(pr_path)
    full_schema = load_judge_schema(sc_path)

    inv, requests = _prepare_blind_requests(
        blind_packet_path=bp_path,
        ground_truth_path=gt_path,
        corpus_chunks_path=ch_path,
        corpus_manifest_path=cm_path,
        scoring_batch_id=scoring_batch_id,
        protocol_metadata=proto_meta,
        expected_total=expected_total,
        expected_scoreable=expected_scoreable,
        expected_not_scoreable=expected_not_scoreable,
        require_clean_blind_packet_on_disk=False,
    )

    # Uji klien dry-run juga menolak eksekusi jaringan
    dry_client = JudgeProviderClient(
        JudgeClientConfig(
            provider="mock",
            model_id="dry-run-no-network",
            dry_run=True,
        )
    )
    sdk_name, sdk_ver = dry_client.sdk_identity()

    prompt_sha = compute_prompt_template_sha256(protocol_metadata=proto_meta)
    payload_hashes = {req.evaluation_item_id: req.payload_sha256 for req in requests}

    input_paths = [bp_path, gt_path, ch_path]
    if cm_path is not None:
        input_paths.append(cm_path)
    input_paths.extend([pr_path, sc_path])

    metadata = build_execution_metadata(
        scoring_batch_id=scoring_batch_id,
        execution_status="DRY_RUN_VALIDATED_NO_API_CALL",
        protocol_status=proto_meta.protocol_status,
        protocol_version=proto_meta.protocol_version,
        output_schema_version=extract_schema_version(full_schema),
        ground_truth_sha256=compute_file_sha256(gt_path),
        provider_requested=provider_label,
        model_id_requested=model_label,
        provider_actual="NOT_RUN",
        model_id_actual="NOT_RUN",
        model_versions_returned="NOT_RUN",
        sdk_name=sdk_name,
        sdk_version=sdk_ver,
        requested_inference_parameters="NOT_RUN",
        effective_inference_parameters="NOT_RUN",
        prompt_version=proto_meta.prompt_version,
        prompt_sha256=prompt_sha,
        payload_sha256_per_request=payload_hashes,
        evaluation_inventory_count=len(inv.all_items),
        scoreable_count=len(inv.scoreable_items),
        not_scoreable_api_error_count=len(inv.not_scoreable_items),
        judge_request_count=0,
        successfully_scored_count=0,
        needs_review_count=0,
        judge_failed_count=0,
        retry_count=0,
        input_files=_collect_input_file_hashes(input_paths),
        mapping_file="NOT_OPENED",
        mapping_sha256="NOT_OPENED",
        mapping_opened_before_raw_saved=False,
        errors_and_retries="NOT_RUN",
        secret_values_read=dry_client.secret_values_read,
        api_called=dry_client.api_called,
        blind_input_warnings=list(inv.packet_audit.findings),
    )

    if output_metadata_path is not None:
        out_p = Path(output_metadata_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return DryRunResult(
        scoring_batch_id=scoring_batch_id,
        inventory_count=len(inv.all_items),
        scoreable_count=len(inv.scoreable_items),
        not_scoreable_count=len(inv.not_scoreable_items),
        scoreable_item_ids=tuple(it.evaluation_item_id for it in inv.scoreable_items),
        not_scoreable_item_ids=tuple(
            it.evaluation_item_id for it in inv.not_scoreable_items
        ),
        built_request_count=len(requests),
        prompt_sha256=prompt_sha,
        payload_sha256_per_request=payload_hashes,
        blind_packet_clean_on_disk=inv.packet_audit.is_strictly_blind_on_disk,
        blind_packet_findings=inv.packet_audit.findings,
        api_called=dry_client.api_called,
        secret_values_read=dry_client.secret_values_read,
        metadata=metadata,
    )


def run_blind_judge_batch(
    *,
    blind_packet_path: str | Path,
    ground_truth_path: str | Path,
    corpus_chunks_path: str | Path,
    corpus_manifest_path: str | Path | None = None,
    client: JudgeProviderClient,
    output_dir: str | Path,
    scoring_batch_id: str,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH,
    protocol_path: str | Path = DEFAULT_PROTOCOL_PATH,
    expected_total: int = 60,
    expected_scoreable: int | None = 56,
    expected_not_scoreable: int | None = 4,
    require_clean_blind_packet_on_disk: bool = True,
    resume: bool = False,
) -> JudgeBatchRunResult:
    """Mengeksekusi batch blind Judge (tanpa mapping A/B) & menyimpan raw response utuh.

    Setiap item di-flush + fsync ke `raw_judge_responses.jsonl` dan dicatat atomik ke
    `judge_checkpoint.json` sebelum request berikutnya dikirim. Saat `resume=True`,
    hanya item yang belum memiliki raw response valid yang dikirim ulang (zero duplicate)
    dan model/parameter dikunci identik terhadap checkpoint.
    """
    if client.config.dry_run:
        raise ValueError(
            "Gunakan run_judge_dry_run untuk dry-run; client.config.dry_run=True."
        )

    bp_path = Path(blind_packet_path)
    gt_path = Path(ground_truth_path)
    ch_path = Path(corpus_chunks_path)
    cm_path = Path(corpus_manifest_path) if corpus_manifest_path is not None else None
    sc_path = Path(schema_path)
    pr_path = Path(protocol_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_out_path = out_dir / "raw_judge_responses.jsonl"
    checkpoint_path = out_dir / "judge_checkpoint.json"
    if raw_out_path.exists() and not resume:
        raise FileExistsError(
            f"Berkas raw_judge_responses sudah ada ({raw_out_path}); menolak "
            "menimpa raw response yang bersifat immutable. Gunakan resume=True untuk melanjutkan."
        )

    req_params_snapshot = client.config.requested_parameters()
    req_params_sha = canonical_sha256(req_params_snapshot)

    if resume and checkpoint_path.is_file():
        prev_cp = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if prev_cp.get("scoring_batch_id") != scoring_batch_id:
            raise ValueError(
                f"Resume ditolak: scoring_batch_id berbeda ({prev_cp.get('scoring_batch_id')!r} "
                f"!= {scoring_batch_id!r})."
            )
        if (
            prev_cp.get("provider_requested") != client.config.provider
            or prev_cp.get("model_id_requested") != client.config.model_id
        ):
            raise ValueError(
                "Resume ditolak: dilarang mengganti provider/model di tengah batch "
                f"(checkpoint={prev_cp.get('provider_requested')}/{prev_cp.get('model_id_requested')}, "
                f"baru={client.config.provider}/{client.config.model_id})."
            )
        if prev_cp.get("requested_parameters_sha256") != req_params_sha:
            raise ValueError(
                "Resume ditolak: parameter inferensi berubah dibanding checkpoint "
                f"(checkpoint={prev_cp.get('requested_parameters_sha256')}, baru={req_params_sha})."
            )

    proto_meta = load_protocol_metadata(pr_path)
    full_schema = load_judge_schema(sc_path)
    inv, requests = _prepare_blind_requests(
        blind_packet_path=bp_path,
        ground_truth_path=gt_path,
        corpus_chunks_path=ch_path,
        corpus_manifest_path=cm_path,
        scoring_batch_id=scoring_batch_id,
        protocol_metadata=proto_meta,
        expected_total=expected_total,
        expected_scoreable=expected_scoreable,
        expected_not_scoreable=expected_not_scoreable,
        require_clean_blind_packet_on_disk=require_clean_blind_packet_on_disk,
    )

    scoreable_by_id = {it.evaluation_item_id: it for it in inv.scoreable_items}
    requests_by_id = {r.evaluation_item_id: r for r in requests}
    all_scoreable_ids = [r.evaluation_item_id for r in requests]

    raw_envelopes: list[dict[str, Any]] = []
    completed_valid_ids: set[str] = set()
    resumed_valid_count = 0
    judge_failures: list[dict[str, Any]] = []
    observed_providers_actual: set[str] = set()
    observed_api_methods: set[str] = set()
    returned_model_versions: set[str] = set()
    effective_params_observed: list[dict[str, Any]] = []
    interaction_ids_by_item: dict[str, str] = {}
    finish_statuses_by_item: dict[str, str] = {}
    rate_limit_headers_by_item: dict[str, dict[str, str]] = {}
    usage_dicts_observed: list[dict[str, Any]] = []

    successfully_scored = 0
    needs_review_count = 0
    request_count = 0
    paused_due_to_rate_limit = False
    pause_reason: str | None = None
    last_429_info: dict[str, Any] | None = None

    if resume and raw_out_path.is_file():
        existing_valid, existing_ids = _load_valid_envelopes_for_resume(
            raw_out_path=raw_out_path,
            full_schema=full_schema,
            scoreable_by_id=scoreable_by_id,
            requests_by_id=requests_by_id,
            scoring_batch_id=scoring_batch_id,
        )
        resumed_valid_count = len(existing_valid)
        completed_valid_ids.update(existing_ids)
        raw_envelopes.extend(existing_valid)
        for env in existing_valid:
            ev_id = str(env["evaluation_item_id"])
            pm = env.get("provider_metadata") or {}
            if pm.get("provider_actual"):
                observed_providers_actual.add(str(pm["provider_actual"]))
            if pm.get("api_method") and pm.get("api_method") != "NOT_EXPOSED":
                observed_api_methods.add(str(pm["api_method"]))
            if pm.get("model_version_returned") and pm.get("model_version_returned") != "NOT_EXPOSED":
                returned_model_versions.add(str(pm["model_version_returned"]))
            if isinstance(pm.get("effective_parameters"), dict):
                effective_params_observed.append(pm["effective_parameters"])
            interaction_ids_by_item[ev_id] = str(pm.get("interaction_id") or "NOT_EXPOSED")
            finish_statuses_by_item[ev_id] = str(pm.get("finish_status") or "NOT_EXPOSED")
            if isinstance(pm.get("rate_limit_headers"), dict) and pm["rate_limit_headers"]:
                rate_limit_headers_by_item[ev_id] = dict(pm["rate_limit_headers"])
            if isinstance(pm.get("usage_metadata"), dict):
                usage_dicts_observed.append(pm["usage_metadata"])
            parsed_prev = env["parsed_json"]
            if parsed_prev.get("overall_status") == "NEEDS_REVIEW":
                needs_review_count += 1
            else:
                successfully_scored += 1

    def _save_checkpoint(
        *,
        status: str,
        last_item_id: str | None = None,
        rate_limit_event: dict[str, Any] | None = None,
    ) -> None:
        remaining_ids = [
            eid for eid in all_scoreable_ids if eid not in completed_valid_ids
        ]
        cp_payload: dict[str, Any] = {
            "scoring_batch_id": scoring_batch_id,
            "status": status,
            "provider_requested": client.config.provider,
            "model_id_requested": client.config.model_id,
            "requested_parameters_sha256": req_params_sha,
            "total_scoreable": len(all_scoreable_ids),
            "completed_valid_count": len(completed_valid_ids),
            "remaining_count": len(remaining_ids),
            "completed_valid_item_ids": sorted(completed_valid_ids),
            "remaining_item_ids": remaining_ids,
            "last_processed_item_id": last_item_id,
            "resumed_valid_count": resumed_valid_count,
            "requests_sent_this_invocation": request_count,
            "rate_limiter_state": client.rate_limiter.snapshot()
            if client.rate_limiter is not None
            else "NOT_ENABLED",
            "last_rate_limit_429": rate_limit_event or last_429_info,
            "updated_at_timezone": current_timezone_timestamp(),
        }
        _write_json_atomic(checkpoint_path, cp_payload)

    def _on_429_cb(ev_id: str, err: JudgeCallError) -> None:
        nonlocal last_429_info
        last_429_info = {
            "evaluation_item_id": ev_id,
            "error_type": err.error_type,
            "error_message_sanitized": str(err),
            "retry_after_sec": err.retry_after_sec,
            "rate_limit_headers": err.rate_limit_headers,
            "timestamp_timezone": current_timezone_timestamp(),
        }
        _save_checkpoint(
            status="RATE_LIMIT_429_OBSERVED",
            last_item_id=ev_id,
            rate_limit_event=last_429_info,
        )

    client.set_rate_limit_429_callback(_on_429_cb)
    file_mode = "a" if (resume and raw_out_path.exists()) else "w"
    try:
        with raw_out_path.open(file_mode, encoding="utf-8", newline="\n") as raw_fh:
            for req in requests:
                # Duplicate prevention: jangan pernah mengirim ulang item yang sudah valid tersimpan
                if req.evaluation_item_id in completed_valid_ids:
                    continue

                item = scoreable_by_id[req.evaluation_item_id]
                request_count += 1
                try:
                    provider_resp = client.score_request(req)
                except JudgeCallError as call_err:
                    failure_entry: dict[str, Any] = {
                        "evaluation_item_id": req.evaluation_item_id,
                        "qid": req.qid,
                        "blind_label": req.blind_label,
                        "failure_stage": "judge_provider_call",
                        "error_type": call_err.error_type,
                        "error_message_sanitized": str(call_err),
                        "retry_after_sec": call_err.retry_after_sec,
                        "rate_limit_headers": call_err.rate_limit_headers,
                        "timestamp_timezone": current_timezone_timestamp(),
                    }
                    judge_failures.append(failure_entry)
                    if call_err.error_type in ("rate_limit", "daily_quota_exhausted"):
                        paused_due_to_rate_limit = True
                        pause_reason = call_err.error_type
                        last_429_info = {
                            "evaluation_item_id": req.evaluation_item_id,
                            "error_type": call_err.error_type,
                            "error_message_sanitized": str(call_err),
                            "retry_after_sec": call_err.retry_after_sec,
                            "rate_limit_headers": call_err.rate_limit_headers,
                            "timestamp_timezone": current_timezone_timestamp(),
                        }
                        _save_checkpoint(
                            status=(
                                "PAUSED_RATE_LIMIT_429"
                                if call_err.error_type == "rate_limit"
                                else "PAUSED_DAILY_QUOTA"
                            ),
                            last_item_id=req.evaluation_item_id,
                            rate_limit_event=last_429_info,
                        )
                        break
                    _save_checkpoint(
                        status="IN_PROGRESS_WITH_ERROR",
                        last_item_id=req.evaluation_item_id,
                    )
                    continue

                if provider_resp.provider_actual:
                    observed_providers_actual.add(provider_resp.provider_actual)
                if provider_resp.api_method and provider_resp.api_method != "NOT_EXPOSED":
                    observed_api_methods.add(provider_resp.api_method)
                if provider_resp.model_version_returned != "NOT_EXPOSED":
                    returned_model_versions.add(provider_resp.model_version_returned)
                if isinstance(provider_resp.effective_parameters, dict):
                    effective_params_observed.append(provider_resp.effective_parameters)
                interaction_ids_by_item[req.evaluation_item_id] = (
                    provider_resp.interaction_id or "NOT_EXPOSED"
                )
                finish_statuses_by_item[req.evaluation_item_id] = (
                    provider_resp.finish_status or "NOT_EXPOSED"
                )
                if isinstance(provider_resp.rate_limit_headers, dict) and provider_resp.rate_limit_headers:
                    rate_limit_headers_by_item[req.evaluation_item_id] = dict(
                        provider_resp.rate_limit_headers
                    )
                if isinstance(provider_resp.usage_metadata, dict):
                    usage_dicts_observed.append(provider_resp.usage_metadata)

                # Raw response wajib disimpan persis tanpa modifikasi string apa pun
                raw_text_verbatim = provider_resp.raw_text
                raw_text_sha = hashlib.sha256(
                    raw_text_verbatim.encode("utf-8")
                ).hexdigest()

                parsed_obj: Any = None
                json_parse_error: str | None = None
                try:
                    parsed_obj = json.loads(raw_text_verbatim)
                except json.JSONDecodeError as exc:
                    json_parse_error = f"Invalid JSON from Judge: {exc}"

                if json_parse_error is not None:
                    validation_errors = (json_parse_error,)
                    is_valid = False
                else:
                    val_report = validate_raw_judge_response(
                        parsed_obj,
                        schema=full_schema,
                        expected_item=item,
                        expected_metadata_ref=scoring_batch_id,
                        allowed_source_quotes_by_chunk=req.allowed_source_quotes_by_chunk,
                    )
                    is_valid = val_report.is_valid
                    validation_errors = val_report.errors

                envelope = {
                    "evaluation_item_id": req.evaluation_item_id,
                    "qid": req.qid,
                    "blind_label": req.blind_label,
                    "payload_sha256": req.payload_sha256,
                    "raw_response_text": raw_text_verbatim,
                    "raw_response_sha256": raw_text_sha,
                    "parsed_json": parsed_obj if isinstance(parsed_obj, dict) else None,
                    "schema_valid": is_valid,
                    "validation_errors": list(validation_errors),
                    "provider_metadata": {
                        "api_method": provider_resp.api_method,
                        "provider_actual": provider_resp.provider_actual,
                        "model_id_requested": provider_resp.model_id_requested,
                        "model_version_returned": provider_resp.model_version_returned,
                        "interaction_id": provider_resp.interaction_id,
                        "response_id": provider_resp.response_id,
                        "finish_status": provider_resp.finish_status,
                        "effective_parameters": provider_resp.effective_parameters,
                        "usage_metadata": provider_resp.usage_metadata,
                        "rate_limit_headers": provider_resp.rate_limit_headers,
                        "attempt_count": provider_resp.attempt_count,
                        "latency_sec": provider_resp.latency_sec,
                        "received_at_timezone": provider_resp.received_at_timezone,
                    },
                }
                raw_fh.write(json.dumps(envelope, ensure_ascii=False) + "\n")
                raw_fh.flush()
                os.fsync(raw_fh.fileno())
                raw_envelopes.append(envelope)

                if not is_valid:
                    judge_failures.append(
                        {
                            "evaluation_item_id": req.evaluation_item_id,
                            "qid": req.qid,
                            "blind_label": req.blind_label,
                            "failure_stage": "raw_schema_validation",
                            "error_type": "schema_validation_error",
                            "validation_errors": list(validation_errors),
                            "raw_response_sha256": raw_text_sha,
                            "timestamp_timezone": current_timezone_timestamp(),
                        }
                    )
                else:
                    assert isinstance(parsed_obj, dict)
                    completed_valid_ids.add(req.evaluation_item_id)
                    if parsed_obj["overall_status"] == "NEEDS_REVIEW":
                        needs_review_count += 1
                    else:
                        successfully_scored += 1

                # Checkpoint atomik wajib tersimpan sebelum request berikutnya
                _save_checkpoint(
                    status=(
                        "COMPLETED"
                        if len(completed_valid_ids) == len(all_scoreable_ids)
                        else "IN_PROGRESS"
                    ),
                    last_item_id=req.evaluation_item_id,
                )
    finally:
        client.set_rate_limit_429_callback(None)

    if not checkpoint_path.is_file():
        _save_checkpoint(
            status=(
                "COMPLETED"
                if len(completed_valid_ids) == len(all_scoreable_ids)
                else "IN_PROGRESS"
            )
        )

    raw_file_sha = compute_file_sha256(raw_out_path)
    sdk_name, sdk_ver = client.sdk_identity()
    payload_hashes = {req.evaluation_item_id: req.payload_sha256 for req in requests}

    input_paths = [bp_path, gt_path, ch_path]
    if cm_path is not None:
        input_paths.append(cm_path)
    input_paths.extend([pr_path, sc_path])

    retry_dicts = [
        {
            "event_type": "provider_attempt_error",
            "evaluation_item_id": r.evaluation_item_id,
            "attempt_number": r.attempt_number,
            "max_attempts": r.max_attempts,
            "error_type": r.error_type,
            "error_message_sanitized": r.error_message_sanitized,
            "will_retry": r.will_retry,
            "timestamp_timezone": r.timestamp_timezone,
        }
        for r in client.retry_records
    ]
    all_error_events = retry_dicts + judge_failures
    retry_count = sum(1 for r in client.retry_records if r.will_retry)

    exec_status = (
        "BLIND_RAW_SCORING_PAUSED_RATE_LIMIT_429"
        if paused_due_to_rate_limit and pause_reason == "rate_limit"
        else (
            "BLIND_RAW_SCORING_PAUSED_DAILY_QUOTA"
            if paused_due_to_rate_limit
            else (
                "BLIND_RAW_SCORING_COMPLETED"
                if not judge_failures and len(completed_valid_ids) == len(all_scoreable_ids)
                else (
                    "BLIND_RAW_SCORING_ALL_FAILED"
                    if request_count > 0 and len(raw_envelopes) == 0
                    else "BLIND_RAW_SCORING_PARTIAL_WITH_JUDGE_FAILURES"
                )
            )
        )
    )

    # Pisahkan secara ketat model_id_requested vs model_id_actual:
    # jangan pernah menyalin model_id_requested sebagai model_id_actual.
    if request_count > 0 and len(raw_envelopes) == 0:
        provider_actual_meta = "NOT_RUN_ALL_FAILED"
        model_id_actual_meta: str | list[str] = "NOT_RUN_ALL_FAILED"
        model_ver_meta: list[str] | str = "NOT_RUN_ALL_FAILED"
        api_method_meta = client.api_method()
        interaction_ids_meta: dict[str, str] | str = "NOT_RUN_ALL_FAILED"
        finish_statuses_meta: dict[str, str] | str = "NOT_RUN_ALL_FAILED"
        usage_summary_meta: dict[str, Any] | str = "NOT_RUN_ALL_FAILED"
        rate_limit_meta: dict[str, Any] | str = "NOT_RUN_ALL_FAILED"
    else:
        provider_actual_meta = (
            next(iter(observed_providers_actual))
            if len(observed_providers_actual) == 1
            else (
                "NOT_EXPOSED"
                if not observed_providers_actual
                else ",".join(sorted(observed_providers_actual))
            )
        )
        api_method_meta = (
            next(iter(observed_api_methods))
            if len(observed_api_methods) == 1
            else (
                client.api_method()
                if not observed_api_methods
                else ",".join(sorted(observed_api_methods))
            )
        )
        if not returned_model_versions:
            model_id_actual_meta = "NOT_EXPOSED"
            model_ver_meta = "NOT_EXPOSED"
        else:
            sorted_versions = sorted(returned_model_versions)
            model_id_actual_meta = (
                sorted_versions[0] if len(sorted_versions) == 1 else sorted_versions
            )
            model_ver_meta = sorted_versions

        interaction_ids_meta = (
            interaction_ids_by_item if interaction_ids_by_item else "NOT_EXPOSED"
        )
        finish_statuses_meta = (
            finish_statuses_by_item if finish_statuses_by_item else "NOT_EXPOSED"
        )
        if not usage_dicts_observed:
            usage_summary_meta = "NOT_EXPOSED"
        else:
            token_totals: dict[str, int] = {}
            for u in usage_dicts_observed:
                for k, v in u.items():
                    if isinstance(v, int) and not isinstance(v, bool):
                        token_totals[k] = token_totals.get(k, 0) + v
            usage_summary_meta = {
                "items_with_usage": len(usage_dicts_observed),
                "totals": token_totals,
            }
        rate_limit_meta = (
            rate_limit_headers_by_item if rate_limit_headers_by_item else "NOT_EXPOSED"
        )

    eff_params_meta: dict[str, Any] | str = (
        effective_params_observed[0]
        if len(effective_params_observed) == 1
        else ("NOT_EXPOSED" if not effective_params_observed else {"observed": effective_params_observed})
    )

    metadata = build_execution_metadata(
        scoring_batch_id=scoring_batch_id,
        execution_status=exec_status,
        protocol_status=proto_meta.protocol_status,
        protocol_version=proto_meta.protocol_version,
        output_schema_version=extract_schema_version(full_schema),
        ground_truth_sha256=compute_file_sha256(gt_path),
        provider_requested=client.config.provider,
        model_id_requested=client.config.model_id,
        api_method=api_method_meta,
        execution_concurrency=1,
        provider_actual=provider_actual_meta,
        model_id_actual=model_id_actual_meta,
        model_versions_returned=model_ver_meta,
        sdk_name=sdk_name,
        sdk_version=sdk_ver,
        requested_inference_parameters=client.config.requested_parameters(),
        effective_inference_parameters=eff_params_meta,
        interaction_ids_by_item=interaction_ids_meta,
        finish_statuses_by_item=finish_statuses_meta,
        usage_summary=usage_summary_meta,
        rate_limit_headers_by_item=rate_limit_meta,
        prompt_version=proto_meta.prompt_version,
        prompt_sha256=compute_prompt_template_sha256(protocol_metadata=proto_meta),
        payload_sha256_per_request=payload_hashes,
        evaluation_inventory_count=len(inv.all_items),
        scoreable_count=len(inv.scoreable_items),
        not_scoreable_api_error_count=len(inv.not_scoreable_items),
        judge_request_count=resumed_valid_count + request_count,
        successfully_scored_count=successfully_scored,
        needs_review_count=needs_review_count,
        judge_failed_count=len(judge_failures),
        retry_count=retry_count,
        input_files=_collect_input_file_hashes(input_paths),
        raw_output_file={
            "path": raw_out_path.as_posix(),
            "sha256": raw_file_sha,
        },
        mapping_file="NOT_OPENED_DURING_BLIND_RUN",
        mapping_sha256="NOT_OPENED_DURING_BLIND_RUN",
        mapping_opened_before_raw_saved=False,
        errors_and_retries=all_error_events,
        secret_values_read=client.secret_values_read,
        api_called=client.api_called,
        blind_input_warnings=list(inv.packet_audit.findings),
    )

    metadata_path = out_dir / "judge_execution_metadata.json"
    metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return JudgeBatchRunResult(
        scoring_batch_id=scoring_batch_id,
        raw_responses_path=raw_out_path,
        raw_responses_sha256=raw_file_sha,
        metadata_path=metadata_path,
        inventory_count=len(inv.all_items),
        scoreable_count=len(inv.scoreable_items),
        not_scoreable_count=len(inv.not_scoreable_items),
        judge_request_count=resumed_valid_count + request_count,
        successfully_scored_count=successfully_scored,
        needs_review_count=needs_review_count,
        judge_failed_count=len(judge_failures),
        raw_envelopes=tuple(raw_envelopes),
        judge_failures=tuple(judge_failures),
        metadata=metadata,
        checkpoint_path=checkpoint_path,
        resumed_valid_count=resumed_valid_count,
        paused_due_to_rate_limit=paused_due_to_rate_limit,
    )


def run_judge_postprocess(
    *,
    raw_responses_path: str | Path,
    blind_packet_path: str | Path,
    ground_truth_path: str | Path,
    mapping_path: str | Path,
    output_dir: str | Path,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH,
    protocol_path: str | Path = DEFAULT_PROTOCOL_PATH,
    metadata_path: str | Path | None = None,
    expected_total: int = 60,
    expected_scoreable: int | None = 56,
    expected_not_scoreable: int | None = 4,
    validate_60_manifest_contract: bool = True,
) -> PostprocessRunResult:
    """Tahap post-processing terpisah: membuka mapping A/B hanya setelah raw response tersimpan."""
    raw_p = Path(raw_responses_path)
    if not raw_p.is_file() or raw_p.stat().st_size == 0:
        raise NormalizationError(
            f"Berkas raw Judge responses belum tersimpan di disk ({raw_p}); "
            "membuka mapping A/B sebelum raw response tersimpan dilarang keras."
        )

    proto_meta = load_protocol_metadata(protocol_path)
    raw_sha_before = compute_file_sha256(raw_p)

    gt_by_qid = load_frozen_ground_truth(ground_truth_path)
    inv = load_blind_inventory(
        blind_packet_path,
        gt_by_qid,
        expected_total=expected_total,
        expected_scoreable=expected_scoreable,
        expected_not_scoreable=expected_not_scoreable,
        require_clean_on_disk=False,
    )
    full_schema = load_judge_schema(schema_path)

    # Baca raw envelopes dari disk secara read-only
    valid_raw_envelopes: list[dict[str, Any]] = []
    recorded_failures: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(
        raw_p.read_text(encoding="utf-8").splitlines(), start=1
    ):
        s = raw_line.strip()
        if not s:
            continue
        env = json.loads(s)
        if not isinstance(env, dict):
            raise NormalizationError(f"Baris {line_no} pada {raw_p} bukan object.")
        if env.get("schema_valid") is False:
            recorded_failures.append(
                {
                    "evaluation_item_id": env.get("evaluation_item_id"),
                    "qid": env.get("qid"),
                    "blind_label": env.get("blind_label"),
                    "failure_stage": "raw_schema_validation",
                    "validation_errors": env.get("validation_errors") or [],
                }
            )
            continue
        # Verifikasi integritas hash verbatim raw_response_text
        if "raw_response_text" in env and "raw_response_sha256" in env:
            actual_txt_sha = hashlib.sha256(
                str(env["raw_response_text"]).encode("utf-8")
            ).hexdigest()
            if actual_txt_sha != str(env["raw_response_sha256"]).lower():
                raise NormalizationError(
                    f"Integritas raw_response_text rusak pada baris {line_no} "
                    f"({env.get('evaluation_item_id')})."
                )
        valid_raw_envelopes.append(env)

    # Baru pada titik ini mapping A/B dibuka
    map_p = Path(mapping_path)
    ab_mapping = load_ab_mapping(map_p, expected_qids=set(gt_by_qid.keys()))
    mapping_sha = compute_file_sha256(map_p)

    manifest_60 = build_evaluation_manifest_60(
        inv.all_items,
        ab_mapping,
        schema=full_schema,
        validate_60_contract=validate_60_manifest_contract,
    )

    normalized_records, decisions = normalize_judge_batch(
        valid_raw_envelopes,
        scoreable_items=inv.scoreable_items,
        ab_mapping=ab_mapping,
        schema=full_schema,
    )

    aggregation = aggregate_normalized_results(
        all_items=inv.all_items,
        normalized_records=normalized_records,
        ab_mapping=ab_mapping,
        judge_failures=recorded_failures,
        protocol_metadata=proto_meta,
    )
    markdown_report = format_aggregation_markdown_report(aggregation)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    norm_out_path = out_dir / "normalized_judge_ratings.jsonl"
    if norm_out_path.resolve() == raw_p.resolve():
        raise NormalizationError(
            "Path output normalized tidak boleh sama dengan raw_responses_path."
        )
    norm_out_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in normalized_records)
        + ("\n" if normalized_records else ""),
        encoding="utf-8",
    )
    norm_sha = compute_file_sha256(norm_out_path)

    decisions_path = out_dir / "normalization_decisions.json"
    decisions_path.write_text(
        json.dumps(decisions, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    manifest_path = out_dir / "evaluation_manifest_60.json"
    manifest_path.write_text(
        json.dumps(manifest_60, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    agg_path = out_dir / "judge_aggregation_summary.json"
    agg_path.write_text(
        json.dumps(aggregation, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    report_path = out_dir / "judge_aggregation_report.md"
    report_path.write_text(markdown_report, encoding="utf-8")

    if metadata_path is not None and Path(metadata_path).is_file():
        meta_p = Path(metadata_path)
        meta_obj = json.loads(meta_p.read_text(encoding="utf-8"))
        meta_obj.setdefault("output_files", {})["normalized_ratings"] = {
            "path": norm_out_path.as_posix(),
            "sha256": norm_sha,
        }
        meta_obj["mapping_file"] = map_p.as_posix()
        meta_obj["mapping_sha256"] = mapping_sha
        meta_obj["mapping_opened_before_new_raw_response"] = False
        meta_obj["postprocessed_at_timezone"] = current_timezone_timestamp()
        post_meta_path = out_dir / "judge_postprocess_metadata.json"
        post_meta_path.write_text(
            json.dumps(meta_obj, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # Pastikan berkas raw Judge response sama sekali tidak berubah byte-pun
    raw_sha_after = compute_file_sha256(raw_p)
    if raw_sha_after != raw_sha_before:
        raise NormalizationError(
            "PELANGGARAN KRITIS: SHA-256 berkas raw_judge_responses berubah saat "
            "post-processing!"
        )

    return PostprocessRunResult(
        raw_responses_path=raw_p,
        raw_responses_sha256_before=raw_sha_before,
        raw_responses_sha256_after=raw_sha_after,
        normalized_ratings_path=norm_out_path,
        normalized_ratings_sha256=norm_sha,
        manifest_60_path=manifest_path,
        aggregation_json_path=agg_path,
        report_markdown_path=report_path,
        normalized_records=tuple(normalized_records),
        decisions=tuple(decisions),
        aggregation_summary=aggregation,
    )
