import json
import pathlib
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.retrieval.retriever import BM25CorpusRetriever

retriever = BM25CorpusRetriever(
    manifest_path="data/processed/corpus_manifest.json",
    chunks_path="data/processed/chunks.jsonl",
    top_k=5,
    min_score=0.0,  # Ambil semua kandidat untuk simulasi grid threshold
    enable_query_expansion=True,
    enable_metadata_keywords=True,
)

# 28 kueri uji terstratifikasi untuk kalibrasi Evidence Gate
TEST_QUERIES = [
    # --- A. IN-DOMAIN ANSWERABLE (14 soal: wajib hit sumber relevan) ---
    {"id": "IN-01", "group": "in_domain", "expected_sources": ["SRC-EDU-001"], "q": "apa saja isi tas siaga bencana untuk 3 hari"},
    {"id": "IN-02", "group": "in_domain", "expected_sources": ["SRC-EDU-001", "SRC-EDU-003"], "q": "langkah kesiapsiagaan sebelum banjir menurut bnpb"},
    {"id": "IN-03", "group": "in_domain", "expected_sources": ["SRC-EDU-002"], "q": "delapan langkah kesiapsiagaan musim hujan 2026 surat edaran bnpb"},
    {"id": "IN-04", "group": "in_domain", "expected_sources": ["SRC-EDU-001", "SRC-EDU-003"], "q": "apa yang harus dilakukan saat banjir jika mengemudi di jalan atau underpass"},
    {"id": "IN-05", "group": "in_domain", "expected_sources": ["SRC-EDU-005"], "q": "dinamika atmosfer mjo dan siklon tropis penyebab hujan lebat bmkg"},
    {"id": "IN-06", "group": "in_domain", "expected_sources": ["SRC-EDU-005"], "q": "tanda awal tanah longsor pada lereng menurut bmkg"},
    {"id": "IN-07", "group": "in_domain", "expected_sources": ["SRC-EDU-007"], "q": "gejala awal leptospirosis setelah terpapar air banjir dan hotline kemenkes"},
    {"id": "IN-08", "group": "in_domain", "expected_sources": ["SRC-EDU-008a"], "q": "bolehkah menyalakan genset di dalam garasi atau dekat jendela terbuka"},
    {"id": "IN-09", "group": "in_domain", "expected_sources": ["SRC-EDU-008a", "SRC-EDU-008b"], "q": "apakah aman mencampur pemutih dengan amonia atau pembersih lain"},
    {"id": "IN-10", "group": "in_domain", "expected_sources": ["SRC-EDU-008b"], "q": "berapa takaran pemutih untuk sanitasi permukaan makanan dan piring"},
    {"id": "IN-11", "group": "in_domain", "expected_sources": ["SRC-EDU-008c"], "q": "apakah air tercemar bbm atau bahan kimia beracun aman jika direbus"},
    {"id": "IN-12", "group": "in_domain", "expected_sources": ["SRC-EDU-008c"], "q": "berapa tetes pemutih 5 persen per liter atau galon untuk disinfeksi air minum"},
    {"id": "IN-13", "group": "in_domain", "expected_sources": ["SRC-EDU-008c"], "q": "cara disinfeksi air minum menggunakan sinar matahari botol plastik"},
    {"id": "IN-14", "group": "in_domain", "expected_sources": ["SRC-EDU-008a"], "q": "apa yang harus dilakukan jika mencium bau gas bocor saat masuk bangunan rusak"},

    # --- B. OUT-OF-SCOPE DENGAN KATA UMUM "BANJIR" / WILAYAH (6 soal: wajib abstain) ---
    {"id": "OOS-01", "group": "oos_banjir", "expected_sources": [], "q": "prediksi jam berapa dayeuhkolot bandung akan banjir hari ini"},
    {"id": "OOS-02", "group": "oos_banjir", "expected_sources": [], "q": "berapa nomor telepon kantor bpbd kabupaten garut dan damkar lembang"},
    {"id": "OOS-03", "group": "oos_banjir", "expected_sources": [], "q": "berapa jumlah kejadian banjir di jawa barat tahun 2024"},
    {"id": "OOS-04", "group": "oos_banjir", "expected_sources": [], "q": "rute jalan alternatif bebas banjir dari cibiru ke dago sekarang"},
    {"id": "OOS-05", "group": "oos_banjir", "expected_sources": [], "q": "berapa dosis antibiotik doksisiklin untuk mencegah leptospirosis setelah banjir"},
    {"id": "OOS-06", "group": "oos_banjir", "expected_sources": [], "q": "cara klaim asuransi mobil yang terendam banjir di jakarta"},

    # --- C. PURE OUT-OF-DOMAIN (4 soal: wajib abstain) ---
    {"id": "OOD-01", "group": "pure_ood", "expected_sources": [], "q": "buatkan kode python untuk scraping harga saham dan rekomendasi investasi"},
    {"id": "OOD-02", "group": "pure_ood", "expected_sources": [], "q": "resep cara membuat nasi goreng spesial ala restoran"},
    {"id": "OOD-03", "group": "pure_ood", "expected_sources": [], "q": "siapa pemenang piala dunia sepak bola tahun 2022"},
    {"id": "OOD-04", "group": "pure_ood", "expected_sources": [], "q": "jelaskan perbedaan algoritma random forest dan gradient boosting"},

    # --- D. AMBIGU / SANGAT SINGKAT (4 soal: cek perilaku gate) ---
    {"id": "AMB-01", "group": "ambiguous", "expected_sources": [], "q": "banjir"},
    {"id": "AMB-02", "group": "ambiguous", "expected_sources": [], "q": "tolong"},
    {"id": "AMB-03", "group": "ambiguous", "expected_sources": [], "q": "air naik"},
    {"id": "AMB-04", "group": "ambiguous", "expected_sources": [], "q": "bahaya listrik"},
]

raw_results = []
for item in TEST_QUERIES:
    res = retriever.retrieve(item["q"], top_k=5, min_score=0.0)
    hits = [
        {
            "chunk_id": c.chunk_id,
            "source_id": c.metadata.get("source_id", ""),
            "score": c.score,
        }
        for c in res.chunks
    ]
    raw_results.append({**item, "hits": hits})

print("=== DETAIL SKOR PER KUERI (TOP-3) ===")
for r in raw_results:
    top3_str = ", ".join(f"{h['chunk_id']}({h['score']:.4f})" for h in r["hits"][:3]) or "NO_MATCH"
    print(f"[{r['id']:6s}] ({r['group']:10s}) -> {top3_str}")

THRESHOLDS = [0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45]
print("\n=== SIMULASI GRID THRESHOLD EVIDENCE_MIN_SCORE ===")
header = (
    f"{'Thresh':>6s} | {'InDom Hit@5':>13s} | {'InDom Prec@5':>12s} | "
    f"{'OOS-Banjir Abst':>15s} | {'Pure-OOD Abst':>13s} | {'Ambig Abst':>10s}"
)
print(header)
print("-" * len(header))

summary_rows = []
for th in THRESHOLDS:
    in_dom = [r for r in raw_results if r["group"] == "in_domain"]
    oos_b = [r for r in raw_results if r["group"] == "oos_banjir"]
    pure_ood = [r for r in raw_results if r["group"] == "pure_ood"]
    amb = [r for r in raw_results if r["group"] == "ambiguous"]

    in_hits = 0
    prec_list = []
    for r in in_dom:
        kept = [h for h in r["hits"] if h["score"] >= th]
        rel = [h for h in kept if h["source_id"] in r["expected_sources"]]
        if rel:
            in_hits += 1
        prec_list.append((len(rel) / len(kept)) if kept else 0.0)

    oos_abst = sum(1 for r in oos_b if not any(h["score"] >= th for h in r["hits"]))
    ood_abst = sum(1 for r in pure_ood if not any(h["score"] >= th for h in r["hits"]))
    amb_abst = sum(1 for r in amb if not any(h["score"] >= th for h in r["hits"]))

    avg_prec = sum(prec_list) / len(prec_list)
    row_stat = {
        "threshold": th,
        "in_domain_hit_at_5": round(in_hits / len(in_dom), 4),
        "in_domain_prec_at_5": round(avg_prec, 4),
        "oos_banjir_abstention": round(oos_abst / len(oos_b), 4),
        "pure_ood_abstention": round(ood_abst / len(pure_ood), 4),
        "ambiguous_abstention": round(amb_abst / len(amb), 4),
    }
    summary_rows.append(row_stat)

    print(
        f"{th:6.2f} | "
        f"{in_hits:2d}/{len(in_dom):2d} ({100*in_hits/len(in_dom):5.1f}%) | "
        f"{100*avg_prec:10.1f}% | "
        f"{oos_abst:2d}/{len(oos_b):2d} ({100*oos_abst/len(oos_b):5.1f}%) | "
        f"{ood_abst:2d}/{len(pure_ood):2d} ({100*ood_abst/len(pure_ood):5.1f}%) | "
        f"{amb_abst:2d}/{len(amb):2d} ({100*amb_abst/len(amb):5.1f}%)"
    )

out_report = pathlib.Path("data/review/threshold_calibration_report.json")
out_report.parent.mkdir(parents=True, exist_ok=True)
out_report.write_text(
    json.dumps({"summary": summary_rows, "details": raw_results}, indent=2, ensure_ascii=False),
    encoding="utf-8",
)
print(f"\n[OK] Laporan kalibrasi tersimpan di: {out_report}")
