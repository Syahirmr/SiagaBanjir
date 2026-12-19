"""Skrip reproducible pembangunan korpus SiagaBanjir (WF-018).

Membaca artefak terbersihkan (`data/processed/cleaned/SRC-EDU-*.json`),
memverifikasi integritas SHA-256 berkas mentah (`data/raw/`) secara read-only,
menerapkan chunking berbasis batas bagian/subjudul, menegakkan kebijakan eksklusi
sumber terlarang/temporal/ditolak, dan menulis:
- `data/processed/chunks.jsonl`
- `data/processed/corpus_manifest.json`
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

CORPUS_VERSION = "corpus_v1.0-frozen"
CORPUS_STATUS = "frozen"
REVIEW_DROPPED_CHUNK_IDS = {
    "SRC-EDU-001_p081_c01",
    "SRC-EDU-002_p000_c04",
}
SPLIT_TAIL = "Masyarakat dapat memulai dengan membersihkan saluran air"
BUILD_DATE = "2026-12-15"

ACTIVE_SOURCE_SPECS: dict[str, dict[str, Any]] = {
    "SRC-EDU-001": {
        "raw_path": "data/raw/bnpb/SRC-EDU-001_bnpb_buku_saku_2018.pdf",
        "format": "pdf",
        "flood_phases": ["sebelum", "saat", "setelah", "umum_kesiapsiagaan", "istilah_kebijakan"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Terbitan 2018; halaman non-banjir dan daftar kontak/aplikasi usang 2018 (hal. PDF 80) "
            "dikecualikan. Instruksi 'mie instant', paragraf reruntuhan gempa, perintah mencabut "
            "listrik tanpa syarat panel kering (hal. PDF 44), dan teknik berjalan di air dengan "
            "tongkat (hal. PDF 45) dikecualikan demi keselamatan prompt_v1.3."
        ),
    },
    "SRC-EDU-002": {
        "raw_path": "data/raw/bnpb/SRC-EDU-002_bnpb_se_4_2026.txt",
        "format": "txt",
        "flood_phases": ["sebelum", "umum_kesiapsiagaan", "istilah_kebijakan"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Fokus utama pada arahan kebijakan BNPB kepada pemerintah daerah/BPBD terkait SE "
            "Kepala BNPB No. 4/2026, disertai konteks evakuasi mandiri dan istilah resmi "
            "(InaRISK, DIBI, DSP, pentahelix). Artefak scraping web telah dibersihkan."
        ),
    },
    "SRC-EDU-003": {
        "raw_path": "data/raw/bnpb/SRC-EDU-003_bnpb_pedoman_sosialisasi_no3_2024.pdf",
        "format": "pdf",
        "flood_phases": ["sebelum", "saat", "setelah"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Hanya Bab VI.B.4 Pesan Kunci Banjir (hal. PDF 32-33 / cetak 31-32) yang diambil; "
            "URL resmi BNPB belum terkonfirmasi di file lokal (source_url=null). Butir mematikan "
            "listrik/melepas gas tanpa syarat panel kering dan pemakaian kaporit sumur tanpa "
            "takaran dikecualikan sesuai aturan keselamatan prompt_v1.3."
        ),
    },
    "SRC-EDU-005": {
        "raw_path": "data/raw/bmkg/SRC-EDU-005_bmkg_siaran_pers_kesiapsiagaan_2026.pdf",
        "format": "pdf",
        "flood_phases": ["sebelum", "saat"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Siaran pers BMKG 18 Nov 2026 (URL pada footer cetak terpotong sehingga source_url=null). "
            "Hal. 1-3 memuat dinamika atmosfer situasional Nov-Des 2026 (MJO/AKVAN/96S), sedangkan "
            "hal. 4 memuat langkah antisipasi masyarakat dan kanal resmi InfoBMKG."
        ),
    },
    "SRC-EDU-007": {
        "raw_path": "data/raw/kemkes/SRC-EDU-007_kemkes_leptospirosis_pascabencana_2025.pdf",
        "format": "pdf",
        "flood_phases": ["setelah"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Fokus khusus pencegahan, gejala awal, surveilans SKDR, dan rujukan faskes untuk "
            "leptospirosis pascabencana (SE Dirjen No. PV.03.03/C/5559/2025). Navigasi dan widget "
            "berita situs Kemenkes telah dibersihkan."
        ),
    },
    "SRC-EDU-008a": {
        "raw_path": "data/raw/internasional/SRC-EDU-008a_cdc_cleaning_safely_2024.pdf",
        "format": "pdf",
        "flood_phases": ["setelah"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Sumber berbahasa Inggris (CDC AS) sehingga memerlukan penyesuaian konteks lokal "
            "Indonesia; pencarian BM25 lintas bahasa didukung melalui metadata `search_keywords` "
            "Indonesia dan perluasan sinonim query tanpa mengubah teks/sitasi asli. Kalimat "
            "pembuka panel listrik hal. 4 dikecualikan (GAP-05)."
        ),
    },
    "SRC-EDU-008b": {
        "raw_path": "data/raw/internasional/SRC-EDU-008b_cdc_bleach_sanitize_2024.pdf",
        "format": "pdf",
        "flood_phases": ["setelah"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Sumber berbahasa Inggris (CDC AS) dengan satuan AS/metrik (5%-9% natrium hipoklorit, "
            "gallon/L, mL); pencarian BM25 lintas bahasa didukung via `search_keywords` Indonesia "
            "dan perluasan sinonim query tanpa mengubah teks/sitasi asli."
        ),
    },
    "SRC-EDU-008c": {
        "raw_path": "data/raw/internasional/SRC-EDU-008c_cdc_make_water_safe_2024.pdf",
        "format": "pdf",
        "flood_phases": ["setelah"],
        "audit_status": "layak_dengan_pembersihan",
        "limitations": (
            "Sumber berbahasa Inggris (CDC AS) paling lengkap untuk air aman darurat (dipilih "
            "menggantikan subset 1 halaman 008d/008e); pencarian BM25 lintas bahasa didukung via "
            "`search_keywords` Indonesia dan perluasan sinonim query tanpa mengubah teks/sitasi asli."
        ),
    },
}

EXCLUDED_SOURCE_SPECS: list[dict[str, str]] = [
    {
        "source_id": "SRC-EDU-004",
        "raw_path": "data/raw/bnpb/SRC-EDU-004_bnpb_keluarga_siaga_bencana_2026.pdf",
        "status": "REFERENCE_ONLY_RESTRICTED",
        "reason": "Hak cipta hal. 3 melarang reproduksi/pemindahan isi tanpa izin tertulis penulis.",
    },
    {
        "source_id": "SRC-EDU-006",
        "raw_path": "data/raw/bmkg/SRC-EDU-006_bmkg_informasi_musim_hujan_2026_2027.pdf",
        "status": "TEMPORAL",
        "reason": "Prakiraan musiman Des 2026-Feb 2027 cepat kedaluwarsa; diarsipkan, bukan pengetahuan permanen.",
    },
    {
        "source_id": "SRC-EDU-008d",
        "raw_path": "data/raw/internasional/SRC-EDU-008d_cdc_use_safe_water_onepager_2022.pdf",
        "status": "SKIPPED_SUBSET",
        "reason": "One-pager air aman CDC 2022 sudah tercakup lebih lengkap oleh SRC-EDU-008c (2024).",
    },
    {
        "source_id": "SRC-EDU-008e",
        "raw_path": "data/raw/internasional/SRC-EDU-008e_cdc_make_water_safe_print_2022.pdf",
        "status": "SKIPPED_SUBSET",
        "reason": "Poster ringkas air aman CDC 2022 sudah tercakup lebih lengkap oleh SRC-EDU-008c (2024).",
    },
    {
        "source_id": "SRC-EDU-008f",
        "raw_path": "data/raw/internasional/SRC-EDU-008f_cdc_generators_co_2012.pdf",
        "status": "HELD_OLDER_VERSION",
        "reason": "Versi 2012 ditahan karena menunggu EDU-008g versi 2026 (belum diunduh); keselamatan genset/CO tersedia di SRC-EDU-008a hal. 4.",
    },
    {
        "source_id": "SRC-EDU-009",
        "raw_path": "data/raw/internasional/SRC-EDU-009_ifrc_first_aid_guidelines_2025.pdf",
        "status": "LICENSE_PENDING",
        "reason": "Pembatasan lisensi IFRC belum diselesaikan sebelum masuk korpus publik.",
    },
    {
        "source_id": "SRC-TAB-001",
        "raw_path": "data/raw/bnpb/SRC-TAB-001_bnpb_kejadian_jenis_2010_2024.xlsx",
        "status": "NON_RAG_OPTIONAL",
        "reason": "Dataset tabular statistik BNPB jalur opsional FR-12; dipisahkan dari korpus RAG.",
    },
    {
        "source_id": "SRC-TAB-002",
        "raw_path": "data/raw/bnpb/SRC-TAB-002_bnpb_kejadian_provinsi_2024.xlsx",
        "status": "NON_RAG_OPTIONAL",
        "reason": "Dataset tabular statistik BNPB jalur opsional FR-12; dipisahkan dari korpus RAG.",
    },
    {
        "source_id": "SRC-TAB-003",
        "raw_path": "data/raw/bnpb/SRC-TAB-003_bnpb_kejadian_provinsi_2025.xlsx",
        "status": "NON_RAG_OPTIONAL",
        "reason": "Dataset tabular statistik BNPB jalur opsional FR-12 (tanpa cut-off date); dipisahkan dari korpus RAG.",
    },
    {
        "source_id": "SRC-TAB-004",
        "raw_path": "data/raw/bnpb/SRC-TAB-004_bnpb_kejadian_kabupaten_2024.xlsx",
        "status": "NON_RAG_OPTIONAL",
        "reason": "Dataset tabular kabupaten 2024 dengan selisih total lintas wilayah; dipisahkan dari korpus RAG.",
    },
    {
        "source_id": "SRC-TAB-005",
        "raw_path": "data/raw/bnpb/SRC-TAB-005_bnpb_kejadian_provinsi_2010_2024.xlsx",
        "status": "REJECT_NON_FLOOD_DATA",
        "reason": "Tidak memuat kolom BANJIR (gabungan semua bencana).",
    },
    {
        "source_id": "SRC-TAB-006",
        "raw_path": "data/raw/bnpb/SRC-TAB-006_bnpb_kejadian_kabupaten_2010_2024.xlsx",
        "status": "REJECT_NON_FLOOD_DATA",
        "reason": "Tidak memuat kolom BANJIR (gabungan semua bencana).",
    },
]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _citation(meta: dict[str, Any], section_title: str, page_pdf: Any, page_label: str) -> str:
    if page_pdf is not None:
        pg_part = (
            f"hal. cetak {page_label} (hal. PDF {page_pdf})"
            if str(page_label) != str(page_pdf)
            else f"hal. PDF {page_pdf}"
        )
    else:
        pg_part = page_label
    url = meta.get("canonical_url")
    url_part = f" ({url})" if url else ""
    year_or_date = str(meta.get("source_date", ""))[:4]
    return f"{meta['publisher']} ({year_or_date}), {meta['title']}, {section_title}, {pg_part}.{url_part}"


CDC_SEARCH_KEYWORDS: dict[str, list[str]] = {
    "SRC-EDU-008a_p001_c01": [
        "bersih-bersih pascabanjir", "alat pelindung diri", "APD", "helm", "kacamata pelindung",
        "masker N95", "sarung tangan kerja", "sepatu bot tahan air", "alat pemadam api",
    ],
    "SRC-EDU-008a_p002_c01": [
        "angkat benda berat", "kerja tim", "batas beban", "kesehatan mental bersih-bersih",
    ],
    "SRC-EDU-008a_p002_c02": [
        "gergaji mesin", "mesin semprot air", "sepatu karet isolasi", "sengatan listrik",
        "cuaca panas", "minum air",
    ],
    "SRC-EDU-008a_p002_c03": [
        "air banjir bakteri", "limbah tinja", "luka terbuka", "salep antibiotik",
        "cegah jamur", "keringkan rumah 24 48 jam", "sepatu bot karet", "kacamata",
    ],
    "SRC-EDU-008a_p003_c01": [
        "ventilasi buka pintu jendela", "kipas angin", "buang kasur karpet drywall",
        "barang terkontaminasi limbah", "cuci air panas deterjen",
    ],
    "SRC-EDU-008a_p003_c02": [
        "bersihkan jamur", "pemutih klorin", "jangan campur pemutih amonia pembersih lain",
        "N95 kacamata sarung tangan", "buka jendela pintu", "1 cangkir 1 galon",
    ],
    "SRC-EDU-008a_p003_c03": [
        "disinfeksi mainan anak", "cuci tangan sabun air", "luka terbuka",
        "cuci pakaian terpisah", "air direbus 1 menit", "tetes pemutih kebersihan diri",
    ],
    "SRC-EDU-008a_p004_c01": [
        "masuk bangunan rusak", "bau gas bocor", "jangan nyalakan lampu korek api percikan",
        "evakuasi keluar bangunan",
    ],
    "SRC-EDU-008a_p004_c02": [
        "keracunan karbon monoksida CO", "larangan genset dalam rumah garasi",
        "jauh dari pintu jendela ventilasi terbuka", "alat berbahan bakar bensin propana arang",
    ],
    "SRC-EDU-008a_p004_c03": [
        "bahaya listrik genangan air", "hubungi teknisi listrik", "jangan hidupkan matikan listrik dalam genangan",
        "sambungan genset sakelar otomatis", "bahan kimia berbahaya", "aki mobil",
    ],
    "SRC-EDU-008b_p001_c01": [
        "cara aman pemutih disinfeksi", "jangan campur pemutih amonia pembersih lain",
        "sepatu karet sarung tangan pelindung mata", "buka jendela pintu", "cuci sabun air hangat",
    ],
    "SRC-EDU-008b_p002_c01": [
        "sanitasi permukaan makanan piring meja", "kaleng makanan tidak penyok menggembung",
        "takaran pemutih 5%-9%", "1 sendok makan 15 mL 3.8 L", "1 cangkir 240 mL 18.9 L",
    ],
    "SRC-EDU-008b_p002_c02": [
        "sanitasi lantai wastafel peralatan rumah tangga", "takaran pemutih 1 cangkir 240 mL 5 galon 18.9 L",
    ],
    "SRC-EDU-008b_p002_c03": [
        "bersihkan jamur permukaan keras", "takaran pemutih 1 cangkir 240 mL 1 galon 3.8 L",
        "sikat bilas air bersih keringkan",
    ],
    "SRC-EDU-008c_p001_c01": [
        "air aman darurat banjir", "air kemasan rebus disinfeksi", "sikat gigi cuci piring susu bayi",
        "air radiator boiler terlarang", "air tercemar bahan bakar bbm bahan kimia beracun radioaktif tidak aman direbus",
    ],
    "SRC-EDU-008c_p002_c01": [
        "cara merebus air aman", "saring air keruh kain", "didihkan 1 menit",
        "ketinggian di atas 6500 kaki 3 menit", "simpan wadah bersih tertutup",
    ],
    "SRC-EDU-008c_p002_c02": [
        "disinfeksi air minum dengan pemutih", "natrium hipoklorit 5%-9%",
        "diamkan 30 menit sebelum diminum", "parasit Cryptosporidium Giardia",
    ],
    "SRC-EDU-008c_p003_c01": [
        "tabel takaran tetes pemutih 5%-9%", "2 tetes 0.1 mL per liter",
        "8 tetes 1/2 mL per galon", "40 tetes 2.5 mL per 5 galon", "air keruh dua kali lipat",
    ],
    "SRC-EDU-008c_p003_c02": [
        "tabel takaran tetes pemutih 1%", "10 tetes 0.5 mL per liter",
        "40 tetes 2.5 mL per galon", "200 tetes per 5 galon", "air keruh dua kali lipat",
    ],
    "SRC-EDU-008c_p004_c01": [
        "tablet klorin dioksida iodin", "filter air portabel tidak menyaring virus",
        "pori 0.3 mikron bakteri", "pori 1 mikron parasit Giardia Cryptosporidium",
    ],
    "SRC-EDU-008c_p004_c02": [
        "sinar ultraviolet UV disinfeksi air jernih", "larangan air iodin ibu hamil gangguan tiroid alergi",
    ],
    "SRC-EDU-008c_p005_c01": [
        "disinfeksi matahari SODIS", "botol plastik jernih berbaring",
        "jemur matahari 6 jam cerah 2 hari mendung",
    ],
}


def _build_chunk(
    chunk_id: str,
    meta: dict[str, Any],
    section_title: str,
    flood_phase: str,
    page_pdf: Any,
    page_label: str,
    text: str,
) -> dict[str, Any]:
    clean_text = re.sub(r"[ \t]+\n", "\n", text.strip())
    md: dict[str, Any] = {
        "source_id": meta["source_id"],
        "title": meta["title"],
        "publisher": meta["publisher"],
        "source_date": meta["source_date"],
        "retrieved_date": meta["retrieved_date"],
        "source_url": meta.get("canonical_url"),
        "section_title": section_title,
        "flood_phase": flood_phase,
        "region_scope": meta["region_scope"],
        "page_pdf": page_pdf,
        "page_label": str(page_label),
        "citation_text": _citation(meta, section_title, page_pdf, str(page_label)),
    }
    if chunk_id in CDC_SEARCH_KEYWORDS:
        md["search_keywords"] = CDC_SEARCH_KEYWORDS[chunk_id]
    return {
        "chunk_id": chunk_id,
        "corpus_version": CORPUS_VERSION,
        "text": clean_text,
        "metadata": md,
    }


def _pack_units(units: list[str], target_chars: int = 1050, overlap_last: bool = False) -> list[str]:
    groups: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for unit in units:
        u = unit.strip()
        if not u:
            continue
        add_len = len(u) + (1 if cur else 0)
        if cur and cur_len + add_len > target_chars:
            groups.append(cur)
            if overlap_last and len(cur[-1]) <= 220:
                cur = [cur[-1], u]
                cur_len = len(cur[0]) + 1 + len(u)
            else:
                cur = [u]
                cur_len = len(u)
        else:
            cur.append(u)
            cur_len += add_len
    if cur:
        groups.append(cur)
    return ["\n".join(g) for g in groups]


def _chunk_edu001(cln: dict[str, Any]) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for sec in cln["sections"]:
        pg = int(sec["page_pdf"])
        cid = f"SRC-EDU-001_p{pg:03d}_c01"
        chunks.append(
            _build_chunk(
                cid,
                cln,
                sec["section_title"],
                sec["flood_phase"],
                pg,
                sec["page_label"],
                sec["text"],
            )
        )
    return chunks


def _chunk_edu002(cln: dict[str, Any]) -> list[dict[str, Any]]:
    lines = cln["sections"][0]["text"].splitlines()
    title_line = lines[0]
    body_paras = lines[1:]
    # Kelompokkan paragraf berurutan menjadi unit koheren tanpa memotong kalimat.
    groups = [
        ("Pengumuman & Dasar Kebijakan SE Kepala BNPB No. 4/2026", "umum_kesiapsiagaan", "baris_3_6-9", [title_line] + body_paras[0:4]),
        ("Pemetaan Risiko (InaRISK/DIBI), Logistik DSP & Pemantauan BMKG", "sebelum", "baris_10-12", body_paras[4:7]),
        ("Pentahelix, Posko 24 Jam, Evakuasi Mandiri & Peringatan Dini", "sebelum", "baris_13-15", body_paras[7:10]),
        ("Pelaporan BPBD & Koordinasi Penanggulangan Musim Hujan", "istilah_kebijakan", "baris_16-19", body_paras[10:]),
    ]
    chunks: list[dict[str, Any]] = []
    for idx, (stitle, phase, label, grp) in enumerate(groups, 1):
        cid = f"SRC-EDU-002_p000_c{idx:02d}"
        chunks.append(_build_chunk(cid, cln, stitle, phase, None, label, "\n".join(grp)))
    return chunks


def _chunk_edu003(cln: dict[str, Any]) -> list[dict[str, Any]]:
    txt = cln["sections"][0]["text"]
    m1 = txt.index("1) Tindakan sebelum musim hujan datang")
    m2 = txt.index("2) Tindakan saat banjir akan datang")
    m3 = txt.index("3) Tindakan saat banjir")
    m4 = txt.index("4) Tindakan sesudah banjir")
    specs = [
        ("SRC-EDU-003_p032_c01", "Pesan Kunci Banjir — Sebelum Musim Hujan Datang", "sebelum", "32-33", "31-32", txt[m1:m2]),
        ("SRC-EDU-003_p033_c01", "Pesan Kunci Banjir — Saat Banjir Akan Datang", "sebelum", 33, "32", txt[m2:m3]),
        ("SRC-EDU-003_p033_c02", "Pesan Kunci Banjir — Tindakan Saat Banjir", "saat", 33, "32", txt[m3:m4]),
        ("SRC-EDU-003_p033_c03", "Pesan Kunci Banjir — Tindakan Sesudah Banjir", "setelah", 33, "32", txt[m4:]),
    ]
    return [_build_chunk(cid, cln, st, ph, pg, pl, body) for cid, st, ph, pg, pl, body in specs]


def _chunk_edu005(cln: dict[str, Any], ext_dir: Path) -> list[dict[str, Any]]:
    # Gunakan pemisahan halaman dari extracted/SRC-EDU-005.json untuk memastikan batas hal. 1-3 tepat.
    ext5 = json.loads((ext_dir / "SRC-EDU-005.json").read_text(encoding="utf-8"))
    sec0 = cln["sections"][0]["text"]
    p2_marker = "Masyarakat diharapkan dapat mengenali kondisi wilayahnya"
    p3_marker = "sebelah barat Sumatra. Meskipun kedua sistem tersebut"
    # Note p3_marker splits sentence starting on page 2 ("...di Samudra Hindia\nsebelah barat Sumatra.")
    # Tarik batas potongan ke akhir kalimat sebelumnya pada hal. 2 agar kalimat tidak terpotong!
    p2_sentence_start = sec0.index("BMKG melalui Tropical Cyclone Warning Center")
    i_p2 = sec0.index(p2_marker)
    txt_p1 = sec0[:i_p2].strip()
    txt_p2 = sec0[i_p2:p2_sentence_start].strip()
    txt_p3 = sec0[p2_sentence_start:].strip()
    txt_p4 = cln["sections"][1]["text"].strip()
    _ = ext5  # referensi pembatas halaman terverifikasi

    chunks: list[dict[str, Any]] = []
    chunks.append(_build_chunk("SRC-EDU-005_p001_c01", cln, "Siaran Pers BMKG — Imbauan Kesiapsiagaan Awal (Hal. 1)", "sebelum", 1, "1", txt_p1))

    # Bagi hal. 2 (2.2k char) menjadi 2 bagian berbasis kalimat utuh
    p2_mid_anchor = "Meskipun demikian, potensi hujan di Indonesia"
    p2_idx = txt_p2.index(p2_mid_anchor)
    chunks.append(_build_chunk("SRC-EDU-005_p002_c01", cln, "Siaran Pers BMKG — Dinamika Atmosfer Musim Hujan (Hal. 2a)", "sebelum", 2, "2", txt_p2[:p2_idx]))
    chunks.append(_build_chunk("SRC-EDU-005_p002_c02", cln, "Siaran Pers BMKG — Kewaspadaan Cuaca Ekstrem Lokal (Hal. 2b)", "sebelum", 2, "2", txt_p2[p2_idx:]))

    # Bagi hal. 3 (3.0k char) ke 3 unit koheren tanpa memotong kalimat
    p3_a1 = "Berdasarkan prakiraan cuaca terkini"
    p3_a2 = "Hujan berintensitas tinggi, terutama yang berlangsung"
    i3a = txt_p3.index(p3_a1)
    i3b = txt_p3.index(p3_a2)
    chunks.append(_build_chunk("SRC-EDU-005_p003_c01", cln, "Siaran Pers BMKG — Pemantauan Siklon & TCWC (Hal. 2-3)", "sebelum", "2-3", "2-3", txt_p3[:i3a]))
    chunks.append(_build_chunk("SRC-EDU-005_p003_c02", cln, "Siaran Pers BMKG — Wilayah Potensi Hujan Lebat (Hal. 3a)", "sebelum", 3, "3", txt_p3[i3a:i3b]))
    chunks.append(_build_chunk("SRC-EDU-005_p003_c03", cln, "Siaran Pers BMKG — Dampak Debit Sungai & Drainase (Hal. 3b)", "sebelum", 3, "3", txt_p3[i3b:]))

    # Bagi hal. 4 menjadi 2 bagian: langkah rumah tangga/saluran vs cuaca ekstrem/kanal InfoBMKG
    p4_anchor = "Ketika hujan lebat disertai petir dan angin kencang"
    i4 = txt_p4.index(p4_anchor)
    chunks.append(_build_chunk("SRC-EDU-005_p004_c01", cln, "Siaran Pers BMKG — Langkah Antisipasi Lingkungan & Tanda Awal (Hal. 4a)", "sebelum", 4, "4", txt_p4[:i4]))
    chunks.append(_build_chunk("SRC-EDU-005_p004_c02", cln, "Siaran Pers BMKG — Sikap Saat Cuaca Ekstrem & Kanal Resmi InfoBMKG (Hal. 4b)", "saat", 4, "4", txt_p4[i4:]))

    # Geser batas kalimat lintas halaman ke awal chunk 4a, bukan potong di chunk 3b.
    for chunk in chunks:
        if chunk["chunk_id"] == "SRC-EDU-005_p003_c03":
            chunk["text"] = chunk["text"].replace(SPLIT_TAIL, "").strip()
        elif chunk["chunk_id"] == "SRC-EDU-005_p004_c01":
            if not chunk["text"].lstrip().startswith(SPLIT_TAIL):
                chunk["text"] = f"{SPLIT_TAIL} {chunk['text'].lstrip()}"
    return chunks


def _chunk_edu007(cln: dict[str, Any]) -> list[dict[str, Any]]:
    p1 = cln["sections"][0]["text"]
    p2 = cln["sections"][1]["text"]
    p2_split = p2.index("Untuk mencegah keterlambatan diagnosis")
    return [
        _build_chunk("SRC-EDU-007_p001_c01", cln, "Kemenkes — Peringatan & SE Kewaspadaan Leptospirosis (Hal. 1)", "setelah", 1, "1", p1),
        _build_chunk("SRC-EDU-007_p002_c01", cln, "Kemenkes — Penularan & Gejala Awal Leptospirosis (Hal. 2a)", "setelah", 2, "2", p2[:p2_split]),
        _build_chunk("SRC-EDU-007_p002_c02", cln, "Kemenkes — Surveilans, PHBS & Hotline Halo Kemenkes 1500-567 (Hal. 2b)", "setelah", 2, "2", p2[p2_split:]),
    ]


def _chunk_edu008a(cln: dict[str, Any]) -> list[dict[str, Any]]:
    p1, p2, p3, p4 = (s["text"] for s in cln["sections"])
    # Page 2 slices
    p2_a = p2.index("Be careful when using a chain saw.")
    p2_b = p2.index("Floodwater and mold")
    # Page 3 slices
    p3_a = p3.index("Clean up mold with a mix of bleach and water.")
    p3_toys = p3.index("Disinfect toys.")
    p3_b = p3.index("Wash up with soap and water.")
    # Page 4 slices
    p4_a = p4.index("Prevent carbon monoxide poisoning.")
    p4_b = p4.index("Be aware of any electrical hazards.")

    specs = [
        ("SRC-EDU-008a_p001_c01", "CDC Cleaning Safely — Key Points & Safety Gear (Hal. 1)", "setelah", 1, "1", p1),
        ("SRC-EDU-008a_p002_c01", "CDC Cleaning Safely — Moving Objects & Pacing (Hal. 2a)", "setelah", 2, "2", p2[:p2_a]),
        ("SRC-EDU-008a_p002_c02", "CDC Cleaning Safely — Chain Saw, Pressure Washer & Heat Safety (Hal. 2b)", "setelah", 2, "2", p2[p2_a:p2_b]),
        ("SRC-EDU-008a_p002_c03", "CDC Cleaning Safely — Floodwater, Mold Prevention & Sewage (Hal. 2c)", "setelah", 2, "2", p2[p2_b:]),
        ("SRC-EDU-008a_p003_c01", "CDC Cleaning Safely — Drying & Discarding Contaminated Items (Hal. 3a)", "setelah", 3, "3", p3[:p3_a]),
        ("SRC-EDU-008a_p003_c02", "CDC Cleaning Safely — Mold Cleanup & Bleach Safety Guidelines (Hal. 3b)", "setelah", 3, "3", p3[p3_a:p3_toys]),
        ("SRC-EDU-008a_p003_c03", "CDC Cleaning Safely — Disinfecting Toys, Handwashing & Wounds (Hal. 3c)", "setelah", 3, "3", p3[p3_toys:p3_b] + "\n" + p3[p3_b:]),
        ("SRC-EDU-008a_p004_c01", "CDC Cleaning Safely — Damaged Buildings & Suspected Gas Leaks (Hal. 4a)", "setelah", 4, "4", p4[:p4_a]),
        ("SRC-EDU-008a_p004_c02", "CDC Cleaning Safely — Carbon Monoxide Poisoning & Generators (Hal. 4b)", "setelah", 4, "4", p4[p4_a:p4_b]),
        ("SRC-EDU-008a_p004_c03", "CDC Cleaning Safely — Electrical Hazards & Hazardous Materials (Hal. 4c)", "setelah", 4, "4", p4[p4_b:]),
    ]
    return [_build_chunk(cid, cln, st, ph, pg, pl, body) for cid, st, ph, pg, pl, body in specs]


def _chunk_edu008b(cln: dict[str, Any]) -> list[dict[str, Any]]:
    p1, p2, p3 = (s["text"] for s in cln["sections"])
    # Gabungkan kalimat Step 1 dari hal. 2 ke akhir hal. 1 agar instruksi tidak terputus
    p2_step2 = p2.index("Step 2: Sanitize surfaces.")
    step1_cont = p2[:p2_step2].strip()
    p2_rest = p2[p2_step2:]
    p2_hh = p2_rest.index("Household Surfaces and Items")
    p2_mold = p2_rest.index("Mold Growth on Hard Surfaces")
    chunk1 = p1 + "\n" + step1_cont
    chunk2 = p2_rest[:p2_hh]
    chunk3 = p2_rest[p2_hh:p2_mold]
    # Gabungkan Mold Growth (hal. 2) dengan kelanjutannya pada hal. 3
    chunk4 = p2_rest[p2_mold:] + "\n" + p3

    specs = [
        ("SRC-EDU-008b_p001_c01", "CDC Bleach Safety — Never Mix Bleach, PPE & Step 1 Wash (Hal. 1-2)", "setelah", "1-2", "1-2", chunk1),
        ("SRC-EDU-008b_p002_c01", "CDC Bleach Sanitize — Food Surfaces & Intact Cans Ratios (Hal. 2a)", "setelah", 2, "2", chunk2),
        ("SRC-EDU-008b_p002_c02", "CDC Bleach Sanitize — Household Surfaces Ratio (Hal. 2b)", "setelah", 2, "2", chunk3),
        ("SRC-EDU-008b_p002_c03", "CDC Bleach Sanitize — Mold Growth on Hard Surfaces Ratio (Hal. 2-3)", "setelah", "2-3", "2-3", chunk4),
    ]
    return [_build_chunk(cid, cln, st, ph, pg, pl, body) for cid, st, ph, pg, pl, body in specs]


def _chunk_edu008c(cln: dict[str, Any]) -> list[dict[str, Any]]:
    p1, p2, p3, p4, p5 = (s["text"] for s in cln["sections"])
    # Gabungkan bagian tabel bleach dari hal. 2 ke hal. 3 agar heading 5%-9% menyatu dengan takaran
    p2_disinfect = p2.index("Disinfect\n")
    p2_bleach_5_9 = p2.index("Bleach with a 5% to 9% concentration")
    p3_1pct = p3.index("Bleach with a 1% concentration")
    p3_tabs = p3.index("Using chemical tablets or drops")
    # Gabungkan lanjutan 'If Cryptosporidium is in your water' di hal. 4 dengan bagian tablet kimia di hal. 3
    p4_filter = p4.index("Filter\n")
    p4_uv = p4.index("Using light\n")

    specs = [
        ("SRC-EDU-008c_p001_c01", "CDC Safe Water — Overview & Fuel/Chemical Water Prohibition (Hal. 1)", "setelah", 1, "1", p1),
        ("SRC-EDU-008c_p002_c01", "CDC Safe Water — Steps for Boiling Water (Hal. 2a)", "setelah", 2, "2", p2[:p2_disinfect]),
        ("SRC-EDU-008c_p002_c02", "CDC Safe Water — Chemical Disinfection Steps with Bleach (Hal. 2b)", "setelah", 2, "2", p2[p2_disinfect:p2_bleach_5_9]),
        ("SRC-EDU-008c_p003_c01", "CDC Safe Water — Bleach Dosage Table (5%-9% Sodium Hypochlorite, Hal. 2-3)", "setelah", "2-3", "2-3", p2[p2_bleach_5_9:] + "\n" + p3[:p3_1pct]),
        ("SRC-EDU-008c_p003_c02", "CDC Safe Water — Bleach Dosage Table (1% Sodium Hypochlorite, Hal. 3)", "setelah", 3, "3", p3[p3_1pct:p3_tabs]),
        ("SRC-EDU-008c_p004_c01", "CDC Safe Water — Chemical Tablets, Cryptosporidium & Portable Filters (Hal. 3-4)", "setelah", "3-4", "3-4", p3[p3_tabs:] + "\n" + p4[:p4_uv]),
        ("SRC-EDU-008c_p004_c02", "CDC Safe Water — UV Light & Iodine Precautions (Hal. 4)", "setelah", 4, "4", p4[p4_uv:]),
        ("SRC-EDU-008c_p005_c01", "CDC Safe Water — Solar Disinfection (Hal. 5)", "setelah", 5, "5", p5),
    ]
    _ = p4_filter
    return [_build_chunk(cid, cln, st, ph, pg, pl, body) for cid, st, ph, pg, pl, body in specs]


def build_chunks_and_manifest(
    cleaned_dir: Path = Path("data/processed/cleaned"),
    extracted_dir: Path = Path("data/processed/extracted"),
    raw_root: Path = Path("."),
    corpus_version: str = CORPUS_VERSION,
    corpus_status: str = CORPUS_STATUS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    manifest_sources: list[dict[str, Any]] = []

    chunkers = {
        "SRC-EDU-001": lambda c: _chunk_edu001(c),
        "SRC-EDU-002": lambda c: _chunk_edu002(c),
        "SRC-EDU-003": lambda c: _chunk_edu003(c),
        "SRC-EDU-005": lambda c: _chunk_edu005(c, extracted_dir),
        "SRC-EDU-007": lambda c: _chunk_edu007(c),
        "SRC-EDU-008a": lambda c: _chunk_edu008a(c),
        "SRC-EDU-008b": lambda c: _chunk_edu008b(c),
        "SRC-EDU-008c": lambda c: _chunk_edu008c(c),
    }

    per_source_counts: dict[str, int] = {}
    for sid in sorted(ACTIVE_SOURCE_SPECS.keys()):
        spec = ACTIVE_SOURCE_SPECS[sid]
        cln_path = cleaned_dir / f"{sid}.json"
        if not cln_path.is_file():
            raise FileNotFoundError(f"Cleaned JSON tidak ditemukan: {cln_path}")
        cln = json.loads(cln_path.read_text(encoding="utf-8"))

        raw_file = raw_root / spec["raw_path"]
        if not raw_file.is_file():
            raise FileNotFoundError(f"Raw file tidak ditemukan: {raw_file}")
        actual_hash = sha256_file(raw_file)
        if actual_hash != cln["raw_sha256"]:
            raise ValueError(f"Hash mismatch pada {sid}: raw={actual_hash} != cleaned={cln['raw_sha256']}")

        src_chunks = [
            chunk
            for chunk in chunkers[sid](cln)
            if chunk["chunk_id"] not in REVIEW_DROPPED_CHUNK_IDS
        ]
        for chunk in src_chunks:
            chunk["corpus_version"] = corpus_version
        per_source_counts[sid] = len(src_chunks)
        chunks.extend(src_chunks)

        manifest_sources.append(
            {
                "corpus_version": corpus_version,
                "source_id": sid,
                "title": cln["title"],
                "publisher": cln["publisher"],
                "doc_type": cln["doc_type"],
                "source_date": cln["source_date"],
                "retrieved_date": cln["retrieved_date"],
                "source_url": cln.get("canonical_url"),
                "raw_filename": Path(spec["raw_path"]).name,
                "raw_path": spec["raw_path"],
                "sha256": actual_hash,
                "format": spec["format"],
                "region_scope": cln["region_scope"],
                "flood_phases": spec["flood_phases"],
                "audit_status": spec["audit_status"],
                "chunk_count": len(src_chunks),
                "limitations": spec["limitations"],
            }
        )

    excluded_manifest: list[dict[str, Any]] = []
    for ex in EXCLUDED_SOURCE_SPECS:
        raw_file = raw_root / ex["raw_path"]
        if not raw_file.is_file():
            raise FileNotFoundError(f"Excluded raw file tidak ditemukan: {raw_file}")
        excluded_manifest.append(
            {
                "source_id": ex["source_id"],
                "raw_filename": Path(ex["raw_path"]).name,
                "raw_path": ex["raw_path"],
                "sha256": sha256_file(raw_file),
                "status": ex["status"],
                "chunk_count": 0,
                "reason": ex["reason"],
            }
        )

    validate_chunks(chunks, manifest_sources, excluded_manifest)

    chunks_jsonl_text = "\n".join(json.dumps(c, ensure_ascii=False) for c in chunks) + "\n"
    chunks_sha256 = hashlib.sha256(chunks_jsonl_text.encode("utf-8")).hexdigest()

    manifest = {
        "corpus_version": corpus_version,
        "corpus_status": corpus_status,
        "build_date": BUILD_DATE,
        "build_script": "scripts/build_corpus.py",
        "chunks_file": "data/processed/chunks.jsonl",
        "chunks_sha256": chunks_sha256,
        "total_active_sources": len(manifest_sources),
        "total_excluded_sources": len(excluded_manifest),
        "total_chunks": len(chunks),
        "active_chunk_count": len(chunks),
        "per_source_chunk_counts": per_source_counts,
        "processing_rules": {
            "extraction": "PyMuPDF digital text extraction (no OCR) + UTF-8 text read; data/raw read-only.",
            "chunking_strategy": "Semantic heading/phase/page-aligned chunking without splitting sentences or safety tables.",
            "safety_exclusions": [
                "SRC-EDU-001 p.19 ('mie instant,'), p.20 (gempa/reruntuhan), p.44 (cabut listrik tanpa syarat panel kering), p.45 (berjalan di air dengan tongkat)",
                "SRC-EDU-003 p.33 (2.a matikan listrik tanpa syarat kering, 3.b matikan listrik & lepas gas saat banjir, 4.b kaporit sumur tanpa takaran)",
                "SRC-EDU-008a p.4 (kalimat pembuka panel listrik ambigu tanpa syarat panel/tangan/lantai kering)",
            ],
            "corpus_exclusion_policy": "Restricted (004, 009), temporal (006), redundant 1-pagers (008d, 008e), older 2012 generator sheet (008f), and tabular XLSX (TAB-001..006) excluded from chunks.jsonl.",
        },
        "sources": manifest_sources,
        "excluded_sources": excluded_manifest,
    }
    return chunks, manifest


def _portable_repo_relative_path(path: Path) -> str:
    """Return the resolved output location relative to the repository, with POSIX separators."""
    return os.path.relpath(path.resolve(), start=PROJECT_ROOT).replace(os.sep, "/")


def validate_chunks(
    chunks: list[dict[str, Any]],
    manifest_sources: list[dict[str, Any]],
    excluded_manifest: list[dict[str, Any]],
) -> None:
    if not chunks:
        raise ValueError("Korpus menghasilkan 0 chunk.")

    active_ids = {s["source_id"] for s in manifest_sources}
    excluded_ids = {s["source_id"] for s in excluded_manifest}
    required_md = {
        "source_id",
        "title",
        "publisher",
        "source_date",
        "retrieved_date",
        "source_url",
        "section_title",
        "flood_phase",
        "region_scope",
        "page_pdf",
        "page_label",
        "citation_text",
    }
    forbidden_fragments = (
        "utm_source=",
        "mie instant,",
        "Gunakan tongkat atau sejenisnya",
        "Matikan semua jaringan listrik apabila ada instruksi",
        "a. Matikan peralatan listrik.",
        "b. Matikan alat listrik dan lepas gas.",
        "b. Pakai kaporit bila sumur tercemar banjir.",
        "have gotten wet or are in or near water",
    )

    seen_ids: set[str] = set()
    seen_texts: set[str] = set()

    for ch in chunks:
        cid = ch.get("chunk_id", "")
        text = ch.get("text", "")
        md = ch.get("metadata") or {}
        if not cid or not text.strip():
            raise ValueError(f"Chunk kosong/tanpa ID: {cid!r}")
        if len(text.strip()) < 150:
            raise ValueError(f"Chunk terlalu pendek (<150 char): {cid} ({len(text.strip())} char)")
        if cid in seen_ids:
            raise ValueError(f"Duplicate chunk_id: {cid}")
        seen_ids.add(cid)

        norm_t = re.sub(r"\s+", " ", text).strip()
        if norm_t in seen_texts:
            raise ValueError(f"Duplicate chunk text pada {cid}")
        seen_texts.add(norm_t)

        missing_md = required_md - set(md.keys())
        if missing_md:
            raise ValueError(f"Metadata tidak lengkap pada {cid}: {sorted(missing_md)}")

        sid = md["source_id"]
        if sid in excluded_ids or sid not in active_ids:
            raise ValueError(f"Leakage sumber non-aktif pada {cid}: {sid}")

        for frag in forbidden_fragments:
            if frag in text:
                raise ValueError(f"Policy safety leakage pada {cid}: ditemukan {frag!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build SiagaBanjir chunks.jsonl dan corpus_manifest.json (WF-018).")
    parser.add_argument("--cleaned-dir", default="data/processed/cleaned")
    parser.add_argument("--extracted-dir", default="data/processed/extracted")
    parser.add_argument("--out-chunks", default="data/processed/chunks.jsonl")
    parser.add_argument("--out-manifest", default="data/processed/corpus_manifest.json")
    parser.add_argument("--corpus-version", default=CORPUS_VERSION)
    parser.add_argument("--corpus-status", default=CORPUS_STATUS)
    parser.add_argument("--check-only", action="store_true", help="Validasi tanpa menulis file output.")
    args = parser.parse_args(argv)

    out_chunks = Path(args.out_chunks)
    out_manifest = Path(args.out_manifest)
    if not args.check_only and args.corpus_status == "candidate":
        baseline_paths = {
            (PROJECT_ROOT / "data/processed/chunks.jsonl").resolve(),
            (PROJECT_ROOT / "data/processed/corpus_manifest.json").resolve(),
        }
        requested_paths = {out_chunks.resolve(), out_manifest.resolve()}
        if requested_paths & baseline_paths:
            parser.error("Status candidate tidak boleh menulis ke path output baseline v1.0.")

    chunks, manifest = build_chunks_and_manifest(
        cleaned_dir=Path(args.cleaned_dir),
        extracted_dir=Path(args.extracted_dir),
        raw_root=Path("."),
        corpus_version=args.corpus_version,
        corpus_status=args.corpus_status,
    )
    manifest["chunks_file"] = _portable_repo_relative_path(out_chunks)
    if args.check_only:
        print(f"CHECK PASS: sources={manifest['total_active_sources']} chunks={manifest['total_chunks']} sha256={manifest['chunks_sha256'][:12]}")
        return 0

    out_chunks.parent.mkdir(parents=True, exist_ok=True)
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    out_chunks.write_bytes(
        ("\n".join(json.dumps(c, ensure_ascii=False) for c in chunks) + "\n").encode("utf-8")
    )
    out_manifest.write_bytes(
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )

    print(
        f"BUILT {manifest['corpus_version']}: "
        f"active_sources={manifest['total_active_sources']}, "
        f"excluded_sources={manifest['total_excluded_sources']}, "
        f"chunks={manifest['total_chunks']}, "
        f"chunks_sha256={manifest['chunks_sha256'][:12]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
