# Brainstorming & Diskusi: Engine 2 (PAC — Pivot & Control)

**Branch**: `docs/engine2-pac-brainstorming`  
**Target Plan**: `docs/engine2/PLAN_ENGINE2.md`  
**Review Pra-Stage 1**: `docs/engine2/REVIEW_ENGINE2.md` (`R1–R16` `LOCKED`)  
**Aturan Main**:
1. **Zero Assumptions**: Tidak ada angka atau aturan implisit yang dikunci tanpa konfirmasi user atau bukti empiris data historis.
2. **Diskusi 1-per-1**: Setiap topik dibahas secara skeptis dan tuntas satu demi satu. Setelah solusi terkonfirmasi, langsung dipromosikan ke `docs/engine2/PLAN_ENGINE2.md`.

---

## 1. Catatan Ide Awal User

### A. Core Functions & Entry
1. `DetectPIVOT(Period, 5 candle)`:
   - Jika dalam 5 candle terdapat highest/lowest + candle pembalikan (misal `RBD` / `DBR`), yakni 2 candle berlawanan di mana body candle latest meng-engulf body candle lawannya yang sebelumnya $\to$ `pivot = True`, tandai candle paling ekstrem sebagai **candle pivot** (deteksi swing).
2. `DetectControl(Period, 5 candle)`:
   - Cari `RBR` atau `DBD`, di mana **Base** `1~3` candle dengan syarat *dominant wick*, **Impulse** dengan syarat *dominant body*, dan *impulse leg-out* wajib meng-break base (`body candle close`).
3. Object `Langit` (`Roof` & `Floor`):
   - Memori: `pivot candle`, `control candle`, `touch` (jika area base disentuh), `point` (harga ekstrem dari base control).
   - Alur: `Pivot` terdeteksi $\to$ cari `Control` ke belakang $\to$ buat `Roof`/`Floor` $\to$ hitung `touch`, jika `> 4` $\to$ delete / expired.
   - Selalu harus punya **2 layer Floor** dan **2 layer Roof** (jika Layer 1 expired, Layer 2 aktif dan sistem mencari layer baru).
4. `TradingArea`:
   - Aktif jika ada `Roof` dan `Floor` aktif.
   - Tarik persentase: `0%` di `Floor.point` sampai `100%` di `Roof.point`.
   - **Special condition**: jika `Roof` / `Floor` berdekatan (*closely*) dengan pivot yang lebih ekstrem $\to$ pindahkan `point` ke harga ekstrem pada pivot.
   - Zona adaptif: `0%–25%` Buy area, `-15%` CL area, `75%–100%` Sell area, `115%` CL area (`CL = Cut Loss by close candle`).

### B. Ide Fase Berikutnya (Out of Entry Scope — Dibahas Setelah Entry Lock)
- **TP Area (saat posisi aktif)**: cari opposing control (`RBR` / `DBD`) $\to$ jika ditemukan $\to$ **[NARUTO]** *partial close* / *close all* saat menyentuh base / *Smart pantau (trailing)*.
- **Kage Bunshin**: uji empiris variasi parameter & rule pada data historis sebelum dipakai live.

---

## 2. Fakta Observasi dari Video Referensi NFC (`Tjdb1NqFO0w` & 5 Video Terkait)

Poin faktual yang tercatat langsung dari praktik live trading & edukasi PAC/iScalp Pro ekosistem NFC (`Tjdb1NqFO0w`, `VNyLLDzUjCg`, `oQB9OTj18MQ`, `BxvhIEOYNxk`, `tW8XRqP9UzM`, `3xNMvpm34Go`):
- **Validasi PAC**: Control (`RBR`/`DBD`) tidak langsung di-entry sebelum terbukti bekerja membentuk `Pivot`.
- **Definisi Pivot NFC**:
  - `VNyLLDzUjCg` & `tW8XRqP9UzM`: Pivot adalah pantulan harga (huruf **A** untuk swing high, huruf **V** untuk swing low) yang terjadi setelah menyentuh Control (`RBR`/`DBD`).
  - `BxvhIEOYNxk` (Mas Arya) & `oQB9OTj18MQ` (Mas Fadli): Pivot valid membutuhkan **minimal 2 close candle pembalikan arah** setelah candle ekstrem (boleh diselingi candle kecil searah jika membentuk struktur penolakan, dikonfirmasi Mas Fadli di Q&A `oQB9OTj18MQ`).
  - **Jarak Meninggalkan Extreme Point**: Tidak ada angka jarak *fixed pips* atau persentase baku di video-video NFC. Oleh karena itu `min_departure` dijadikan parameter riset empiris **Kage Bunshin** untuk menyaring noise M1 tanpa asumsi.
- **Atap & Lantai Cadangan**: Selain atap & lantai aktif, di chart selalu disiapkan garis atap & lantai cadangan sebagai antisipasi jika level aktif ditembus.
- **Adjust ke Pivot**: Ketika DBD/RBR dekat dengan pivot ekstremnya, atap/lantai ditarik sampai ke ujung pivot tersebut.
- **Cut Loss**: Menggunakan *close candle* (break candle di M1). Ekor (*wick*) yang menembus garis CL lalu memantul tidak memicu CL. Namun akun tetap memasang *Hard Stop Loss* darurat jauh di luar (contoh $3\times$ lebar area) sebagai proteksi *news/spike* tak terduga.
- **Opposing Zone TP**: Saat entry Buy dan harga menyentuh area DBD (*opposing zone*), dilakukan *close all* atau *partial close* sebelum/saat menyentuh area tersebut.
- **Sentuhan (Touch)**: Di video disebut Pivot = sentuhan ke-1, entry pertama = sentuhan ke-2, dan sentuhan ke-3 diambil lebih sempit/lebih sedikit layer karena sisa likuiditas menipis. *(Perbedaan dengan rule `touch > 4` di catatan awal user akan diklarifikasi di Topik #3).*

---

## 3. Antrian Diskusi Skeptis (1-per-1)

### 🟢 Topik #1 (LOCKED): Definisi Eksak `DetectPIVOT(Period, 5 candle)`
**Ringkasan Diskusi**:
- Konvensi indeks disepakati: `c0` = *newest closed candle*, hingga `c4` = 4 candle lalu.
- Opsi 1 (murni 2 counter candle setelah ekstrem) dinilai user masih punya celah pada pembalikan impulsif 1 candle (misal `c2` extreme bull $\to$ `c1` bear besar menelan `c2` $\to$ `c0` bull kecil), sehingga digabungkan dengan logika Engulfing + RBD/DBR tanpa tabrakan.

**Keputusan User (Final)**:
1. **Model 2 Jalur Terpadu (`Jalur A OR Jalur B`)** dalam window `[c4..c0]`:
   - **Jalur A**: `c_ext` di `c4..c2` diikuti minimal 2 candle *close* berlawanan arah berakhir di `c0`.
   - **Jalur B**: `c0` berlawanan arah dengan syarat **Impulse (`dominant body`)** dan `close[c0]` menembus `low[c1]` (Pivot High) / `high[c1]` (Pivot Low), baik pola 2-candle (`c_ext` di `c1` atau `c0` sweep) maupun pola 3-candle RBD/DBR (`c_ext` di `c2`/`c1`) dengan syarat strict:
     - **RBD**: `c2` bullish (`dominant body`), `low[c1] > open[c2]`, `c0` bearish (`dominant body`) dengan `close[c0] < low[c1]`.
     - **DBR**: `c2` bearish (`dominant body`), `high[c1] < open[c2]`, `c0` bullish (`dominant body`) dengan `close[c0] > high[c1]`.
2. **Syarat Impulse `dominant body`** disetujui untuk Jalur B (angkanya diselaraskan dengan Topik #2).
3. **`min_departure`** (jarak keluar dari titik ekstrem) dicatat sebagai parameter uji empiris **Kage Bunshin**.

---

### 🟢 Topik #2 (LOCKED): Definisi Matematis `DetectControl(Period, 5 candle)`
**Ringkasan Diskusi**:
- User mengoreksi rancangan awal Metrik 3 (`MFE / LebarKotak`): jauhnya dorongan institusi bergantung pada likuiditas/opposing zone di depan, bukan bisa ditebak dari ukuran kotak base. Disepakati sebagai pengganti: **Metrik 1A** ($\ge 1\times \text{ZoneWidth}$), **Metrik 1B** ($\ge 1\times \text{ATR}$ & $\ge 3\times \text{Spread}$ sebagai penggaris adil untuk semua lebar kotak), **Metrik 2** (daya tahan 1–4 sentuhan), serta **Uji Kotak Acak & Uji Periode Berbeda**.
- Eksekusi uji data disepakati dilakukan belakangan setelah seluruh spesifikasi Entry terkunci agar tidak ada logic yang setengah matang.

**Keputusan User (Final)**:
1. **Struktur Formasi**: `1 Leg-In + (1..3) Base + 1 Leg-Out` dengan `c0 = Leg-Out` (RBR: Leg-In & Leg-Out Bullish; DBD: Leg-In & Leg-Out Bearish).
2. **Batas Strict Base**:
   - **Terhadap `Leg-In`**: RBR `min(low[Base]) > open[Leg-In]`; DBD `max(high[Base]) < open[Leg-In]`.
   - **Terhadap `Leg-Out` (Tafsir A)**: `low`/`high` belakang `Leg-Out` tidak membatasi Base; wajib `close[Leg-Out] > max(high[Base])` (RBR) / `close[Leg-Out] < min(low[Base])` (DBD).
3. **Koordinat Zona Control**: Diambil dari titik tertinggi dan terendah **Base** (*wick-to-wick Base*).
4. **Rasio `dominant body` / `dominant wick` & Filter ATR**: Menggunakan **Opsi C (Riset Empiris Kage Bunshin)** di akhir fase spesifikasi Entry memakai Metrik 1A, 1B, Metrik 2, Pembanding Kotak Acak, dan Walk-Forward split.

---

### 🟢 Topik #3 (LOCKED): Siklus Hidup Object `Langit` & Aturan `Touch`
**Ringkasan Diskusi & Riset Video NFC (`Tjdb1NqFO0w`, `oQB9OTj18MQ`, `K8ieGJFUyeg`)**:
- Mas Fadli menghitung `touch` berdasarkan gelombang reaksi/kunjungan (*Pivot = sentuhan pertama*, entry = sentuhan kedua & ketiga), dan menegaskan bahwa selama belum ada *close candle* menembus batas, area & posisi masih dianggap valid (*"selama belum diclose candle... tetap area"*, *"kalau cuma ekor doang nyenggol terus balik lagi kita tidak cut loss"*).
- User membatasi scope Kage Bunshin Topik #3 agar **bebas dari variabel TradingArea (`50%`), lot, layer, atau profit factor**: fokus murni mengukur *Hold Rate* vs *Immediate Break Rate* pada level `Roof`/`Floor` tunggal tanpa bias ayam-dan-telur.

**Keputusan User (Final)**:
1. **Definisi 1 Touch**: *Visit State Machine* (`in_zone`), dengan **4 Clone Kage Bunshin (`R1..R4`)** untuk menentukan aturan reset:
   - `R1` (1 candle penuh di luar proximal), `R2` (`close` keluar $\ge 1\times \text{LebarBase}$), `R3` (menjauh $\ge 1\times \text{ATR}$), `R4` (memicu `DetectPIVOT` valid).
2. **Touch #1**: `touch_count` dihitung mundur mulai `Leg-Out + 1` sampai `Pivot` terbentuk (jika Pivot menyentuh Base Control, `touch_count` awal `= 1`).
3. **Max Touch (`#1..#4`)**: Diuji lewat Kage Bunshin **tanpa lot/layer/PF** dengan mengukur `Hold Rate` vs `Immediate Break Rate` per sentuhan (`#1, #2, #3, #4, #5`) vs Kotak Acak untuk batas `Max = 2`, `Max = 3`, dan `Max = 4`.
4. **Early Expiry & Wick**:
   - Posisi berjalan tetap hidup selama belum ada *close candle* di area CL (`LOCKED`).
   - Jika *close candle* masuk area CL $\to$ area langsung hangus (`LOCKED`).
   - Jika hanya **wick** menembus `point` tanpa *close* $\to$ masuk Kage Bunshin (`W-Loose` tetap valid vs `W-Strict` hangus setelah kunjungan selesai untuk sentuhan berikutnya).

---

### 🟢 Topik #4 (LOCKED): `ControlRegistry`, `PivotRegistry`, 2-Layer Queue, Inducement & `Closely`
**Ringkasan Diskusi & Riset Video NFC (`2wdvX6YX1Yg` iZone Pro, `BxvhIEOYNxk`, `Tjdb1NqFO0w`, `oQB9OTj18MQ`)**:
- User meluruskan dua peran Pivot yang berbeda: (1) **`proving_pivot` sesudah `Control` (`Timeline A`)** yang menaikkan status `CANDIDATE` menjadi `PROVEN` (`Floor`/`Roof`), dan (2) **1 Pivot terakhir sebelum `Control`** yang masih utuh sebagai penanda `has_extreme_swing_close`.
- Riset video NFC menemukan bahwa untuk multiple `Control` / penyaringan setup, iZone Pro NFC resmi memakai konfirmasi **Fibonacci `0.382` dan `0.618`** pada swing yang melahirkan `Control`.

**Keputusan User (Final)**:
1. **Memori Terpisah**: `ControlRegistry` (pencarian berbasis daftar zona hidup, mencatat `bar_age`, `ATR_birth`, `max_excursion_atr`, `near_miss_count`, `intervening_controls`, `has_extreme_swing_close`) + `PivotRegistry`.
2. **Kage Bunshin Bagian 1 & 2 (`K4-M`, `K4-A..K4-E`, `Q1/Q2`)**:
   - `K4-M`: Syarat `Pivot` menyentuh Control (`Strict Overlap` vs `Near-Miss Base` vs `Near-Miss ATR`).
   - `K4-A`: `K4-A1` (`Static Point`) vs `K4-A2` (`Dynamic Deeper Point` **hanya jika `point` lama tertembus wick** tanpa *close* CL).
   - `K4-B`: Evaluasi `Fresh vs Aged` memakai `bar_age`, `max_excursion_atr` (`ATR_birth` vs `ATR_return`), `near_miss_count`, `intervening_controls`.
   - `K4-C` & `K4-E`: Multi-Control 1 swing/cluster + filter anti-inducement Fibonacci **`0.382` & `0.618`** (`F0`, `F-382_618`, `F-618_Only`, `F-382_Only`, `F-618_Pref`).
   - `K4-D` & `Q1/Q2`: Snapshot CL mutlak saat posisi terbuka + BOS otomatis geser; uji `1+1` vs `2+2 PROVEN` serta `K4-D1/D2/D3` saat tanpa posisi.
3. **Special Condition `Closely` (`Opsi D1` + `K4-F`)**:
   - Cukup **1 Pivot terakhir sebelum Control** yang masih utuh. Jika `Closely`, kotak `Touch` tetap Base Control asli dan `extreme_swing_price` hanya menggeser jangkar `0%`/`100%` `TradingArea`.
   - **`K4-F` (Cara A — Fibo Swing Selesai Sebelumnya `[Prev_Pivot -> Last_Pivot]`)**:
     - **Objective & Result**: Mengukur apakah menggeser jangkar ke `Last_Pivot` pada ambang **`.2` vs `.3`** (`<= 0.20 / 0.236` vs `<= 0.30 / 0.382`, dibandingkan baseline `K4-F0` tanpa geser) menurunkan *False CL Rate* akibat sapuan wick tanpa menurunkan *Area Fill & Reversal Hold Rate* di `0–25%` / `75–100%`.

---

### 🟢 Topik #5 (LOCKED): Eksekusi di `TradingArea`, Virgin Area, CL NFC & Guardrail `RETROSPEKTIF.md`
**Ringkasan Diskusi & Riset Video NFC (`Tjdb1NqFO0w`, `K8ieGJFUyeg`, `oQB9OTj18MQ`)**:
- Untuk menghindari bias ayam-dan-telur, uji entry Topik #5 disepakati memakai **Protokol 2-Lapis** bersama TP Topik #6.
- Verifikasi matematis angka live Mas Fadli (`Tjdb1NqFO0w` Set 1: `4182.17–4192.29`, CL `4181.41`/`4193.05`; Set 2: `4180.38–4183.38`, CL `4179.48`; serta pernyataan langsung di `K8ieGJFUyeg` & `oQB9OTj18MQ`) membuktikan NFC memakai buffer **`20%–30%` dari lebar area entry** (`-5% / -7.5%` pada `TradingArea`), bukan `-15% / 115%`.

**Keputusan User (Final)**:
1. **Entry Eksekusi (Bagian 1)**: Uji `E1/E2/E3` dan `E-A/E-B` di atas 3 Benchmark TP tetap sebelum masuk Final Matrix.
2. **Virgin / Unused Area (`K5-VIR`)**:
   - *Intra-visit* mutlak dilarang re-order pada `deepest_touch` yang sudah terisi (`INCIDENT-001`).
   - Antar-visit (`Touch #2` $\to$ `#3+`) diuji 3 clone: `V1` (*Strict Virgin Depth*), `V2` (*Reset + Kurangi Layer 50%*), `V3` (*> 50% Untouched Gate*).
3. **Cut Loss & Emergency Hard SL (`K5-CL`, `K5-HSL` & Broker Invariant)**:
   - `K5-CL` menguji `-5%`, `-7.5%`, `-10%`, `-15%`, dan `20% Base` (berdasarkan temuan live NFC vs ide awal).
   - Hard Invariant `BUY SL < Entry - MinBuffer` & `SELL SL > Entry + MinBuffer` bersifat mutlak (crash/reject, tanpa fallback). `K5-HSL` menguji `-38.2%`, `-50%`, dan `3x lebar area` (`-75%`).
4. **Lot Sizing**: `Fixed-Risk 1R Non-Compounding` + biaya spread/komisi/slippage nyata untuk semua uji **Kage Bunshin**; `% Equity` risk-based (`+ Daily Circuit Breaker -1%`) untuk **Forward Test / Live**.

---

### 🟢 Topik #6 (LOCKED): TP Area, `Opposing Control`, `[NARUTO]` & Protokol Evaluasi 2-Lapis
**Keputusan User (Final)**:
1. **Titik Sentuh `Opposing Control`**: Dikunci di **`proximal`** (*bibir depan yang pertama kali disentuh harga*).
2. **Kage Bunshin `K6-OPP` (Suplemen Opposing Control + Partial Close & BEP)**:
   - Uji definisi penghalang (`O1` Semua Virgin vs `O2` Swing Penjemputan Terbaru vs Tanpa Filter) $\times$ `P0..P4` (*Ignore*, *Close All*, *Adaptive Partial + BEP*, *Adaptive Partial Tanpa BEP*, *Reaction-Confirmed*), diukur dari `Profit Factor`, `Net Expectancy (R)`, `Payoff Ratio`, `Opposing Rejection Rate`, dan `Premature BEP Sweep Rate`.
3. **Kage Bunshin `K6-NAR` (`[NARUTO]` & Clean Path TP)**:
   - Target `TP-50`, `TP-75`, `TP-50 + Runner`; Trailing `T-Pivot`, `T-Control`, `T-ATR`, `T-None`; Reversal Guardian `N1 (Pure PAC)` vs `N2 (Candle Reversal)`; serta `K6-TOUCH-TP` (`Touch #3+` TP lebih konservatif).
4. **Protokol 2-Lapis**: Entry Topik #5 diuji pada **3 Benchmark TP tetap**, lalu Top Entry $\times$ Top TP masuk **Final Matrix Walk-Forward** (`M1 2020–2025` + fraktal `M5 2016–2024` & `M30 2016–2019` In-Sample vs `M1 2026` Out-of-Sample Disegel — disempurnakan melalui `REVIEW_ENGINE2.md` `R1–R16`).
