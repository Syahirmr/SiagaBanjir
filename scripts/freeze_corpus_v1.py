import hashlib
import json
import pathlib
import re

# 1. Perbaiki parser sitasi di src/pipeline/chat_service.py agar mendukung [SUMBER 1, SUMBER 2]
chat_path = pathlib.Path("src/pipeline/chat_service.py")
chat_src = chat_path.read_text(encoding="utf-8")

old_regex = '_CITATION_MARKER_RE = re.compile(r"\\[SUMBER\\s+(\\d+)\\]", re.IGNORECASE)'
new_regex = (
    '_CITATION_MARKER_RE = re.compile(\n'
    '    r"\\[SUMBER\\s+(\\d+(?:\\s*(?:,|dan|&)\\s*(?:SUMBER\\s+)?\\d+)*)\\]",\n'
    '    re.IGNORECASE,\n'
    ')'
)

old_loop = """    for match in _CITATION_MARKER_RE.finditer(answer_text or ""):
        num = int(match.group(1))
        if 1 <= num <= len(retrieved_chunks):
            if num not in seen_indices:
                seen_indices.add(num)
                citations_returned.append(retrieved_chunks[num - 1].format_citation())
        else:
            marker = f"[SUMBER {num}]"
            if marker not in anomalies:
                anomalies.append(marker)"""

new_loop = """    for match in _CITATION_MARKER_RE.finditer(answer_text or ""):
        for num_str in re.findall(r"\\d+", match.group(1)):
            num = int(num_str)
            if 1 <= num <= len(retrieved_chunks):
                if num not in seen_indices:
                    seen_indices.add(num)
                    citations_returned.append(retrieved_chunks[num - 1].format_citation())
            else:
                marker = f"[SUMBER {num}]"
                if marker not in anomalies:
                    anomalies.append(marker)"""

assert old_regex in chat_src, "Regex sitasi lama tidak ditemukan"
assert old_loop in chat_src, "Loop verifikasi sitasi lama tidak ditemukan"
chat_path.write_text(
    chat_src.replace(old_regex, new_regex).replace(old_loop, new_loop),
    encoding="utf-8",
)

# 2. Tambah bentuk pasif/morfologi pada _BILINGUAL_SYNONYMS di src/retrieval/retriever.py
ret_path = pathlib.Path("src/retrieval/retriever.py")
ret_src = ret_path.read_text(encoding="utf-8")
target_syn = '"mencampur": ("mix",),'
replacement_syn = (
    '"mencampur": ("mix",),\n'
    '    "dicampur": ("mix",),\n'
    '    "tercampur": ("mix",),\n'
    '    "pascabanjir": ("flood", "floodwater", "after", "cleanup"),'
)
if '"dicampur":' not in ret_src:
    assert target_syn in ret_src, "Anchor sinonim tidak ditemukan"
    ret_path.write_text(ret_src.replace(target_syn, replacement_syn), encoding="utf-8")

# 3. Kunci corpus_v1.0-frozen (54 chunk) & perbarui SHA-256 di corpus_manifest.json
chunks_path = pathlib.Path("data/processed/chunks.jsonl")
raw_lines = [l for l in chunks_path.read_text(encoding="utf-8").splitlines() if l.strip()]
frozen_lines = []
for line in raw_lines:
    obj = json.loads(line)
    obj["corpus_version"] = "corpus_v1.0-frozen"
    frozen_lines.append(json.dumps(obj, ensure_ascii=False))

chunks_bytes = ("\n".join(frozen_lines) + "\n").encode("utf-8")
chunks_path.write_bytes(chunks_bytes)
new_sha = hashlib.sha256(chunks_bytes).hexdigest()

manifest_path = pathlib.Path("data/processed/corpus_manifest.json")
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
manifest["corpus_version"] = "corpus_v1.0-frozen"
manifest["active_chunk_count"] = len(frozen_lines)
manifest["chunks_sha256"] = new_sha
manifest["freeze_signoff"] = {
    "status": "FROZEN",
    "evidence_min_score": 0.30,
    "audit_summary": "52 PASS, 2 FIX (SRC-EDU-005 boundary), 2 DROP (SRC-EDU-001_p081_c01, SRC-EDU-002_p000_c04)",
}
manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

print(f"[OK] Corpus dikunci ke 'corpus_v1.0-frozen' ({len(frozen_lines)} chunk, sha256={new_sha[:16]}...)")