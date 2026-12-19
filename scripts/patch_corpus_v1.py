import json
import pathlib

chunks_path = pathlib.Path("data/processed/chunks.jsonl")
chunks = [
    json.loads(l)
    for l in chunks_path.read_text(encoding="utf-8").splitlines()
    if l.strip()
]

DROP_IDS = {"SRC-EDU-001_p081_c01", "SRC-EDU-002_p000_c04"}
SPLIT_TAIL = "Masyarakat dapat memulai dengan membersihkan saluran air"

patched = []
for c in chunks:
    cid = c["chunk_id"]
    if cid in DROP_IDS:
        continue
    if cid == "SRC-EDU-005_p003_c03":
        c["text"] = c["text"].replace(SPLIT_TAIL, "").strip()
    elif cid == "SRC-EDU-005_p004_c01":
        if not c["text"].lstrip().startswith("Masyarakat dapat memulai"):
            c["text"] = f"{SPLIT_TAIL} {c['text'].lstrip()}"
    patched.append(c)

chunks_path.write_text(
    "\n".join(json.dumps(c, ensure_ascii=False) for c in patched) + "\n",
    encoding="utf-8",
)

# Catat jejak drop ke corpus_manifest.json bila ada
manifest_path = pathlib.Path("data/processed/corpus_manifest.json")
if manifest_path.exists():
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["active_chunk_count"] = len(patched)
    manifest["dropped_chunks_review"] = [
        {"chunk_id": "SRC-EDU-001_p081_c01", "reason": "Daftar singkatan umum non-prosedural"},
        {"chunk_id": "SRC-EDU-002_p000_c04", "reason": "Boilerplate administratif & kontak humas"},
    ]
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

print(f"[OK] Patch selesai. Jumlah chunk aktif sekarang: {len(patched)} (dari {len(chunks)})")