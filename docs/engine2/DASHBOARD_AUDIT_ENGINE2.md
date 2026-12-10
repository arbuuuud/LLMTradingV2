# Audit Visual HTML Dashboard (`src/dashboard/`) & Arsitektur Multi-Engine untuk Engine 2

**Tanggal Audit**: 2026-12-09  
**Branch**: `docs/engine2-pac-brainstorming`  
**File yang Diaudit**: `src/dashboard/index.html` (3.769 baris), `src/dashboard/server.py`, `configs/engines/engine_2_slot.yaml`, `configs/engines/pac_scalper.yaml`.  
**Status**: `AUDIT COMPLETE — BELUM ADA IMPLEMENTASI KODE` (menunggu approval setelah Stage 1/Stage 2).

---

## 1. Ringkasan Temuan Utama (Mengapa Berisiko Tumpang Tindih & Chaos)

Saat ini dashboard memang sudah memiliki beberapa tombol placeholder `"Plug-in Engine #2"` di 3 tab, **tetapi fondasi data dan layout-nya masih terikat pada Engine 1**:
1. **Tidak Ada Global Engine Scope**: Pemilih engine tersebar lokal di 3 tab (`Radar`, `Engine Specs`, `Incubation Gate`), sedangkan 3 tab lain (`Accounts`, `Target & Riwayat PnL`, `Roadmap & Plan`) **tidak memiliki pemisahan engine sama sekali**.
2. **State & Endpoint Backend Masih Tunggal**:
   - `/api/radar` & `/api/radar/chart` hanya membaca 1 file `reports/radar_state.json` tanpa namespace `engine_id` $\to$ jika Engine 1 & Engine 2 jalan bersamaan, state akan saling menimpa (*overwrite*).
   - `/api/kage-bunshin/history`, `/api/forward-trades`, `/api/performance-ledger`, `/api/benchmark-matrix`, dan `/api/state` belum memisahkan `engine_1` vs `engine_2`.
3. **Konsep Visual Engine 1 vs Engine 2 Berbeda**:
   - Engine 1 memakai 7 timeframe grid (`M1..M30`), `HTF Bias`, `HYBRID_4`, `Reflex Guard`, dan `1 Floor / 1 Roof` SMC.
   - Engine 2 memakai **`PivotRegistry` + `ControlRegistry`**, **2-Layer `Roof[0..1]` & `Floor[0..1]`** (`CANDIDATE` vs `PROVEN`, `touch_count`), **`TradingArea`** (`0–25%`, `75–100%`, garis CL, Emergency Hard SL, `Closely` anchor shift), serta **`Opposing Control` & `[NARUTO]`**.
   - Jika dipaksa memakai kartu yang sama, informasi akan padat, membingungkan, dan mencampur dua logika yang berbeda.
4. **Placeholder Lama Masih Hardcoded**:
   - `configs/engines/engine_2_slot.yaml` masih berisi deskripsi dummy lama (*ICT Silver Bullet / Liquidity Sweep*), bukan spesifikasi PAC Engine 2 yang telah dikunci (`PLAN_ENGINE2.md`).
   - Badge `DAEMON LIVE (PORT 5555)` di header selalu tampil hijau statis meskipun daemon mati.

---

## 2. Audit Per Halaman / Tab Saat Ini

| Tab / Halaman | Kondisi Saat Ini (`index.html` & `server.py`) | Risiko Jika Engine 2 Masuk | Rekomendasi Perbaikan Tampilan & API |
| :--- | :--- | :--- | :--- |
| **Header / Navbar Global** | 6 tab horizontal + badge `DAEMON LIVE` statis. Tidak ada *Global Engine Switcher*. | User harus klik ulang pemilih engine di tiap tab; tidak jelas sedang memantau Engine 1 atau Engine 2. | Tambahkan **Global Engine Switcher** di top-bar: `[ All Fleet ]` \| `[ Engine 1: PAC v1 ]` \| `[ Engine 2: PAC Clean-Slate ]`. Buat status daemon dinamis berdasarkan umur `updated_at`. |
| **1. Tactical Radar** (`#tab-radar`) | Ada pill `PAC Scalper` vs `Plug-in Engine #2` (placeholder kosong). API `/api/radar` baca 1 file `radar_state.json`. Layout: 7 TF cards, canvas chart 420px, Checklist kanan, 2 kartu Roof/Floor, tabel Pending Orders. | `radar_state.json` tertimpa jika 2 engine aktif. Grafik & kartu 7 TF tidak punya slot untuk menampilkan `2-Layer Roof[0..1]/Floor[0..1]`, `touch_count`, status `CANDIDATE/PROVEN`, `Closely`, `TradingArea`, dan status `[NARUTO]`. | Pisahkan endpoint `/api/radar?engine=engine2` (`reports/radar_state_engine2.json`). Render **Workspace Khusus Engine 2** saat Engine 2 dipilih:<br>1. **Kiri (Chart 65%)**: Candlestick + zona `Control`, label `Pivot`, garis `Floor[0..1]` & `Roof[0..1]`, pita `TradingArea` (`0-25%`, `75-100%`, garis CL & Hard SL), serta `Opposing Control`.<br>2. **Kanan (Panel Inspector 35% — Ringkas, Bertab Kecil)**: Sub-tab `Langit 2-Layer` (detail `Roof/Floor [0]` & `[1]`, `touch_count`, `Closely`), `Posisi & Naruto` (status trailing/partial), dan `Log Event` (kenapa entry/skip/expired). |
| **2. Engine Specs** (`#tab-engine-spec`) | 3 pill: `PAC Scalper` (HTML hardcode), `Historical Kage Bunshin` (`all_kage_bunshin_tournaments_history.json`), `Engine #2` (placeholder dummy). | Turnamen Kage Bunshin Engine 2 (`Gelombang 1–3`) akan tercampur dengan turnamen lama Engine 1; halaman Engine 1 terlalu panjang karena hardcode. | Update `configs/engines/engine2_pac.yaml` agar sesuai `PLAN_ENGINE2.md` & render dinamis dari `/api/engine/spec?id=...`. Pada sub-tab **Kage Bunshin**, tambahkan filter **Engine 1 vs Engine 2** + sub-filter **Gelombang 1 (Fisika) / Gelombang 2 (Entry) / Gelombang 3 (Naruto & Walk-Forward)** agar leaderboard puluhan klon tidak menumpuk. |
| **3. User & Accounts** (`#tab-accounts`) | Tabel akun sudah punya kolom `PAC SCALPER PROFILE` dan `ENGINE #2 (SLOT)` (`engine_2_profile`), tetapi `/api/accounts/save` & `/api/accounts/update-settings` (`server.py` baris 951–993) masih berbagi **1 boolean `active`** dan **1 array `assigned_timeframes`**. Di bawahnya ada 4 kartu profil & Playbook panjang milik Engine 1. | Pengguna tidak dapat mengaktifkan Engine 2 secara independen dari Engine 1 atau memberi timeframe berbeda pada akun MT5 yang sama; batas risiko gabungan & `Daily 1% Goal` tidak terlihat jelas; Playbook Engine 1 menyesaki halaman. | Tambahkan field independen **`engine_2_active`** (boolean) dan **`engine_2_timeframes`** (list TF) pada skema `accounts.yaml` & API `server.py` (`R31`). Pertahankan 1 tabel akun dengan kolom Engine 1 & Engine 2, tambahkan **kolom `Allocated Risk %` per Engine** dan **guardrail peringatan** jika 2 engine aktif di login MT5 yang sama. Pindahkan Playbook panjang ke *collapsible accordion* dan tampilkan kartu profil sesuai engine yang dipilih. |
| **4. Incubation Gate** (`#tab-forward`) | Sudah ada pill `PAC Scalper` vs `Plug-in Engine #2`, kartu `Local` vs `VPS`, 4 Risk Profiles, dan tabel trades. Status `GRADUATED_LIVE` hardcoded. `/api/forward-trades` tanpa filter `engine_id`. | Trade Forward Test Engine 2 akan tercampur dengan trade Engine 1 jika file JSON tidak dipisah/diberi tag `engine_id`. | Filter `/api/forward-trades?engine=engine2` (`forward_trades_engine2_local.json` / `vps.json` atau tag `engine_id`). Ganti kartu `4 Risk Profiles` hardcoded dengan **Disparity Audit Card (Backtest OOS vs Forward VPS)** per engine agar perbandingan degradasi langsung terbaca. |
| **5. Target & Riwayat PnL** (`#tab-ledger`) | **Belum ada pemisahan engine sama sekali.** Menampilkan Daily/Weekly Ledger + Tabel 3 `Before vs After DEC-043`. | PnL Engine 2 akan tercampur dengan Engine 1; baseline `DEC-043` Engine 1 tertimpa atau tidak relevan untuk Engine 2. | Wajib mengikuti **Global Engine Switcher** (`Fleet Gabungan`, `Engine 1`, `Engine 2`) melalui `/api/performance-ledger?engine=...` dan `/api/benchmark-matrix?engine=...`. Saat `Engine 2` dipilih, tampilkan kurva **Walk-Forward (`M1 2020–2025` + Fraktal `M5/M30` IS vs `M1 2026` OOS)** dan metrik **`Expectancy (R)` / `PF`** milik Engine 2. |
| **6. Roadmap & Plan** (`#tab-roadmap`) | Merender `data/project_state.json` milik Engine 1 (17/22 tasks). | Progress Stage 0–5 Engine 2 tidak terlihat atau bercampur dengan checklist lama Engine 1. | Tambahkan selector/section terpisah: **`Engine 2 Roadmap (Stage 0–5)`** dari file state khusus (`data/project_state_engine2.json` atau node `engine_2` di state) agar checklist `Q1–Q6` dan progres `Kage Bunshin` terbaca bersih. |

---

## 3. Prinsip Tata Letak Anti-Chaos untuk Engine 2

Agar dashboard tidak terasa penuh sesak saat Engine 2 mulai masuk **Stage 2 (Visual Sanity Check)** & **Stage 3 (Kage Bunshin)**:
1. **Satu Sumber Konteks (*Global Engine Pill*)**: Pengguna memilih `Engine 2` sekali di header, seluruh tab (`Radar`, `Specs`, `Forward`, `Ledger`, `Roadmap`) otomatis menyesuaikan.
2. **Progressive Disclosure (*Ringkas di Atas, Detail di Drawer/Sub-Tab*)**:
   - Di **Radar Engine 2**, hanya tampilkan **Chart + 2-Layer `Roof/Floor` Aktif + `TradingArea` Saat Ini** di layar utama. Daftar `ControlRegistry` kandidat lama dan histori event ditaruh di sub-tab/drawer agar tidak menjadi tembok teks.
3. **Pemisahan Visual Riset vs Live**:
   - Data riset **Stage 2 (Chart Replay Sanity Check)** dan **Stage 3 (Kage Bunshin)** memakai mode `OFFLINE RESEARCH / REPLAY` yang jelas badge-nya, terpisah dari mode `LIVE / FORWARD TEST` agar tidak pernah tertukar.
4. **Rekomendasi Eksekusi**:
   - **Stage 2A (Ringan & Cepat)**: Untuk Visual Sanity Check Engine 2 (menginspeksi `DetectPIVOT`, `DetectControl`, `Roof/Floor`, `TradingArea`), cukup tambahkan endpoint replay statis/HTML ringan yang terhubung ke tab Radar mode `Engine 2 Replay` sebelum menyentuh fitur akun/ledger.
   - **Stage 2B (Penuh)**: Refactor multi-engine global di `server.py` & `index.html` setelah logika Engine 2 teruji di Stage 1 & 2A.
