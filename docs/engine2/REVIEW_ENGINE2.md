# Review & Pre-Stage 1 Audit: Engine 2 (PAC)

**Branch**: `docs/engine2-pac-brainstorming`  
**Referensi**: `docs/engine2/PLAN_ENGINE2.md`, `docs/engine2/BRAINSTORMING_ENGINE2.md`, `RETROSPEKTIF.md`  
**Aturan Bahas**: Dibahas **1-per-1** secara singkat. **Status saat ini: `16/16 LOCKED`** — siap dipromosikan ke `PLAN_ENGINE2.md` sebelum masuk **Stage 1 (`src/engine2/`)**.

---

## Ringkasan Antrian Review Lengkap (`R1–R16`)

| ID | Topik | Kategori | Status |
| :--- | :--- | :--- | :--- |
| **R1** | Ambiguitas `DetectControl`: 2 kandidat `Leg-In` (Base terpendek vs terpanjang) | Celah Logika | `LOCKED` |
| **R2** | Ambiguitas `DetectPIVOT` Jalur A: 2 counter berturut-turut vs boleh terselingi | Celah Logika | `LOCKED` |
| **R3** | `DetectPIVOT` Jalur B (`c_ext == c0`): syarat `dominant body` + sweep di 1 candle | Celah Logika | `LOCKED` |
| **R4** | Transisi `CANDIDATE` $\to$ `PROVEN`: `touch_count` saat transisi & early expiry | Celah Logika | `LOCKED` |
| **R5** | Paradoks `Opposing Control` (`O1`): `PROVEN` saja vs `CANDIDATE + PROVEN` | Celah Logika | `LOCKED` |
| **R6** | Batas Minimum `TradingArea` & Inversi `Floor >= Roof` | Celah Logika & Guardrail | `LOCKED` |
| **R7** | Asimetri `Bid` vs `Ask` pada Limit Fill, `Close CL`, & `Hard SL` | Edge-Case Trading | `LOCKED` |
| **R8** | Filter Rollover Harian & Gap / News Spike di `Hard SL` | Edge-Case Trading | `LOCKED` |
| **R9** | Intra-Bar Ordering Paradox (1 bar M1 kena Limit lalu langsung CL/SL) | Edge-Case Trading | `LOCKED` |
| **R10** | `Snapshot CL` pada Pending Limit (`E1` multi-layer saat `Control` baru lahir) | Edge-Case Trading | `LOCKED` |
| **R11** | Segel Data Walk-Forward (`M1 2020–2025` + Fraktal `M5/M30` IS vs `M1 2026` OOS) | Bias Riset | `LOCKED` |
| **R12** | Survivorship Bias `PROVEN Control` pada `Touch #1` | Bias Riset | `LOCKED` |
| **R13** | Regime Shift Harga Emas (`$1,200` vs `$4,200+`) & Asumsi Spread/Slippage | Bias Riset | `LOCKED` |
| **R14** | Multiple Testing Bias (`K4-A..K4-F` & kombinasi ribuan klon) | Bias Riset | `LOCKED` |
| **R15** | Penyebut Risiko `1R` (`Close CL` vs `Hard SL`) & Kalkulasi Lot | Potensi Bug & Risiko | `LOCKED` |
| **R16** | Performa Jutaan Bar M1, Format Comment MT5 (`<= 31 char`), & Eksekusi Atomik `Close CL` | Potensi Bug | `LOCKED` |

---

## Detail Pembahasan 1-per-1

### 🟢 R1: Ambiguitas `DetectControl` saat 2 Kandidat `Leg-In` di Window 5 Candle (`LOCKED`)
- **Keputusan**: Ambang `dominant body` (`Leg-In`/`Leg-Out`) dan `dominant wick` (`Base`) di Kage Bunshin wajib **saling eksklusif** (tidak boleh overlap). Jika tetap ada kasus 2 `Leg-In` valid, pilih **Base terpendek (`Leg-In` terdekat ke `Leg-Out`)**.

---

### 🟢 R2: Ambiguitas `DetectPIVOT` Jalur A (`LOCKED`)
- **Keputusan**: Tanpa asumsi — kedua varian dimasukkan ke **Kage Bunshin** (`A-Strict`: `c1` & `c0` berturut-turut counter vs `A-Interleaved`: total $\ge 2$ counter setelah `c_ext` dan `c0` counter, boleh terselingi candle kecil yang tidak memecah ekstrem).

---

### 🟢 R3: `DetectPIVOT` Jalur B (`c_ext == c0`) (`LOCKED`)
- **Keputusan**: **Opsi C (Kage Bunshin)** — uji `c_ext == c0` wajib `dominant body` vs bebas `dominant body` (asal `close[c0]` tembus `c1`).
- **Objective Kage Bunshin `DetectPIVOT` (`R2` & `R3`)**:
  1. `Swing Survival Rate` (harga berbalik $\ge 1.0\times \text{ATR}$ sebelum menembus ekstrem `pivot_candle` vs *false signal* langsung tembus).
  2. `Proving Lift & Coverage` (dampak ke `Next-Touch Hold Rate` `PROVEN Control` vs jumlah setup).

---

### 🟢 R4: Transisi `CANDIDATE` $\to$ `PROVEN` (`touch_count` & Early Expiry) (`LOCKED`)
- **Keputusan**:
  1. `CANDIDATE Control` yang ditembus *close candle* melewati `distal`/CL sebelum membentuk `proving_pivot` langsung **`EXPIRED`**.
  2. Status `in_zone` terbawa terus saat `CANDIDATE` naik ke `PROVEN` (tidak di-reset artifisial saat `proving_pivot` terbentuk).
  3. `touch_count` saat menjadi `PROVEN` mengikuti **hitungan riil state machine sejak `Leg-Out + 1`** (tidak dipaksa `= 1`, agar anti *spent-area blindness* dan konsisten dengan seluruh varian `R1..R4`).

---

### 🟢 R5: Paradoks `Opposing Control` (`O1`) (`LOCKED`)
- **Keputusan**: **Opsi B (Kage Bunshin `K6-OPP`)** — menguji keduanya tanpa asumsi: `O1-Proven` (hanya `PROVEN` opposing Control) vs `O1-VirginAll` (`CANDIDATE` virgin `touch == 0` + `PROVEN`).

---

### 🟢 R6: Batas Minimum `TradingArea` & Inversi `Floor >= Roof` (`LOCKED`)
- **Keputusan**:
  1. Jika `Floor[0].point >= Roof[0].point` $\to$ `TradingArea` dinyatakan **`INVALID` (skip)**; dilarang melompat paksa ke `[1]`.
  2. **Batas Keras Anti-Bug (Tanpa Asumsi ATR)**: Order/setup di-skip jika melanggar invariant broker (`RETROSPEKTIF.md`: jarak `TP` & `Hard SL` wajib `>= MinBuffer 0.50 pt`) atau jika `area_width <= 2 * Spread` (tidak layak biaya transaksi). Kelayakan lebar optimal dievaluasi lewat data empiris Kage Bunshin (`>= 3x Spread`), bukan ditebak di awal.

---

### 🟢 R7: Asimetri `Bid` vs `Ask` (`BUY_LIMIT`, `Close CL`, `Hard SL`) (`LOCKED`)
- **Keputusan**: Simulator memakai **`mean_spread`** dari Parquet (`OHLC` = **Bid**) dengan asimetri Bid/Ask penuh:
  - **BUY**: `BUY_LIMIT` fill di `Low_Bid + mean_spread <= Limit`; `TP` / `Close CL` / `Hard SL` dieksekusi di harga **Bid**.
  - **SELL**: `SELL_LIMIT` fill di `High_Bid >= Limit`; `TP` di `Low_Bid + mean_spread <= TP`; `Hard SL` di `High_Bid + mean_spread >= Hard_SL`; `Close CL` mengecek **`Close_Bid >= CL`** (sesuai candle chart MT5).

---

### 🟢 R8: Filter Rollover Harian & Gap / News Spike di `Hard SL` (`LOCKED`)
- **Keputusan**:
  1. **Gap / News Spike melewati `Hard SL`**: Eksekusi wajib di harga **`Open` bar gap** (bukan harga SL ideal) agar *tail-loss* tercatat jujur.
  2. **Rollover Harian**: **Tanpa hardcode jam** (menghindari bias DST/broker); gunakan `mean_spread` historis nyata di Parquet + batas alami R6 (`area_width > 2 * spread`).

---

### 🟢 R9: Intra-Bar Ordering Paradox (1 Bar M1) (`LOCKED`)
- **Keputusan**: Simulator memakai aturan **Conservative Worst-Case Intra-Bar**:
  1. `Fill` + `Hard SL` di bar yang sama $\to$ dianggap terisi lalu langsung kena `Hard SL`.
  2. `Fill` + `TP` di bar yang sama $\to$ hanya dihitung `Fill` pada bar `t`; pengecekan `TP` baru dimulai pada bar `t + 1` (mencegah *lookahead* TP sebelum fill).
  3. `Fill` + `Close CL` di bar yang sama $\to$ dianggap terisi lalu langsung keluar di `Close CL`.

---

### 🟢 R10: `Snapshot CL` pada Pending Limit (`E1`) (`LOCKED`)
- **Keputusan**: **Uji Kage Bunshin** (`Opsi A: Lock 1 Siklus Utuh` vs `Opsi B: Batalkan Sisa Pending Limit` dengan pagar wajib larangan buka siklus searah baru sebelum siklus lama tutup).
- **Objective Kage Bunshin**:
  - **Primary Objective**: `Net Expectancy (R)` setelah biaya nyata.
  - **Guardrail**: `Max Drawdown (R)` & frekuensi kasus terjadinya `Control` baru saat posisi `E1` masih terbuka (harus ada sampel memadai; jika selisih tidak signifikan, pilih varian lebih sederhana).

---

### 🟢 R11: Segel Data Walk-Forward Lintas Gelombang 1–3 (`LOCKED`)
- **Keputusan (Opsi A — Berlaku Seragam untuk Gelombang 1, 2, & 3)**:
  - **In-Sample (Riset & Seleksi)**: `M1 2020–2025` + konfirmasi fraktal **`M5 (2016–2024)`** & **`M30 (2016–2019)`**.
  - **Out-of-Sample (Disegel Mutlak — 1x Run Akhir Gelombang 3)**: **`M1 2026`** (`250.165` bar).

---

### 🟢 R12: Survivorship Bias `PROVEN Control` pada `Touch #1` (`LOCKED`)
- **Keputusan**:
  - Evaluasi **`CANDIDATE` (`DetectControl` murni — `Q2`)** dihitung mulai **`Touch #1`**.
  - Evaluasi **`PROVEN` (`Floor`/`Roof` — `Q3`, `Q4`)** wajib dihitung mulai **`Touch #2` ke atas** (`Touch #1` dikeluarkan dari statistik *Hold Rate* `PROVEN`).

---

### 🟢 R13: Regime Shift Harga Emas & Biaya Eksekusi Broker-Agnostic (`LOCKED`)
- **Keputusan**:
  1. **Anti *Fixed-Pips***: Seluruh ukuran logika PAC berbasis rasio / `ATR` / `spread` (kecuali batas keras broker `MinBuffer >= 0.50 pt`).
  2. **Biaya Simulator**: Memakai `mean_spread` Parquet + `commission = 0.0` (*configurable*, tidak double-counting di atas spread Standard Parquet). **Slippage (`0.05 pt` configurable) hanya dikenakan pada eksekusi Market (`Close CL`, exit `[NARUTO]`) dan Stop (`Hard SL`)** — tidak memperburuk harga fill `LIMIT ORDER`.
  3. **Uji Ketahanan**: Cek *Cost Sensitivity* finalis secara bertahap tanpa mengunci aturan 1 broker tertentu.

---

### 🟢 R14: Multiple Testing Bias (`K4-A..K4-F` & Ribuan Kombinasi Klon) (`LOCKED`)
- **Keputusan**:
  1. **Gelombang 1 (Sequential + Top-3)**: Slot diuji bertahap satu per satu; jika beda tipis/berinteraksi kuat, bawa maksimal **Top-3** ke langkah berikutnya.
  2. **Gelombang 2 & 3**: Bawa **Top-2 / Top-3** yang konsisten di minimal 2 dari 3 Benchmark TP.
  3. **Stability Gate**: Harus konsisten di mayoritas sub-periode In-Sample + uji fraktal `M5/M30`, serta wajib pilih varian paling sederhana jika selisih tipis (*Occam's Razor*).

---

### 🟢 R15: Penyebut Risiko `1R` (`Close CL` vs `Hard SL`) & Kalkulasi Lot (`LOCKED`)
- **Keputusan**:
  1. **Opsi A (`1R` diukur ke jarak `CL`)** dipakai murni di *Kage Bunshin* (untuk `E1`, total risiko seluruh layer gabungan = `1R`), tanpa cap buatan agar uji `K5-CL` & `K5-HSL` jujur.
  2. **Antisipasi Tail-Loss tanpa Overfitting**: `Max DD (R)` & `Worst Single Cycle Loss (R)` menjadi **Hard Guardrail** di `K5-HSL`. Di **Stage 4 Live**, dipakai pengaman modal eksternal (`lot = min(lot_CL, lot_max_HardSL)` + *Daily Equity Circuit Breaker*).
  3. **Anti-Bug Pending Nyangkut**: Jika `Hard SL` tersentuh *wick* dan menutup posisi sebelum candle close, **seluruh sisa pending limit siklus itu wajib langsung dibatalkan**.

---

### 🟢 R16: Guardrail Teknis Stage 1 & MT5 (`LOCKED`)
- **Keputusan**:
  1. **Format Comment MT5 `<= 31 char` & Isolasi Timeframe**: Pakai format pendek terstruktur (misal `E2_<TF>_<CID>_T<touch>_L<layer>`) + parser ketat & unit test batas 31 karakter.
  2. **Eksekusi Atomik `Close CL` / `Hard SL`**: Wajib menutup semua posisi terbuka siklus **dan** membatalkan semua pending limit siklus dengan verifikasi status.
  3. **Performa & Parity**: Pisahkan `active_controls` vs `archived_controls` di `ControlRegistry` dan precompute array numerik; hasil simulasi cepat wajib *bit-for-bit* identik dengan mode bar-by-bar.
