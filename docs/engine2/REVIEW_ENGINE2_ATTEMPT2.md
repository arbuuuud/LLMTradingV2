# Review & Pre-Stage 1 Audit (Attempt 2 / Round 2): Engine 2 (PAC)

**Branch**: `docs/engine2-review-attempt2`  
**Referensi**: `RETROSPEKTIF.md`, `docs/engine2/PLAN_ENGINE2.md`, `docs/engine2/REVIEW_ENGINE2.md` (`R1–R16`), `docs/engine2/BRAINSTORMING_ENGINE2.md`, `docs/engine2/DASHBOARD_AUDIT_ENGINE2.md`, `data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`, `bridge/mt5/LLMTradingBridge.mq5`, `src/bridge/server.py`  
**Aturan Bahas**: Dibahas **1-per-1** secara detail dari `R17` hingga `R21`.  
**Status Saat Ini**: **`5/5 LOCKED` (`COMPLETE`)** — seluruh temuan Round 2 (`R17–R21`) sudah dikunci dan disinkronkan ke `docs/engine2/PLAN_ENGINE2.md` sebelum menulis kode di `src/engine2/` (Stage 1).

---

## Ringkasan Antrian Review Attempt 2 (`R17–R21`)

| ID | Topik Keputusan | Temuan Terkait | Tingkat Keparahan Tertinggi | Status |
| :--- | :--- | :--- | :--- | :--- |
| **R17** | State-Machine & Timeline (`Control` $\leftrightarrow$ `Proving Pivot` $\leftrightarrow$ `Visit` & Expiry/`Snapshot Siklus`) | `C1`, `C2` | `CRITICAL` | **`LOCKED`** |
| **R18** | Guardrail `1R` ke `CL`, Partial Grid `E-B`, & Asimetri Bid/Ask State | `H1`, `H2`, `M3` | `HIGH` | **`LOCKED`** |
| **R19** | Definisi Eksak Konstanta & Algoritma Abstrak (`Placebo`, `ATR`, `K4-E/F/B/C/D3`, `E1/E3`, `[NARUTO]`) | `H3`, `H4` | `HIGH` | **`LOCKED`** |
| **R20** | Anti-Overfitting, Walk-Forward Period-Matched, Uji Fraktal `M5/M30`, & Normalisasi Biaya | `C3`, `H5`, `M1`, `M2` | `CRITICAL` | **`LOCKED`** |
| **R21** | Checklist Refactor Integrasi EA MT5 (`LLMTradingBridge.mq5`) untuk Stage 4 | `C4` | `CRITICAL` | **`LOCKED`** |

---

## Inventaris Lengkap Temuan Audit Round 2 (Tanpa Pemotongan)

### 🔴 CRITICAL (Blocker Sebelum Stage 1)

#### C1. Ketergantungan Melingkar (*Circular Dependency*) & Ambiguitas Timeline `Control` $\leftrightarrow$ `Proving Pivot` $\leftrightarrow$ `Visit State Machine`
- **Lokasi**: `PLAN_ENGINE2.md` §2.1, §2.3 (`R4`, `R12`, `K4-M`, `Visit State Machine`), §4 (`Stage 3`).
- **Skenario Kegagalan Konkret**:
  1. **Pivot Pra-Birth Salah Dianggap `Proving Pivot`**: `§2.3` hanya mensyaratkan *"setelah harga menyentuh Control dan membentuk `proving_pivot` di `PivotRegistry`"*, tanpa mengunci kapan **`c_ext`** (`pivot_candle`) boleh terjadi. Jika `DetectControl` selesai (`Leg-Out`) di bar `t`, dan `DetectPIVOT` Jalur A (`c_ext` di `t-1` atau `t-2`) baru mengonfirmasi pivot di bar `t+1`, secara timestamp konfirmasi terjadi setelah `t`, padahal ekstremnya terbentuk **sebelum** `Leg-Out`.
  2. **Double-Counting Touch pada `Reset R4` vs `Proving Pivot`**: Jika `DetectPIVOT` Jalur B terjadi pada bar `t+2` (masih menyentuh zona RBR) lalu `R4` me-reset `in_zone = False` pada akhir bar `t+2`, maka di bar `t+3` (saat wick masih di bawah `proximal`), `touch_count` langsung meloncat ke `#2` padahal harga **belum pernah keluar dari zona**.
  3. **Kontradiksi `K4-M (Near-Miss)` vs `R4` & `R12`**: Jika `K4-M` memilih `M2`/`M3` (*Near-Miss*), harga membentuk `proving_pivot` tanpa masuk `[proximal .. distal]`. Akibatnya `CANDIDATE` naik jadi `PROVEN` dengan **`touch_count == 0`** (Visit State Machine tidak terpicu), lalu sentuhan fisik pertama dicatat sebagai `Touch #1`—padahal `R12` mengeluarkan `Touch #1` `PROVEN` dari evaluasi!
  4. **Circular Dependency Urutan Gelombang 1 (`§4 Stage 3`)**: Urutan ditulis `Q2 -> Q1 -> Q3 -> Q4`, padahal objective `Q1` (`DetectPIVOT`) adalah **`Proving Lift` pada `PROVEN Control >= Touch #2`**, yang definisi touch-nya (`R1..R4`) baru diuji di `Q3`!
- **Opsi Perbaikan**:
  - **Opsi A**: Kunci aturan keras: (i) `proving_pivot` wajib punya `c_ext_bar >= control.birth_bar + 1` **dan** `touch_bar >= control.birth_bar + 1`; (ii) untuk `R4`, `in_zone` baru boleh reset setelah minimal 1 bar tidak overlap zona atau saat `c0` menutup di luar `proximal`; (iii) jika `K4-M` Near-Miss memicu `proving_pivot`, tetapkan apakah `touch_count` dipaksa `= 1` (karena secara logika dianggap Touch #1) atau tetap `0` (dan `R12` hanya mengecualikan touch yang menjadi pemicu `proving_pivot`); (iv) balik urutan uji Gelombang 1: `Q2 (Control)` $\to$ `Q1 (Pivot pakai Swing Survival + R1 baseline)` $\to$ `Q3 (Reset R1..R4 & Max Touch)` $\to$ ulang validasi `Q1` bila perlu.

---

#### C2. Konflik Expiry `Control` Cadangan vs `TradingArea CL`, serta Celah `Snapshot CL` Saat BOS (`§2.3`, `R10`, `R16`)
- **Lokasi**: `PLAN_ENGINE2.md` §2.3 (*Batas Expiry*, *Antrian 2-Layer*, *Aturan Mutlak Pergantian Layer*), §2.4 (`R6`, `R10`).
- **Skenario Kegagalan Konkret**:
  1. **Object `[1]` & Cadangan Tidak Punya `CL Aktif`**: `§2.3` mengunci *"Area saat Close Tembus CL Aktif: Object langsung hangus/expired seketika"*. Masalahnya: `Floor[1]` dan `Control` cadangan di `ControlRegistry` **tidak sedang membentuk `TradingArea`**, jadi mereka **tidak punya garis CL `-7.5% / -15%`**! Jika mereka diukur memakai `CL` milik `Floor[0]`, `Floor[1]` (yang posisinya lebih dalam/rendah) tidak akan ikut hangus saat `Floor[0]` tembus; sebaliknya, kalau `Floor[1]` diukur memakai `TradingArea` lama, garis `CL`-nya bergantung pada `Roof[0]` lawan yang berubah-ubah—menciptakan *zombie control* yang sudah ditembus *close* `distal`-nya tetapi bangkit lagi jadi `[0]`.
  2. **Kontradiksi Kalimat Pergantian Layer Saat BOS**: `§2.3` menulis *"Jika `Roof[0]`/`Floor[0]` lawan sudah tembus close (BOS), `PROVEN Control` terdekat baru otomatis menjadi layer `[0]` baru dan layer lama bergeser ke `[1]`"*. Jika yang ditembus adalah `Roof[0]` (berarti `Roof[0]` **hangus**), tidak jelas apakah kalimat ini bermaksud: *`Floor[0]` lama geser ke `Floor[1]` karena `Floor` baru lahir saat BOS*, atau *`Roof` yang bergeser*. Jika `Floor` baru terbentuk saat BOS di atas `Roof[1]`, bisa memicu `Floor[0] >= Roof[0]` (`R6 INVALID`) dan mematikan area secara tiba-tiba.
  3. **Snapshot CL Hanya Mengunci CL, Bukan Target TP & Siklus (`§2.3` vs `R10`)**: Saat posisi BUY masih terbuka dan terjadi BOS atau `Control` baru lahir, `§2.3` hanya mengunci **garis CL**, tidak menyebut nasib **TP (`50%`/`75%`)**, **`Closely` anchor**, dan **`Roof[0]`** untuk perhitungan persentase posisi terbuka. Jika `Roof[0]` berubah di tengah posisi BUY terbuka, level `TP-75%` bisa bergeser turun di bawah `Entry` (melanggar invariant `TP >= Entry + MinBuffer`!).
  4. **Kasus `R10` dengan 0 Posisi Terisi**: `R10` membahas `Control` baru lahir saat masih ada pending limit `E1`, tetapi tidak membedakan **kasus A (sudah ada posisi terbuka + sisa pending limit)** vs **kasus B (belum ada 1 pun pending limit yang terisi)**.
- **Opsi Perbaikan**:
  - **Opsi A**: Pisahkan tegas 2 jenis invalidasi: (1) **Object Level (`ControlRegistry`)** hangus jika `close_bid < distal` (RBR) / `close_bid > distal` (DBD) *(atau `distal ± k * BaseWidth` khusus objek non-aktif)*; (2) **Cycle Level (`TradingArea`)** mengalami Cut Loss jika `close_bid` melewati `CL` snapshot siklus aktif (`Floor[0]` ikut hangus saat `CL` Buy ditembus).
  - **Opsi B**: Pada `Snapshot Siklus`, saat **minimal 1 posisi terbuka**, bekukan seluruh koordinat siklus (`0%`, `100%`, `CL`, `Hard SL`, `TP-50/TP-75` awal) sampai siklus selesai; jika **0 posisi terbuka** saat `Control[0]` berganti, batalkan seluruh pending limit lama dan ganti ke siklus baru.

---

#### C3. Rezim Volatilitas Ekstrem & OOS `M1 2026` Terlalu Singkat / Bias Bull-Volatilitas (`R11`, `R13`, `R14`)
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.5, §4 (`Stage 3`), `REVIEW_ENGINE2.md` `R11`, `R13`, `R14`.
- **Verifikasi Data Aktual (`data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet`)**:
  - `2020`: close `$1,452–$2,075`, median range M1 = **`$0.52`**, median spread = `$0.49` (`1.06x` spread).
  - `2021–2023`: close `$1,615–$2,145`, median range M1 = **`$0.37–$0.43`**, median spread = `$0.37–$0.42` (**`1.00x` spread — sama sempitnya dengan 2016–2019 yang dikecualikan R11!**).
  - `2024`: close `$1,985–$2,790`, median range M1 = **`$0.55`**, median spread = `$0.42` (`1.31x`).
  - `2025`: close `$2,617–$4,549`, median range M1 = **`$1.05`**, median spread = `$0.68` (`1.54x`).
  - **`2026` (OOS Disegel)**: hanya `2026-01-01` s/d `2026-09-15` (**8.5 bulan**, `250.165` baris), harga `$3,944–$5,593`, median range M1 = **`$2.08`** (**4x–5x lebih besar dari 2021–2023**!), median spread = `$0.77` (`2.70x` spread).
- **Skenario Kegagalan Konkret**:
  1. **Ilusi Rata-rata Agregat IS (`2020–2025`)**: Dengan `Primary Objective` berupa total `Net Expectancy (R)` lintas `2020–2025`, tahun `2025` (dan `2024`) menghasilkan jauh lebih banyak setup yang lolos batas `area_width > 2 * Spread` (`R6`) dan jauh lebih menguntungkan karena `range/spread = 1.54x`. Sebuah varian bisa **rugi di 2021–2023** (rezim normal/sideway `1.0x` spread) namun menang mutlak di agregat karena ditopang lonjakan 2024–2025.
  2. **OOS `M1 2026` Tidak Menguji Rezim Normal**: Lolos di `M1 2026` (`8.5` bulan super-volatil `$2.08/menit`, bull ekstrem) sangat rentan menjadi *false validation* karena biaya spread relatif kecil (`2.70x`) dan tren beli dominan. Jika pasar kembali ke volatilitas `$0.40–$0.60/menit`, sistem bisa bangkrut perlahan.
  3. **Definisi "Mayoritas Sub-Periode" (`R14`) Terlalu Longgar & Directional Bias**: Tidak ada batas minimum performa per tahun (bolehkah kalah 2 tahun berturut-turut dari 6 tahun IS?), dan tidak ada pengecekan terpisah **BUY vs SELL** (selama `2020–2026`, XAUUSD naik `+285%` dari `$1,452` ke `$5,593`—strategi yang diam-diam hanya menang di `BUY` dan rugi di `SELL` bisa terlihat hebat).
  4. **Data M30 Tidak Ada di Disk**: `data/parquet/XAUUSD/HTF/` hanya berisi `M2, M3, M5, M15, H1, H4, D1`—**tidak ada `XAUUSD_M30`**. Selain itu `M5 (2016–2024)` bertumpuk 5 tahun dengan `M1 (2020–2024)` sehingga bukan pengujian independen.
- **Opsi Perbaikan**:
  - **Opsi A (Struktur Walk-Forward & Equal-Year Guardrail)**:
    1. Pisah IS menjadi **Train (`2020–2023` + `2024`)** dan **Internal Validation (`2025`)** atau pakai **Anchored/Rolling Walk-Forward** di IS sebelum menyentuh OOS `2026`; dan tambahkan **Stress-OOS Rezim Ketat** pada `M1 2016–2019` (atau M2/M3 `2016–2019`) untuk melihat apakah strategi hancur di rezim spread ketat seperti `2021–2023`.
    2. Ubah *Stability Gate* `R14` dari "mayoritas kabur" menjadi terukur: **wajib `Net Expectancy (R) > 0` pada $\ge 5$ dari $6$ tahun IS (`2020..2025`)**, **tahun terburuk $\ge -0.05R$/trade**, **minimal $N$ trade per tahun**, dan **BUY serta SELL keduanya wajib `Expectancy >= 0` secara terpisah** (atau selisih kontribusi tidak timpang ekstrem).
    3. Kunci rumus resample `M30` dari `M1` (`00:00`/`00:30` UTC) sejak Stage 1.

---

#### C4. Konflik `LLMTradingBridge.mq5` vs Guardrail `RETROSPEKTIF.md` & `R16` (Bom Waktu Integrasi MT5)
- **Lokasi**: `bridge/mt5/LLMTradingBridge.mq5` (baris 495–565, 570–710, 860–1005) & `src/bridge/server.py` (baris 325–345) vs `PLAN_ENGINE2.md` §1.3, §2.4 (`R16`).
- **Skenario Kegagalan Konkret**:
  1. **Duplicate Guard EA Diam-Diam Membuang Grid `E1`**: Di `LLMTradingBridge.mq5` baris 495–510 & 533–548, EA menolak pending limit jika jarak ke pending order lain `<= 0.50 pt` dan langsung `return;` **tanpa mengirim `ORDER_RECEIPT`**. Di M1 XAUUSD (`2021–2024`), `area_width` sering hanya `$1.20–$2.00` $\to$ jarak antar-layer `E1` (4–6 layer di `0–25%`) hanya **`$0.25–$0.45`**! EA akan diam-diam membuang L2/L3/L4 sementara Python mengira order terpasang!
  2. **Auto-Repair SL/TP di EA Melanggar Anti-Inverted SL**: Baris 514–522 & 551–559 di `LLMTradingBridge.mq5` **diam-diam memperbaiki** `sl >= execPrice` menjadi `execPrice - 3.50`, bukan menolak order seperti mandat mutlak `RETROSPEKTIF.md`.
  3. **Field `comment` Hilang di `CLOSED_TRADE` & Tidak Ada Isolasi Siklus di `CLOSE_ALL`**: Baris 984–1000 `OnTradeTransaction` **tidak mengirim `comment`** dalam JSON `CLOSED_TRADE`, padahal `server.py` mengandalkan `comment` untuk melacak layer yang tertutup. Selain itu, `CLOSE_ALL` dan `CANCEL_PENDING` di EA hanya memfilter `magic` & `symbol` (tidak per-comment/cycle ID) serta hardcode `"success":true` bahkan jika eksekusi gagal. `MODIFY_POSITION` & `PARTIAL_CLOSE` juga tidak mengirim receipt balik ke Python.
  4. **Magic Number Hardcoded `1001 || 2001`**: Di 5 tempat (`OnTick`, `OnTradeTransaction`, `UpdateChartHUD`, `OnTimer`, `CalculatePeriodPerformance`), EA meng-hardcode magic `1001 || 2001`. Jika Engine 2 memakai magic baru (mis. `3001`), Engine 2 akan tercampur atau terlewat di watchdog jika `InpMagicNumber` tidak cocok.
- **Opsi Perbaikan**:
  - Catat sebagai **Deliverable Wajib Stage 4 (sebelum Forward Test)** untuk memfork/memperbarui EA (`LLMTradingBridge_v3.mq5` atau mode Engine 2): hapus auto-repair SL, kecilkan/hapus proximity guard `0.50` (ganti exact `comment` / `cycle_id` dedup), tambahkan `comment` di `CLOSED_TRADE`, kirim receipt gagal/sukses pada semua action (`CLOSE_ALL`, `CANCEL_PENDING`, `MODIFY_POSITION`, `PARTIAL_CLOSE`), serta dukung filter `magic` & `comment_prefix` khusus Engine 2.

---

### 🟠 HIGH (Celah Logika, Asumsi Tersembunyi & Risiko Simulasi)

#### H1. Ledakan Risiko `1R` ke `CL` Saat Dipasangkan dengan `Hard SL` Jauh (`K5-CL` × `K5-HSL` × `E1`)
- **Lokasi**: `PLAN_ENGINE2.md` §2.4 (`R6`, `R15`, `K5-CL`, `K5-HSL`).
- **Skenario Kegagalan Konkret**:
  - `R15` mengukur `1R` ke jarak `CL`, sementara `R6` hanya mensyaratkan `area_width > 2 * Spread` dan jarak `Hard SL >= 0.50 pt`, **tanpa batas minimum jarak ke `CL`**.
  - Contoh riil: Jika `area_width = $1.50` (`> 2 * $0.42`), pada `K5-CL = -5%` dan `E1` layer terendah (`0%`), jarak `Entry` ke `CL` hanya `$0.075`! Untuk keseluruhan grid `E1` (rata-rata `12.5%` ke `-5%`), jarak rata-rata ke `CL` hanya `$0.26`.
  - Akibatnya: (1) `slippage 0.05 pt` + `spread` memakan porsi sangat besar dari `1R`; (2) saat kena `Hard SL` di `-75%` (`K5-HSL`), jarak ke `Hard SL` (`87.5%` = `$1.31`) adalah **`5.0x`** jarak ke `CL` $\to$ 1x wick spike berujung **`-5R` hingga `-10R`** dalam satu siklus; (3) di `E-B` (misal hanya sisa 2 dari 4 layer yang belum termitigasi), tidak ada aturan apakah risiko `1R` dipadatkan ke 2 layer sisa (lot per layer naik 2x!) atau tetap `0.5R` total.
- **Opsi Perbaikan**:
  - Tetapkan **batas minimum jarak `CL`** (misal `min(Entry_to_CL) >= 1.5 * Spread` atau `>= 0.50 pt`) di `R6`, kunci aturan alokasi `1R` untuk `E-B` / partial grid (tetap `1R / N_total_layers` per layer vs rescale ke layer tersisa), dan pastikan `Max Worst Single Cycle Loss (R)` pada `K5-HSL` benar-benar menghitung rasio `HardSL / CL`.

---

#### H2. Asimetri Bid/Ask (`R7`) Terputus dari `Visit State Machine`, `E-B`, & `Opposing Control`
- **Lokasi**: `PLAN_ENGINE2.md` §2.3, §2.4 (`R7`), §2.5.
- **Skenario Kegagalan Konkret**:
  1. `R7` mengunci fill `BUY_LIMIT` di `Low_Bid + mean_spread <= Limit`. Namun `Visit State Machine` (`touch_count`, `deepest_touch`) bekerja pada bar **Bid**. Jika `Low_Bid` masuk `0–25%` (`18%`), tetapi `Low_Bid + spread` masih di `26%`, **`BUY_LIMIT` tidak terisi**, namun `Visit State Machine` sudah mencatat `touch_count += 1` dan `deepest_touch = 18%` $\to$ kunjungan berikutnya di-blok oleh `K5-VIR` padahal belum pernah ada fill!
  2. Pada posisi **SELL** yang mengejar `Opposing Control` (`Floor.proximal`), close SELL nyata terjadi di harga **Ask** (`Low_Bid + spread <= Floor.proximal`). Jika `Naruto` mengecek `Low_Bid <= Floor.proximal` memakai harga Bid mentah, simulator akan TP sementara akun live belum tersentuh!
  3. **`mean_spread == max_spread` di Parquet**: Verifikasi file Parquet menunjukkan `mean_spread == max_spread` pada **100% dari 7,93 juta baris** (hanya ada snapshot spread bar, bukan max tick spread intra-bar), dan ada 1 baris `2017` dengan `mean_spread == 0.0`. Selain itu, pada **457 gap 2–60 menit** dan **>1.700 gap >60 menit** (rollover harian `21:59 -> 23:00 UTC`), `R7/R8` belum mendefinisikan harga fill `LIMIT` jika market membuka melewati limit (`Open_Ask < BuyLimit` $\to$ isi di `Open_Ask`, bukan di `Limit` yang tidak ada di pasar, dan cek jangan sampai gap rollover mengisi order di `spread = $15`).
- **Opsi Perbaikan**:
  - Kunci: (i) `deepest_touch` untuk *eksekusi order* (`K5-VIR` / `E-B`) dilacak dari level **yang benar-benar ter-trigger sisi eksekusi** (`Bid + spread` untuk Buy, `Bid` untuk Sell), terpisah dari `touch_count` struktur zona Bid; (ii) `Opposing Control` untuk exit **SELL** dicek di `Ask` (`Low_Bid + spread <= Floor.proximal`); (iii) tambah aturan **Gap Limit Fill** di `Open` + filter `spread == 0.0` fallback ke median spread.

---

#### H3. Spesifikasi Placebo "Kotak Acak" Belum Bisa Dikodekan Tanpa Menebak (`§2.2`, `§2.3`, `RETROSPEKTIF`)
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.2, §2.3.
- **Skenario Kegagalan Konkret**:
  - Seluruh Gelombang 1 bergantung pada syarat *"wajib mengalahkan Kotak Acak (Placebo)"*, tetapi belum ada definisi: (1) cara sampling lokasi/waktu kotak acak (uniform random vs *matched-session/matched-ATR* offset dari sinyal asli); (2) distribusi lebar kotak acak (apakah disamakan dengan distribusi empiris lebar `Control` varian yang diuji?); (3) apakah Placebo untuk uji `PROVEN Touch #2+` juga melewati filter `proving_pivot` (jika tidak, perbandingannya bias); dan (4) jumlah replikasi Monte Carlo + ambang kelulusan statistik (cukup `> mean`, atau `> mean + 2*SD` / `p < 0.01`?).
- **Opsi Perbaikan**:
  - Definisikan **1 protokol baku Placebo** (mis. *Volatility- & Session-Matched Permutation*: ambil setiap sinyal `Control` valid, geser waktunya secara acak `±[30..360]` bar pada jam sesi yang sama atau di hari berbeda dengan lebar kotak `k * ATR` yang identik, jalankan pipeline `proving_pivot` yang sama untuk uji `PROVEN`, ulangi `N = 200` kali, syarat lulus: metrik varian asli `> P95` atau `mean + 2*SD` Placebo).

---

#### H4. Detail Mekanik `[NARUTO]`, `K6-OPP`, `K4-E`, `K4-F`, & `K5-CL Base20` Belum Spesifik (`§2.3–2.5`)
- **Lokasi**: `PLAN_ENGINE2.md` §2.3 (`K4-B`, `K4-C`, `K4-D3`, `K4-E`), §2.4 (`K4-F`, `E1`, `E3`, `K5-CL`), §2.5 (`K6-OPP`, `K6-NAR`).
- **Skenario Kegagalan Konkret** *(tidak bisa diterjemahkan ke kode Stage 1 tanpa menebak)*:
  1. **`ATR` Period**: Tidak ada angka periode `ATR` (`ATR(14)` Wilder RMA? `ATR(20)`?) untuk `DetectControl`, `min_departure`, `R3`, `K4-B`, `K4-M`, `1B`, dan `T-ATR`.
  2. **`K4-E` (Fibo `0.382`/`0.618`)**: Tidak dijelaskan titik awal/akhir swing Fibo (`Prev_Pivot` $\to$ `Last_Pivot`? Apakah `RBR` harus berada di zona retracement `0.382–0.618` dari swing naik sebelumnya, atau `0.618–1.0`? Dan titik mana dari `Base` yang dicek: `proximal`, `midpoint`, atau seluruh kotak?).
  3. **`K4-F` (`Closely` Cara A)**: Tertulis `<= 0.20 / 0.236` vs `<= 0.30 / 0.382` (4 angka berbeda) dan belum mengunci syarat `Last_Pivot.low < Floor.distal` (untuk Floor) agar `Closely` tidak pernah menggeser `point` ke dalam kotak Base.
  4. **`K5-CL` (`CL-Base20`) vs `Closely`**: Jika `Closely` menggeser `Floor.point` ke `extreme_swing_price`, `distal Base - 20% lebar Base` bisa berakhir **di atas `Floor.point` (`0%`)**, sehingga order di `0%` langsung berada di luar CL!
  5. **`E1` & `E3`**: Di `E1` (`3–6` layer di `0–25%`), belum dikunci bobot lot antar-layer (*equal lot* vs *equal risk* ke `CL` vs *scaled*) dan posisi pasti layer (`uniform` vs `Fibo`). Di `E3` (*Reaction/Pivot Confirmation*), belum dikunci pemicunya (`DetectPIVOT` di dalam zona? Candle counter close?).
  6. **`K6-OPP` (`P2`/`P3` & `P4`)**: Belum dikunci fraksi partial close (50% lot? close semua kecuali 1 layer terdalam?), cara menghitung `BEP` multi-posisi (per tiket vs *weighted average BEP*, plus apakah BEP menjadi Hard SL wick-triggered atau close candle!), serta definisi reaksi di `P4`.
  7. **`K6-NAR` (`N1`/`N2` & `Runner`)**: Belum dikunci definisi kode `N1` (`DetectPIVOT` lawan? `DetectControl` lawan?), `N2` (pola candle apa, rasio berapa?), syarat minimum profit (`>= +0.5R` / `> 50%`) sebelum `N1/N2` aktif, apakah `TP-50 + Runner` bersifat *uncapped* atau *capped* (di `Bench-2` disebut *ke 75%*), dan aturan *monotonic ratchet* untuk `T-Pivot`/`T-Control` agar SL tidak bergeser mundur di bawah entry.
  8. **`K4-B`, `K4-C`, `K4-D3`**: Belum ada angka kandidat untuk `bar_age` / `near_miss` (`K4-B`), cara gabung `touch_count` pada `C3 Merge-Cluster` (`K4-C`), dan definisi jarak `Distance-Gated Shift` (`K4-D3`).
- **Opsi Perbaikan**:
  - Kunci seluruh konstanta/rumus kandidat di atas dalam satu tabel spesifikasi mikro sebelum Stage 1 dimulai (sehingga Stage 1 benar-benar zero-guessing).

---

#### H5. Risiko *Multiple Testing Snooping* Lintas 3 Gelombang di IS yang Sama (`R14`)
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.5, §4 (`Stage 3`).
- **Skenario Kegagalan Konkret**:
  - Meskipun `R14` membatasi menjadi `Sequential + Top-3`, seluruh ~12 langkah Gelombang 1 + Gelombang 2 + ~2.880 kombinasi Gelombang 3 dievaluasi berulang kali pada **IS `M1 2020–2025` yang sama**. Tanpa uji signifikansi (mis. *Block Bootstrap* untuk selisih Expectancy vs baseline) dan tanpa pemisahan internal (`IS-Train` vs `IS-Val`), fitur seperti `K4-A..F` dan `K6-NAR` berisiko kuat memilih varian yang kebetulan cocok dengan noise `2020–2025`.
- **Opsi Perbaikan**:
  - Tambahkan: (1) pembagian internal IS (misal seleksi parameter di `2020–2024`, verifikasi pra-OOS 1x di `2025`, sebelum OOS final `2026`); dan (2) **Occam Significance Gate**: varian kompleks (`K4-E`, `K4-F`, `N1/N2`, `Runner`) hanya boleh mengalahkan baseline sederhana jika selisih `Net Expectancy (R)` lolos uji *Block Bootstrap* (mis. batas bawah CI 90% > 0 atau peningkatan $\ge +0.03R$ per trade).

---

### 🟡 MEDIUM (Perlu Penyelarasan Sebelum Riset Gelombang 1–3)

#### M1. Definisi Kelulusan Uji Fraktal `M5 (2016–2024)` & `M30 (2016–2019)` Belum Eksplisit
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.5; `REVIEW_ENGINE2.md` `R11`, `R14`.
- **Celah**: Tidak tertulis apakah varian yang lolos `M1 2020–2025` wajib mencetak `Net Expectancy > 0` pada `M5` dan `M30`, atau cukup mengalahkan Placebo pada `M5`/`M30` (Gelombang 1) dan tidak rugi parah pada Gelombang 2/3. Selain itu, karena `M5 (2020–2024)` adalah agregasi dari `M1 (2020–2024)`, yang benar-benar independen hanyalah **`M5 (2016–2019)`** & **`M30 (2016–2019)`**.
- **Opsi**: Tetapkan kriteria kuantitatif terpisah untuk `M5/M30 (2016–2019)` (mis. Gelombang 1: wajib > Placebo di M5 & M30; Gelombang 2–3: wajib `PF >= 1.05` & `Net Expectancy > 0` di M5 `2016–2019` maupun M30 `2016–2019`).

---

#### M2. Trade-Count Imbalance & Normalisasi Biaya Saat Harga Emas Naik 4x (`2020 -> 2026`)
- **Lokasi**: `PLAN_ENGINE2.md` §1.4, §2.4 (`R6`, `R13`).
- **Celah**: Karena `MinBuffer >= 0.50 pt` bersifat *fixed points*, di tahun `2021–2023` (median range `$0.40`), `MinBuffer 0.50` jauh lebih sering memblokir setup daripada di `2025–2026` (median range `$1.05–$2.08`). Sebaliknya, `slippage = 0.05 pt` bersifat *fixed points* sementara spread naik dari `$0.37` (`2023`) ke `$0.77` (`2026`). Jika `R13` *Cost Sensitivity* hanya menaikkan slippage secara flat (`0.05 -> 0.15 -> 0.30 pt`), di tahun `2026` itu relatif ringan sedangkan di `2021–2023` bisa mematikan.
- **Opsi**: Lakukan *Cost Sensitivity* sebagai **kelipatan spread + slippage proporsional ATR** (`1.0x, 1.5x, 2.0x` spread+slippage), dan laporkan metrik IS **per tahun** (bukan hanya agregat).

---

#### M3. Perbedaan `1B` di `DetectControl` (`>= 1.0 * ATR` dan `>= 3 * Spread`) Saat `spread == 0` atau Spike Rollover
- **Lokasi**: `PLAN_ENGINE2.md` §2.2 (`1B`).
- **Celah**: Di `2017` ada 1 bar dengan `mean_spread == 0.0`, dan di jam rollover spread melompat ke `$15.0`. Jika `spread` diukur pada bar kejadian `Leg-Out`, lalu `touch` terjadi 2 jam kemudian di sesi London (`spread $0.40`), `>= 3 * Spread` pada saat mana yang dipakai? Saat `birth` atau saat `touch`?
- **Opsi**: Gunakan `spread` pada saat **`touch`** (karena itu biaya transaksi riil saat reaksi diuji) dengan sanitasi `spread > 0` (fallback ke rolling median spread 100 bar jika `<= 0`).

---

## Detail Pembahasan 1-per-1 & Keputusan Terkunci (`R17–R21`)

### 🟢 R17: State-Machine & Timeline (`Control` $\leftrightarrow$ `Proving Pivot` $\leftrightarrow$ `Visit` & Expiry/`Snapshot Siklus`) (`LOCKED`)
- **Keputusan Terkunci (`C1` + `C2`)**:
  1. **`R17.1` (Kronologi `proving_pivot`)**: `proving_pivot` sah hanya jika **`c_ext_bar >= touch_bar >= control.birth_bar + 1`** (untuk `K4-M` Near-Miss: `c_ext_bar >= control.birth_bar + 1`), **DAN** `CANDIDATE` Control tersebut belum `EXPIRED` oleh aturan `Close`/`Wick` (`W-Strict` vs `W-Loose`) yang sedang aktif.
  2. **`R17.2` (Anti-Double-Count `Reset R4`)**: Pada varian `R4`, `DetectPIVOT` baru boleh mereset `in_zone = False` pada bar pertama di mana `c0` sudah menutup di luar `proximal` (`close > proximal` untuk Floor / `close < proximal` untuk Roof) setelah `DetectPIVOT` terkonfirmasi; penghitungan touch baru aktif mulai bar `t + 1`.
  3. **`R17.3` (`K4-M` Near-Miss vs `touch_count` & `R12` — `Opsi A`)**: Pisahkan `physical_touch` dari `near_miss_proving`. `R12` hanya mengecualikan kunjungan yang memicu `proving_pivot`. Jika `proving_pivot` lahir via Near-Miss (`M2`/`M3`), `physical_touch` tetap `0` saat naik menjadi `PROVEN`, sehingga sentuhan fisik pertama (`physical_touch = 1`) sah dihitung dalam Hold Rate `PROVEN` maupun entry (`E-A`/`E-B`). *(Lacak `visit_count = physical + near_miss_proving` secara terpisah sebagai metrik pembanding `K4-M`.)*
  4. **`R17.4` (Urutan Gelombang 1 Bebas Sirkular)**:
     1. `Q2` (`DetectControl`) dijalankan dengan aturan reset standar sementara `R1` (`1A/1B + Endurance` vs Placebo).
     2. `Q1` (`DetectPIVOT`) diseleksi Top-3 memakai **`Swing Survival Rate`** sebagai objektif bebas-`Q3` (+ sanity check `Proving Lift` via `R1`).
     3. `Q3` (`R1..R4`, `Max Touch`, `Wick`) dijalankan di atas pemenang `Q2` + Top-3 `Q1`.
     4. Verifikasi akhir apakah peringkat Top-3 `Q1` tetap konsisten saat dihitung ulang memakai pemenang `Q3`.
  5. **`R17.5` (Expiry Cadangan, Pergeseran BOS, & `Snapshot Siklus`)**:
     - **`R17.5A` (Expiry Non-Aktif)**: `CANDIDATE` dan `Control` non-aktif (`[1]`/cadangan di `ControlRegistry`) langsung `EXPIRED` jika **`Close` candle menembus `distal` Base-nya sendiri** (plus `Wick` tembus `distal` bila `W-Strict` aktif). Sedangkan `Control [0]` yang aktif di siklus `TradingArea` tetap tunduk pada **`Close` tembus `CL` aktif**.
     - **`R17.5B` (BOS)**: Saat `Roof[0]`/`Floor[0]` ditembus *close* (BOS), objek yang ditembus menjadi `EXPIRED` dan layer `[1]`-nya naik menjadi `[0]`; pada sisi searah dorongan BOS, `PROVEN` baru terdekat menjadi `[0]` dan `[0]` lama bergeser ke `[1]` (tetap tunduk pada validasi `R6`).
     - **`R17.5C` (`Snapshot Siklus` Lengkap)**: Jika **`>= 1` posisi terbuka**, yang di-snapshot adalah **1 paket koordinat siklus lengkap** (`0%`, `100%`, `CL`, `Hard SL`, serta target awal `TP-50`/`TP-75`) sampai siklus selesai (`R10` tetap menguji nasib sisa pending limit `E1`). Jika **`0` posisi terbuka** dan `Control[0]` berganti, seluruh pending limit lama otomatis dibatalkan dan diganti `TradingArea` baru.

---

### 🟢 R18: Guardrail `1R` ke `CL`, Partial Grid `E-B`, & Asimetri Bid/Ask State (`LOCKED`)
- **Keputusan Terkunci (`H1` + `H2` + `M3`)**:
  1. **`R18.1` (Jarak Minimum `Entry -> CL` di `R6`)**: Setup `TradingArea` wajib memenuhi **`weighted_avg_entry -> CL >= max(0.50 pt, 1.0 * Spread)`**; jika kurang, setup di-skip (`INVALID_WIDTH`).
  2. **`R18.2` (Alokasi `1R` Partial Grid `E-B` / `K5-VIR V1` — `Opsi A`)**: *Fixed Per-Layer Risk Slice* (`1R / N_total_layers` per layer). Jika hanya sebagian layer tersisa yang dipasang (`E-B` atau `V1`), hanya jatah layer tersisa yang dieksekusi (total risiko siklus `<= 1R`, tidak di-rescale memadatkan `1R` ke bibir CL).
  3. **`R18.3` (Pemisahan Tracker Bid vs Eksekusi & `Opposing Control` SELL)**:
     - `zone_touch_count` / `in_zone` (struktur PAC) tetap diukur pada **Bid**; `virgin_execution_depth` (untuk `E-B` & `K5-VIR`) dilacak dari **sisi eksekusi nyata** (`Low_Bid + mean_spread` untuk BUY, `High_Bid` untuk SELL).
     - Exit `Opposing Control` & `TP` posisi **SELL** wajib dicek pada **Ask** (`Low_Bid + mean_spread <= Floor.proximal`), sedangkan posisi **BUY** di **Bid** (`High_Bid >= Roof.proximal`).
  4. **`R18.4` (Gap Fill, Sanitasi Spread, & Titik Ukur `1B`)**:
     - Jika bar pasca-gap membuka melampaui harga limit (`Open_Ask < BuyLimit` / `Open_Bid > SellLimit`), order terisi pada **`Open_Ask` / `Open_Bid`** (dan langsung cek *worst-case* `Hard SL` di `Open`).
     - Jika `mean_spread <= 0.0` di Parquet (`2017`), fallback ke **rolling median spread 100 bar sebelumnya**.
     - Batas `>= 3 * Spread` pada metrik `1B` (`DetectControl`) diukur memakai `mean_spread` pada **bar `touch`**.

---

### 🟢 R19: Definisi Eksak Konstanta & Algoritma Abstrak (`LOCKED`)
- **Keputusan Terkunci (`H3` + `H4`)**:
  1. **`R19.1` (Placebo Kotak Acak)**: *Session- & Volatility-Matched Permutation* (`±[60..1440]` bar pada jam sesi yang sama, skip rollover/gap, lebar kotak identik `k * ATR`, melewati `proving_pivot` jika menguji `PROVEN`), **`N = 100` replikasi** Monte Carlo (fixed seed), syarat lulus **`> P95`** Placebo.
  2. **`R19.2` (`ATR`)**: **`ATR(14)` Wilder RMA** (`alpha = 1/14`), kausal hingga candle tertutup `c0` (`t - 1`).
  3. **`R19.3` (`K4-E` Fibo Zona Discount/Premium)**: Diukur pada swing selesai terakhir `[Prev_Pivot -> Last_Pivot]` sebelum `Control.birth_bar` (`0.0` di ujung swing pemicu, `1.0` di pangkal swing). Posisi `Control.proximal` harus masuk **zona discount** (`>= 0.382` / `>= 0.618` untuk BUY Floor) atau **zona premium** (`>= 0.382` / `>= 0.618` untuk SELL Roof): `F-382_618` (`>= 0.382`), `F-618_Only` (`>= 0.618`), `F-382_Only` (`0.382..0.618`), `F-618_Pref` (prioritaskan `>= 0.618`, fallback `>= 0.382`).
  4. **`R19.4` (`K4-F` `Closely` & `CL-Base20`)**: Syarat `has_extreme_swing_close` mewajibkan `Last_Pivot` masih utuh **dan** lebih ekstrem di luar `distal` Base (`Last_Pivot.low < Floor.distal` / `Last_Pivot.high > Roof.distal`). Klon `K4-F`: `K4-F0` (Off) vs `K4-F20` (`<= 0.236`) vs `K4-F38` (`<= 0.382`). `CL-Base20` memakai `min(point, distal) - 0.20 * BaseWidth` (Floor) / `max(point, distal) + 0.20 * BaseWidth` (Roof).
  5. **`R19.5` (`E1`, `E3`, `K4-B`, `K4-C`, `K4-D3`)**:
     - `E1`: `3–5` layer *uniform* di `0–25%` / `75–100%` dengan bobot **`Equal Risk Slice`** (`1/N` dari `1R` ke `CL` per layer).
     - `E3`: **Opsi 1** dipertahankan sebagai penantang *Market-on-Pivot* (`c0` di dalam zona mencetak `DetectPIVOT` searah).
     - `K4-B`: Bucket evaluasi `bar_age` (`<= 60`, `61–240`, `> 240` bar) + `intervening_controls` (`0` vs `>= 1`).
     - `K4-C`: Lingkup Stage 1–3 adalah **Single-TF standalone** (`M1` dengan `M1`, dst.); `C3 (Merge-Cluster)` hanya menggabung dua `Control` searah yang bersentuhan/overlap (`gap <= 0.25 * ATR`) dan tetap lolos `R6`.
     - `K4-D3`: Shift `[0]` tanpa posisi hanya jika `proximal` baru `>= 1.0 * ATR` lebih dekat atau `[0]` lama masih `touch == 0`.
  6. **`R19.6` (`K6-OPP` `P2`/`P3`/`P4`)**: `P2` = 1 posisi close 100%, `>= 2` posisi close 50% volume dari layer terluar + SL sisa ke `Weighted Avg BEP + 0.15 pt` (*wick-triggered*); `P3` = close 50% volume tanpa geser BEP; `P4` = butuh konfirmasi candle reversal / `DetectPIVOT` lawan di zona opposing.
  7. **`R19.7` (`K6-NAR`)**: `TP-50 + Runner` bersifat *uncapped* (trailing `T-Pivot`/`T-Control`/`T-ATR`); `T-Pivot` & `T-Control` menggunakan *monotonic ratchet* (hanya bergerak searah profit setelah melewati `>= +0.5R` / `TP-50`); `N1` (Control/Pivot lawan) & `N2` (Engulfing / Pin Bar wick `>= 60%`) hanya aktif saat profit `>= +0.5R`.

---

### 🟢 R20: Anti-Overfitting, Walk-Forward *Period-Matched*, Uji Fraktal `M5/M30`, & Normalisasi Biaya (`LOCKED`)
- **Verifikasi Data Aktual Parquet (`XAUUSD_M1_2003_2026.parquet`, `2016–2026`)**:

| Tahun | Daily Median | Spread Median | M1 Bar (`x Spr`) | M3 Bar (`x Spr`) | M5 Bar (`x Spr`) | M15 Bar (`x Spr`) | M30 Bar (`x Spr`) | Period Sehat (`>= 1.5x Spr`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `2016–2019` | `$10.1–$14.0` | `$0.26–$0.34` | `$0.21–$0.29` (`0.7–0.85x`) | `$0.39–$0.54` (`1.3–1.6x`) | `$0.51–$0.72` (`1.8–2.1x`) | `$0.93–$1.31` (`3.2–3.9x`) | `$1.33–$1.91` (`4.7–5.6x`) | `M5 / M15 / M30` |
| `2020–2023` | `$19.1–$22.8` | `$0.37–$0.49` | `$0.37–$0.52` (`0.97–1.03x`) | `$0.70–$0.98` (`1.8–1.9x`) | `$0.93–$1.30` (`2.4–2.5x`) | `$1.65–$2.33` (`4.3–4.5x`) | `$2.35–$3.31` (`6.2–6.5x`) | `M3 / M5 / M15` |
| `2024` | `$26.7` | `$0.42` | `$0.55` (`1.29x`) | `$1.02` (`2.39x`) | `$1.34` (`3.16x`) | `$2.40` (`5.62x`) | `$3.41` (`8.05x`) | `M2 / M3 / M5` |
| `2025` | `$45.1` | `$0.68` | `$1.05` (`1.49x`) | `$1.91` (`2.74x`) | `$2.50` (`3.60x`) | `$4.45` (`6.44x`) | `$6.35` (`9.21x`) | `M1 / M2 / M3 / M5` |
| `2026` (OOS) | `$91.1` | `$0.77` | `$2.08` (`2.57x`) | `$3.77` (`4.75x`) | `$4.96` (`6.26x`) | `$8.75` (`11.2x`) | `$12.55` (`16.1x`) | `M1` (setara `M15` 2020–2024) |

- **Keputusan Terkunci (`C3` + `H5` + `M1` + `M2`)**:
  1. **`R20.1` (Riset Multi-Regime *Period-Matched* — `Opsi A`)**:
     - **In-Sample Utama**: `M5 (2016–2024)` + `M3 (2020–2024)` + `M1 (2024–2025)` (rezim sehat `1.5x–3.6x` spread), plus cek kompatibilitas `M1 (2020–2023)` & `M15/M30 (2016–2019)`.
     - **Out-of-Sample Disegel (1x Run)**: **`M1 2026`** (plus kontrol `M5 2026`).
     - **Guardrail Operasional Live (Stage 4)**: Period yang dijalankan wajib memenuhi fisika biaya transaksi **`ATR(14) / spread >= 1.5x`** (`Daily ~$10–15 -> M15/M30`; `Daily ~$20–30 -> M3/M5`; `Daily >= $40 -> M1/M2/M3`).
  2. **`R20.2` (*Stability Gate* Per-Tahun & Simetri Arah)**:
     - **`M5`**: Wajib `Net Expectancy (R) > 0` pada `>= 7/9` tahun (`2016–2024`) dan `>= 5/6` tahun (`2020–2025`), tahun terburuk `>= -0.05R`/trade, minimal `>= 30` siklus/tahun.
     - **`M1`**: Syarat `>= 30` siklus/tahun & `Expectancy > 0` per tahun berlaku di era sehat `2024–2025`; era sempit `2020–2023` dievaluasi agregat (`Expectancy >= 0` pada setup yang lolos `R6/R18.1`).
     - **Simetri `BUY` vs `SELL`**: Di In-Sample sehat (`M5 2016–2025` & `M1 2024–2025`), sisi `BUY` saja dan `SELL` saja keduanya wajib `Net Expectancy (R) >= 0`.
  3. **`R20.3` (Resample `M30` & Kriteria Fraktal Independen)**: `M30` dibangun deterministik dari `XAUUSD_M1` pada batas `:00`/`:30` UTC. Pada fraktal independen **`M5 (2016–2019)`** & **`M30 (2016–2019)`**: Gelombang 1 wajib `> P95` Placebo; Gelombang 2–3 wajib `Net Expectancy (R) > 0` dan `PF >= 1.05`.
  4. **`R20.4` (*Occam Simplicity* Lintas-Rezim & *Cost Sensitivity* Realistis)**:
     - Fitur kompleks (`Closely`, `Fibo`, `N1/N2`, `Runner`) baru boleh mengalahkan baseline sederhana bila unggul `Net Expectancy (R)` di **rezim tenang (`2020–2024 M3/M5`) DAN rezim volatil (`2025 M1`)** tanpa memperburuk `Max DD (R)`.
     - *Cost Sensitivity* (`R13`): uji `1.0x` biaya nyata vs stress slippage **`+0.15 pt`** dan **`+0.30 pt`** pada market/stop exit (finalis wajib tetap `Net Expectancy (R) > 0`).

---

### 🟢 R21: Checklist Refactor Integrasi EA MT5 (`LLMTradingBridge.mq5`) untuk Stage 4 (`LOCKED`)
- **Keputusan Terkunci (`C4`) — Deliverable Wajib Stage 4 Sebelum Forward Test**:
  1. **`R21.1`**: Hapus silent auto-repair SL/TP (baris 514–522 & 551–559); EA wajib **reject keras** jika melanggar invariant broker (`RETROSPEKTIF.md`) dan kirim `ORDER_RECEIPT` gagal (`INVALID_SL_INVARIANT`).
  2. **`R21.2`**: Ganti proximity duplicate guard `0.50 pt` (baris 495–510 & 533–548) dengan **exact `comment` deduplication** agar grid `E1` di rentang sempit tidak terbuang, serta wajib kirim `ORDER_RECEIPT` meski ditolak.
  3. **`R21.3`**: Sertakan `comment` & `magic` di payload `CLOSED_TRADE`, perbaiki status `success` agar sesuai hasil aktual, tambah receipt untuk `MODIFY_POSITION` & `PARTIAL_CLOSE`, serta dukung filter `comment_prefix`/`cycle_id` pada `CLOSE_ALL` & `CANCEL_PENDING`.
  4. **`R21.4`**: Hilangkan hardcode magic `1001 || 2001` di 5 fungsi EA; gunakan konfigurasi magic terisolasi khusus Engine 2 (mis. `3001` atau fork `LLMTradingBridge_v3.mq5`).
