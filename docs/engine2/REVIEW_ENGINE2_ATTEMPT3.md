# Review & Pre-Stage 1 Final Gate Audit (Attempt 3 / Round 3): Engine 2 (PAC)

**Branch**: `docs/engine2-review-attempt3`  
**Referensi**: `RETROSPEKTIF.md`, `docs/engine2/PLAN_ENGINE2.md`, `docs/engine2/REVIEW_ENGINE2.md` (`R1–R16`), `docs/engine2/REVIEW_ENGINE2_ATTEMPT2.md` (`R17–R21`), `docs/engine2/BRAINSTORMING_ENGINE2.md`, `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`, `data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`, `bridge/mt5/LLMTradingBridge.mq5`, `src/bridge/server.py`, `src/dashboard/server.py`  
**Aturan Audit**: *Zero Assumptions* — seluruh celah implementasi Stage 1 (`src/engine2/`), kelayakan *Period Selector `R20`*, bias *Kage Bunshin*, serta kesiapan Bridge/Dashboard diverifikasi langsung terhadap kode dan data aktual Parquet, lalu dikunci 1-per-1 (`R22–R31`).  
**Status Saat Ini**: **`10/10 LOCKED` (`R22–R31 COMPLETE`)** — seluruh perbaikan `C1–C3`, `H1–H4`, dan `M1–M3` telah disetujui, disinkronkan ke `docs/engine2/PLAN_ENGINE2.md` dan `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`, siap untuk implementasi **Stage 1 (`src/engine2/`)**.

---

## Ringkasan Antrian Review Attempt 3 (`R22–R31`)

| ID | Topik Keputusan | Temuan Terkait | Tingkat Keparahan | Status |
| :--- | :--- | :--- | :---: | :--- |
| **R22** | Penguncian `DetectPIVOT` (`range == 0`, Tie-Breaker `c_ext`, `A-Strict`, Arah `c0` Jalur B) & Ikatan Geometris `R17.1` `proving_pivot` | `C1` | `CRITICAL` | **`LOCKED`** |
| **R23** | Urutan Eksekusi Intra-Bar 5-Langkah, Definisi `Max Touch`, Kriteria Sortir `[0]`/`[1]`, & Resolusi `K4-D2` vs `R17.5B` | `C2` | `CRITICAL` | **`LOCKED`** |
| **R24** | Rumus Eksplisit `K4-E` Fibo, Entry `E3`, Partial Layer `P2`, & Mekanik `N1` / `T-Pivot` / `T-Control` | `C3` | `CRITICAL` | **`LOCKED`** |
| **R25** | Penggantian *Period Selector* Intraday Whipsaw `44–80x/Hari` ke Selector Harian `00:00 UTC` + Paritas Stage 3 $\leftrightarrow$ Stage 4 | `H1` | `HIGH` | **`LOCKED`** |
| **R26** | Sinkronisasi Skala Waktu `K4-B` (Menit Absolut) & *Equal-Regime Weighting* Lintas-TF (`M5 + M3 + M1`) | `H2` | `HIGH` | **`LOCKED`** |
| **R27** | *Stability Gate* `M3`, *Internal Holdout `2025`*, Placebo Adil `Q1`, & Metrik `per 1R Deployed` (`E1/E-B` vs `E2/E3`) | `H3` | `HIGH` | **`LOCKED`** |
| **R28** | Tambahan Checklist Wajib `R21.5–R21.8` pada `src/bridge/server.py` & `LLMTradingBridge.mq5` (`Bid` OHLC, Mapping Tiket, `MODIFY/PARTIAL`, `OnInit/OnTimer`) | `H4` | `HIGH` | **`LOCKED`** |
| **R29** | Klarifikasi Trigger `R10 Opsi B` (`PROVEN` Searah) & Pembacaan Live `Opposing Control` / `N1` Saat `Snapshot Siklus` Aktif | `M1` | `MEDIUM` | **`LOCKED`** |
| **R30** | Pengetatan `R18.1` (`min(Entry_to_CL)`) untuk `CL-Base20` & Pembulatan Lot `P2` di Akun Mikro (`0.01`) | `M2` | `MEDIUM` | **`LOCKED`** |
| **R31** | Pemisahan `engine_2_active` & `engine_2_timeframes` pada `accounts.yaml` / `src/dashboard/server.py` | `M3` | `MEDIUM` | **`LOCKED`** |

---

## Inventaris Lengkap Temuan Audit Round 3 (Tanpa Pemotongan)

### 🔴 CRITICAL (Blocker Stage 1 — Tidak Bisa Dikodekan Tanpa Menebak)

#### C1. Bug `R17.1` Mempromosikan `CANDIDATE` dari Pivot di Luar Zona + Ambiguitas `DetectPIVOT` (`range == 0`, Tie-Breaker, `A-Strict`)
- **Lokasi**: `PLAN_ENGINE2.md` §2.1, §2.2, §2.3 (`R2`, `R3`, `R17.1`); `REVIEW_ENGINE2_ATTEMPT2.md` (`R17.1`).
- **Skenario Kegagalan Konkret**:
  1. **Bug `proving_pivot` Jauh di Luar Zona (`R17.1`)**: `R17.1` hanya mensyaratkan `c_ext_bar >= touch_bar >= control.birth_bar + 1`, **tanpa mengikat `c_ext` pada sentuhan/kunjungan zona**! Contoh: `RBR` lahir di bar `100`. Bar `101` menyentuh zona (`touch_bar = 101`), lalu harga keluar zona (`in_zone = False` via `R1`) tanpa membentuk `DetectPIVOT` valid. Di bar `125`, harga membentuk `Pivot Low` acak **+8 ATR di atas zona RBR**. Syarat `125 >= 101 >= 101` bernilai **`True`** $\to$ `CANDIDATE` dipromosikan secara salah menjadi `PROVEN` oleh pivot yang tidak pernah menyentuh zona!
  2. **Division-by-Zero pada Bar `high == low` (`Zero-Range`)**: Verifikasi langsung pada `XAUUSD_M1_2003_2026.parquet` menunjukkan keberadaan ribuan bar `high == low`: **`2.282` bar (`0.644%`) di 2016**, **`3.238` (`0.918%`) di 2017**, **`2.971` (`0.839%`) di 2018**, **`3.667` (`1.038%`) di 2019**, **`1.395` (`0.392%`) di 2020**, **`547` di 2021**, **`367` di 2022**, **`618` di 2023**, **`267` (`0.075%`) di 2024**, **`54` (`0.015%`) di 2025**, dan **`10` (`0.004%`) di 2026**. `§2.1` & `§2.2` memakai `body/range` tanpa penanganan `range == 0` (`ZeroDivisionError` / `NaN`).
  3. **Tie-Breaker `c_ext` Equal High/Low**: Jika di dalam `[c4..c0]` terdapat $\ge 2$ candle dengan `High == max(High)` (atau `Low == min(Low)`), tidak dikunci apakah `c_ext` adalah **bar terbaru** atau **bar tertua** — mengubah kelulusan `A-Strict` maupun kronologi `R17.1`.
  4. **Ambiguitas `R2 A-Strict` saat `c_ext` di `c4`/`c3`**: `R2` menyebut `A-Strict` (`c1` & `c0` berturut-turut counter) vs `A-Interleaved` (total $\ge 2$ counter setelah `c_ext` dan `c0` counter). Jika `c_ext == c4`, `c3 = bull`, `c2 = bull`, `c1 = bear`, `c0 = bear`, syarat "`c1` & `c0` berturut-turut counter" bernilai **`True`** meski ada candle searah `c3, c2` di antara `c_ext` dan `c1` — membuat `A-Strict` tidak benar-benar *strict*.
  5. **Arah `c0` Jalur B pada `R3` (*bebas dominant body*)**: Jika `R3` membebaskan `dominant body`, belum tertulis eksplisit penolakan doji `close[c0] == open[c0]`.

---

#### C2. Urutan Eksekusi Intra-Bar, Definisi `Max Touch`, & Konflik `K4-D2` vs `R17.5B` Belum Eksplisit
- **Lokasi**: `PLAN_ENGINE2.md` §2.3 (*Visit State Machine*, *Max Touch*, `R17.5`, `K4-D`); `BRAINSTORMING_ENGINE2.md` §1 & §3 Topik #3.
- **Skenario Kegagalan Konkret**:
  1. **Urutan Loop 1 Bar `t` Tidak Didefinisikan**: Dalam 1 bar tertutup `t`, ada berbagai operasi bersamaan (eksekusi order dari `t-1`, `Close CL`, `Close distal`, `Visit State Machine`, `DetectPIVOT(t)`, promosi `PROVEN`, `DetectControl(t)` + `has_extreme_swing_close`, `TradingArea` rebuild). Tanpa urutan baku: (a) simulasi bar `t` bisa tercampur dengan `TradingArea` yang baru lahir di close bar `t` (*lookahead*); (b) `DetectControl(t)` bisa membaca `Pivot(t)` yang baru lahir di bar yang sama; (c) bar yang sekaligus menyentuh zona dan menutup di bawah `distal` bisa salah menaikkan `CANDIDATE -> PROVEN` sebelum expired.
  2. **Kontradiksi Konstanta `Max Touch` (`T1=2, T2=3, T3=4`)**: `BRAINSTORMING_ENGINE2.md` §1 menulis `touch > 4 -> expired` (berarti sentuhan ke-4 masih valid), sedangkan `PLAN_ENGINE2.md` §2.3 menulis `T1 (Max 2)`, `T2 (Max 3)`, `T3 (Max 4)`. Belum dikunci apakah pada `Max K`, **`touch_count == K` masih sah untuk entry** lalu `EXPIRED` setelah kunjungan ke-`K` selesai (`in_zone` reset ke `False`), atau langsung hangus sebelum sempat entry.
  3. **Konflik `R17.5B` vs `K4-D2` & Kriteria Sortir `[0]`/`[1]`**: `R17.5B` memaksa pergeseran `PROVEN` baru terdekat ke `[0]` pada sisi searah BOS, yang langsung bertabrakan dengan `K4-D2` (*Anchor-Until-Expired*). Selain itu belum ada aturan deterministik apakah `[0]` dan `[1]` di `ControlRegistry` diurutkan berdasarkan **`proximal` terdekat ke harga saat ini** atau **`birth_bar` terbaru**, serta posisi relatifnya terhadap `close[t]` saat harga sedang *in-zone*.

---

#### C3. Rumus `K4-E` Fibo Terbalik/Ambigu & Mekanik Eksekusi `E3`, `P2`, `N1`, `T-Control` Belum Dapat Dikodekan
- **Lokasi**: `PLAN_ENGINE2.md` §2.3 (`K4-E`), §2.4 (`E3`), §2.5 (`K6-OPP`, `K6-NAR`); `REVIEW_ENGINE2_ATTEMPT2.md` (`R19.3`, `R19.5–R19.7`).
- **Skenario Kegagalan Konkret**:
  1. **`K4-E` Arah Swing vs Discount/Premium (`R19.3`)**: `R19.3` berbunyi *"Diukur pada swing selesai terakhir `[Prev_Pivot -> Last_Pivot]` sebelum `Control.birth_bar` (`0.0` di ujung swing pemicu, `1.0` di pangkal swing). Posisi `Control.proximal` harus masuk zona discount (`>= 0.382` untuk BUY Floor)"*. Saat `RBR` (`Floor`) baru lahir di tengah rally naik, swing yang **sudah selesai** sebelum `RBR.birth_bar` adalah **swing turun** `High -> Low` (`0.0` di Low, `1.0` di High). Memaksa `>= 0.382` dari `0.0` Low justru membuang `RBR` di dasar murah (`0.0..0.382`) dan meloloskan `RBR` di bagian mahal (`0.382..1.0`)! Sebaliknya jika memakai swing naik `Low -> High`, `Last_Pivot (High)` belum terbentuk saat `RBR` lahir!
  2. **`E3` (*Market-on-Pivot Confirmation* — `R19.5`)**: Belum dikunci harga fill-nya (`Open[t+1]` Bid/Ask vs `Close[t]`) dan apa yang terjadi jika pada bar konfirmasi `c0`, `close[c0]` sudah melesat keluar dari zona entry `0–25%` / `75–100%` (bahkan melewati `50%` `TP-50`).
  3. **`K6-OPP P2` (*50% Volume dari Layer Terluar* — `R19.6`)**: Jika terbuka 3 posisi `L1 (25%)`, `L2 (16.7%)`, `L3 (8.3%)`, tidak jelas mana "layer terluar" (`L1` terdekat 50% vs `L3` terdekat 0%) dan apakah `Weighted Avg BEP + 0.15 pt` dihitung dari **sisa posisi terbuka** saja atau termasuk posisi yang sudah ditutup, serta bagaimana guard bila `BEP + 0.15 pt` terlalu dekat ke harga berjalan (`< MinBuffer`).
  4. **`K6-NAR` (`T-Pivot`, `T-Control`, `N1`)**: Belum dikunci titik anchor trailing `T-Control` (`proximal` vs `distal`, *close-triggered* vs *wick-triggered*), titik trailing `T-Pivot` (*spread buffer*, *wick-triggered*), serta batasan `N1` agar `DetectPIVOT` kecil tidak membunuh posisi `Runner` sebelum `T-Pivot` sempat bekerja.

---

### 🟠 HIGH (Celah `R20` Period Selector, Anti-Overfitting, & Bridge MT5)

#### H1. Period Selector `ATR(14) / spread >= 1.5x` (`R20.1`) Whipsaw `44–80x/Hari` & Disparity Stage 3 vs Stage 4
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §4 (`Stage 4`); `REVIEW_ENGINE2_ATTEMPT2.md` (`R20.1`).
- **Verifikasi Data Aktual (`XAUUSD_M1_2003_2026.parquet`)**:
  - **`M1 2024`** (`n=355.893`): `ATR(14)/spread` median = `1.40x`, hanya **`44.3%`** bar `>= 1.5x` (Asia `1.18x` / **`29.2%`**, London `1.49x` / **`49.4%`**, NY `1.80x` / **`62.9%`**, Off `0.68x` / **`7.5%`**); melintasi garis `1.5x` sebanyak **`47.3` kali per hari**.
  - **`M1 2025`** (`n=354.435`): `ATR(14)/spread` median = `1.62x`, **`56.1%`** bar `>= 1.5x` (Asia `1.49x` / **`49.2%`**, London `1.67x` / **`62.3%`**, NY `1.88x` / **`65.5%`**, Off `1.00x` / **`24.6%`**); melintasi garis `1.5x` sebanyak **`79.9` kali per hari** (~setiap 14 menit!).
  - **`M1 2026` (OOS)** (`n=250.165`): `ATR(14)/spread` median = `2.81x`, **`92.7%`** bar `>= 1.5x`; melintasi `1.5x` sebanyak **`44.4` kali per hari**.
  - **`M3 2020–2024`** (`n=591.228`): `ATR(14)/spread` median = `2.15x`, `77.0%` `>= 1.5x`; melintasi `1.5x` sebanyak **`14.1` kali per hari** (vs `M5 2016–2024`: `6.3` kali/hari).
- **Skenario Kegagalan Konkret**:
  1. Jika Stage 4 mengevaluasi `ATR(14)/spread >= 1.5x` per bar sebagai Period Selector, bot akan berpindah `M1 <-> M3 <-> M5` puluhan kali dalam satu hari (khususnya saat Asia/London di `1.49x`).
  2. **Disparity Stage 3 vs Stage 4**: Stage 3 (`R19.5`) menguji `M1 2024–2025` sebagai Single-TF murni **tanpa** filter `>= 1.5x` (padahal `55.7%` bar 2024 dan `43.9%` bar 2025 di bawah `1.5x`), sementara Stage 4 tiba-tiba mengaktifkannya tanpa aturan nasib posisi terbuka saat Period berganti (risiko posisi ganda `2R` lintas-TF).
  3. `R20.1` mencampur dua sinyal berbeda dalam satu paragraf: `ATR(14)/spread >= 1.5x` (intraday) dan tabel *Daily Median Range* (`$10–15`, `$20–30`, `>= $40`).

---

#### H2. Cross-Timeframe Transferability Bias & Time-Scale Mismatch `bar_age` (`K4-B`)
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.3 (`K4-B`); `REVIEW_ENGINE2_ATTEMPT2.md` (`R19.5`, `R20.1`).
- **Skenario Kegagalan Konkret**:
  1. **Time-Scale Mismatch `K4-B` (`R19.5`)**: Bucket `bar_age` dikunci sebagai **`<= 60`, `61–240`, `> 240` bar**. Pada `M1`, `60` bar = **1 jam**; pada `M3` = **3 jam**; pada `M5` = **5 jam**; pada `M30` = **30 jam**! Memakai batas jumlah bar identik lintas TF membuat parameter usia `Control` melenceng `5x–30x` dalam waktu nyata.
  2. **Microstructure & Pooling Bias `M5/M3 -> M1`**: `M5` menyerap noise 1-menitan (`zero_range` hingga `1.04%` di 2019, spike rilis berita 1-menit) sehingga memiliki `body/range` median lebih rendah (`0.480` pada `M5 2016–2024` vs `0.522` pada `M1 2024`) dan crossing volatilitas jauh lebih tenang (`6.3x/hari` vs `47.3–79.9x/hari`). Jika skor Gelombang 1–3 dijumlahkan mentah (*trade-weighted pooling*) lintas `M5 (637.926 bar) + M3 (591.228 bar) + M1 (710.328 bar)`, rezim `M1` atau `M5` dapat mendominasi secara tidak seimbang.

---

#### H3. Celah Anti-Overfitting `R20`: `M3` Hilang di `Stability Gate`, Tidak Ada `Internal Holdout`, & Skala Risiko `E1/E-B` vs `E2/E3`
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.4 (`R18.2`); `REVIEW_ENGINE2_ATTEMPT2.md` (`R18.2`, `R19.1`, `R20.2`, `H5`).
- **Skenario Kegagalan Konkret**:
  1. **`M3 (2020–2024)` Tanpa `Stability Gate` (`R20.2`)**: Meskipun `M3 (2020–2024)` adalah salah satu dari 3 pilar IS utama `R20.1`, `R20.2` hanya mencantumkan *Stability Gate* dan simetri `BUY/SELL` untuk **`M5`** dan **`M1`**.
  2. **Bias Bullish Ekstrem `M1 2024–2025` vs Rezim Two-Way `2026 OOS`**: Verifikasi Parquet menunjukkan `2024` naik **`+27.2%`** (`$2,062 -> $2,624`) dan `2025` naik **`+64.5%`** (`$2,625 -> $4,318`), tanpa 1 tahun pun yang bearish/sideways — berbeda kontras dengan `2026 OOS` yang berayun ekstrem `$3,941 -> $5,596 -> $4,283` (`-0.9%` net).
  3. **`Internal Holdout` (`H5`) Belum Masuk `R20`**: Seluruh IS ter-snooping berulang kali sepanjang Gelombang 1–3 sebelum menyentuh OOS tunggal `M1 2026` (8.5 bulan).
  4. **Bias Placebo `Q1` (`DetectPIVOT` — `R19.1`)**: `Swing Survival Rate` pada `DetectPIVOT` memiliki *built-in survivorship* 2–4 bar (`c_ext` pasti belum tertembus selama `c1..c0`). Jika Placebo `N=100` menguji bar acak tanpa kondisi *matching* hingga `c0`, `DetectPIVOT` dapat mengalahkan Placebo secara artifisial.
  5. **Distorsi `Net Expectancy (R)` antara `E1/E-B` vs `E2/E3` (`R18.2`)**: `E-B`/`V1` hanya memakai sebagian slice (`0.25R–0.50R`), sedangkan `E2`/`E3` memakai **`1.0R`** penuh, sehingga membandingkan `Net Expectancy per Siklus` mentah merugikan strategi *partial risk slice*.

---

#### H4. Celah Integrasi `src/bridge/server.py` & `LLMTradingBridge.mq5` yang Terlewat di `R21`
- **Lokasi**: `src/bridge/server.py` (baris 780–782, 854–875, 915–929); `bridge/mt5/LLMTradingBridge.mq5` (baris 50–52, 614–678, 847, 1067–1110); `REVIEW_ENGINE2_ATTEMPT2.md` (`R21`).
- **Skenario Kegagalan Konkret**:
  1. **OHLC Live di `server.py` Pakai Mid-Price, Menit Tidak Sinkron, & Agregasi Sliding-Index**: `TICK` di `LLMTradingBridge.mq5` (baris 847 & 964) mengirim `TimeCurrent()` (**waktu server broker**, bukan UTC `TimeGMT()`) tanpa field `last`, sehingga `src/bridge/server.py` baris 780–782 (`c = float(msg.get("last", mid))`) menyusun candle `M1` dari **`mid = (bid + ask) / 2`** (**mid-price**, bukan **Bid** seperti Parquet & chart MT5!), baris 859 (`if t_sec - last_b["time"] < 60:`) memotong bar secara sliding 60 detik sejak tick pertama, dan baris 915–929 (`range(0, m1_len, mult)`) mengagregasi TF dari indeks awal list 450-bar yang bergeser (`pop(0)` di baris 875), bukan batas jam `:00` UTC! `DetectPIVOT` dan `DetectControl` live akan membaca OHLC berbeda dari backtest & MT5.
  2. **Broker MT5 Menimpa/Memotong `Comment` Pasca `PositionClosePartial` / SL / TP**: `R21.3` mengandalkan `comment` pada `CLOSED_TRADE`, padahal pada eksekusi MT5 nyata `PositionClosePartial` (`K6-OPP P2/P3`) atau hit SL/TP sering membuat broker mengubah `DEAL_COMMENT` (`[sl ...]`, `partial ...`). Pelacakan layer berbasis `comment` semata akan terputus.
  3. **Celah `MODIFY_POSITION` & `PARTIAL_CLOSE` (`LLMTradingBridge.mq5` baris 614–678)**: `MODIFY_POSITION` tidak memfilter `m_position.Magic()`, tidak memvalidasi invariant SL/TP, dan baris `(newTP > 0) ? newTP : m_position.TakeProfit()` **mencegah penghapusan TP** (`tp: 0.0` saat berubah ke `Runner` uncapped diabaikan); `PARTIAL_CLOSE` tidak membulatkan volume ke `SYMBOL_VOLUME_STEP` (risiko reject `10014`) dan diam-diam gagal jika sisa `< minLot`.
  4. **Hardcode `1001` di `OnInit` (baris 52) & `OnTimer` Watchdog (baris 1067–1110)**: `m_trade.SetExpertMagicNumber(1001)` mengabaikan `InpMagicNumber`, dan `OnTimer` Watchdog (baris 1099) masih menyapu `1001 || 2001 || InpMagicNumber`.

---

### 🟡 MEDIUM (Edge-Case Spesifikasi & Kesiapan Dashboard)

#### M1. Trigger `R10 Opsi B` Ambigu & Status `Opposing Control`/`N1` Saat `Snapshot Siklus` Aktif
- **Lokasi**: `PLAN_ENGINE2.md` §2.3 (`R17.5C`), §2.4 (`R10`), §2.5.
- **Skenario Kegagalan Konkret**: `R10 Opsi B` membatalkan sisa pending limit `E1` *"saat `Control` baru lahir"* tanpa membedakan **`CANDIDATE` baru** vs **`PROVEN Control` baru searah yang menggantikan `[0]`**. Selain itu, saat `Snapshot Siklus` (`R17.5C`) mengunci target saat `Runner` berjalan, tidak tertulis apakah `Opposing Control` (`K6-OPP`) dan `N1` membaca `ControlRegistry` **live** terbaru atau hanya `Roof[0]` snapshot.

#### M2. Skala Ekstrem `CL-Base20` (`R19.4`) & Pembulatan Lot `P2` di Akun Mikro (`0.01`)
- **Lokasi**: `PLAN_ENGINE2.md` §2.4 (`R18.1`, `CL-Base20`), §2.5 (`K6-OPP P2`).
- **Skenario Kegagalan Konkret**: Jika `Closely` aktif (`point < distal`) dan `BaseWidth` sempit (`$0.15`), `CL-Base20` hanya berjarak `$0.03` dari `0%` (`point`), padahal `weighted_avg_entry` (untuk `12.5%` dengan `area_width = $10`) berjarak `$1.28` sehingga lolos `R18.1` — membuat layer `0%` langsung tersapu spread begitu terisi. Di sisi live, `P2` (*close 50% volume*) pada 2 posisi $\times$ `0.01` lot tidak dapat membelah `0.005` lot.

#### M3. Celah Skema `accounts.yaml` di `src/dashboard/server.py` Terlewat di `DASHBOARD_AUDIT_ENGINE2.md`
- **Lokasi**: `src/dashboard/server.py` (baris 951–993); `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`.
- **Skenario Kegagalan Konkret**: `/api/accounts/save` dan `/api/accounts/update-settings` baru memiliki `engine_2_profile`, tetapi masih berbagi **1 boolean `active`** dan **1 array `assigned_timeframes`**. Pengguna tidak bisa mengaktifkan Engine 2 secara independen dari Engine 1 atau memberi timeframe berbeda pada akun MT5 yang sama.

---

## Detail Keputusan Terkunci (`R22–R31`) — Disetujui & Diterapkan 1-per-1

### 🟢 R22: Penguncian `DetectPIVOT` & Ikatan Geometris `R17.1` `proving_pivot` (`LOCKED`)
1. **`R22.1` (`Zero-Range` `high == low` & Warmup `ATR(14)`)**: Bila `range == 0.0`, maka `body_ratio = 0.0` dan `wick_ratio = 0.0` (dilarang membagi dengan nol; bar tidak pernah lolos `dominant body` maupun `dominant wick`). Detektor dan `TradingArea` wajib menunggu warmup **`>= 14` bar tertutup** dan **`ATR(14) > 0.0`**.
2. **`R22.2` (Tie-Breaker `c_ext`)**: Jika $\ge 2$ candle dalam `[c4..c0]` memiliki `High == max(High)` (Pivot High) atau `Low == min(Low)` (Pivot Low), `c_ext` memilih **candle terbaru** (indeks paling dekat ke `c0`).
3. **`R22.3` (`R2 A-Strict` vs `A-Interleaved` & Syarat Arah `c0` Jalur B)**:
   - `A-Strict`: `c_ext` di `c4..c2`, dan **seluruh** candle setelah `c_ext` hingga `c0` (`c_{ext-1} .. c0`, minimal 2 candle) **wajib** *counter close* (`close < open` untuk Pivot High; `close > open` untuk Pivot Low) tanpa selingan candle searah atau doji.
   - `A-Interleaved`: `c_ext` di `c4..c2`, total minimal 2 candle *counter close* setelah `c_ext`, dan `c0` wajib *counter close* (tidak ada candle sesudah `c_ext` yang memecah ekstrem `c_ext`).
   - Jalur B (termasuk varian `R3` bebas `dominant body`): `c0` **wajib** menutup berlawanan arah secara tegas (`close[c0] < open[c0]` untuk Pivot High; `close[c0] > open[c0]` untuk Pivot Low — menolak doji `close == open`).
4. **`R22.4` (Ikatan Geometris `R17.1` `proving_pivot`)**: Memperketat `R17.1` — `proving_pivot` sah hanya jika `c_ext_bar >= touch_bar >= control.birth_bar + 1` (`c_ext_bar >= control.birth_bar + 1` untuk `K4-M` Near-Miss), `CANDIDATE` belum `EXPIRED`, **DAN** salah satu terpenuhi: (a) `c_ext` sendiri menyentuh/memenuhi kedekatan zona (`M1`: `low[c_ext] <= proximal` & `high[c_ext] >= distal`; `M2`: jarak `c_ext` ke `proximal <= 0.5 * BaseWidth`; `M3`: jarak `c_ext` ke `proximal <= k * ATR(14)`), **atau** (b) `c_ext` terbentuk selama kunjungan aktif (`in_zone == True` pada `c_ext_bar` tanpa sempat keluar zona sejak `touch_bar`). Pivot di luar zona setelah `in_zone` reset ditolak sebagai `proving_pivot`.

### 🟢 R23: Urutan Eksekusi Intra-Bar, Definisi `Max Touch`, & Resolusi `K4-D2` vs `R17.5B` (`LOCKED`)
1. **`R23.1` (Urutan Deterministik Loop 1 Bar `t`)**:
   - **Step 1 (Simulasi Order dari `t-1`)**: Evaluasi order pending/aktif terhadap `[Open, High, Low, Close]` bar `t` dengan urutan: Gap `Open` $\to$ Limit `Fill` (incl. `Gap Limit Fill`) $\to$ `Hard SL` (*wick*) $\to$ `TP` / `Opposing Control` / `[NARUTO]` (hanya untuk posisi yang sudah terbuka sebelum bar `t` atau mulai `t+1`) $\to$ `Close CL` (evaluated at `Close` bar `t`; memicu penutupan atomik posisi + pembatalan pending siklus).
   - **Step 2 (Early Expiry `Close` & `W-Strict`)**: Evaluasi invalidasi `Close` (`Close` tembus `CL` pada `[0]` aktif, `Close` tembus `distal` pada `CANDIDATE` & `[1]`/cadangan; plus `Wick` tembus `distal` bila `W-Strict` aktif) **sebelum** promosi `PROVEN` pada bar `t`.
   - **Step 3 (Update `Visit State Machine`)**: Update `in_zone`, `physical_touch`, `near_miss_proving`, `deepest_touch`, `virgin_execution_depth`, dan reset `in_zone` (`R1..R4`, di mana **`R1` wajib keluar di sisi pantulan `low[t] > Floor.proximal` / `high[t] < Roof.proximal`** agar drawdown di bawah `distal` tidak memicu reset palsu, dan `R4` baru berlaku aktif touch baru di `t+1` per `R17.2`). Terapkan kondisi state `Max Touch`: jika **`physical_touch >= MaxTouch and not in_zone and open_positions_for_control == 0`**, `Control` berubah menjadi **`EXPIRED`** (dicek juga setelah posisi siklus selesai sehingga tidak bocor bila posisi masih terbuka saat `in_zone` reset).
   - **Step 4 (`DetectPIVOT(t)` & Promosi `PROVEN`)**: Jalankan `DetectPIVOT(c0=t)` $\to$ `PivotRegistry`, lalu promosikan `CANDIDATE` yang masih hidup dan memenuhi `R17.1 + R22.4` ke `PROVEN`.
   - **Step 5 (`DetectControl(t)` & Rebuild `TradingArea`)**: Jalankan `DetectControl(c0=t)` $\to$ evaluasi `has_extreme_swing_close` hanya terhadap `Pivot` dengan `c_ext_bar < Leg-In.bar` (anti-lookahead intra-bar) $\to$ masukkan ke `ControlRegistry`, perbarui `TradingArea` (`2-Layer`, `BOS`, `Snapshot Siklus`, `R10`), dan pasang/perbarui pending limit serta entry `E3` (`Open[t+1]`) untuk bar `t+1`.
2. **`R23.2` (Definisi `Max Touch = K` pada `T1=2, T2=3, T3=4`)**: Sentuhan fisik ke-`K` (`physical_touch == K`) **masih valid** untuk dievaluasi & di-entry. `Control` baru berstatus `EXPIRED` setelah kunjungan ke-`K` berakhir (`in_zone` reset menjadi `False` dan tidak ada posisi terbuka dari siklusnya).
3. **`R23.3` (Kriteria Sortir `[0]`/`[1]` & Resolusi `K4-D2` vs `R17.5B`)**:
   - **Pemilihan `[0]` & `[1]`**: Untuk `Floor`, sortir `PROVEN Floor` hidup (`distal < close[t]` atau sedang `in_zone`) berdasarkan **`proximal` tertinggi** (terdekat ke harga saat ini), tie-breaker `birth_bar` terbaru. Untuk `Roof`, sortir `PROVEN Roof` hidup (`distal > close[t]` atau sedang `in_zone`) berdasarkan **`proximal` terendah**, tie-breaker `birth_bar` terbaru.
   - **Resolusi `K4-D2` vs `R17.5B`**: Saat `Control[0]` ditembus close (`EXPIRED`), `Control[1]` pada sisi tersebut selalu naik menjadi `[0]`. Pada sisi **yang tidak expired** ketika `0` posisi terbuka: `K4-D1` (*Adaptive Nearest*) dan `K4-D3` (*Distance-Gated*) mengizinkan pergeseran `[0]` ke `PROVEN` baru terdekat (termasuk saat BOS `R17.5B`), sedangkan pada varian **`K4-D2` (*Anchor-Until-Expired*)**, `[0]` yang belum expired tetap terkunci sampai ia sendiri `EXPIRED`.

### 🟢 R24: Rumus Eksplisit `K4-E`, Entry `E3`, `K6-OPP P2`, & `K6-NAR` (`LOCKED`)
1. **`R24.1` (`K4-E` Fibo Discount/Premium)**: Menggunakan pasangan **`(Last Pivot High, Last Pivot Low)`** terkonfirmasi terakhir sebelum `Control.birth_bar` (`c0_bar < Control.birth_bar`, `span = Swing_High - Swing_Low > 0.0`; bila belum terbentuk atau `span <= 0.0`, setup dilewati pada varian filter Fibo):
   - **BUY `Floor`**: `discount_depth = (Swing_High - Control.proximal) / span` (`0.0` di puncak, `1.0` di lembah). Zona discount `>= 0.382` = `Control.proximal <= Swing_High - 0.382 * span`; `>= 0.618` = `Control.proximal <= Swing_High - 0.618 * span`; `0.382..0.618` = `0.382 <= discount_depth <= 0.618`.
   - **SELL `Roof`**: `premium_depth = (Control.proximal - Swing_Low) / span` (`0.0` di lembah, `1.0` di puncak). Zona premium `>= 0.382` = `Control.proximal >= Swing_Low + 0.382 * span`; `>= 0.618` = `Control.proximal >= Swing_Low + 0.618 * span`; `0.382..0.618` = `0.382 <= premium_depth <= 0.618`.
2. **`R24.2` (`E3` Market-on-Pivot Confirmation)**: Entry dieksekusi di **`Open_Ask[t+1]`** (BUY) / **`Open_Bid[t+1]`** (SELL) **hanya jika `close[t]` masih berada di dalam zona entry** (`Floor.point <= close[t] <= 25%` untuk BUY; `75% <= close[t] <= Roof.point` untuk SELL) dan memenuhi `R18.1 + R30.1`. Jika `close[t]` sudah keluar dari zona entry, atau `Open[t+1]` mengalami gap menembus `CL`/`Hard SL` atau sudah melampaui `TP - MinBuffer`, sinyal `E3` dibatalkan.
3. **`R24.3` (`K6-OPP P2` Layer Urutan & BEP Sisa)**: Saat `>= 2` posisi terbuka, penutupan `50%` volume dilakukan berurutan mulai dari **layer paling dangkal dekat `50%` (`L1 -> L2`)** agar layer terdalam (`0%`/`100%`) tetap menjadi runner. `Weighted Avg BEP + 0.15 pt` (BUY) / `- 0.15 pt` (SELL) dihitung hanya dari **posisi yang masih tersisa terbuka**, dan hanya menggeser SL secara searah (*monotonic*) bila berada di sisi profit aman: **`CurrentBid - BEP_SL >= MinBuffer (0.50 pt)`** (BUY) / **`BEP_SL - CurrentAsk >= MinBuffer (0.50 pt)`** (SELL).
4. **`R24.4` (`K6-NAR` `T-Pivot`, `T-Control`, & `N1`)**:
   - `T-Pivot`: Trailing SL pada `Pivot.low - spread` (BUY) / `Pivot.high + spread` (SELL), **wick-triggered**, monotonic ratchet, aktif saat profit `>= +0.5R` / `TP-50` (dan tetap di sisi aman `>= MinBuffer` dari harga berjalan pada Stage 4).
   - `T-Control`: Trailing SL pada `Control.distal` milik `PROVEN` (`RBR`/`DBD`) searah baru yang terkonfirmasi pasca-entry, **close-triggered** (Emergency `Hard SL` tetap di `K5-HSL`), monotonic ratchet, aktif saat profit `>= +0.5R` / `TP-50`.
   - `N1`: Reversal Guardian dipicu **hanya oleh `DetectControl` berlawanan arah yang baru lahir** (`DBD` untuk BUY / `RBR` untuk SELL) saat posisi berjalan **`>= +0.5R`**, bukan oleh `DetectPIVOT` minor.

### 🟢 R25: Period Selector Harian `00:00 UTC` Anti-Whipsaw & Paritas Stage 3 $\leftrightarrow$ Stage 4 (`LOCKED`)
1. Menghilangkan whipsaw `44–80x/hari` (`47.3x` di `M1 2024`, `79.9x` di `M1 2025`, `44.4x` di `M1 2026`) **sekaligus mematuhi `R19.2` (Anti *Fixed-Pips* / *Fixed-Dollar* `$40`/`$18` yang non-stationer saat harga XAUUSD bergeser dari `$1,200` ke `$5,500` dan sempat menyingkirkan `93.9%` hari `M1 2024`)**: evaluasi Period aktif dilakukan **1x per hari pada batas `00:00 UTC`** berdasarkan **Rolling Median `10` hari bursa penuh terakhir (`[D-10..D-1]`, hanya hari dengan `>= 60` bar `M1` agar sesi singkat pembukaan Minggu UTC tidak mendistorsi median)** dari **`Median Harian ATR(14) / spread >= 1.5x`**:
   - Pilih timeframe terkecil pada urutan **`[M1, M3, M5, M15, M30]`** yang **`Roll10_Median(Daily_Median(ATR(14)/spread)) >= 1.5x`** (verifikasi Parquet: menghasilkan `M1` pada `29.7%` hari `2024`, `50.0%` hari `2025`, `100.0%` hari `2026 OOS`, dan otomatis `M3`/`M5`/`M15` pada era tenang `2016–2023` tanpa konstanta dolar tetap).
2. **Transisi `00:00 UTC`**: Jika Period berganti saat ada siklus terbuka, TF lama tetap mengelola siklus/posisi terbukanya hingga selesai (TP/CL) dan membatalkan pending limit `0`-posisi; TF baru baru diizinkan membuka siklus baru setelah TF lama selesai (**maksimal 1 siklus aktif per akun**).
3. **Paritas Stage 3**: Di Stage 3, selain uji Single-TF baseline (`M1 2024–2025`), finalis wajib diuji pula dengan aturan selector harian `00:00 UTC` (`Roll10 >= 1.5x`) yang sama persis sebelum menuju Stage 4.

### 🟢 R26: Sinkronisasi Skala Waktu `K4-B` & *Equal-Regime Weighting* Lintas-TF (`LOCKED`)
1. **`R26.1` (`K4-B` Satuan Menit Absolut)**: Bucket usia `Control` `K4-B` dikonversi dari jumlah bar tetap menjadi **menit absolut**: **`<= 60 menit`**, **`61–240 menit`**, **`> 240 menit`**, sehingga ekuivalen secara fisik antara `M1`, `M3`, `M5`, dan `M30`.
2. **`R26.2` (*Equal-Regime Weighting*)**: Evaluasi gabungan In-Sample `M5 (2016–2024) + M3 (2020–2024) + M1 (2024)` wajib menggunakan **Equal-Regime Weighting** (rata-rata metrik per blok TF/rezim, bukan penjumlahan trade mentah) serta tetap unggul secara mandiri pada `M1 (2024–2025)`.

### 🟢 R27: *Stability Gate* `M3`, *Internal Holdout `2025`*, Placebo Adil `Q1`, & Metrik `per 1R Deployed` (`LOCKED`)
1. **`R27.1` (*Stability Gate* `M3 2020–2024`)**: Menambah `R20.2` — pada `M3 (2020–2024)`, wajib `Net Expectancy (R) > 0` pada $\ge 4/5$ tahun, tahun terburuk $\ge -0.05R$/siklus, $\ge 30$ siklus/tahun, serta `BUY >= 0` & `SELL >= 0`.
2. **`R27.2` (*Internal Holdout `2025`* Pra-OOS)**: Di dalam In-Sample sebelum menyentuh OOS `M1 2026`: seleksi & tuning Gelombang 1–3 dijalankan pada **`IS-Train`** (`M5 2016–2024` + `M3 2020–2024` + `M1 2024` + kompatibilitas `M1 2020–2023`), lalu top finalis diuji **1x pada `IS-Val` (`M1 2025` + `M5 2025`)** (wajib `Expectancy > 0`, `BUY >= 0`, `SELL >= 0`, serta memenuhi syarat *Occam* `R20.4`), barulah dibuka **1x OOS Disegel (`M1 2026` + kontrol `M5 2026`)**.
3. **`R27.3` (Placebo Adil `Q1` `DetectPIVOT`)**: Placebo `N = 100` untuk `Swing Survival Rate` `DetectPIVOT` memulai evaluasi **dari bar konfirmasi `c0`** terhadap bar acak `±[60..1440]` yang masih mempertahankan ekstrem `2..4` bar sebelumnya belum tertembus hingga `c0` dengan jarak `|close[c0] - c_ext|` yang sepadan.
4. **`R27.4` (Metrik Pendamping `per 1R Deployed`)**: Di Gelombang 2 & 3, selain `Net Expectancy per Siklus (R)`, wajib melaporkan **`Net Expectancy per 1R Deployed`** (`Total Net PnL R / Total Risk Deployed R`) dan **`Return-to-DD Ratio`** (`Total Net R / Max DD (R)`) agar varian partial risk (`E-B` / `V1`) dievaluasi adil terhadap full `1.0R` (`E2`/`E3`).

### 🟢 R28: Tambahan Checklist Refactor Bridge `R21.5–R21.8` (`src/bridge/server.py` & `LLMTradingBridge.mq5`) (`LOCKED`)
1. **`R21.5` (OHLC Live `Bid` & Alignment `:00` UTC)**: Engine 2 live wajib membangun candle `M1` dari **harga Bid** dengan timestamp **UTC (`TimeGMT()` / normalisasi offset server broker $\to$ UTC)** dan pemotongan tepat batas menit UTC (`t_sec // 60 * 60`) serta agregasi TF `M3/M5/M15/M30` berbasis kelipatan clock UTC (`t_sec // (mult*60)`), atau langsung membaca closed candle `CopyRates(_Symbol, PERIOD_M1, 1, 2)` yang dikonversi ke UTC (mengatasi bug *mid-price* baris 780–782, *sliding 60s* baris 859, agregasi sliding-index baris 915–929 di `src/bridge/server.py`, serta `TimeCurrent()` broker-time di `LLMTradingBridge.mq5` baris 847).
2. **`R21.6` (Peta Lokal `ticket / position_id -> cycle_id, layer_idx`)**: Python wajib memelihara tabel mapping lokal dari `ORDER_RECEIPT` (`ticket`, `position_id`) sehingga pelacakan layer tidak gagal bila broker MT5 menimpa/memotong `DEAL_COMMENT` pasca `PositionClosePartial` atau SL/TP.
3. **`R21.7` (`MODIFY_POSITION` & `PARTIAL_CLOSE` Hardening)**: Pada `LLMTradingBridge.mq5` baris 614–678, `MODIFY_POSITION` wajib mengecek `m_position.Magic()`, memvalidasi invariant SL/TP, dan mendukung penghapusan TP (`clear_tp` / `tp == 0.0`); `PARTIAL_CLOSE` wajib membulatkan volume ke `SYMBOL_VOLUME_STEP` (fallback ke `PositionClose` penuh jika sisa `< minLot`) dan mengirim receipt sukses/gagal.
4. **`R21.8` (`OnInit` Magic & `OnTimer` Watchdog)**: Ubah `m_trade.SetExpertMagicNumber(1001)` (baris 52) ke `InpMagicNumber` dan isolasi `OnTimer` Watchdog (baris 1067–1110) agar hanya menghapus pending order milik magic Engine terkait.

### 🟢 R29: Trigger `R10 Opsi B` & Pembacaan Live `Opposing Control`/`N1` Saat `Snapshot Siklus` (`LOCKED`)
1. **`R29.1` (`R10 Opsi B`)**: Pemicu pembatalan sisa pending limit `E1` pada `R10 Opsi B` adalah **`PROVEN Control` baru searah yang layak menggantikan/menggeser `[0]`** (bukan `CANDIDATE` baru dan bukan `Control` lawan).
2. **`R29.2` (`Opposing Control` & `N1` Live)**: Selama `Snapshot Siklus` (`R17.5C`) mengunci koordinat awal (`0%`, `100%`, `CL`, `Hard SL`, `TP-50/75`), evaluasi **`Opposing Control` (`K6-OPP`) dan `N1` (`K6-NAR`) tetap membaca `ControlRegistry` LIVE terbaru** pada jalur profit posisi berjalan.

### 🟢 R30: Pengetatan `R18.1` (`min(Entry_to_CL)`) & Pembulatan Lot `P2` Akun Mikro (`LOCKED`)
1. **`R30.1` (`min(Entry_to_CL)`)**: Perketat `R18.1` agar setiap layer entry aktif memenuhi **`min(Entry_to_CL) >= max(0.50 pt, 1.0 * Spread)`** (mencegah layer `0%`/`100%` pada `CL-Base20` dengan `BaseWidth` sempit menempel terlalu dekat ke `CL`).
2. **`R30.2` (Lot Rounding `P2` Stage 4)**: Saat `P2` menutup `50%` volume pada akun mikro dengan lot `0.01` per tiket (`>= 2` tiket), pembulatan ke kelipatan `lot_step` dilakukan dengan menutup tiket penuh paling dangkal terlebih dahulu (mis. 2 tiket $\times$ `0.01` $\to$ tutup `1` tiket penuh), dan geser BEP baru dijalankan bila berada di sisi profit aman (`CurrentBid - BEP_SL >= MinBuffer` BUY / `BEP_SL - CurrentAsk >= MinBuffer` SELL).

### 🟢 R31: Pemisahan `engine_2_active` & `engine_2_timeframes` di Dashboard (`LOCKED`)
1. Tambahkan `engine_2_active` (boolean independen dari `active` Engine 1) dan `engine_2_timeframes` (daftar TF independen dari `assigned_timeframes` Engine 1) ke rencana refactor `accounts.yaml` & `src/dashboard/server.py` (`/api/accounts/save`, `/api/accounts/update-settings`) di `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`.
