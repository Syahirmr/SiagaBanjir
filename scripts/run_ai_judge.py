"""CLI Executable AI Judge Runner SiagaBanjir (dry-run, prepare-blind-input, score, validate-raw).

Contoh pemakaian offline dry-run (tanpa API call, tanpa membuka ab_mapping_separate.json):
    python scripts/run_ai_judge.py dry-run
    python scripts/run_ai_judge.py dry-run --from-raw-logs
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.judge.inventory import (
    build_fresh_blind_packet_from_raw,
    load_blind_inventory,
    load_corpus_chunks,
    load_frozen_ground_truth,
)
from src.judge.metadata import (
    ProtocolMetadataError,
    load_protocol_metadata,
)
from src.judge.prompt_builder import collect_allowed_source_quotes_for_item
from src.judge.provider import (
    ALLOWED_GEMINI_THINKING_LEVELS,
    ALLOWED_GROQ_REASONING_EFFORTS,
    DEFAULT_GEMINI_THINKING_LEVEL,
    DEFAULT_GROQ_MODEL_ID,
    DEFAULT_GROQ_REASONING_EFFORT,
    JudgeClientConfig,
    JudgeProviderClient,
)
from src.judge.runner import run_blind_judge_batch, run_judge_dry_run
from src.judge.validator import load_judge_schema, validate_judge_batch_56

DEFAULT_RUN_DIR = Path("data/eval/eval_30_corpus_v1.1_20261216_network_retry")
DEFAULT_BLIND_PACKET = DEFAULT_RUN_DIR / "blind_review_packet.jsonl"
DEFAULT_RAW_BASELINE = DEFAULT_RUN_DIR / "raw_baseline.jsonl"
DEFAULT_RAW_RAG = DEFAULT_RUN_DIR / "raw_rag.jsonl"
DEFAULT_GROUND_TRUTH = DEFAULT_RUN_DIR / "ground_truth_points_v1.0-frozen.json"
DEFAULT_CORPUS_CHUNKS = Path("data/processed/releases/corpus_v1.1/chunks.jsonl")
DEFAULT_CORPUS_MANIFEST = Path(
    "data/processed/releases/corpus_v1.1/corpus_manifest.json"
)
DEFAULT_PROTOCOL = Path("docs/AI_JUDGE_PROTOCOL.md")
DEFAULT_SCHEMA = Path("docs/AI_JUDGE_OUTPUT_SCHEMA.json")


def _is_same_or_inside(target: Path, protected_root: Path) -> bool:
    t = target.resolve()
    p = protected_root.resolve()
    return t == p or t.is_relative_to(p)


def _assert_not_protected_run_dir(target_path: Path) -> None:
    if _is_same_or_inside(target_path, DEFAULT_RUN_DIR):
        raise ValueError(
            f"Menolak menulis output pada atau di dalam direktori artefak terlindungi: "
            f"{DEFAULT_RUN_DIR} (target: {target_path}). Gunakan direktori terpisah."
        )


def _assert_disjoint_blind_and_mapping_paths(
    blind_output_dir: Path,
    mapping_output_file: Path,
) -> None:
    blind_dir = blind_output_dir.resolve()
    map_file = mapping_output_file.resolve()
    map_parent = map_file.parent

    if map_file.exists() and map_file.is_dir():
        raise ValueError(
            f"--mapping-output wajib berupa path berkas JSON, bukan direktori: {mapping_output_file}"
        )
    if (
        map_file == blind_dir
        or map_file.is_relative_to(blind_dir)
        or blind_dir.is_relative_to(map_file)
        or map_parent == blind_dir
        or map_parent.is_relative_to(blind_dir)
    ):
        raise ValueError(
            "Path --mapping-output harus berada di luar direktori --output-dir blind "
            f"packet (tidak boleh sama atau bersarang): output_dir={blind_dir}, "
            f"mapping_output={map_file}."
        )


def _cmd_dry_run(args: argparse.Namespace) -> int:
    if args.output_metadata:
        try:
            _assert_not_protected_run_dir(Path(args.output_metadata))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    try:
        proto_meta = load_protocol_metadata(Path(args.protocol))
    except ProtocolMetadataError as exc:
        print(f"PROTOKOL TIDAK VALID (FAIL CLOSED): {exc}", file=sys.stderr)
        return 2

    if args.from_raw_logs:
        gt = load_frozen_ground_truth(args.ground_truth)
        blind_rows, _ = build_fresh_blind_packet_from_raw(
            raw_baseline_path=args.raw_baseline,
            raw_rag_path=args.raw_rag,
            ground_truth=gt,
            seed=args.seed,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_packet = Path(tmp_dir) / "sanitized_blind_packet.jsonl"
            temp_packet.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in blind_rows) + "\n",
                encoding="utf-8",
            )
            result = run_judge_dry_run(
                blind_packet_path=temp_packet,
                ground_truth_path=args.ground_truth,
                corpus_chunks_path=args.corpus_chunks,
                corpus_manifest_path=args.corpus_manifest,
                schema_path=args.schema,
                protocol_path=args.protocol,
                scoring_batch_id=args.batch_id,
                output_metadata_path=args.output_metadata,
            )
            input_source_desc = (
                f"fresh_in_memory_from_raw_logs ({args.raw_baseline} + {args.raw_rag})"
            )
    else:
        result = run_judge_dry_run(
            blind_packet_path=args.blind_packet,
            ground_truth_path=args.ground_truth,
            corpus_chunks_path=args.corpus_chunks,
            corpus_manifest_path=args.corpus_manifest,
            schema_path=args.schema,
            protocol_path=args.protocol,
            scoring_batch_id=args.batch_id,
            output_metadata_path=args.output_metadata,
        )
        input_source_desc = str(args.blind_packet)

    summary = {
        "mode": "DRY_RUN_OFFLINE",
        "input_source": input_source_desc,
        "scoring_batch_id": result.scoring_batch_id,
        "inventory_count": result.inventory_count,
        "scoreable_count": result.scoreable_count,
        "not_scoreable_count": result.not_scoreable_count,
        "not_scoreable_item_ids": list(result.not_scoreable_item_ids),
        "built_request_count": result.built_request_count,
        "unique_payload_hash_count": len(set(result.payload_sha256_per_request.values())),
        "prompt_sha256": result.prompt_sha256,
        "blind_packet_clean_on_disk": result.blind_packet_clean_on_disk,
        "blind_packet_findings": list(result.blind_packet_findings),
        "api_called": result.api_called,
        "secret_values_read": result.secret_values_read,
        "ab_mapping_opened": False,
        "protocol_status": proto_meta.protocol_status,
        "protocol_version": proto_meta.protocol_version,
        "protocol_frozen": proto_meta.is_frozen,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_prepare_blind_input(args: argparse.Namespace) -> int:
    out_dir = Path(args.output_dir)
    mapping_out = Path(args.mapping_output)
    try:
        _assert_not_protected_run_dir(out_dir)
        _assert_not_protected_run_dir(mapping_out)
        _assert_disjoint_blind_and_mapping_paths(out_dir, mapping_out)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    mapping_out.parent.mkdir(parents=True, exist_ok=True)

    packet_out = out_dir / "blind_judge_inputs_60.jsonl"
    if packet_out.exists() or mapping_out.exists():
        print(
            f"Menolak menimpa berkas blind packet/mapping yang sudah ada "
            f"({packet_out} / {mapping_out}).",
            file=sys.stderr,
        )
        return 2

    gt = load_frozen_ground_truth(args.ground_truth)
    blind_rows, ab_mapping = build_fresh_blind_packet_from_raw(
        raw_baseline_path=args.raw_baseline,
        raw_rag_path=args.raw_rag,
        ground_truth=gt,
        seed=args.seed,
    )
    packet_out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in blind_rows) + "\n",
        encoding="utf-8",
    )
    mapping_out.write_text(
        json.dumps({"mapping": ab_mapping}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "FRESH_BLIND_INPUT_CREATED",
                "blind_packet_path": packet_out.as_posix(),
                "separate_mapping_path": mapping_out.as_posix(),
                "total_records": len(blind_rows),
                "scoreable_records": sum(
                    1 for r in blind_rows if r["record_status"] == "SCOREABLE"
                ),
                "not_scoreable_records": sum(
                    1 for r in blind_rows if r["record_status"] == "NOT_SCOREABLE"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_score(args: argparse.Namespace) -> int:
    protocol_path = Path(args.protocol)
    try:
        proto_meta = load_protocol_metadata(protocol_path)
    except ProtocolMetadataError as exc:
        print(
            f"EKSEKUSI DIBLOKIR (FAIL CLOSED): marker PROTOCOL_METADATA tidak valid "
            f"atau hilang pada {protocol_path}: {exc}",
            file=sys.stderr,
        )
        return 2

    if not proto_meta.is_frozen:
        print(
            f"EKSEKUSI DIBLOKIR: protokol pada {protocol_path} berstatus "
            f"{proto_meta.protocol_status!r} ({proto_meta.protocol_version}), "
            "bukan 'FROZEN'. Gunakan subcommand 'dry-run' untuk verifikasi offline.",
            file=sys.stderr,
        )
        return 2

    out_dir = Path(args.output_dir)
    try:
        _assert_not_protected_run_dir(out_dir)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    cfg = JudgeClientConfig(
        provider=args.provider,
        model_id=args.model_id,
        temperature=args.temperature,
        max_output_tokens=args.max_output_tokens,
        thinking_level=args.thinking_level if args.provider == "gemini" else None,
        reasoning_effort=args.reasoning_effort if args.provider == "groq" else None,
        include_reasoning=False,
        store=False,
        timeout_sec=args.timeout_sec,
        max_retries=args.max_retries,
        dry_run=False,
    )
    client = JudgeProviderClient(cfg, env_file=args.env_file)
    run_res = run_blind_judge_batch(
        blind_packet_path=args.blind_packet,
        ground_truth_path=args.ground_truth,
        corpus_chunks_path=args.corpus_chunks,
        corpus_manifest_path=args.corpus_manifest,
        client=client,
        output_dir=out_dir,
        scoring_batch_id=args.batch_id,
        schema_path=args.schema,
        protocol_path=protocol_path,
        require_clean_blind_packet_on_disk=not args.allow_packet_field_stripping,
        resume=args.resume,
    )
    print(
        json.dumps(
            {
                "scoring_batch_id": run_res.scoring_batch_id,
                "raw_responses_path": run_res.raw_responses_path.as_posix(),
                "raw_responses_sha256": run_res.raw_responses_sha256,
                "checkpoint_path": run_res.checkpoint_path.as_posix()
                if run_res.checkpoint_path is not None
                else None,
                "metadata_path": run_res.metadata_path.as_posix(),
                "judge_request_count": run_res.judge_request_count,
                "resumed_valid_count": run_res.resumed_valid_count,
                "successfully_scored_count": run_res.successfully_scored_count,
                "needs_review_count": run_res.needs_review_count,
                "judge_failed_count": run_res.judge_failed_count,
                "paused_due_to_rate_limit": run_res.paused_due_to_rate_limit,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if (run_res.judge_failed_count == 0 and not run_res.paused_due_to_rate_limit) else 1


def _cmd_validate_raw(args: argparse.Namespace) -> int:
    gt = load_frozen_ground_truth(args.ground_truth)
    corpus_chunks = load_corpus_chunks(args.corpus_chunks, args.corpus_manifest)
    inv = load_blind_inventory(args.blind_packet, gt)
    schema = load_judge_schema(args.schema)

    raw_p = Path(args.raw_responses)
    if not raw_p.is_file():
        print(f"Berkas raw responses tidak ditemukan: {raw_p}", file=sys.stderr)
        return 2

    text = raw_p.read_text(encoding="utf-8").strip()
    if text.startswith("["):
        parsed_list = json.loads(text)
    else:
        parsed_list = []
        for line in text.splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            parsed_list.append(
                obj["parsed_json"] if isinstance(obj, dict) and "parsed_json" in obj else obj
            )

    allowed_quotes_by_item = {
        item.evaluation_item_id: collect_allowed_source_quotes_for_item(
            item, gt[item.qid], corpus_chunks
        )
        for item in inv.scoreable_items
    }

    report = validate_judge_batch_56(
        parsed_list,
        eligible_items=inv.scoreable_items,
        schema=schema,
        expected_metadata_ref=args.batch_id,
        allowed_source_quotes_by_item=allowed_quotes_by_item,
    )
    print(
        json.dumps(
            {
                "is_valid": report.is_valid,
                "response_count": len(parsed_list),
                "verbatim_source_quote_validation_active": True,
                "error_count": len(report.errors),
                "errors": list(report.errors),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if report.is_valid else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SiagaBanjir AI Judge Runner & Offline Dry-Run Validator."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. dry-run
    p_dry = sub.add_parser(
        "dry-run",
        help="Validasi offline 60->56+4 & bangun request blind tanpa API call.",
    )
    p_dry.add_argument("--blind-packet", default=str(DEFAULT_BLIND_PACKET))
    p_dry.add_argument(
        "--from-raw-logs",
        action="store_true",
        help="Bangun blind packet bersih di memori dari raw_baseline & raw_rag tanpa menyentuh mapping lama.",
    )
    p_dry.add_argument("--raw-baseline", default=str(DEFAULT_RAW_BASELINE))
    p_dry.add_argument("--raw-rag", default=str(DEFAULT_RAW_RAG))
    p_dry.add_argument("--seed", type=int, default=20261216)
    p_dry.add_argument("--ground-truth", default=str(DEFAULT_GROUND_TRUTH))
    p_dry.add_argument("--corpus-chunks", default=str(DEFAULT_CORPUS_CHUNKS))
    p_dry.add_argument("--corpus-manifest", default=str(DEFAULT_CORPUS_MANIFEST))
    p_dry.add_argument("--protocol", default=str(DEFAULT_PROTOCOL))
    p_dry.add_argument("--schema", default=str(DEFAULT_SCHEMA))
    p_dry.add_argument("--batch-id", default="dry_run_offline_v1_candidate")
    p_dry.add_argument("--output-metadata", default=None)
    p_dry.set_defaults(func=_cmd_dry_run)

    # 2. prepare-blind-input
    p_prep = sub.add_parser(
        "prepare-blind-input",
        help="Bangun berkas blind input 60 record bersih & mapping terpisah baru di path terpisah.",
    )
    p_prep.add_argument("--raw-baseline", default=str(DEFAULT_RAW_BASELINE))
    p_prep.add_argument("--raw-rag", default=str(DEFAULT_RAW_RAG))
    p_prep.add_argument("--ground-truth", default=str(DEFAULT_GROUND_TRUTH))
    p_prep.add_argument("--output-dir", required=True)
    p_prep.add_argument(
        "--mapping-output",
        required=True,
        help="Path berkas JSON mapping A/B (wajib di luar --output-dir dan di luar direktori terlindungi).",
    )
    p_prep.add_argument("--seed", type=int, default=None)
    p_prep.set_defaults(func=_cmd_prepare_blind_input)

    # 3. score
    p_score = sub.add_parser(
        "score",
        help="Jalankan blind AI Judge pada 56 item valid (hanya diizinkan bila PROTOCOL_METADATA berstatus FROZEN).",
    )
    p_score.add_argument("--provider", default="groq", choices=("groq", "gemini"))
    p_score.add_argument(
        "--model-id",
        default=None,
        help=f"Model ID Judge (default Groq: {DEFAULT_GROQ_MODEL_ID}; Gemini: gemini-3.8-flash).",
    )
    p_score.add_argument("--blind-packet", required=True)
    p_score.add_argument("--output-dir", required=True)
    p_score.add_argument("--batch-id", required=True)
    p_score.add_argument("--ground-truth", default=str(DEFAULT_GROUND_TRUTH))
    p_score.add_argument("--corpus-chunks", default=str(DEFAULT_CORPUS_CHUNKS))
    p_score.add_argument("--corpus-manifest", default=str(DEFAULT_CORPUS_MANIFEST))
    p_score.add_argument("--protocol", default=str(DEFAULT_PROTOCOL))
    p_score.add_argument("--schema", default=str(DEFAULT_SCHEMA))
    p_score.add_argument("--env-file", default=".env")
    p_score.add_argument(
        "--reasoning-effort",
        default=DEFAULT_GROQ_REASONING_EFFORT,
        choices=ALLOWED_GROQ_REASONING_EFFORTS,
        help="Reasoning effort untuk Groq Chat Completions (default: medium; include_reasoning selalu false).",
    )
    p_score.add_argument(
        "--thinking-level",
        default=DEFAULT_GEMINI_THINKING_LEVEL,
        choices=ALLOWED_GEMINI_THINKING_LEVELS,
        help="Thinking level untuk Gemini Interactions API (default: medium).",
    )
    p_score.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Sampling temperature (dilarang untuk Groq/Gemini Judge; biarkan None).",
    )
    p_score.add_argument(
        "--max-output-tokens",
        type=int,
        default=None,
        help="Batas token output/completion (default: 8192).",
    )
    p_score.add_argument(
        "--timeout-sec",
        type=int,
        default=None,
        help="HTTP timeout per request dalam detik (default Groq: 180, Gemini: 300; sequential concurrency=1).",
    )
    p_score.add_argument("--max-retries", type=int, default=2)
    p_score.add_argument(
        "--resume",
        action="store_true",
        help="Lanjutkan batch dari judge_checkpoint.json & raw_judge_responses.jsonl hanya untuk item yang belum valid.",
    )
    p_score.add_argument("--allow-packet-field-stripping", action="store_true")
    p_score.set_defaults(func=_cmd_score)

    # 4. validate-raw
    p_val = sub.add_parser(
        "validate-raw",
        help="Validasi berkas raw Judge responses terhadap skema judge_scoring_batch_56 & kutipan korpus.",
    )
    p_val.add_argument("--raw-responses", required=True)
    p_val.add_argument("--blind-packet", default=str(DEFAULT_BLIND_PACKET))
    p_val.add_argument("--ground-truth", default=str(DEFAULT_GROUND_TRUTH))
    p_val.add_argument("--corpus-chunks", default=str(DEFAULT_CORPUS_CHUNKS))
    p_val.add_argument("--corpus-manifest", default=str(DEFAULT_CORPUS_MANIFEST))
    p_val.add_argument("--schema", default=str(DEFAULT_SCHEMA))
    p_val.add_argument("--batch-id", default=None)
    p_val.set_defaults(func=_cmd_validate_raw)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
