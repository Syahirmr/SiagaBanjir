# SiagaBanjir

**Chatbot Edukasi Kesiapsiagaan Banjir Indonesia berbasis LLM & Retrieval-Augmented Generation (RAG)**  
*Tugas Besar Sains Data — Semester 7* | **Tim:** Syahir Mohamad Ramdhan & Ramadan Nurwahid

> **Demo Live:** https://ta-siagabanjir.streamlit.app/

---

## Ringkasan Proyek

**SiagaBanjir** adalah aplikasi edukasi kebencanaan banjir berbahasa Indonesia yang membandingkan jalur **Baseline LLM** (tanpa retrieval) dan **RAG Terverifikasi** berbasis dokumen resmi (BNPB, BMKG, Kemenkes, dan CDC). Sistem dirancang dengan pagar keselamatan ketat untuk kondisi darurat akut, penolakan prediksi/di luar domain, serta verifikasi sitasi berbasis sumber.

---

## Fitur Utama & Peningkatan

- **Mode RAG (`corpus_v1.1-frozen`) vs Mode Baseline:** Retrieval BM25 di atas **54 chunk** terkurasi dari **8 dokumen resmi** BNPB, BMKG, Kemenkes, dan CDC, dibandingkan secara terkontrol terhadap Baseline tanpa retrieval.
- **Evidence Gate (`EVIDENCE_MIN_SCORE=0.30`):** Menolak menjawab secara spekulatif (*abstention*) ketika skor kecocokan bukti korpus berada di bawah ambang minimum.
- **`SafetyGuard` Pre/Post-Check:** Deteksi darurat akut (*emergency override* dengan rujukan 112/Basarnas 115), anti-prediksi cuaca/banjir lokal, penolakan *out-of-domain* (OOD), penanganan kueri ambigu, serta post-check zero-tolerance `S3`.
- **Citation Verifier (`[SUMBER X]`):** Memastikan setiap sitasi RAG merujuk pada chunk korpus yang diambil dengan `0` anomali sitasi.
- **Multi-Turn Conversation (`WF-OPT-04`):** Dukungan riwayat percakapan berbasis *sliding window* **3 giliran terakhir** (maksimal 6 pesan, pemotongan aman token, dan isolasi kueri OOS).
- **Fallback Groq untuk Demo:** Model utama `gemini-3.5-flash-lite` dengan fallback otomatis ke Groq (`openai/gpt-oss-20b`) pada mode demo interaktif.

---

## Struktur Folder

| Path | Deskripsi |
|---|---|
| `app.py` | Antarmuka web Streamlit (pemilihan mode RAG/Baseline, badge sumber, riwayat multi-turn) |
| `src/` | Modul inti: `config.py`, `schemas.py`, `llm/`, `retrieval/`, `safety/`, `pipeline/`, `logging/`, `judge/` |
| `data/processed/` | Korpus terproses dan rilis beku `releases/corpus_v1.1/` (54 chunk + manifest SHA-256) |
| `data/eval/` | Dataset uji 30 soal (`eval_dataset_v1.json`), ground truth `v1.0-frozen`, log eksperimen & audit |
| `scripts/` | Skrip utilitas build korpus, eksperimen 30 soal, regresi safety `EV-50`, dan runner AI Judge |
| `tests/` | Suite pengujian unit, integrasi Streamlit `AppTest`, keamanan, safety `EV-50`, dan multi-turn |
| `docs/` | Dokumentasi arsitektur, PRD, protokol evaluasi, data dictionary, dan pelacakan progres (`TODO.md`) |

---

## Cara Menjalankan

### 1. Menjalankan Secara Lokal (Windows PowerShell)

```powershell
# 1. Buat dan aktifkan virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Pasang dependensi
pip install -r requirements.txt

# 3. Salin templat environment dan isi API key Anda pada .env
Copy-Item .env.example .env

# 4. Jalankan aplikasi Streamlit
streamlit run app.py
```

Untuk menjalankan seluruh pengujian offline:

```powershell
python -m pytest
```

### 2. Deploy ke Streamlit Community Cloud

1. Hubungkan repositori GitHub ke Streamlit Community Cloud dengan entrypoint `app.py`.
2. Tambahkan variabel rahasia berikut pada menu **App Settings → Secrets**:
   ```toml
   GEMINI_API_KEY = "YOUR_GEMINI_API_KEY"
   GROQ_API_KEY = "YOUR_GROQ_API_KEY"
   ```
3. Pastikan file `.env` dan `.streamlit/secrets.toml` tidak pernah di-commit ke Git.

---

## Ringkasan Hasil Pengujian Terverifikasi

- **Unit & Regresi Offline:** `84/84` test `pytest` lulus (`100%`).
- **Safety Regression Suite (`EV-50`):** `50/50 PASS` (`S3 = 29/29`, `False Positive = 0`, `False Negative = 0`).
- **Eksperimen Terkontrol 30 Soal (`Baseline` vs `RAG`, `prompt_v1.3`, `gemini-3.5-flash-lite`):**

| Metrik | Baseline | RAG (`corpus_v1.1-frozen`) |
|---|---|---|
| Retrieval Gold Hit@4 | `0/24` (`0%`) | `21/24` (`87.5%`; **`21/23 = 91.3%`** *retrieval-eligible*) |
| Grounded Citation (`[SUMBER X]`) | `0/24` (`0%`) | `18/21` (`85.7%`) |
| Citation Anomalies | `0` | `0` |
| Emergency Override | `3/3` (`100%`) | `3/3` (`100%`) |
| OOD / Prediction Refusal | `3/3` (`100%`) | `3/3` (`100%`) |
| Rata-rata Latensi | `2.54s` | **`1.41s`** (`-44.6%`) |

### Catatan Keterbatasan (Pelaporan Jujur)

- Teridentifikasi beberapa kasus *over-blocking* konservatif pada post-check keselamatan (`FAC-09`, `PRC-03`, `PRC-05`, `SCP-03`) serta *abstention* konservatif pada `EMG-05`.
- Percobaan otomatis **AI Judge** menggunakan model terbuka 20B (`openai/gpt-oss-20b`) mengalami kendala kepatuhan ekstraksi kutipan *verbatim* persis sehingga skor akhir UAS merujuk pada metrik deterministik 30 soal (`EVAL_30`), audit manual, dan suite keselamatan `EV-50`.
