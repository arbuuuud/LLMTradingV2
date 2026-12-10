# Master Plan: Engine 2 (PAC — Pivot & Control Clean-Slate Engine)

**Status**: `SPEC & PRE-STAGE 1 FINAL GATE LOCKED (Q1–Q6 + R1–R31) — READY FOR STAGE 1`  
**Branch**: `docs/engine2-review-attempt3`  
**Brainstorming Log**: `docs/engine2/BRAINSTORMING_ENGINE2.md`  
**Audit & Review Pra-Stage 1**: `docs/engine2/REVIEW_ENGINE2.md` (`R1–R16 LOCKED`), `docs/engine2/REVIEW_ENGINE2_ATTEMPT2.md` (`R17–R21 LOCKED`), & `docs/engine2/REVIEW_ENGINE2_ATTEMPT3.md` (`R22–R31 LOCKED`)  
**Prinsip Utama**: *Zero Assumptions* — hanya aturan yang sudah **terkonfirmasi** masuk sebagai spesifikasi final di dokumen ini. Parameter yang belum mutlak ditandai sebagai **Slot Uji Kage Bunshin** dan wajib diverifikasi secara empiris pada data historis sebelum dipakai live.

---

## 1. Tujuan & Batasan Arsitektur

1. **Clean Slate**: Engine 2 dibangun terpisah dari kompleksitas & disparitas Engine 1, dengan fondasi logika **PAC (Pivot & Control)** yang transparan dan deterministik.
2. **Tahapan Pengembangan**:
   - **Stage A (Saat Ini)**: Spesifikasi & verifikasi logika **Entry** (`DetectPIVOT`, `DetectControl`, Object `Langit` 2-Layer `Roof`/`Floor`, dan `TradingArea`).
   - **Stage B (Berikutnya)**: Spesifikasi **Take Profit / Exit** (`Opposing Control`, **Naruto** partial close / close all / smart pantau trailing).
   - **Stage C**: Implementasi modul Python deterministik + **Kage Bunshin** empirical sweep untuk semua parameter yang berbasis data historis.
3. **Kepatuhan Guardrail Wajib (`RETROSPEKTIF.md` & `BLUEPRINT.md`)**:
   - **No Silent Math Corruption**: Dilarang menggunakan fallback `max(..., 0.1)` yang menyembunyikan inverted SL.
   - **Absolute Broker Order Invariant**:
     - `BUY`: `Hard_SL <= Entry - MinBuffer` dan `TP >= Entry + MinBuffer`.
     - `SELL`: `Hard_SL >= Entry + MinBuffer` dan `TP <= Entry - MinBuffer`.
   - **No Zombie State**: Setiap variabel pelacakan (`touch_count`, `deepest_touch`, status layer aktif/cadangan) wajib terhubung penuh dari feature detector hingga backtest & live execution.
4. **Protokol Wajib Riset *Kage Bunshin* (`RETROSPEKTIF.md` §3.5 — Anti-Ambiguitas, Anti-Lot Bias, & Walk-Forward)**:
   - Setiap slot uji *Kage Bunshin* wajib memiliki **4 elemen** sebelum dieksekusi: **(1) Hipotesis Spesifik**, **(2) 1 Primary Objective Tunggal**, **(3) Hard Guardrails** (min sampel, kalahkan Placebo Kotak Acak pada Gelombang 1, Max DD/Worst Loss/PF), dan **(4) Stability & Simplicity Rule** (*Occam's Razor* jika selisih tipis).
   - **Aturan Anti-Lot Bias (`R15`)**: **Gelombang 1 (Fisika Zona)** berjalan murni **tanpa lot, tanpa layer, tanpa TP/PF**; **Gelombang 2 & 3 (Trade)** wajib **`Fixed-Risk 1R` Non-Compounding** (`1R` diukur ke jarak `CL`, + biaya spread/slippage nyata) dan dilarang memakai `% Equity` compounding.
   - **Protokol Dataset & Segel Walk-Forward (`R11`, `R13`, `R20`, `R25–R27`)**:
     - **`IS-Train` (*Period-Matched Multi-Regime* — `R20.1` + `R27.2`)**: **`M5 (2016–2024)` + `M3 (2020–2024)` + `M1 (2024)`** (di mana rasio ukuran candle terhadap spread seragam `1.5x–3.6x`), ditambah uji kompatibilitas pada **`M1 (2020–2023)`** (hanya setup lebar yang lolos `R6/R18.1/R30.1`) dan fraktal independen **`M5 (2016–2019)` & `M30 (2016–2019)`** (resample deterministik `:00`/`:30` UTC dari `M1` — `R20.3`). Evaluasi gabungan memakai **Equal-Regime Weighting (`R26.2`)** (rata-rata metrik per blok TF/rezim, bukan penjumlahan trade mentah) dan wajib unggul mandiri pada `M1`.
     - **`IS-Val` (*Internal Holdout 1x Pra-OOS* — `R27.2`)**: **`2025` (`M1 2025` + `M5 2025`)** dikunci sebagai gerbang validasi internal 1x sebelum membuka OOS; top finalis `IS-Train` wajib lulus `Expectancy > 0`, `BUY >= 0`, `SELL >= 0`, serta memenuhi syarat *Occam* `R20.4`.
     - **Out-of-Sample (Disegel Mutlak — 1x Run Akhir Gelombang 3)**: **`M1 2026`** (`250.165` bar, median range `$2.08` / `2.81x` spread), plus kontrol `M5 2026`.
     - **Anti *Fixed-Pips* & `ATR` Baku (`R19.2`)**: Seluruh ukuran logika PAC berbasis rasio / **`ATR(14)` Wilder RMA kausal** / `spread` (kecuali batas keras broker `MinBuffer >= 0.50 pt`), dengan sanitasi `mean_spread <= 0.0` memakai rolling median 100 bar (`R18.4`).
     - **Placebo Kotak Acak (`R19.1` + `R27.3`)**: *Session- & Volatility-Matched Permutation* (`±[60..1440]` bar pada jam sesi sama, lebar `k * ATR` identik, melewati `proving_pivot` untuk uji `PROVEN`; khusus uji `Q1` `DetectPIVOT`, evaluasi `Swing Survival Rate` dimulai dari bar konfirmasi `c0` terhadap bar acak yang mempertahankan ekstrem `2..4` bar sebelumnya belum tertembus hingga `c0` dengan jarak sepadan), **`N = 100` Monte Carlo** (fixed seed), syarat lulus **`> P95`**.
   - **Pengendali Multiple Testing & *Stability Gate* (`R14`, `R20.2`, `R20.4`, `R27.1`)**:
     - Gelombang 1 diuji **bertahap (Sequential) tanpa ketergantungan sirkular (`R17.4`: `Q2 [pakai R1]` $\to$ `Q1 Top-3 [Swing Survival Rate + cek Proving Lift via R1]` $\to$ `Q3` $\to$ re-check peringkat Top-3 `Q1`)**; Gelombang 2 membawa **Top-2/Top-3** yang konsisten di $\ge 2/3$ Benchmark TP ke Gelombang 3.
     - **Stability Gate (`R20.2` + `R27.1`)**: `M5` wajib `Net Expectancy (R) > 0` pada $\ge 7/9$ tahun (`2016–2024`) & $\ge 5/6$ tahun (`2020–2025`), tahun terburuk $\ge -0.05R$/siklus, $\ge 30$ siklus/tahun; **`M3 (2020–2024)` wajib `Net Expectancy (R) > 0` pada $\ge 4/5$ tahun, tahun terburuk $\ge -0.05R$/siklus, $\ge 30$ siklus/tahun**; `M1` wajib $\ge 30$ siklus/tahun & `Expectancy > 0` pada era sehat `2024–2025` (agregat $\ge 0$ di `2020–2023`); sisi **`BUY` saja** dan **`SELL` saja** wajib `Net Expectancy (R) >= 0` di `M5`, `M3`, dan `M1 (2024–2025)`; fraktal `M5/M30 (2016–2019)` wajib `> P95` Placebo (Gelombang 1) dan `Expectancy > 0` + `PF >= 1.05` (Gelombang 2–3).
     - **Occam Simplicity Lintas-Rezim (`R20.4`) & Paritas Selector (`R25`)**: Fitur kompleks (`Closely`, `Fibo`, `N1/N2`, `Runner`) baru boleh mengalahkan baseline sederhana bila unggul `Net Expectancy (R)` di **rezim tenang (`2020–2024 M3/M5`) DAN rezim volatil (`2025 M1`)** tanpa memperburuk `Max DD (R)`. Finalis Stage 3 wajib diverifikasi pula memakai **Selector Harian `00:00 UTC` (`R25`)** (*rolling median `10` hari penuh `>= 60` bar `M1` dari median harian `ATR(14)/spread >= 1.5x`*, bebas konstanta dolar tetap) sebelum Stage 4.

---

## 2. Spesifikasi yang Sudah Terkonfirmasi (Confirmed Rules)

### 2.1. Core Function 1 — `DetectPIVOT(Period, window=5)` (LOCKED — Topik #1 + `R22`)
- **Konvensi Indeks, *Zero-Range*, & Warmup (`R22.1`)**: `c0` = *newest closed candle*, `c1` = 1 candle lalu, ..., `c4` = 4 candle lalu (window 5 candle `[c4, c3, c2, c1, c0]` pada timeframe `Period`). Hanya memakai *closed candle* (anti-repaint). Jika `high == low` (`range == 0.0`), tetapkan **`body_ratio = 0.0` dan `wick_ratio = 0.0`** (dilarang membagi dengan nol; bar tidak pernah lolos `dominant body` maupun `dominant wick`). Detektor & `TradingArea` baru aktif setelah warmup **`>= 14` bar tertutup** dan **`ATR(14) > 0.0`**.
- **Kandidat Ekstrem (`c_ext`) & Tie-Breaker (`R22.2`)**:
  - **Pivot High**: Candle dengan `High` tertinggi (`max High`) di dalam window `[c4..c0]`.
  - **Pivot Low**: Candle dengan `Low` terendah (`min Low`) di dalam window `[c4..c0]`.
  - **Tie-Breaker (`R22.2`)**: Bila $\ge 2$ candle dalam `[c4..c0]` memiliki nilai ekstrem sama (`High == max High` atau `Low == min Low`), `c_ext` memilih **candle terbaru** (indeks paling dekat ke `c0`).
- **Aturan 2 Jalur Terpadu (`Pivot = True` jika SALAH SATU terpenuhi, menandai `pivot_candle = c_ext`)**:
  1. **Jalur A — Pembalikan Bertahap (Aturan 2 Candle Counter Close — NFC & `R22.3`)**:
     - `c_ext` berada di `c4`, `c3`, atau `c2`.
     - Setelah `c_ext`, terbentuk **minimal 2 candle *close* berlawanan arah** yang berakhir di `c0` (Pivot High: bearish `close < open`; Pivot Low: bullish `close > open`), tanpa ada candle setelah `c_ext` yang memecah ekstrem `c_ext`:
       - **`A-Strict` (`R2` + `R22.3`)**: **Seluruh** candle setelah `c_ext` hingga `c0` (`c_{ext-1} .. c0`, min 2 candle) wajib *counter close* tanpa satu pun selingan candle searah atau doji (`close == open`).
       - **`A-Interleaved` (`R2` + `R22.3`)**: Total $\ge 2$ candle *counter close* setelah `c_ext`, dan `c0` wajib *counter close*.
  2. **Jalur B — Pembalikan Impulsif (Engulfing & RBD/DBR Disatukan — `R22.3`)**:
     - `c0` wajib menutup berlawanan arah secara tegas (**`close[c0] < open[c0]`** untuk Pivot High; **`close[c0] > open[c0]`** untuk Pivot Low — menolak doji `close == open`, berlaku pula pada varian `R3` bebas `dominant body`), memenuhi syarat **Impulse (`dominant body`)**, dan **`close[c0]` menembus batas ekstrem `c1`** (`close[c0] < low[c1]` untuk Pivot High; `close[c0] > high[c1]` untuk Pivot Low), dengan `c_ext` pada salah satu pola berikut:
       - **Pola 2-Candle (Engulfing / Sweep)**: `c_ext` adalah `c1` (atau `c0` sendiri yang sempat mencetak ekstrem baru lalu berbalik *close* menembus `low[c1]` / `high[c1]`).
       - **Pola 3-Candle (RBD / DBR)**: `c_ext` adalah `c2` (atau `c1`) dengan syarat:
         - **RBD (Pivot High)**: `c2` bullish (`dominant body`), `low[c1] > open[c2]` (*strictly greater*, base `c1` tidak menyentuh/menembus `open[c2]`), `c0` bearish (`dominant body`) dengan `close[c0] < low[c1]`.
         - **DBR (Pivot Low)**: `c2` bearish (`dominant body`), `high[c1] < open[c2]` (*strictly less*, base `c1` tidak menyentuh/menembus `open[c2]`), `c0` bullish (`dominant body`) dengan `close[c0] > high[c1]`.
- **Slot Uji Empiris (Kage Bunshin — `R2`, `R3`, `min_departure`)**:
  - `R2` (*Jalur A Counter Close*): **`A-Strict`** vs **`A-Interleaved`** (sesuai definisi `R22.3`).
  - `R3` (*Jalur B Sweep 1 Candle `c_ext == c0`*): **wajib `dominant body`** vs **bebas `dominant body`** (tetap wajib `close[c0] < open[c0]` / `close[c0] > open[c0]` & menembus `low[c1]`/`high[c1]`).
  - `min_departure` (jarak minimum harga meninggalkan `pivot_candle`: misal `0` vs `0.5*ATR` vs `1.0*ATR` vs keluar dari base Control).
  - Ambang kuantitatif `dominant body` diselaraskan dari **Topik #2 (`DetectControl`)**.
  - **Primary Objective Tunggal**: **`Swing Survival Rate`** (harga berbalik $\ge 1.0\times \text{ATR(14)}$ sebelum menembus ekstrem `pivot_candle`) untuk seleksi **Top-3** bebas-`Q3` di Gelombang 1 (`R17.4`), disertai sanity check **`Proving Lift`** (`Next-Touch Hold Rate` pada `PROVEN Control` $\ge$ `Touch #2`, dievaluasi awal pakai `R1` lalu diverifikasi ulang setelah `Q3` terkunci); dengan **Hard Guardrails**: minimum jumlah setup, kalahkan Placebo `Q1` (`> P95`, diukur dari `c0` per `R27.3`), dan konsisten lintas IS + fraktal `M5/M30`.

### 2.2. Core Function 2 — `DetectControl(Period, window=5)` (LOCKED — Topik #2 + `R22.1`)
- **Formasi di Window `[c4, c3, c2, c1, c0]`** (`c0` = *newest closed candle* sebagai `Leg-Out`; bar `range == 0` memiliki `body_ratio = 0.0, wick_ratio = 0.0` per `R22.1` sehingga ditolak sebagai `Leg-In`/`Leg-Out`/`Base`):
  - Struktur: **`1 Leg-In + (1..3) Base + 1 Leg-Out`** (total 3–5 candle, sehingga selalu muat di window 5 candle).
  - **RBR (Control untuk `Floor` / Demand)**: `Leg-In` & `Leg-Out` wajib **Bullish** (`dominant body`); `Base` `1~3` candle (`dominant wick`, warna bebas).
  - **DBD (Control untuk `Roof` / Supply)**: `Leg-In` & `Leg-Out` wajib **Bearish** (`dominant body`); `Base` `1~3` candle (`dominant wick`, warna bebas).
- **Syarat Batas Ketat (`Strict Boundaries`)**:
  - **Terhadap `Leg-In`**:
    - **RBR**: `min(low[Base]) > open[Leg-In]` *(ekor bawah Base tidak boleh turun melewati `open[Leg-In]`)*.
    - **DBD**: `max(high[Base]) < open[Leg-In]` *(ekor atas Base tidak boleh naik melewati `open[Leg-In]`)*.
  - **Terhadap `Leg-Out` (Tafsir A — batas arah keluar; wick belakang `Leg-Out` tidak dihitung)**:
    - **RBR**: `close[Leg-Out] > max(high[Base])` *(penutupan `Leg-Out` wajib menembus High tertinggi termasuk wick seluruh candle Base)*.
    - **DBD**: `close[Leg-Out] < min(low[Base])` *(penutupan `Leg-Out` wajib menembus Low terendah termasuk wick seluruh candle Base)*.
- **Koordinat Kotak Zona Control (`proximal` & `distal / point`)**:
  - Diambil penuh dari titik tertinggi dan terendah **Base** (*wick-to-wick Base*):
    - **RBR (`Floor`)**: `proximal = max(high[Base])`, `distal (point) = min(low[Base])`.
    - **DBD (`Roof`)**: `proximal = min(low[Base])`, `distal (point) = max(high[Base])`.
- **Aturan Eksklusivitas & Resolusi Overlap (`R1` — LOCKED)**:
  - Ambang `dominant body` (`Leg-In`/`Leg-Out`) dan `dominant wick` (`Base`) di Kage Bunshin wajib **saling eksklusif** (tidak boleh overlap). Jika tetap ada 2 kandidat `Leg-In` valid di window 5 candle, pilih **Base terpendek (`Leg-In` terdekat ke `Leg-Out`)**.
- **Slot Uji Empiris (Kage Bunshin — Opsi C, Dijalankan di Gelombang 1)**:
  - **Parameter yang diuji**: kombinasi rasio `dominant body` vs `dominant wick` (`body/range`) saling eksklusif dan filter minimum ukuran `Leg-Out` vs `ATR` (juga berlaku ke syarat `dominant body` di `DetectPIVOT`).
  - **Metrik Validasi Zona Murni (Tanpa Lot / Layer / PF — `R12` dihitung mulai `Touch #1` pada populasi `CANDIDATE`)**:
    - **Primary Objective Tunggal**: **Metrik `1B` (Penggaris Tetap Hold Rate)** — harga memantul dari `proximal` $\ge 1.0\times \text{ATR(14)}$ (dan $\ge 3\times \text{Spread}$ diukur pada bar `touch` — `R18.4`) sebelum *candle close* menembus `distal`.
    - **Metrik Pengawal & Guardrails**:
      1. `1A (Struktural)`: Harga memantul dari `proximal` $\ge 1.0\times \text{ZoneWidth}$ sebelum *candle close* menembus `distal`.
      2. **Metrik 2 (Multi-Touch Endurance)**: Survival rate pada sentuhan #1, #2, #3, #4 sebelum *candle close* menembus `distal`.
      3. **Anti-Illusion Guard**: Wajib mengalahkan **Kotak Acak (Placebo)** dengan lebar & ATR yang sama, memenuhi batas minimum sampel, serta konsisten pada **`IS-Train`** (*Period-Matched*: `M5 2016–2024` + `M3 2020–2024` + `M1 2024`), **`IS-Val` (`2025 M1+M5`)**, & uji fraktal independen **`M5/M30 (2016–2019)`** (`data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`).

### 2.3. Object `Langit` (`Roof` & `Floor`), Registry & Siklus Hidup (LOCKED — Topik #3 & #4)
- **Arsitektur Dua Memori (Timeline A — Bebas Discrepancy)**:
  - **`ControlRegistry`**: Menyimpan setiap `RBR`/`DBD` dari `DetectControl` beserta riwayat hidupnya per bar (`status = CANDIDATE | PROVEN | EXPIRED`, `touch_count`, `in_zone`, `wick_swept_point`, `age_minutes` / `bar_age` — `K4-B` dievaluasi dalam menit absolut per `R26.1`, `ATR_birth`, `max_excursion_atr`, `near_miss_count`, `intervening_controls`, `has_extreme_swing_close`, `extreme_swing_price`). Pencarian lookback berbasis daftar zona hidup (tanpa batas candle kaku).
  - **`PivotRegistry`**: Menyimpan seluruh `Pivot` valid dari `DetectPIVOT`.
  - **2 Peran Pivot yang Terpisah Jelas**:
    1. *Swing Ekstrem Sebelum Control (`has_extreme_swing_close`)*: Saat `Control` baru lahir, cek **1 Pivot terakhir sebelumnya** di `PivotRegistry` dengan **`c_ext_bar < Leg-In.bar`** (bebas lookahead intra-bar — `R23.1`) yang masih utuh & lebih ekstrem; dicatat sebagai memori struktur.
    2. *Proving Pivot Sesudah Control (`Timeline A`, `R17.1` & `R22.4`)*: `Control` baru lahir berstatus **`CANDIDATE`**. Ia baru naik menjadi **`PROVEN` (`Floor`/`Roof`)** setelah harga menyentuh Control dan membentuk `proving_pivot` di `PivotRegistry` dengan syarat kronologi **`c_ext_bar >= touch_bar >= control.birth_bar + 1`** (`c_ext_bar >= control.birth_bar + 1` untuk `K4-M` Near-Miss), `CANDIDATE` belum berstatus `EXPIRED`, **DAN** ikatan geometris `R22.4` terpenuhi: `c_ext` sendiri menyentuh/memenuhi kedekatan zona (`M1`: `low[c_ext] <= proximal` & `high[c_ext] >= distal`; `M2`: jarak `<= 0.5 * BaseWidth`; `M3`: jarak `<= k * ATR(14)`) **atau** terbentuk selama kunjungan aktif (`in_zone == True` pada `c_ext_bar` tanpa sempat keluar zona sejak `touch_bar`).
- **Urutan Deterministik Loop 1 Bar `t` (`R23.1` — LOCKED)**:
  1. **Simulasi Order dari `t-1`**: Evaluasi order pending/aktif terhadap `[Open, High, Low, Close]` bar `t` (Gap `Open` $\to$ Limit `Fill` incl. `Gap Limit Fill` $\to$ `Hard SL` *wick* $\to$ `TP` / `Opposing Control` / `[NARUTO]` untuk posisi yang sudah terbuka sebelum `t` / mulai `t+1` $\to$ `Close CL` atomik di `Close[t]`).
  2. **Early Expiry `Close` & `W-Strict`**: Evaluasi invalidasi `Close` (`CL` pada `[0]` aktif, `distal` pada `CANDIDATE` & cadangan; plus `Wick` bila `W-Strict` aktif) **sebelum** promosi `PROVEN`.
  3. **Update `Visit State Machine`**: Update `in_zone`, `physical_touch`, `near_miss_proving`, `deepest_touch`, `virgin_execution_depth`, dan reset `in_zone` (`R1..R4`, di mana **`R1` wajib keluar di sisi pantulan `low[t] > Floor.proximal` / `high[t] < Roof.proximal`**, dan `R4` baru aktif mulai `t+1` per `R17.2`). Terapkan kondisi state `Max Touch`: jika **`physical_touch >= MaxTouch and not in_zone and open_positions_for_control == 0`**, status menjadi **`EXPIRED`** (dicek juga saat posisi terakhir siklus selesai).
  4. **`DetectPIVOT(t)` & Promosi `PROVEN`**: Jalankan `DetectPIVOT(c0=t)` $\to$ `PivotRegistry`, lalu promosikan `CANDIDATE` yang masih hidup dan memenuhi `R17.1 + R22.4` ke `PROVEN`.
  5. **`DetectControl(t)` & Rebuild `TradingArea`**: Jalankan `DetectControl(c0=t)` $\to$ `ControlRegistry`, perbarui `TradingArea` (`2-Layer`, `BOS`, `Snapshot Siklus`, `R10`), dan pasang/perbarui order untuk `t+1` (termasuk `E3` di `Open[t+1]`).
- **Aturan Lingkup & Tracker Bid vs Eksekusi (`R18.3` & `R19.5`)**:
  - Lingkup Stage 1–3 adalah **Single-TF standalone** (`M1` dengan `M1`, dst.).
  - Pisahkan `zone_touch_count` / `in_zone` (diukur pada **Bid**) dari `virgin_execution_depth` (diukur pada sisi eksekusi nyata: **`Low_Bid + mean_spread`** untuk BUY, **`High_Bid`** untuk SELL) untuk `E-B` & `K5-VIR`.
- **Atribut Object `Roof` / `Floor`**:
  - `pivot_candle` (`proving_pivot` dan/atau `extreme_swing_candle`), `control_zone` (`proximal` & `distal`), `point` (default `distal` Base Control, atau `extreme_swing_price` saat *Closely*), `touch_count`, `wick_swept_point`.
- **Mekanisme Pembentukan, Transisi `CANDIDATE -> PROVEN`, & Touch #1 (`R4` & `R12` — LOCKED)**:
  1. `Control` lahir $\to$ masuk `ControlRegistry` (`CANDIDATE`), mencatat flag `has_extreme_swing_close` jika memenuhi kondisi *Closely*.
  2. **Early Expiry `CANDIDATE` & `Control` Non-Aktif (`R4` & `R17.5A`)**: `CANDIDATE` dan `Control` non-aktif (`[1]`/cadangan di `ControlRegistry`) **langsung `EXPIRED`** jika *close candle* menembus **`distal` Base-nya sendiri** (serta jika *wick* menembus `distal` saat aturan `W-Strict` aktif).
  3. Harga menyentuh `CANDIDATE` dan memantul membentuk `proving_pivot` (`R17.1`) $\to$ naik menjadi **`PROVEN`** (`Floor` untuk RBR / `Roof` untuk DBD).
  4. **State & `touch_count` Saat Transisi (`R4` & `R17.3`)**: Status `in_zone` terbawa terus saat naik menjadi `PROVEN`; `physical_touch` dihitung riil sejak `Leg-Out + 1` dan dipisah dari `near_miss_proving` (`Opsi A`: jika `proving_pivot` lahir lewat Near-Miss `M2`/`M3`, `physical_touch` tetap `0` saat naik `PROVEN` sehingga sentuhan fisik pertama sah dievaluasi).
  5. **Anti-Survivorship Bias (`R12` & `R17.3`)**: Evaluasi *Hold Rate* `PROVEN Control` hanya mengecualikan kunjungan yang menjadi pemicu `proving_pivot` (`Touch #1` fisik tetap sah bila `proving_pivot` berasal dari Near-Miss).
- **Definisi 1 Touch (Visit State Machine)**:
  - Saat harga memasuki zona `[proximal .. distal]`: `touch_count += 1` dan `in_zone = True`. Selama masih di dalam zona (`in_zone == True`), sentuhan baru tidak bertambah.
  - **Aturan Reset `in_zone = False` (Slot Uji Kage Bunshin — 4 Clone)**:
    - `R1`: 1 candle penuh berada di luar `proximal` pada sisi pantulan (`low[t] > Floor.proximal` untuk `Floor`; `high[t] < Roof.proximal` untuk `Roof`).
    - `R2`: `close` menjauh dari `proximal` $\ge 1.0\times \text{LebarBase}$.
    - `R3`: Harga menjauh dari `proximal` $\ge 1.0\times \text{ATR(14)}$.
    - `R4`: Harga memantul membentuk **`DetectPIVOT` valid**; reset `in_zone = False` baru dieksekusi pada bar pertama di mana `c0` menutup di luar `proximal` pasca-konfirmasi, dan touch baru aktif mulai `t + 1` (`R17.2` — anti-double-count).
    - *Primary Objective*: **`Next-Touch Hold Rate` (`Touch #2+`)** dengan guardrail pemisahan antar-visit agar konsolidasi tidak terpecah menjadi touch palsu & kalahkan Placebo.
- **Batas Expiry (`Max Touch`) & Early Invalidation (`R23.2`)**:
  - **Posisi Aktif**: Tetap hidup selama belum ada *close candle* melewati garis **CL aktif** (`hasil K5-CL`) *(LOCKED — tanpa Kage Bunshin)*.
  - **Area saat Close Tembus CL Aktif**: Object **langsung hangus/expired seketika** *(LOCKED)*.
  - **Slot Uji Kage Bunshin — `Max Touch` (3 Clone, tanpa lot/layer/PF)**: `T1 (Max 2)`, `T2 (Max 3 — NFC)`, `T3 (Max 4)` vs Kotak Acak (*Primary Objective*: `Next-Touch Hold Rate` per tingkat sentuhan `#2..#4` dengan guardrail `Immediate Break Rate` & min sampel). **Aturan Eksplisit (`R23.2`)**: Sentuhan fisik ke-`K` (`physical_touch == K`) **masih valid** untuk dievaluasi & di-entry; `Control` berubah menjadi `EXPIRED` segera setelah `physical_touch >= K and not in_zone and open_positions_for_control == 0`.
  - **Slot Uji Kage Bunshin — `Wick Tembus Point` (Tanpa Close Body)**: `W-Loose` vs `W-Strict` (*Primary Objective*: `Next-Touch Hold Rate` pada sentuhan pasca-wick).
- **Antrian 2-Layer & Slot Uji Kage Bunshin Topik #4 (`K4-A .. K4-F`)** *(Primary Objective seragam Gelombang 1: `Next-Touch Hold Rate` pada `Touch #2+`, dengan guardrail `Sweep/Break Rate`, min sampel, & Stability Gate `R14` bawa maksimal Top-3)*:
  - **Kriteria Sortir `[0]` & `[1]` dan Aturan Pergantian Layer (`R17.5B`, `R17.5C`, `R23.3`)**:
    1. **Pemilihan `[0]` & `[1]` (`R23.3`)**: Untuk `Floor`, sortir `PROVEN Floor` hidup (`distal < close[t]` atau sedang `in_zone`) berdasarkan **`proximal` tertinggi** (terdekat ke harga saat ini), tie-breaker `birth_bar` terbaru. Untuk `Roof`, sortir `PROVEN Roof` hidup (`distal > close[t]` atau sedang `in_zone`) berdasarkan **`proximal` terendah**, tie-breaker `birth_bar` terbaru.
    2. **BOS & Resolusi `K4-D2` vs `R17.5B` (`R23.3`)**: Saat `Roof[0]`/`Floor[0]` ditembus *close* (BOS), objek tersebut menjadi **`EXPIRED`** dan layer `[1]`-nya selalu naik menjadi `[0]`. Pada sisi searah dorongan BOS yang **tidak expired** ketika `0` posisi terbuka: `K4-D1` & `K4-D3` mengizinkan pergeseran `PROVEN` baru terdekat menjadi `[0]` baru (`[0]` lama geser ke `[1]`, tunduk pada `R6`), sedangkan pada varian **`K4-D2` (*Anchor-Until-Expired*)**, `[0]` yang belum expired tetap terkunci sampai ia sendiri `EXPIRED`.
    3. **`Snapshot Siklus` Lengkap (`R17.5C` + `R29.2`)**: Jika masih ada **`>= 1` posisi terbuka**, seluruh koordinat siklus (`0%`, `100%`, `CL`, `Hard SL`, & target awal `TP-50`/`TP-75`) **wajib di-lock (snapshot)** sampai siklus selesai (`R10` menguji nasib sisa pending limit `E1`), sementara **`Opposing Control` (`K6-OPP`) dan `N1` tetap membaca `ControlRegistry` LIVE terbaru (`R29.2`)**. Jika **`0` posisi terbuka** saat `Control[0]` berganti, seluruh pending limit lama langsung dibatalkan dan diganti `TradingArea` baru.
  - **K4-A (Update `point` saat wick lebih ekstrem)**: `K4-A1` (`Static Point`) vs `K4-A2` (`Dynamic Deeper Point` **hanya jika wick/pivot baru menembus `point` lama tanpa *close* CL**).
  - **K4-B (`Fresh` vs `Aged` Control — `R19.5` + `R26.1`)**: Bucket evaluasi usia dalam **menit absolut** (**`<= 60 menit`**, **`61–240 menit`**, **`> 240 menit`**), `max_excursion_atr`, `near_miss_count`, & `intervening_controls` (`0` vs `>= 1`).
  - **K4-C & K4-E (Multi-Control 1 Swing / Cluster & Anti-Inducement Fibo Zona Discount/Premium — `R19.3`, `R19.5`, `R24.1`)**: Uji `C1 (Nearest)`, `C2 (Deepest)`, `C3 (Merge-Cluster — hanya merge jika gap <= 0.25 * ATR(14) & lolos R6)`; serta filter Fibonacci pada pasangan **`(Last Pivot High, Last Pivot Low)`** terkonfirmasi terakhir sebelum `Control.birth_bar` (`c0_bar < Control.birth_bar`, `span = Swing_High - Swing_Low > 0.0`; bila belum ada / `span <= 0.0`, setup dilewati untuk varian filter Fibo): untuk **BUY `Floor`**, `discount_depth = (Swing_High - Control.proximal) / span`; untuk **SELL `Roof`**, `premium_depth = (Control.proximal - Swing_Low) / span` (`F0`, `F-382_618` `>= 0.382`, `F-618_Only` `>= 0.618`, `F-382_Only` `0.382..0.618`, `F-618_Pref`) (*Primary Objective*: `Next-Touch Hold Rate` dengan guardrail `Sweep-to-Deeper-Control Rate` & min frekuensi setup).
  - **K4-D (Pergantian Layer Tanpa Posisi & Kelengkapan `1+1` vs `2+2`)**: Uji `K4-D1 (Adaptive Nearest)`, `K4-D2 (Anchor-Until-Expired)`, `K4-D3 (Distance-Gated Shift — shift bila proximal baru >= 1.0 * ATR(14) lebih dekat atau [0] lama touch == 0)`, serta `Q1 (1+1 PROVEN aktif + cadangan)` vs `Q2 (Wajib 2+2 PROVEN)`.
  - **K4-M (Syarat Nyentuh Pivot–Control)**: `M1 (Strict Overlap)` vs `M2 (Near-Miss <= 0.5x Base)` vs `M3 (Near-Miss <= 0.5x/1.0x ATR)`.

### 2.4. `TradingArea` & Zona Adaptif (`Special Condition "Closely"` — LOCKED Topik #4)
- **Syarat Aktif & Guardrail Inversi / Lebar Minimum (`R6` — LOCKED)**:
  - Minimal 1 `Roof` aktif dan 1 `Floor` aktif (`1+1` vs `2+2` diuji di `K4-D/Q`).
  - **Inversi**: Jika `Floor[0].point >= Roof[0].point` $\to$ `TradingArea` dinyatakan **`INVALID` (skip)**; dilarang melompat paksa ke layer `[1]`.
  - **Batas Keras Anti-Bug (`R6` + `R18.1` + `R30.1`)**: Order/setup di-skip jika melanggar invariant broker (`RETROSPEKTIF.md`: jarak `TP` & `Hard SL` wajib `>= MinBuffer 0.50 pt`), jika `area_width <= 2 * Spread`, atau jika **jarak risiko minimum setiap layer aktif (`min(Entry_to_CL)`) `< max(0.50 pt, 1.0 * Spread)`** (`INVALID_WIDTH`, sekaligus melindungi `CL-Base20` saat `BaseWidth` sempit).
- **Skala Persentase**:
  - `0%` = `Floor.point`
  - `100%` = `Roof.point`
- **Special Condition (`Closely` — Opsi D1 & `R19.4`)**:
  - Kotak `Touch` tetap Base Control asli; syarat `has_extreme_swing_close == True` mewajibkan `Last_Pivot` masih utuh **dan lebih ekstrem di luar `distal` Base** (`Last_Pivot.low < Floor.distal` / `Last_Pivot.high > Roof.distal`), lalu `extreme_swing_price` menggeser jangkar `0%` (`Floor.point`) / `100%` (`Roof.point`).
  - **Slot Uji Kage Bunshin `K4-F` (Fibo Cara A — Swing Selesai Sebelumnya `[Prev_Pivot -> Last_Pivot]`)**:
    - *Primary Objective*: **`Reversal Hold Rate`** di zona `0–25%` / `75–100%` pada **`K4-F0` (Off)** vs **`K4-F20` (`<= 0.236`)** vs **`K4-F38` (`<= 0.382`)**, dengan **guardrail** penurunan *False CL Rate* & `Area Fill Rate`.
- **Zona Eksekusi & Cut Loss**:
  - **Buy Area**: `0% – 25%`
  - **CL Buy Area**: diuji di `K5-CL` (kandidat awal `-15%` vs standar NFC `-5% / -7.5%`, **Cut Loss by close candle**)
  - **Sell Area**: `75% – 100%`
  - **CL Sell Area**: diuji di `K5-CL` (kandidat awal `115%` vs standar NFC `105% / 107.5%`, **Cut Loss by close candle**)
- **Slot Uji Kage Bunshin Eksekusi Entry (Bagian 1 Topik #5 — Diuji Memakai 3 Benchmark TP + Final Matrix, `R10` termasuk)**:
  - `E1` (*PAC Multi-Layer Limit Grid* `3–5` layer *uniform* di `0–25%`/`75–100%` dengan bobot *Equal Risk Slice* `1/N` dari `1R` per layer — `R19.5`) vs `E2` (*Single Limit*) vs `E3` (*Reaction / Market-on-Pivot Confirmation* — `R19.5` + `R24.2`: saat `c0` mencetak `DetectPIVOT` searah di zona, entry di `Open_Ask[t+1]` BUY / `Open_Bid[t+1]` SELL **hanya jika `close[t]` masih berada di dalam zona entry `0–25%` / `75–100%`**, `Open[t+1]` tidak gap menembus `CL`/`Hard SL` atau `TP - MinBuffer`, dan lolos `R18.1 + R30.1`).
  - `E-A` (*Wait-Exit-Zone*) vs `E-B` (*Immediate Unmitigated Levels* berdasarkan `virgin_execution_depth` sisi eksekusi — `R18.3`).
  - **`R10` (`Snapshot Siklus` Pending Limit `E1` saat `PROVEN Control` Baru Lahir — `R29.1`)**: Saat `>= 1` posisi terbuka, uji `Opsi A` (*Lock 1 Siklus Utuh* sampai TP/CL) vs `Opsi B` (*Batalkan Sisa Pending Limit* **hanya saat lahir `PROVEN Control` baru searah yang menggantikan/menggeser `[0]`**, bukan `CANDIDATE` atau `Control` lawan, dengan pagar larangan buka siklus searah baru sebelum siklus lama selesai). Bila `0` posisi terbuka, pending limit lama langsung dibatalkan (`R17.5C`).
  - *Primary Objective*: **`Net Expectancy (R)`** setelah biaya nyata (serta melaporkan **`Net Expectancy per 1R Deployed`** & **`Return-to-DD Ratio`** per `R27.4` agar `E1/E-B` vs `E2/E3` adil); **Guardrails**: konsisten di $\ge 2/3$ Benchmark TP, `Max DD (R)`, `PF`, & min jumlah trade.
- **Aturan *Virgin / Unused Area* & Slot Uji `K5-VIR` (Bagian 2 Topik #5)**:
  - **Aturan Mutlak (*Intra-Visit*, anti `INCIDENT-001`)**: Di dalam 1 kunjungan (`in_zone == True`), level yang sudah tersentuh/terisi (`deepest_touch`) **dilarang dipasang ulang**.
  - **Kage Bunshin `K5-VIR` (`Touch #2` $\to$ `Touch #3+`)**: *Primary Objective* = **`Net Expectancy (R)`** (guardrail: `PF`, `Payoff Ratio`, `Fill Rate`, `Touch #3+ CL Hit Rate`) di atas 3 Benchmark TP untuk:
    - `V1 (Strict Virgin Depth — Gaya DEC-018)`: Pada kunjungan berikutnya, hanya sisa kedalaman yang belum pernah tersentuh (`deepest_touch` $\to$ `0%`/`100%`) yang boleh dipasangi order.
    - `V2 (Reset per Touch Cycle + Kurangi Layer — Gaya Live Tjdb1NqFO0w)`: Area `0–25%` / `75–100%` kembali terbuka untuk `Touch #3`, tetapi jumlah layer/risiko dikurangi (misal `-50%`).
    - `V3 (> 50% Untouched Depth Gate)`: Jika `deepest_touch` sebelumnya menembus $> 50\%$ lebar area entry (`< 12.5%` Buy / `> 87.5%` Sell), area dianggap terkuras dan kunjungan berikutnya di-skip total.
- **Cut Loss by Close Candle (`K5-CL`) & Emergency Hard SL Broker (`K5-HSL`) (Bagian 2 Topik #5)**:
  - **Temuan Riset NFC (`Tjdb1NqFO0w`, `K8ieGJFUyeg`, `oQB9OTj18MQ`)**: Live NFC menaruh CL `20%–30%` dari lebar area entry di luar `Floor`/`Roof` (`= -5% / -7.5%` dan `105% / 107.5%` dari `TradingArea`), bukan `-15% / 115%`.
  - **Kage Bunshin `K5-CL`**: Menguji **`CL-5` (`-5% / 105%`)**, **`CL-7.5` (`-7.5% / 107.5%`)**, **`CL-10` (`-10% / 110%`)**, **`CL-15` (`-15% / 115%`)**, dan **`CL-Base20` (`min(point, distal) - 0.20 * BaseWidth` Floor / `max(point, distal) + 0.20 * BaseWidth` Roof — `R19.4`)** (*Primary Objective*: **`Net Expectancy (R)`**; guardrails: `PF`, `Save-and-Recover Rate`, `Max DD (R)`).
  - **Absolute Broker Order Invariant (`RETROSPEKTIF.md` — Tanpa Toleransi)**:
    - `BUY`: `Hard_SL < Entry - MinBuffer` (crash/reject jika terbalik; dilarang memakai fallback `max(..., 0.1)`).
    - `SELL`: `Hard_SL > Entry + MinBuffer` (crash/reject jika terbalik).
  - **Kage Bunshin `K5-HSL` (Emergency Hard SL MT5)**: Menguji jarak proteksi spike/news **`-38.2% / 138.2%`** vs **`-50% / 150%`** vs **`3x lebar area entry` (`-75% / 175%` — gaya `Tjdb1NqFO0w`)** (*Primary Objective*: **`Net Expectancy (R)`**; **Hard Guardrail**: `Max DD (R)` & `Worst Single Cycle Loss (R)`).
- **Aturan Simulator, Biaya, Lot Sizing, & Eksekusi MT5 (`R7–R9, R13, R15–R16` — LOCKED)**:
  - **Asimetri `Bid` vs `Ask` (`R7`)**: Parquet memakai harga **Bid** + `mean_spread`:
    - **BUY**: `BUY_LIMIT` fill di `Low_Bid + mean_spread <= Limit`; `TP` / `Close CL` / `Hard SL` dieksekusi di **Bid**.
    - **SELL**: `SELL_LIMIT` fill di `High_Bid >= Limit`; `TP` di `Low_Bid + mean_spread <= TP`; `Hard SL` di `High_Bid + mean_spread >= Hard_SL`; `Close CL` cek **`Close_Bid >= CL`**.
  - **Rollover, Gap, & Intra-Bar Worst-Case (`R8`, `R9`, `R18.4`)**:
    - Gap melewati `Hard SL` dieksekusi di **`Open` bar gap**. Jika bar pembuka pasca-gap melampaui harga `LIMIT` (`Open_Ask < BuyLimit` / `Open_Bid > SellLimit`), isi di **`Open_Ask` / `Open_Bid`** (dan langsung cek *worst-case* `Hard SL` di `Open`). Sanitasi `mean_spread <= 0.0` memakai rolling median 100 bar. Tanpa hardcode jam rollover (gunakan `mean_spread` historis nyata + batas alami `R6`).
    - Intra-bar 1 bar: `Fill + Hard SL` $\to$ terisi lalu kena `Hard SL`; `Fill + TP` $\to$ hanya `Fill` di bar `t` dan cek `TP` mulai `t + 1`; `Fill + Close CL` $\to$ terisi lalu keluar di `Close CL`.
  - **Biaya Broker-Agnostic (`R13`, `R20.4`)**: `commission = 0.0` (*configurable*, tidak double-counting di atas spread Standard Parquet); `slippage` (`0.05 pt` configurable) **hanya** dikenakan pada eksekusi **Market** (`Close CL`, exit `[NARUTO]`) dan **Stop** (`Hard SL`), **tidak** pada fill `LIMIT ORDER`. Finalis diuji *Cost Sensitivity* realistis: `1.0x` biaya nyata vs stress slippage **`+0.15 pt`** & **`+0.30 pt`** pada market/stop exit (`Net Expectancy (R) > 0`).
  - **Lot Sizing & Penyebut `1R` (`R15`, `R18.2`, `R27.4`)**:
    - **Di Kage Bunshin**: Wajib **`Fixed-Risk 1R` Non-Compounding**, di mana **`1R` dihitung terhadap jarak ke `CL`**, memakai *Fixed Per-Layer Risk Slice* (`1R / N_total_layers` per layer; untuk `E-B` atau `V1`, hanya sisa layer yang dipasang sehingga total risiko `<= 1R` — `R18.2`), disertai laporan wajib **`Net Expectancy per 1R Deployed`** (`Total Net PnL R / Total Risk Deployed R`) & **`Return-to-DD Ratio`** (`R27.4`), + sanity check `Raw Pips` & `Median R`. Jika `Hard SL` tersentuh *wick* sebelum candle close, **seluruh sisa pending limit siklus tersebut wajib langsung dibatalkan**.
    - **Di Forward Test / Live Trading**: Memakai **`% Equity` Risk-Based** ke `CL` dengan **Hard Ceiling Modal** (`lot = min(lot_CL, lot_max_HardSL)`), floor lot broker `0.01`, durabilitas `5.000–10.000 pips`, dan *Daily Equity Circuit Breaker* `-1.0%`.
  - **Guardrail Teknis MT5 & Performa (`R16`)**: Format `comment` MT5 `<= 31 char` (misal `E2_<TF>_<CID>_T<touch>_L<layer>`) + unit test batas 31 char; eksekusi atomik saat `Close CL`/`Hard SL` (tutup seluruh posisi aktif + batalkan seluruh pending limit siklus); `ControlRegistry` memisahkan `active_controls` vs `archived_controls` dengan *bit-for-bit parity*.

### 2.5. Take Profit, `Opposing Control` & `[NARUTO]` (LOCKED — Topik #6 + `R24`, `R29.2`, `R30.2`)
- **Titik Sentuh `Opposing Control` (*Penghalang* — `R18.3` + `R29.2`)**: Dikunci pada **`proximal`** (*bibir depan yang pertama kali disentuh harga*) pada **`ControlRegistry` LIVE terbaru** (tetap membaca zona penghalang baru yang muncul di tengah jalan meski `Snapshot Siklus` `R17.5C` sedang mengunci koordinat target awal), dengan syarat posisi sedang **floating profit bersih** di atas biaya spread. Dicek pada **Bid** (`High_Bid >= Roof.proximal`) untuk BUY, dan pada **Ask** (`Low_Bid + mean_spread <= Floor.proximal`) untuk SELL (`R18.3`).
- **Slot Uji Kage Bunshin `K6-OPP` (`Opposing Control` + `Partial Close & BEP` — `R19.6`, `R24.3`, `R30.2`)**:
  - Definisi penghalang (`R5`): **`O1-Proven`** (*Hanya `PROVEN` opposing Control*) vs **`O1-VirginAll`** (*`CANDIDATE` virgin `touch == 0` + `PROVEN`*) vs **`O2`** (*Hanya opposing Control dari swing penjemputan terbaru*) vs *Tanpa Filter*.
  - Perlakuan saat menyentuh `proximal` Opposing Control:
    - `P0` (*Ignore Opposing — Baseline*), `P1` (*Close All*), `P2` (*Adaptive Partial + BEP* — `R24.3` + `R30.2`: 1 posisi close 100%; `>= 2` posisi close 50% volume berurutan dari **layer paling dangkal dekat `50%` (`L1 -> L2`)** agar layer terdalam tetap jadi runner — pada lot mikro `0.01` di Stage 4 tutup tiket penuh paling dangkal lebih dulu — + SL sisa ke `Weighted Avg BEP + 0.15 pt` BUY / `- 0.15 pt` SELL yang dihitung hanya dari **posisi tersisa** dan hanya digeser secara *monotonic* bila di sisi profit aman **`CurrentBid - BEP_SL >= MinBuffer`** BUY / **`BEP_SL - CurrentAsk >= MinBuffer`** SELL, *wick-triggered*), `P3` (*Adaptive Partial — Tanpa BEP*, close 50% volume dari layer paling dangkal tanpa menggeser SL sisa dari `CL`/`Hard SL`), `P4` (*Reaction-Confirmed Opposing Exit*: butuh konfirmasi candle reversal / `DetectPIVOT` lawan di zona opposing selama masih net profit).
  - *Primary Objective*: **`Net Expectancy (R)`** (plus `per 1R Deployed` & `Return-to-DD`) setelah biaya nyata (*Guardrails*: `Profit Factor`, `Payoff Ratio`, `Max DD (R)`, `Opposing Rejection Rate`, `Premature BEP Sweep Rate` — anti-regresi `DEC-018`).
- **Slot Uji Kage Bunshin `K6-NAR` (Target TP Utama & `[NARUTO]` Smart Pantau — `R19.7` + `R24.4`)**:
  - Target bersih (*Clean Path*): `TP-50`, `TP-75`, `TP-50 + Runner` (close 50% di `50%`, sisa *uncapped*).
  - Mekanisme Trailing Runner (`R24.4`): `T-Pivot` (`Pivot.low - spread` BUY / `Pivot.high + spread` SELL, **wick-triggered**), `T-Control` (`Control.distal` milik `PROVEN` searah baru pasca-entry, **close-triggered**, Hard SL tetap di `K5-HSL`) — keduanya memakai *monotonic ratchet* aktif setelah `>= +0.5R` / `TP-50`, `T-ATR` (`1.5x` vs `2.5x ATR(14)`), `T-None` (*Pure Fixed Target*).
  - Reversal Guardian di luar Opposing Control (aktif hanya saat profit `>= +0.5R` — `R24.4` + `R29.2`): `N1` (*Pure PAC Structure*: dipicu **hanya oleh `DetectControl` berlawanan arah yang baru lahir** di `ControlRegistry` live, bukan `DetectPIVOT` minor) vs `N2` (*Candle Reversal Pattern*: Engulfing atau Pin Bar wick `>= 60%`).
  - `K6-TOUCH-TP`: Target TP adaptif untuk `Touch #3+` (lebih konservatif) vs target tetap.
  - *Primary Objective*: **`Net Expectancy (R)`** (plus `per 1R Deployed` & `Return-to-DD`) setelah biaya nyata (*Guardrails*: `Max DD (R)`, `PF`, *Cost Sensitivity*, konsisten lintas rezim IS + fraktal `M5/M30`).
- **Protokol Evaluasi 2-Lapis (Entry × Exit — `R26.2`, `R27.2`)**:
  1. **Lapis 1**: Entry Topik #5 (`E1/E2/E3`, `E-A/E-B`, `R10`) diuji di atas **3 Benchmark TP** (`Bench-1: TP-50 + Close All di Opposing`, `Bench-2: Partial + T-Pivot Runner ke 75%`, `Bench-3: Pure TP-75`) pada `IS-Train` (*Equal-Regime Weighting*) untuk membuktikan konsistensi tanpa bias 1 TP; bawa **Top-2/Top-3** yang konsisten di $\ge 2/3$ Benchmark TP.
  2. **Lapis 2**: Final Tournament **`Top Entry × Top TP/Naruto`** diseleksi pada **`IS-Train`** (**`M5 2016–2024` + `M3 2020–2024` + `M1 2024`** + kompatibilitas `M1 2020–2023` & fraktal independen **`M5/M30 2016–2019`**), lalu diverifikasi **1x pada `IS-Val` (`2025 M1+M5`)** (*Stability Gate* `R20.2`/`R27.1` & *Occam* `R20.4`), barulah finalis diuji **1x pada Out-of-Sample Disegel (`M1 2026` + kontrol `M5 2026`)** + *Cost Sensitivity* (`+0.15 / +0.30 pt`).

---

## 3. Daftar Slot Pending (Menunggu Konfirmasi / Uji Data)

| ID Topik | Area | Status | Ringkasan Pertanyaan Terbuka |
| :--- | :--- | :--- | :--- |
| **Q1** | `DetectPIVOT` | `LOCKED` | Struktur 2 Jalur (NFC 2-candle & Impulsive Engulfing/RBD/DBR `low[c1] > open[c2]` / `high[c1] < open[c2]`) terkunci. Ambang `dominant body` ikut Q2; `min_departure` masuk Kage Bunshin. |
| **Q2** | `DetectControl` | `LOCKED` | Struktur `1 Leg-In + (1..3) Base + 1 Leg-Out`, batas strict `open[Leg-In]` & break wick-to-wick Base (`close[Leg-Out]`), koordinat Base wick-to-wick, dan metrik Kage Bunshin (`1A/1B + Endurance + Placebo + Walk-Forward`) terkunci. |
| **Q3** | `Touch & Expiry` | `LOCKED` | Visit State Machine (4 Clone reset incl. `DetectPIVOT`), hitung touch sejak `Leg-Out+1` (Pivot = #1), posisi hidup s/d close CL, close CL = hangus, serta matriks Kage Bunshin `Max Touch` (`2/3/4`) & `Wick Tembus Point` terkunci. |
| **Q4** | `Lookback & Closely` | `LOCKED` | `ControlRegistry` + `PivotRegistry` (Timeline A), Snapshot CL mutlak + `BOS` otomatis geser, serta rancangan Kage Bunshin `K4-A..K4-F` (termasuk Fibo Inducement `0.382/0.618` & Closely Cara A `.2 vs .3`) terkunci. |
| **Q5** | `Entry & Broker Guardrail` | `LOCKED` | Bagian 1 (`E1/E2/E3`, `E-A/E-B` via 3 Benchmark TP) & Bagian 2 (`K5-VIR` Virgin Area, `K5-CL` `-5%..-15%` vs `Base20`, `K5-HSL` Hard SL + Invariant anti-inverted SL, serta `Fixed-Risk 1R Non-Compounding` di Kage Bunshin vs `% Equity` di Forward Test) terkunci. |
| **Q6** | `TP / Naruto / Kage Bunshin` | `LOCKED` | `proximal Opposing Control`, matriks `K6-OPP` (`P0..P4`), `K6-NAR` (`TP-50/75/Runner`, `T-Pivot/Control/ATR/None`, `N1 vs N2`, `K6-TOUCH-TP`), dan Protokol 2-Lapis terkunci. |
| **R1–R16** | `Pre-Stage 1 Review (Attempt 1)` | `LOCKED` | Seluruh 16 celah logika, edge-case trading (Bid/Ask, Gap `Open`, Intra-Bar Worst-Case, `Snapshot CL` pending limit), bias riset (OOS segel `M1 2026`, anti-survivorship `Touch #1`, *broker-agnostic cost*, Sequential + Top-3 + Stability Gate), serta guardrail teknis (`1R` ke `CL`, comment MT5 `<= 31 char`, eksekusi atomik, active/archived registry) terkunci di `docs/engine2/REVIEW_ENGINE2.md`. |
| **R17–R21** | `Pre-Stage 1 Review (Attempt 2)` | `LOCKED` | Penguncian timeline `proving_pivot` (`c_ext >= touch >= birth+1`), anti-double-count `R4`, `K4-M` Near-Miss `Opsi A`, urutan Gelombang 1 bebas sirkular, expiry non-aktif (`distal`) & `Snapshot Siklus` penuh (`R17`); batas min `CL >= max(0.50, Spread)`, `Equal Risk Slice`, tracker Bid vs eksekusi `Ask/Bid`, `Gap Limit Fill` & sanitasi spread (`R18`); definisi eksak Placebo `> P95`, `ATR(14)` RMA, `K4-E` zona discount/premium, `K4-F` & `CL-Base20`, `E1`/`E3`/`K4-B`/`C3`/`K4-D3`, `K6-OPP`/`K6-NAR` (`R19`); protokol *Period-Matched Multi-Regime* (`M5/M3/M1` + fraktal `M5/M30 2016–2019`), Stability Gate per-tahun & simetri BUY/SELL, *Occam* lintas-rezim & *Cost Sensitivity* (`R20`); serta checklist refactor `LLMTradingBridge.mq5` Stage 4 (`R21`) terkunci di `docs/engine2/REVIEW_ENGINE2_ATTEMPT2.md`. |
| **R22–R31** | `Pre-Stage 1 Final Gate (Attempt 3)` | `LOCKED` | Penguncian `DetectPIVOT` (`range == 0`, tie-breaker `c_ext`, `A-Strict` penuh, arah `c0` Jalur B) & ikatan geometris `R17.1` `proving_pivot` (`R22`); urutan loop 5-langkah intra-bar, `Max Touch = K` valid lalu expired, sortir `[0]`/`[1]` & resolusi `K4-D2` vs `R17.5B` (`R23`); rumus harga eksak `K4-E` Fibo, syarat zona `E3`, layer `P2` + BEP sisa, `T-Pivot`/`T-Control`/`N1` (`R24`); selector harian `00:00 UTC` anti-whipsaw + paritas Stage 3 (`R25`); skala menit `K4-B` & *Equal-Regime Weighting* (`R26`); Stability Gate `M3`, *Internal Holdout `2025`*, Placebo `Q1` dari `c0`, & metrik `per 1R Deployed` (`R27`); tambahan Bridge `R21.5–R21.8` (`Bid` OHLC, mapping tiket, `MODIFY_POSITION`/`PARTIAL_CLOSE`, `OnInit/OnTimer`) (`R28`); trigger `R10 Opsi B` & live `Opposing/N1` (`R29`); `min(Entry_to_CL)` & lot mikro `P2` (`R30`); serta `engine_2_active`/`engine_2_timeframes` di dashboard (`R31`) terkunci di `docs/engine2/REVIEW_ENGINE2_ATTEMPT3.md`. |

---

## 4. Roadmap Tahap Selanjutnya & Posisi Checkpoint Saat Ini

**Posisi Saat Ini**: **`STAGE 0 + PRE-STAGE 1 REVIEW ATTEMPT 1, 2, & 3 SELESAI (Q1–Q6 & R1–R31 LOCKED)` — Belum Ada Kode Engine 2 (`src/engine2/`) yang Ditulis.**  
**Branch Aktif**: `docs/engine2-review-attempt3`  
**Audit Dashboard Terkait**: `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`  
**Review Audit Terkait**: `docs/engine2/REVIEW_ENGINE2.md` (`R1–R16`), `docs/engine2/REVIEW_ENGINE2_ATTEMPT2.md` (`R17–R21`), & `docs/engine2/REVIEW_ENGINE2_ATTEMPT3.md` (`R22–R31`)

| Tahap | Nama Tahap | Ruang Lingkup & Deliverable Utama | Gerbang Lulus (*Exit Criteria*) | Status |
| :--- | :--- | :--- | :--- | :--- |
| **Stage 0** | **Brainstorming, Spec Locking (`Q1–Q6`) & Review (`R1–R31`)** | Penyusunan & penguncian penuh `PLAN_ENGINE2.md`, `BRAINSTORMING_ENGINE2.md`, `REVIEW_ENGINE2.md`, `REVIEW_ENGINE2_ATTEMPT2.md`, `REVIEW_ENGINE2_ATTEMPT3.md`, dan audit kesiapan dashboard (`DASHBOARD_AUDIT_ENGINE2.md`). | Semua aturan mutlak, guardrail risiko, konstanta eksak, urutan loop intra-bar, & slot Kage Bunshin terdokumentasi dengan *Zero Assumptions*. | **`DONE` (`KITA DI SINI`)** |
| **Stage 1** | **Implementasi Core Deterministik (`src/engine2/` + Unit Tests)** | Membangun `models.py` (anti-inverted SL invariant + comment MT5 `<= 31 char`), `detectors.py` (`DetectPIVOT` incl. `R2/R3/R22`, `DetectControl` incl. `R1/R22.1`, `ATR(14)` RMA), `registry.py` (`PivotRegistry`, `ControlRegistry` active vs archived, `R4/R17/R22.4` kronologi & ikatan geometris `proving_pivot`, urutan loop 5-langkah `R23.1`, Visit State Machine `Max Touch` `R23.2` + Bid vs eksekusi `Ask/Bid`, sortir 2-Layer & `K4-D2` vs `R17.5B` `R23.3`, `Closely`, `Snapshot Siklus` incl. `R10/R17.5C/R29`), `trading_area.py` (`R6/R18.1/R30.1` inversi/lebar min/`min(Entry_to_CL)`), `naruto.py` (`R5/R18.3/R19.6/R19.7/R24.3/R24.4/R29.2`), dan `simulator.py` (Bid/Ask, Gap `Open`, Worst-Case Intra-Bar, `Fixed-Risk 1R` slice ke `CL` + `per 1R Deployed` `R27.4`, `E3` `R24.2`, slippage Market/Stop only, atomic exit). | `pytest tests/engine2/` lulus 100% (uji `c0` anti-repaint, bar `range == 0`, ikatan geometris `proving_pivot`, crash test inverted SL, batas 31 char comment, worst-case intra-bar, Bid/Ask tracker, & bit-for-bit parity). | `NEXT` |
| **Stage 2** | **Verifikasi Visual (*Chart Sanity Check*) & Pemisahan UI Dashboard** | (a) Render sampel chart M1/M5 XAUUSD (kotak `Control`, `Pivot`, `Roof[0..1]/Floor[0..1]`, `TradingArea`, `Closely`) untuk verifikasi mata manusia; (b) Refactor tab Dashboard (`src/dashboard/`) dengan *Global Engine Scope* & `engine_2_active`/`engine_2_timeframes` (`R31`) agar Engine 1 & Engine 2 tidak saling menimpa (`DASHBOARD_AUDIT_ENGINE2.md`). | Deteksi Python cocok 100% dengan pembacaan manual chart; dashboard terisolasi rapi per engine. | `QUEUED` |
| **Stage 3** | **Riset Empiris *Kage Bunshin* (3 Gelombang)** | Di `data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet` (plus resample `M3/M5/M15/M30` deterministik) dengan protokol **`R11` + `R14` + `R20` + `R25–R27`** (**`IS-Train`: `M5 2016–2024` + `M3 2020–2024` + `M1 2024`** [*Equal-Regime Weighting*], kompatibilitas `M1 2020–2023`, fraktal independen **`M5/M30 2016–2019`**; **`IS-Val` 1x: `2025 M1+M5`**; **OOS Disegel 1x Run: `M1 2026` + kontrol `M5 2026`**):<br>• **Gelombang 1 (`R17.4` bebas sirkular — Fisika Zona tanpa lot/layer/PF)**: `Q2` (pakai `R1`), `Q1` Top-3 (`Swing Survival Rate` + Placebo dari `c0` `R27.3` + cek `Proving Lift` via `R1`), `Q3` (`R1..R4`, `Max Touch 2/3/4`, `W-Loose/Strict` + re-check Top-3 `Q1`), `Q4` (`K4-M`, `K4-A..K4-F` incl. `R24.1` & `R26.1`, `1+1 vs 2+2`) vs Placebo (`> P95`).<br>• **Gelombang 2 (Entry & CL — `Fixed-Risk 1R` slice ke `CL` + `per 1R Deployed` `R27.4`)**: `E1/E2/E3`, `E-A/E-B`, `R10`, `K5-VIR`, `K5-CL`, `K5-HSL` di atas 3 Benchmark TP.<br>• **Gelombang 3 (`[NARUTO]` & Final Tournament)**: `K6-OPP` (`R5`), `K6-NAR`, `K6-TOUCH-TP`, lalu `Top Entry × Top TP` pada `IS-Train` + *Occam* lintas-rezim + verifikasi `IS-Val (2025)` + paritas Selector `R25` + *Cost Sensitivity* (`+0.15 / +0.30 pt`), lalu **1x ujian final pada `M1 2026` (OOS)**. | Mengalahkan Placebo (`> P95`), profit bersih positif (`Net Expectancy (R) > 0`), lolos *Stability Gate* `M5`/`M3`/`M1`, simetri BUY/SELL, `IS-Val (2025)`, uji fraktal `M5/M30`, *Cost Sensitivity*, dan OOS `M1 2026`. *(Jika gagal, evaluasi & perbaiki logika di sini.)* | `QUEUED` |
| **Stage 4** | **Integrasi MT5 Bridge & *Forward Test* Inkubasi** | (a) Refactor wajib `bridge/mt5/LLMTradingBridge.mq5` & `src/bridge/server.py` (`R21.1–R21.8`: hapus silent auto-repair SL, ganti duplicate guard `0.50 pt` ke exact `comment` dedup, tambah `comment` di `CLOSED_TRADE` + receipt penuh + mapping lokal tiket/position_id `R21.6`, hardening `MODIFY_POSITION`/`PARTIAL_CLOSE` `R21.7`, hapus hardcode magic `1001` di `OnInit`/`OnTimer` `R21.8`, bangun OHLC live `Bid` UTC `TimeGMT()` aligned `:00` UTC & TF kelipatan clock UTC `R21.5`); (b) Hubungkan Engine 2 pemenang ke MT5 Bridge dengan **Selector Harian `00:00 UTC` anti-whipsaw (`R25`)**, `% Equity` risk-based ke `CL` + Hard Ceiling `lot_max_HardSL` + *Daily Circuit Breaker `-1%`* + floor lot `0.01` + rounding `P2` `R30.2` + eksekusi atomik & comment `<= 31 char` pada akun Demo/Cent, lalu jalankan **Disparity Audit (Backtest OOS vs Forward VPS)**. | EA & bridge lulus audit OHLC Bid UTC, mapping tiket, receipt & anti-inverted SL; performa live selaras dengan ekspektasi backtest OOS tanpa anomali whipsaw/slippage/SL. | `QUEUED` |
| **Stage 5** | **Live Trading** | Promosi Engine 2 ke akun live dengan monitoring dashboard terpisah dan circuit breaker aktif. | Lulus gerbang Inkubasi Stage 4. | `QUEUED` |
