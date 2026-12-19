"""Tests untuk korpus WF-018 (`chunks.jsonl`, `corpus_manifest.json`, `scripts/build_corpus.py`)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts import build_corpus
from scripts.build_corpus import build_chunks_and_manifest
from src.config import load_config
from src.llm.client import LLMProviderAdapter
from src.pipeline.chat_service import ChatService
from src.retrieval.retriever import BM25CorpusRetriever
from src.schemas import ChatRequest


class _MockGroundingTransport:
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text

    def __call__(
        self,
        provider: str,
        model: str,
        messages: list[dict[str, str]],
        parameters: dict[str, Any],
    ) -> str:
        return self.reply_text


class TestCorpusWF018(unittest.TestCase):
    @staticmethod
    def _cli_build_result(corpus_version: str, corpus_status: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        chunks = [
            {
                "chunk_id": "TEST-CHUNK-001",
                "corpus_version": corpus_version,
                "text": "A deterministic CLI filesystem fixture.",
                "metadata": {"source_id": "TEST-SOURCE"},
            }
        ]
        manifest = {
            "corpus_version": corpus_version,
            "corpus_status": corpus_status,
            "chunks_file": "data/processed/chunks.jsonl",
            "chunks_sha256": "test-sha256",
            "total_active_sources": 1,
            "total_excluded_sources": 0,
            "total_chunks": 1,
        }
        return chunks, manifest

    def test_reproducibility_and_disk_consistency(self) -> None:
        chunks_a, manifest_a = build_chunks_and_manifest()
        chunks_b, manifest_b = build_chunks_and_manifest()
        self.assertEqual(chunks_a, chunks_b)
        self.assertEqual(manifest_a["chunks_sha256"], manifest_b["chunks_sha256"])

        disk_manifest = json.loads(Path("data/processed/corpus_manifest.json").read_text(encoding="utf-8"))
        disk_chunks_bytes = Path("data/processed/chunks.jsonl").read_bytes()
        disk_chunks_sha = hashlib.sha256(disk_chunks_bytes).hexdigest()

        self.assertEqual(disk_manifest["chunks_sha256"], manifest_a["chunks_sha256"])
        self.assertEqual(disk_chunks_sha, disk_manifest["chunks_sha256"])
        self.assertEqual(disk_manifest["corpus_version"], "corpus_v1.0-frozen")
        self.assertEqual(manifest_a["corpus_version"], "corpus_v1.0-frozen")
        self.assertEqual(disk_manifest["corpus_status"], "frozen")
        self.assertEqual(disk_manifest["total_active_sources"], 8)
        self.assertEqual(disk_manifest["total_excluded_sources"], 12)

        disk_chunks = [
            json.loads(line)
            for line in disk_chunks_bytes.decode("utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(disk_chunks), 54)
        self.assertEqual(len(disk_chunks), disk_manifest["total_chunks"])
        self.assertEqual(len(chunks_a), 54)
        self.assertEqual(manifest_a["total_chunks"], 54)
        self.assertEqual(manifest_a["active_chunk_count"], 54)
        self.assertEqual(disk_manifest["active_chunk_count"], 54)
        self.assertEqual(disk_chunks, chunks_a)

        disk_counts: dict[str, int] = {}
        for chunk in disk_chunks:
            source_id = chunk["metadata"]["source_id"]
            disk_counts[source_id] = disk_counts.get(source_id, 0) + 1
        self.assertEqual(disk_manifest["per_source_chunk_counts"], disk_counts)
        self.assertEqual(manifest_a["per_source_chunk_counts"], disk_counts)
        self.assertEqual(
            {"SRC-EDU-001_p081_c01", "SRC-EDU-002_p000_c04"}
            & {chunk["chunk_id"] for chunk in disk_chunks},
            set(),
        )

    def test_no_restricted_temporal_or_rejected_leakage(self) -> None:
        manifest = json.loads(Path("data/processed/corpus_manifest.json").read_text(encoding="utf-8"))
        active_ids = {s["source_id"] for s in manifest["sources"]}
        excluded_ids = {s["source_id"] for s in manifest["excluded_sources"]}
        forbidden_ids = {
            "SRC-EDU-004",
            "SRC-EDU-006",
            "SRC-EDU-008d",
            "SRC-EDU-008e",
            "SRC-EDU-008f",
            "SRC-EDU-009",
            "SRC-TAB-001",
            "SRC-TAB-002",
            "SRC-TAB-003",
            "SRC-TAB-004",
            "SRC-TAB-005",
            "SRC-TAB-006",
        }
        self.assertEqual(active_ids & forbidden_ids, set())
        self.assertTrue(forbidden_ids.issubset(excluded_ids))

        for line in Path("data/processed/chunks.jsonl").read_text(encoding="utf-8").splitlines():
            obj = json.loads(line)
            sid = obj["metadata"]["source_id"]
            self.assertIn(sid, active_ids)
            self.assertNotIn(sid, forbidden_ids)
            self.assertNotIn("mie instant,", obj["text"])
            self.assertNotIn("Gunakan tongkat atau sejenisnya", obj["text"])
            self.assertNotIn("Matikan alat listrik dan lepas gas.", obj["text"])
            self.assertNotIn("utm_source=", obj["text"])

    def test_retriever_and_chat_service_compatibility_offline(self) -> None:
        retriever = BM25CorpusRetriever(
            "data/processed/corpus_manifest.json",
            "data/processed/chunks.jsonl",
            top_k=4,
            min_score=0.30,
        )
        res = retriever.retrieve("Apa saja isi Tas Siaga Bencana untuk menghadapi banjir?")
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.corpus_version, "corpus_v1.0-frozen")
        self.assertTrue(any(c.metadata.get("source_id") == "SRC-EDU-001" for c in res.chunks))
        self.assertTrue(all(bool(c.format_citation()) for c in res.chunks))

        cfg = load_config(env_file=None, environ={"PRIMARY_MODEL": "gemini-test", "GEMINI_API_KEY": "test_key_placeholder_12345"})
        adapter = LLMProviderAdapter(
            cfg,
            transport=_MockGroundingTransport("Siapkan air minum, makanan tahan lama, P3K, senter, dan dokumen penting [SUMBER 1]."),
        )
        service = ChatService(config=cfg, llm_adapter=adapter, retriever=retriever)
        resp = service.handle_request(
            ChatRequest(
                request_id="wf018-compat-01",
                user_query="Apa saja isi Tas Siaga Bencana untuk menghadapi banjir?",
                mode="rag",
                run_context="experiment",
                allow_fallback=False,
            )
        )
        self.assertEqual(resp.outcome_type, "answered_grounded")
        self.assertEqual(resp.corpus_version, "corpus_v1.0-frozen")
        self.assertEqual(resp.citation_anomalies, [])
        self.assertEqual(len(resp.citations), 1)
        self.assertIn("BNPB (2018)", resp.citations[0])

    def test_cli_defaults_preserve_baseline_arguments_and_output_paths(self) -> None:
        chunks, manifest = self._cli_build_result("corpus_v1.0-frozen", "frozen")
        with (
            patch.object(build_corpus, "build_chunks_and_manifest", return_value=(chunks, manifest)) as build_mock,
            patch.object(Path, "mkdir", autospec=True) as mkdir_mock,
            patch.object(Path, "write_bytes", autospec=True) as write_mock,
        ):
            result = build_corpus.main([])

        self.assertEqual(result, 0)
        build_mock.assert_called_once_with(
            cleaned_dir=Path("data/processed/cleaned"),
            extracted_dir=Path("data/processed/extracted"),
            raw_root=Path("."),
            corpus_version="corpus_v1.0-frozen",
            corpus_status="frozen",
        )
        self.assertEqual(
            [call.args[0] for call in write_mock.call_args_list],
            [Path("data/processed/chunks.jsonl"), Path("data/processed/corpus_manifest.json")],
        )
        self.assertEqual(manifest["chunks_file"], "data/processed/chunks.jsonl")
        self.assertEqual(mkdir_mock.call_count, 2)

    def test_build_function_applies_candidate_metadata_consistently(self) -> None:
        chunks, manifest = build_chunks_and_manifest(
            corpus_version="corpus_v1.1",
            corpus_status="candidate",
        )

        self.assertEqual(len(chunks), 54)
        self.assertTrue(all(chunk["corpus_version"] == "corpus_v1.1" for chunk in chunks))
        self.assertTrue(all(source["corpus_version"] == "corpus_v1.1" for source in manifest["sources"]))
        self.assertEqual(manifest["corpus_version"], "corpus_v1.1")
        self.assertEqual(manifest["corpus_status"], "candidate")

    def test_candidate_cli_configuration_and_relative_manifest_path(self) -> None:
        cleaned = "data/processed/candidates/corpus_v1.1/input/cleaned/"
        extracted = "data/processed/candidates/corpus_v1.1/input/extracted/"
        out_chunks = "data/processed/candidates/corpus_v1.1/chunks.jsonl"
        out_manifest = "data/processed/candidates/corpus_v1.1/corpus_manifest.json"
        chunks, manifest = self._cli_build_result("corpus_v1.1", "candidate")

        with patch.object(build_corpus, "build_chunks_and_manifest", return_value=(chunks, manifest)) as build_mock:
            result = build_corpus.main(
                [
                    "--cleaned-dir", cleaned,
                    "--extracted-dir", extracted,
                    "--corpus-version", "corpus_v1.1",
                    "--corpus-status", "candidate",
                    "--out-chunks", out_chunks,
                    "--out-manifest", out_manifest,
                    "--check-only",
                ]
            )

        self.assertEqual(result, 0)
        build_mock.assert_called_once_with(
            cleaned_dir=Path(cleaned),
            extracted_dir=Path(extracted),
            raw_root=Path("."),
            corpus_version="corpus_v1.1",
            corpus_status="candidate",
        )
        self.assertEqual(manifest["corpus_version"], "corpus_v1.1")
        self.assertEqual(manifest["corpus_status"], "candidate")
        self.assertEqual(manifest["chunks_file"], out_chunks)
        self.assertFalse(os.path.isabs(manifest["chunks_file"]))
        self.assertNotIn("\\", manifest["chunks_file"])

    def test_candidate_build_rejects_each_baseline_output_before_building(self) -> None:
        baseline_chunks = build_corpus.PROJECT_ROOT / "data/processed/chunks.jsonl"
        baseline_manifest = build_corpus.PROJECT_ROOT / "data/processed/corpus_manifest.json"
        before = {
            baseline_chunks: baseline_chunks.read_bytes(),
            baseline_manifest: baseline_manifest.read_bytes(),
        }
        cases = (
            ("--out-chunks", baseline_chunks, "--out-manifest", Path("data/processed/candidates/guard/manifest.json")),
            ("--out-chunks", Path("data/processed/candidates/guard/chunks.jsonl"), "--out-manifest", baseline_manifest),
        )

        for chunk_flag, chunk_path, manifest_flag, manifest_path in cases:
            with self.subTest(baseline_target=chunk_flag if chunk_path == baseline_chunks else manifest_flag):
                with (
                    patch.object(build_corpus, "build_chunks_and_manifest") as build_mock,
                    patch.object(Path, "mkdir", autospec=True) as mkdir_mock,
                    patch.object(Path, "write_bytes", autospec=True) as write_mock,
                ):
                    with self.assertRaises(SystemExit) as raised:
                        build_corpus.main(
                            [
                                "--corpus-version", "corpus_v1.1",
                                "--corpus-status", "candidate",
                                chunk_flag, str(chunk_path),
                                manifest_flag, str(manifest_path),
                            ]
                        )
                self.assertEqual(raised.exception.code, 2)
                build_mock.assert_not_called()
                mkdir_mock.assert_not_called()
                write_mock.assert_not_called()

        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_candidate_check_only_does_not_create_paths_or_write_outputs(self) -> None:
        with tempfile.TemporaryDirectory(dir=build_corpus.PROJECT_ROOT) as temp_dir:
            root = Path(temp_dir) / "not-created"
            cleaned = root / "input" / "cleaned"
            extracted = root / "input" / "extracted"
            out_chunks = root / "chunks.jsonl"
            out_manifest = root / "corpus_manifest.json"
            chunks, manifest = self._cli_build_result("corpus_v1.1", "candidate")

            with (
                patch.object(build_corpus, "build_chunks_and_manifest", return_value=(chunks, manifest)) as build_mock,
                patch.object(Path, "mkdir", autospec=True) as mkdir_mock,
                patch.object(Path, "write_bytes", autospec=True) as write_mock,
            ):
                result = build_corpus.main(
                    [
                        "--cleaned-dir", str(cleaned),
                        "--extracted-dir", str(extracted),
                        "--corpus-version", "corpus_v1.1",
                        "--corpus-status", "candidate",
                        "--out-chunks", str(out_chunks),
                        "--out-manifest", str(out_manifest),
                        "--check-only",
                    ]
                )

            self.assertEqual(result, 0)
            build_mock.assert_called_once()
            self.assertFalse(root.exists())
            mkdir_mock.assert_not_called()
            write_mock.assert_not_called()

    def test_candidate_outputs_are_isolated_from_baseline(self) -> None:
        baseline_chunks = build_corpus.PROJECT_ROOT / "data/processed/chunks.jsonl"
        baseline_manifest = build_corpus.PROJECT_ROOT / "data/processed/corpus_manifest.json"
        baseline_before = {
            baseline_chunks: baseline_chunks.read_bytes(),
            baseline_manifest: baseline_manifest.read_bytes(),
        }

        with tempfile.TemporaryDirectory(dir=build_corpus.PROJECT_ROOT) as temp_dir:
            out_dir = Path(temp_dir) / "candidate-output"
            out_chunks = out_dir / "chunks.jsonl"
            out_manifest = out_dir / "corpus_manifest.json"

            def candidate_build(**kwargs: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                self.assertEqual(kwargs["corpus_version"], "corpus_v1.1")
                self.assertEqual(kwargs["corpus_status"], "candidate")
                return self._cli_build_result(kwargs["corpus_version"], kwargs["corpus_status"])

            with patch.object(build_corpus, "build_chunks_and_manifest", side_effect=candidate_build):
                result = build_corpus.main(
                    [
                        "--corpus-version", "corpus_v1.1",
                        "--corpus-status", "candidate",
                        "--out-chunks", str(out_chunks),
                        "--out-manifest", str(out_manifest),
                    ]
                )

            self.assertEqual(result, 0)
            self.assertTrue(out_chunks.is_file())
            self.assertTrue(out_manifest.is_file())
            self.assertEqual(
                {path.relative_to(Path(temp_dir)) for path in Path(temp_dir).rglob("*") if path.is_file()},
                {Path("candidate-output/chunks.jsonl"), Path("candidate-output/corpus_manifest.json")},
            )
            saved_manifest = json.loads(out_manifest.read_text(encoding="utf-8"))
            saved_chunks = [json.loads(line) for line in out_chunks.read_text(encoding="utf-8").splitlines()]
            expected_chunks_path = os.path.relpath(out_chunks.resolve(), start=build_corpus.PROJECT_ROOT).replace(os.sep, "/")
            self.assertEqual(saved_manifest["corpus_version"], "corpus_v1.1")
            self.assertEqual(saved_manifest["corpus_status"], "candidate")
            self.assertEqual(saved_manifest["chunks_file"], expected_chunks_path)
            self.assertFalse(os.path.isabs(saved_manifest["chunks_file"]))
            self.assertNotIn("\\", saved_manifest["chunks_file"])
            self.assertTrue(all(chunk["corpus_version"] == "corpus_v1.1" for chunk in saved_chunks))

        self.assertEqual({path: path.read_bytes() for path in baseline_before}, baseline_before)


if __name__ == "__main__":
    unittest.main()
