"""CLI Executable Post-Processor AI Judge SiagaBanjir (Normalizer, Validator, & Aggregator).

Hanya boleh dijalankan SETELAH `raw_judge_responses.jsonl` tersimpan utuh di disk.
Membuka berkas mapping A/B terpisah, menerapkan `NOT_APPLICABLE_BASELINE_NO_CITATION`
hanya pada jawaban Baseline tanpa sitasi, menghitung ulang `overall_status`,
memvalidasi `postprocessed_rating_record`, serta menulis agregasi & laporan Markdown
tanpa pernah memodifikasi berkas raw Judge responses.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.judge.runner import run_judge_postprocess

DEFAULT_RUN_DIR = Path("data/eval/eval_30_corpus_v1.1_20261216_network_retry")
DEFAULT_GROUND_TRUTH = DEFAULT_RUN_DIR / "ground_truth_points_v1.0-frozen.json"
DEFAULT_SCHEMA = Path("docs/AI_JUDGE_OUTPUT_SCHEMA.json")
DEFAULT_PROTOCOL = Path("docs/AI_JUDGE_PROTOCOL.md")


def _is_same_or_inside(target: Path, protected_root: Path) -> bool:
    t = target.resolve()
    p = protected_root.resolve()
    return t == p or t.is_relative_to(p)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Post-processor normalisasi & agregasi AI Judge SiagaBanjir."
    )
    parser.add_argument(
        "--raw-responses",
        required=True,
        help="Path berkas raw_judge_responses.jsonl yang telah disimpan sebelumnya.",
    )
    parser.add_argument(
        "--blind-packet",
        required=True,
        help="Path inventaris blind packet 60 record.",
    )
    parser.add_argument(
        "--mapping",
        required=True,
        help="Path berkas pemetaan A/B terpisah (dibuka hanya pada tahap ini).",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Direktori output untuk normalized ratings, manifest 60, & laporan agregasi.",
    )
    parser.add_argument(
        "--ground-truth",
        default=str(DEFAULT_GROUND_TRUTH),
        help="Path ground_truth_points_v1.0-frozen.json.",
    )
    parser.add_argument(
        "--schema",
        default=str(DEFAULT_SCHEMA),
        help="Path docs/AI_JUDGE_OUTPUT_SCHEMA.json.",
    )
    parser.add_argument(
        "--protocol",
        default=str(DEFAULT_PROTOCOL),
        help="Path docs/AI_JUDGE_PROTOCOL.md untuk pembacaan PROTOCOL_METADATA.",
    )
    parser.add_argument(
        "--metadata",
        default=None,
        help="Opsional: path judge_execution_metadata.json untuk membuat salinan metadata postprocess.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    out_dir = Path(args.output_dir)
    if _is_same_or_inside(out_dir, DEFAULT_RUN_DIR):
        print(
            f"Menolak menulis output pada atau di dalam direktori artefak terlindungi: "
            f"{DEFAULT_RUN_DIR} (target: {out_dir}).",
            file=sys.stderr,
        )
        return 2

    result = run_judge_postprocess(
        raw_responses_path=args.raw_responses,
        blind_packet_path=args.blind_packet,
        ground_truth_path=args.ground_truth,
        mapping_path=args.mapping,
        output_dir=out_dir,
        schema_path=args.schema,
        protocol_path=args.protocol,
        metadata_path=args.metadata,
    )

    print(
        json.dumps(
            {
                "status": "POSTPROCESS_COMPLETED",
                "raw_responses_sha256_unchanged": (
                    result.raw_responses_sha256_before
                    == result.raw_responses_sha256_after
                ),
                "raw_responses_sha256": result.raw_responses_sha256_after,
                "normalized_ratings_path": result.normalized_ratings_path.as_posix(),
                "normalized_ratings_sha256": result.normalized_ratings_sha256,
                "manifest_60_path": result.manifest_60_path.as_posix(),
                "aggregation_json_path": result.aggregation_json_path.as_posix(),
                "report_markdown_path": result.report_markdown_path.as_posix(),
                "resolved_aggregated_count": result.aggregation_summary[
                    "resolved_aggregated_count"
                ],
                "needs_review_hold_count": result.aggregation_summary[
                    "needs_review_hold_count"
                ],
                "not_scoreable_count": result.aggregation_summary[
                    "not_scoreable_generator_api_error_count"
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
