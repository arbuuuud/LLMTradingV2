# Master Plan: Engine 2 (PAC — Pivot & Control Clean-Slate Engine)

**Status**: `SPEC LOCKED — READY FOR IMPLEMENTATION & KAGE BUNSHIN`  
**Branch**: `docs/engine2-pac-brainstorming`  
**Brainstorming Log**: `docs/engine2/BRAINSTORMING_ENGINE2.md`  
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

---

## 2. Spesifikasi yang Sudah Terkonfirmasi (Confirmed Rules)

### 2.1. Core Function 1 — `DetectPIVOT(Period, window=5)` (LOCKED — Topik #1)
- **Konvensi Indeks**: `c0` = *newest closed candle*, `c1` = 1 candle lalu, ..., `c4` = 4 candle lalu (window 5 candle `[c4, c3, c2, c1, c0]` pada timeframe `Period`). Hanya memakai *closed candle* (anti-repaint).
- **Kandidat Ekstrem (`c_ext`)**:
  - **Pivot High**: Candle dengan `High` tertinggi (`max High`) di dalam window `[c4..c0]`.
  - **Pivot Low**: Candle dengan `Low` terendah (`min Low`) di dalam window `[c4..c0]`.
- **Aturan 2 Jalur Terpadu (`Pivot = True` jika SALAH SATU terpenuhi, menandai `pivot_candle = c_ext`)**:
  1. **Jalur A — Pembalikan Bertahap (Aturan 2 Candle Counter Close — NFC)**:
     - `c_ext` berada di `c4`, `c3`, atau `c2`.
     - Setelah `c_ext`, terbentuk **minimal 2 candle *close* berlawanan arah** yang berakhir di `c0` (Pivot High: 2 candle bearish `close < open`; Pivot Low: 2 candle bullish `close > open`).
  2. **Jalur B — Pembalikan Impulsif (Engulfing & RBD/DBR Disatukan)**:
     - `c0` berlawanan arah, memenuhi syarat **Impulse (`dominant body`)**, dan **`close[c0]` menembus batas ekstrem `c1`** (`close[c0] < low[c1]` untuk Pivot High; `close[c0] > high[c1]` untuk Pivot Low), dengan `c_ext` pada salah satu pola berikut:
       - **Pola 2-Candle (Engulfing / Sweep)**: `c_ext` adalah `c1` (atau `c0` sendiri yang sempat mencetak ekstrem baru lalu berbalik *close* menembus `low[c1]` / `high[c1]`).
       - **Pola 3-Candle (RBD / DBR)**: `c_ext` adalah `c2` (atau `c1`) dengan syarat:
         - **RBD (Pivot High)**: `c2` bullish (`dominant body`), `low[c1] > open[c2]` (*strictly greater*, base `c1` tidak menyentuh/menembus `open[c2]`), `c0` bearish (`dominant body`) dengan `close[c0] < low[c1]`.
         - **DBR (Pivot Low)**: `c2` bearish (`dominant body`), `high[c1] < open[c2]` (*strictly less*, base `c1` tidak menyentuh/menembus `open[c2]`), `c0` bullish (`dominant body`) dengan `close[c0] > high[c1]`.
- **Slot Uji Empiris (Kage Bunshin)**:
  - `min_departure` (jarak minimum harga meninggalkan `pivot_candle` — misal `0` vs `0.5*ATR` vs `1.0*ATR` vs keluar dari base Control) ditetapkan sebagai variabel uji data historis karena tidak ada angka fixed pips/persen baku di sumber referensi.
  - Ambang kuantitatif `dominant body` diselaraskan dari **Topik #2 (`DetectControl`)**.

### 2.2. Core Function 2 — `DetectControl(Period, window=5)` (LOCKED — Topik #2)
- **Formasi di Window `[c4, c3, c2, c1, c0]`** (`c0` = *newest closed candle* sebagai `Leg-Out`):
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
- **Slot Uji Empiris (Kage Bunshin — Opsi C, Dijalankan Setelah Semua Aturan Entry Terkunci)**:
  - **Parameter yang diuji**: kombinasi rasio `dominant body` vs `dominant wick` (`body/range`) dan filter minimum ukuran `Leg-Out` vs `ATR` (juga berlaku ke syarat `dominant body` di `DetectPIVOT`).
  - **Catatan Realitas**: Saat implementasi, `Kage Bunshin` dijalankan pada data historis XAUUSD (`data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`).
  - **Metrik Validasi Zona Murni (Tanpa Halusinasi Jarak Moonshot)**:
    1. **Metrik 1 (Dual-Check Hold Rate)**:
       - `1A (Struktural)`: Harga memantul dari `proximal` $\ge 1.0\times \text{ZoneWidth}$ sebelum *candle close* menembus `distal`.
       - `1B (Penggaris Tetap)`: Harga memantul dari `proximal` $\ge 1.0\times \text{ATR}$ (dan $\ge 3\times \text{Spread}$) sebelum *candle close* menembus `distal`.
    2. **Metrik 2 (Multi-Touch Endurance)**: Survival rate pada sentuhan #1, #2, #3, #4 sebelum *candle close* menembus `distal`.
    3. **Anti-Illusion Guard**: Wajib mengalahkan **Kotak Acak (Placebo)** dengan lebar & ATR yang sama, serta konsisten pada uji periode terpisah (*Walk-Forward* misal `2016–2021` vs `2022–2026`) di `data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`. *(Metrik 4 `Pivot-Proven Lift` diuji setelah kombinasi `DetectPIVOT + DetectControl` lengkap.)*

### 2.3. Object `Langit` (`Roof` & `Floor`), Registry & Siklus Hidup (LOCKED — Topik #3 & #4)
- **Arsitektur Dua Memori (Timeline A — Bebas Discrepancy)**:
  - **`ControlRegistry`**: Menyimpan setiap `RBR`/`DBD` dari `DetectControl` beserta riwayat hidupnya per bar (`status = CANDIDATE | PROVEN | EXPIRED`, `touch_count`, `in_zone`, `wick_swept_point`, `bar_age`, `ATR_birth`, `max_excursion_atr`, `near_miss_count`, `intervening_controls`, `has_extreme_swing_close`, `extreme_swing_price`). Pencarian lookback berbasis daftar zona hidup (tanpa batas candle kaku).
  - **`PivotRegistry`**: Menyimpan seluruh `Pivot` valid dari `DetectPIVOT`.
  - **2 Peran Pivot yang Terpisah Jelas**:
    1. *Swing Ekstrem Sebelum Control (`has_extreme_swing_close`)*: Saat `Control` baru lahir, cek **1 Pivot terakhir sebelumnya** di `PivotRegistry` yang masih utuh & lebih ekstrem; dicatat sebagai memori struktur.
    2. *Proving Pivot Sesudah Control (`Timeline A`)*: `Control` baru lahir berstatus **`CANDIDATE`**. Ia baru naik menjadi **`PROVEN` (`Floor`/`Roof`)** setelah harga menyentuh Control dan membentuk `proving_pivot` di `PivotRegistry`.
- **Atribut Object `Roof` / `Floor`**:
  - `pivot_candle` (`proving_pivot` dan/atau `extreme_swing_candle`), `control_zone` (`proximal` & `distal`), `point` (default `distal` Base Control, atau `extreme_swing_price` saat *Closely*), `touch_count`, `wick_swept_point`.
- **Mekanisme Pembentukan & Touch #1**:
  1. `Control` lahir $\to$ masuk `ControlRegistry` (`CANDIDATE`), mencatat flag `has_extreme_swing_close` jika memenuhi kondisi *Closely*.
  2. Harga menyentuh `Control` dan memantul membentuk `proving_pivot` $\to$ naik menjadi `PROVEN` (`Floor` untuk RBR / `Roof` untuk DBD).
  3. **`touch_count` Awal (Anti *Spent-Area Blindness*)**: Dihitung sejak `Leg-Out + 1` hingga `proving_pivot` terbentuk (`touch_count = 1` saat object tercipta).
- **Definisi 1 Touch (Visit State Machine)**:
  - Saat harga memasuki zona `[proximal .. distal]`: `touch_count += 1` dan `in_zone = True`. Selama masih di dalam zona (`in_zone == True`), sentuhan baru tidak bertambah.
  - **Aturan Reset `in_zone = False` (Slot Uji Kage Bunshin — 4 Clone)**:
    - `R1`: 1 candle penuh berada di luar `proximal`.
    - `R2`: `close` menjauh dari `proximal` $\ge 1.0\times \text{LebarBase}$.
    - `R3`: Harga menjauh dari `proximal` $\ge 1.0\times \text{ATR}$.
    - `R4`: Harga memantul membentuk **`DetectPIVOT` valid** *(murni PAC)*.
    - *Objective*: Mengukur *Next-Touch Hold Rate* & pemisahan antar-visit agar konsolidasi tidak terpecah menjadi touch palsu.
- **Batas Expiry (`Max Touch`) & Early Invalidation**:
  - **Posisi Aktif**: Tetap hidup selama belum ada *close candle* di area CL (`<= -15%` Buy / `>= 115%` Sell) *(LOCKED — tanpa Kage Bunshin)*.
  - **Area saat Close Tembus CL (`-15%`/`115%`)**: Object **langsung hangus/expired seketika** *(LOCKED)*.
  - **Slot Uji Kage Bunshin — `Max Touch` (3 Clone, tanpa lot/layer/profit factor)**: `T1 (Max 2)`, `T2 (Max 3 — NFC)`, `T3 (Max 4)` vs Kotak Acak.
  - **Slot Uji Kage Bunshin — `Wick Tembus Point` (Tanpa Close Body)**: `W-Loose` vs `W-Strict`.
- **Antrian 2-Layer & Slot Uji Kage Bunshin Topik #4 (`K4-A .. K4-F`)**:
  - **Aturan Mutlak Pergantian Layer**:
    1. Jika `Roof[0]`/`Floor[0]` lawan sudah tembus *close* (BOS), `PROVEN Control` terdekat baru otomatis menjadi layer `[0]` baru dan layer lama bergeser ke `[1]`.
    2. Jika masih ada **posisi terbuka**, garis CL `TradingArea` **wajib di-lock (snapshot)** dan tidak boleh digeser oleh `Control` baru (`RETROSPEKTIF.md` anti-SL terbalik).
  - **K4-A (Update `point` saat wick lebih ekstrem)**: `K4-A1` (`Static Point`) vs `K4-A2` (`Dynamic Deeper Point` **hanya jika wick/pivot baru menembus `point` lama tanpa *close* CL**). *Objective*: `Next-Touch Hold Rate` vs `Immediate Break Rate`.
  - **K4-B (`Fresh` vs `Aged` Control)**: Membandingkan `Hold Rate` berdasarkan `bar_age`, `max_excursion_atr` (`ATR_birth` vs `ATR_return`), `near_miss_count`, & `intervening_controls` (`Direct Touch` vs `Age-Gated Pivot-First`).
  - **K4-C & K4-E (Multi-Control 1 Swing / Cluster & Anti-Inducement Fibo `0.382`/`0.618`)**: Uji `C1 (Nearest)`, `C2 (Deepest)`, `C3 (Merge-Cluster)` serta filter Fibonacci iZone NFC: `F0 (Baseline)`, `F-382_618`, `F-618_Only`, `F-382_Only`, `F-618_Pref` (`Hold Rate`, `Sweep-to-Deeper-Control Rate`, frekuensi setup).
  - **K4-D (Pergantian Layer Tanpa Posisi & Kelengkapan `1+1` vs `2+2`)**: Uji `K4-D1 (Adaptive Nearest)`, `K4-D2 (Anchor-Until-Expired)`, `K4-D3 (Distance-Gated Shift)`, serta `Q1 (1+1 PROVEN aktif + cadangan)` vs `Q2 (Wajib 2+2 PROVEN)`.
  - **K4-M (Syarat Nyentuh Pivot–Control)**: `M1 (Strict Overlap)` vs `M2 (Near-Miss <= 0.5x Base)` vs `M3 (Near-Miss <= 0.5x/1.0x ATR)`.

### 2.4. `TradingArea` & Zona Adaptif (`Special Condition "Closely"` — LOCKED Topik #4)
- **Syarat Aktif**: Minimal 1 `Roof` aktif dan 1 `Floor` aktif (`1+1` vs `2+2` diuji di K4-D/Q).
- **Skala Persentase**:
  - `0%` = `Floor.point`
  - `100%` = `Roof.point`
- **Special Condition (`Closely` — Opsi D1)**:
  - Kotak `Touch` tetap Base Control asli; jika `has_extreme_swing_close == True`, `extreme_swing_price` **hanya menggeser jangkar `0%` (`Floor.point`) / `100%` (`Roof.point`)** untuk menggambar `TradingArea`.
  - **Slot Uji Kage Bunshin `K4-F` (Fibo Cara A — Swing Selesai Sebelumnya `[Prev_Pivot -> Last_Pivot]`)**:
    - *Objective*: Mengukur apakah menggeser jangkar ke `Last_Pivot` pada ambang `.2` vs `.3` (termasuk varian `.20`, `.236`, `.30`, `.382` vs `K4-F0` tanpa geser) menurunkan *False CL Rate* tanpa merusak *Area Fill & Reversal Hold Rate* di `0–25%` / `75–100%`.
- **Zona Eksekusi & Cut Loss**:
  - **Buy Area**: `0% – 25%`
  - **CL Buy Area**: diuji di `K5-CL` (kandidat awal `-15%` vs standar NFC `-5% / -7.5%`, **Cut Loss by close candle**)
  - **Sell Area**: `75% – 100%`
  - **CL Sell Area**: diuji di `K5-CL` (kandidat awal `115%` vs standar NFC `105% / 107.5%`, **Cut Loss by close candle**)
- **Slot Uji Kage Bunshin Eksekusi Entry (Bagian 1 Topik #5 — Diuji Memakai 3 Benchmark TP + Final Matrix)**:
  - `E1` (*PAC Multi-Layer Limit Grid* `3–6` layer) vs `E2` (*Single Limit*) vs `E3` (*Reaction / Pivot Confirmation*).
  - `E-A` (*Wait-Exit-Zone*) vs `E-B` (*Immediate Unmitigated Levels* jika `proving_pivot` selesai dan harga masih di `0–25%` / `75–100%`).
- **Aturan *Virgin / Unused Area* & Slot Uji `K5-VIR` (Bagian 2 Topik #5)**:
  - **Aturan Mutlak (*Intra-Visit*, anti `INCIDENT-001`)**: Di dalam 1 kunjungan (`in_zone == True`), level yang sudah tersentuh/terisi (`deepest_touch`) **dilarang dipasang ulang**.
  - **Kage Bunshin `K5-VIR` (`Touch #2` $\to$ `Touch #3+`)**: Mengukur `PF`, `Expectancy (R)`, `Payoff Ratio`, `Fill Rate`, dan `Touch #3+ CL Hit Rate` di atas 3 Benchmark TP untuk:
    - `V1 (Strict Virgin Depth — Gaya DEC-018)`: Pada kunjungan berikutnya, hanya sisa kedalaman yang belum pernah tersentuh (`deepest_touch` $\to$ `0%`/`100%`) yang boleh dipasangi order.
    - `V2 (Reset per Touch Cycle + Kurangi Layer — Gaya Live Tjdb1NqFO0w)`: Area `0–25%` / `75–100%` kembali terbuka untuk `Touch #3`, tetapi jumlah layer/risiko dikurangi (misal `-50%`).
    - `V3 (> 50% Untouched Depth Gate)`: Jika `deepest_touch` sebelumnya menembus $> 50\%$ lebar area entry (`< 12.5%` Buy / `> 87.5%` Sell), area dianggap terkuras dan kunjungan berikutnya di-skip total.
- **Cut Loss by Close Candle (`K5-CL`) & Emergency Hard SL Broker (`K5-HSL`) (Bagian 2 Topik #5)**:
  - **Temuan Riset NFC (`Tjdb1NqFO0w`, `K8ieGJFUyeg`, `oQB9OTj18MQ`)**: Live NFC menaruh CL `20%–30%` dari lebar area entry di luar `Floor`/`Roof` (`= -5% / -7.5%` dan `105% / 107.5%` dari `TradingArea`), bukan `-15% / 115%`.
  - **Kage Bunshin `K5-CL`**: Menguji **`CL-5` (`-5% / 105%`)**, **`CL-7.5` (`-7.5% / 107.5%`)**, **`CL-10` (`-10% / 110%`)**, **`CL-15` (`-15% / 115%`)**, dan **`CL-Base20` (`distal Base ± 20% lebar Base`)** terhadap `PF`, `Expectancy (R)`, `Payoff Ratio`, `Win Rate`, dan `Save-and-Recover Rate`.
  - **Absolute Broker Order Invariant (`RETROSPEKTIF.md` — Tanpa Toleransi)**:
    - `BUY`: `Hard_SL < Entry - MinBuffer` (crash/reject jika terbalik; dilarang memakai fallback `max(..., 0.1)`).
    - `SELL`: `Hard_SL > Entry + MinBuffer` (crash/reject jika terbalik).
  - **Kage Bunshin `K5-HSL` (Emergency Hard SL MT5)**: Menguji jarak proteksi spike/news **`-38.2% / 138.2%`** vs **`-50% / 150%`** vs **`3x lebar area entry` (`-75% / 175%` — gaya `Tjdb1NqFO0w`)**.
- **Aturan Lot Sizing: Riset Kage Bunshin vs Real / Forward Execution (LOCKED)**:
  - **Di Kage Bunshin (Riset Empiris)**: Wajib memakai **Normalisasi `Fixed-Risk 1R` Non-Compounding** (misal risiko siklus = `$100` tetap; untuk multi-layer `E1`, total risiko seluruh layer gabungan = `1R`), dengan tetap mengonversi ke lot nyata dan memotong **spread + komisi + slippage nyata** per transaksi (plus laporan sanity check `Raw Pips` & `Median R`). Tujuannya menghilangkan bias ukuran kotak (`15 pips` vs `80 pips`) dan bias path-dependence compounding.
  - **Di Forward Test / Live Trading**: Memakai **`% Equity` Risk-Based** (`0.5%–1.0%` per siklus, dibatasi floor lot broker `0.01`, durabilitas minimal `5.000–10.000 pips`, dan *Daily Equity Circuit Breaker* `-1.0%` seperti `DEC-018`) sehingga `Expectancy (R)` hasil Kage Bunshin terproyeksi langsung ke pertumbuhan akun nyata.

### 2.5. Take Profit, `Opposing Control` & `[NARUTO]` (LOCKED — Topik #6)
- **Titik Sentuh `Opposing Control` (*Penghalang*)**: Dikunci pada **`proximal`** (*bibir depan yang pertama kali disentuh harga*) dengan syarat posisi sedang **floating profit bersih** di atas biaya spread.
- **Slot Uji Kage Bunshin `K6-OPP` (`Opposing Control` + `Partial Close & BEP`)**:
  - Definisi penghalang: `O1` (*Semua RBR/DBD virgin*) vs `O2` (*Hanya opposing Control dari swing penjemputan terbaru*) vs *Tanpa Filter*.
  - Perlakuan saat menyentuh `proximal` Opposing Control:
    - `P0` (*Ignore Opposing — Baseline*), `P1` (*Close All*), `P2` (*Adaptive Partial + BEP*: 1 posisi close all; $>1$ posisi close sebagian + geser sisa ke BEP), `P3` (*Adaptive Partial — Tanpa BEP*, SL sisa tetap di CL), `P4` (*Reaction-Confirmed Opposing Exit*).
  - *Metrik*: `Profit Factor`, `Net Expectancy (R)`, `Payoff Ratio`, `Max DD`, `Opposing Rejection Rate`, dan `Premature BEP Sweep Rate` (anti-regresi `DEC-018`).
- **Slot Uji Kage Bunshin `K6-NAR` (Target TP Utama & `[NARUTO]` Smart Pantau)**:
  - Target bersih (*Clean Path*): `TP-50`, `TP-75`, `TP-50 + Runner`.
  - Mekanisme Trailing Runner: `T-Pivot` (*Higher Pivot Low / Lower Pivot High*), `T-Control` (*RBR/DBD searah baru*), `T-ATR` (`1.5x` vs `2.5x ATR`), `T-None` (*Pure Fixed Target*).
  - Reversal Guardian di luar Opposing Control: `N1` (*Pure PAC Structure*) vs `N2` (*Candle Reversal Pattern*).
  - `K6-TOUCH-TP`: Target TP adaptif untuk `Touch #3+` (lebih konservatif) vs target tetap.
- **Protokol Evaluasi 2-Lapis (Entry × Exit)**:
  1. **Lapis 1**: Entry Topik #5 (`E1/E2/E3`, `E-A/E-B`) diuji di atas **3 Benchmark TP** (`Bench-1: TP-50 + Close All di Opposing`, `Bench-2: Partial + T-Pivot Runner ke 75%`, `Bench-3: Pure TP-75`) untuk membuktikan konsistensi tanpa bias 1 TP.
  2. **Lapis 2**: Final Tournament **`Top Entry × Top TP/Naruto`** dengan **Walk-Forward Out-of-Sample (`2016–2021` vs `2022–2026`)** + spread/slippage nyata.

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

---

## 4. Roadmap Tahap Selanjutnya & Posisi Checkpoint Saat Ini

**Posisi Saat Ini**: **`STAGE 0 SELESAI (100% SPEC LOCKED)` — Belum Ada Kode Engine 2 (`src/engine2/`) yang Ditulis.**  
**Branch Aktif**: `docs/engine2-pac-brainstorming`  
**Audit Dashboard Terkait**: `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`

| Tahap | Nama Tahap | Ruang Lingkup & Deliverable Utama | Gerbang Lulus (*Exit Criteria*) | Status |
| :--- | :--- | :--- | :--- | :--- |
| **Stage 0** | **Brainstorming & Spec Locking (`Q1–Q6`)** | Penyusunan & penguncian penuh `PLAN_ENGINE2.md`, `BRAINSTORMING_ENGINE2.md`, dan audit kesiapan dashboard (`DASHBOARD_AUDIT_ENGINE2.md`). | Semua aturan mutlak & slot Kage Bunshin terdokumentasi dengan *Zero Assumptions*. | **`DONE` (`KITA DI SINI`)** |
| **Stage 1** | **Implementasi Core Deterministik (`src/engine2/` + Unit Tests)** | Membangun `models.py` (anti-inverted SL invariant), `detectors.py` (`DetectPIVOT`, `DetectControl`), `registry.py` (`PivotRegistry`, `ControlRegistry`, Visit State Machine, 2-Layer `Roof/Floor`, `Closely`, Snapshot CL), `trading_area.py`, `naruto.py`, dan `simulator.py` (`Fixed-Risk 1R` + spread/komisi/slippage). | `pytest tests/engine2/` lulus 100% (termasuk uji `c0` anti-repaint & crash test inverted SL). | `NEXT` |
| **Stage 2** | **Verifikasi Visual (*Chart Sanity Check*) & Pemisahan UI Dashboard** | (a) Render sampel chart M1 XAUUSD (kotak `Control`, `Pivot`, `Roof[0..1]/Floor[0..1]`, `TradingArea`, `Closely`) untuk verifikasi mata manusia; (b) Refactor tab Dashboard (`src/dashboard/`) dengan *Global Engine Scope* agar Engine 1 & Engine 2 tidak saling menimpa (`DASHBOARD_AUDIT_ENGINE2.md`). | Deteksi Python cocok 100% dengan pembacaan manual chart; dashboard terisolasi rapi per engine. | `QUEUED` |
| **Stage 3** | **Riset Empiris *Kage Bunshin* (3 Gelombang)** | Di `data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`:<br>• **Gelombang 1 (Fisika Zona)**: `Q2` (body/wick/ATR vs Random Box), `Q1` (`min_departure`), `Q3` (`R1..R4`, `Max Touch 2/3/4`, `W-Loose/Strict`), `Q4` (`K4-M`, `K4-A..K4-F`, `1+1 vs 2+2`).<br>• **Gelombang 2 (Entry & CL — `Fixed-Risk 1R`)**: `E1/E2/E3`, `E-A/E-B`, `K5-VIR`, `K5-CL`, `K5-HSL` di atas 3 Benchmark TP.<br>• **Gelombang 3 (`[NARUTO]` & Final Tournament)**: `K6-OPP`, `K6-NAR`, `K6-TOUCH-TP`, lalu `Top Entry × Top TP` pada **Walk-Forward (`2016–2021` IS vs `2022–2026` OOS)**. | Mengalahkan Random Box Placebo, profit bersih positif setelah spread/slippage nyata di kedua periode Walk-Forward. *(Jika gagal, evaluasi & perbaiki logika di sini.)* | `QUEUED` |
| **Stage 4** | **Integrasi MT5 Bridge & *Forward Test* Inkubasi** | Menghubungkan Engine 2 pemenang ke MT5 Bridge (`% Equity` risk-based + *Daily Circuit Breaker `-1%`* + floor lot `0.01`) pada akun Demo/Cent, lalu menjalankan **Disparity Audit (Backtest OOS vs Forward VPS)**. | Performa & eksekusi live selaras dengan ekspektasi backtest OOS tanpa anomali slippage/SL. | `QUEUED` |
| **Stage 5** | **Live Trading** | Promosi Engine 2 ke akun live dengan monitoring dashboard terpisah dan circuit breaker aktif. | Lulus gerbang Inkubasi Stage 4. | `QUEUED` |
