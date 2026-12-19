//+------------------------------------------------------------------+
//|                                        PAC_Engine2_Visual.mq5    |
//|        Engine 2 (PAC Clean-Slate) MT5 Visual Backtest Inspector  |
//|                       LLMTradingV2 Autonomous Architecture       |
//+------------------------------------------------------------------+
#property copyright "LLMTradingV2"
#property link      "https://github.com/arbuuuud/LLMTradingV2"
#property version   "1.00"
#property description "Engine 2 PAC Visual Inspector: Causal M1..M15 RBR/DBD, DetectPIVOT, CANDIDATE->PROVEN, Intersection Merge & Strength, TradingArea, & EMA 8/21/125 Overlay"

#define PAC2_PREFIX       "PAC2_"
#define ACTIVE_MTF_MIN    1
#define ACTIVE_MTF_MAX    15
#define PRIMARY_VIS_TF    1
#define SHOW_EMA_OVERLAY  true
#define MAX_STREAMS       16     // index 1..15 used for M1..M15
#define MAX_CANDLES       400
#define KEEP_CANDLES      200
#define MAX_PIVOTS        128
#define MAX_CONTROLS      128
#define MAX_INZONE_BARS   64
#define MAX_MERGE_ITEMS   512
#define MAX_MERGED_OUT    128
#define MAX_AMD_BOXES     64
#define MAX_AMD_EVENTS    128
#define EPS_PRICE         1e-7

enum ENUM_AMD_PHASE
{
   AMD_ACCUMULATION   = 0,
   AMD_MANIP_SPRING   = 1,
   AMD_MANIP_UPTHRUST = 2,
   AMD_DIST_BULL      = 3,
   AMD_DIST_BEAR      = 4
};

enum ENUM_E2_RESET_RULE
{
   RESET_R1 = 1, // R1: Full candle outside proximal
   RESET_R2 = 2, // R2: Close >= 1.0 * BaseWidth outside
   RESET_R3 = 3, // R3: Close >= 1.0 * ATR(14) outside (Wave 1 Winner)
   RESET_R4 = 4  // R4: Pivot + Close outside proximal
};

enum ENUM_E2_CTRL_STATUS
{
   CTRL_CANDIDATE = 0,
   CTRL_PROVEN    = 1,
   CTRL_EXPIRED   = 2
};

enum ENUM_E2_PROXIMAL_MODE
{
   PROX_BASE_WICK = 0, // Base Wick (Highest High / Lowest Low)
   PROX_BASE_BODY = 1  // Base Body (Highest/Lowest Body)
};

//--- INPUTS
input group "=== Mode & History ==="
input bool              InpVisualOnly           = true;   // Visual Backtest Mode (No Orders)
input int               InpPreloadM1Bars        = 4500;   // Preload Historical Closed M1 Bars
input int               InpMaxChartBarsDraw     = 250;    // EMA & Pivot Visual Window (Bars)

input group "=== Engine 2 PAC Core (Multi-Candle S&D + Wave 1) ==="
input int                    InpATRPeriod            = 14;     // Wilder RMA ATR Period
input ENUM_E2_PROXIMAL_MODE  InpProximalMode         = PROX_BASE_WICK; // Proximal Boundary Rule
input double                 InpDomBodyRatio         = 0.60;   // 1-Candle Leg Min Body Ratio
input double                 InpMultiLegMinBodyRatio = 0.45;   // Multi-Candle Leg Min Body Ratio
input double                 InpDomWickRatio         = 0.60;   // Base Min Dominant Wick Ratio
input bool                   InpBaseAllowSmall       = true;   // Hybrid Base: Allow Small Full-Body Base
input double                 InpBaseMaxATR           = 0.60;   // Small Base Max Range / ATR(14)
input double                 InpBaseMaxLegRatio      = 0.55;   // Small Base Max Range / min(Leg-In, Leg-Out)
input double                 InpMinLegInATR          = 0.80;   // Min Leg-In Span / ATR(14)
input double                 InpMinLegOutATR         = 1.50;   // Min Leg-Out Span / ATR(14)
input double                 InpMinDepartureBaseMult = 1.20;   // Min Leg-Out Span / Base Height
input int                    InpMaxLegInCandles      = 3;      // Max Leg-In Candles (1..3)
input int                    InpMinBaseCandles       = 1;      // Min Base Candles
input int                    InpMaxBaseCandles       = 5;      // Max Base Candles (1..5)
input int                    InpMaxLegOutCandles     = 3;      // Max Leg-Out Candles (1..3)
input bool              InpBasePlusLegOutDistal = false;  // Include Leg-Out Wick in Distal
input bool              InpLegOutBreakLegIn     = false;  // Require Leg-Out Close Beyond Leg-In Extreme
input bool              InpJalurAStrict         = true;   // Pivot Jalur A Strict Counter-Close
input bool              InpR3RequireDomBody     = true;   // Pivot Jalur B Sweep Requires Dominant Body
input double            InpMinDepartureATR      = 0.0;    // Pivot Min Departure / ATR(14)
input int               InpMaxTouch             = 3;      // Max Physical Touches Before Expiry
input ENUM_E2_RESET_RULE InpResetRule           = RESET_R3; // Visit Reset Rule
input bool              InpWickStrict           = false;  // Expire on Wick Break Beyond Point/Distal
input bool              InpEnableClosely        = true;   // Enable Closely Extreme Swing Anchor

input group "=== Multi-Timeframe Merge Settings ==="
input bool              InpIncludeCandidates    = true;   // Include CANDIDATE Zones in Merge

input group "=== Visual Chart Layers ==="
input bool              InpShowSingleTFZones    = true;   // Draw Zones from Primary Visual TF
input bool              InpShowExpiredZones     = true;   // Keep Expired Zones on Chart (Dimmed)
input bool              InpShowCandleMarkers    = true;   // Show LI / LO Candle Markers
input bool              InpShowMergedZones      = true;   // Draw MTF Intersection Merged Zones
input bool              InpShowTradingArea      = false;  // Draw Floor[0]/Roof[0] & TradingArea (0-25/75-100)
input bool              InpShowPivots           = false;  // Draw Pivot Markers on Primary Visual TF
input bool              InpShowHUD              = true;   // Show On-Chart HUD Summary
input int               InpExtendBarsRight      = 12;     // Project Active Zone Boxes Right (Chart Bars)

input group "=== EMA Overlay (Visual Observation) ==="
input ENUM_TIMEFRAMES   InpEMATimeframe         = PERIOD_CURRENT; // EMA Timeframe
input int               InpEMAFast              = 8;              // Fast EMA Period
input int               InpEMAMid               = 21;             // Mid EMA Period
input int               InpEMASlow              = 125;            // Slow EMA Period
input color             InpColorEMAFast         = clrDeepSkyBlue; // EMA 8 Color
input color             InpColorEMAMid          = clrGold;        // EMA 21 Color
input color             InpColorEMASlow         = clrMagenta;     // EMA 125 Color

input group "=== Zone Colors ==="
input color             InpColorRBRProven       = C'22,163,74';   // RBR PROVEN (Floor)
input color             InpColorRBRCandidate    = C'74,222,128';  // RBR CANDIDATE
input color             InpColorDBDProven       = C'220,38,38';   // DBD PROVEN (Roof)
input color             InpColorDBDCandidate    = C'248,113,113'; // DBD CANDIDATE
input color             InpColorMergedRBR       = C'16,185,129';  // Merged MTF RBR Intersection
input color             InpColorMergedDBD       = C'244,63,94';   // Merged MTF DBD Intersection
input color             InpColorTradingArea     = C'250,204,21';  // TradingArea 50% & Boundaries
input color             InpColorExpiredZone     = clrDimGray;     // Expired Zone History Color

//--- DATA STRUCTURES (POD for zero-churn MQL5 arrays)
struct E2Candle
{
   int      bar_index;
   datetime time;
   long     minute_epoch;
   double   open;
   double   high;
   double   low;
   double   close;
   double   spread;
   double   atr14;
};

struct E2Pivot
{
   int      pivot_id;
   bool     is_high;
   int      c_ext_bar;
   int      c0_bar;
   datetime time_ext;
   double   price;
   double   c_ext_high;
   double   c_ext_low;
   bool     still_intact;
   int      jalur; // 1=A, 2=B
};

struct E2Control
{
   int      control_id;
   bool     is_rbr;
   int      status; // ENUM_E2_CTRL_STATUS
   int      birth_bar;
   int      leg_in_bar;
   int      base_start_bar;
   int      base_end_bar;
   int      leg_in_cnt;
   int      base_cnt;
   int      leg_out_cnt;
   datetime birth_time;
   datetime leg_in_time;
   datetime base_start_time;
   datetime base_end_time;
   datetime expired_time;
   double   leg_in_high;
   double   leg_in_low;
   double   leg_out_high;
   double   leg_out_low;
   double   proximal;
   double   distal;
   double   point;
   double   base_width;
   double   atr_birth;
   int      physical_touch;
   bool     in_zone;
   int      last_touch_bar;
   int      visit_start_bar;
   int      in_zone_bars[MAX_INZONE_BARS];
   int      in_zone_count;
   int      pending_piv_id;
   double   pending_piv_ext;
   int      proving_piv_id;
   bool     has_closely;
   double   closely_price;
   int      r4_pending_c0;
   int      r4_ready_bar;
};

struct TFStreamState
{
   int      tf_min;
   int      candle_count;
   int      total_bars;
   int      base_bar_index;
   int      pivot_count;
   int      ctrl_count;
   int      next_pid;
   int      next_cid;
   int      prev_floor_0_id;
   int      prev_roof_0_id;

   // Forming bucket state
   bool     has_bucket;
   long     cur_bucket;
   datetime cur_time;
   double   cur_open;
   double   cur_high;
   double   cur_low;
   double   cur_close;
   double   cur_spread_sum;
   int      cur_m1_count;

   // Causal Wilder RMA ATR state
   bool     has_prev_close;
   double   prev_close;
   double   tr_seed_sum;
   int      tr_seed_count;
   double   atr14;
};

struct MTFZoneItem
{
   int      tf_min;
   int      control_id;
   bool     is_rbr;
   int      status;
   datetime base_start_time;
   double   low;
   double   high;
};

struct MergedZone
{
   int      merge_id;
   bool     is_rbr;
   datetime start_time;
   double   low;
   double   high;
   double   proximal;
   double   distal;
   int      tf_count;
   int      proven_count;
   int      candidate_count;
   int      max_tf_min;
   double   strength_score;
   string   strength_tier;
   string   tf_list_str;
};

//--- GLOBAL ARRAYS
TFStreamState g_stream[MAX_STREAMS];
E2Candle      g_candles[MAX_STREAMS][MAX_CANDLES];
E2Pivot       g_pivots[MAX_STREAMS][MAX_PIVOTS];
E2Control     g_controls[MAX_STREAMS][MAX_CONTROLS];

MergedZone    g_merged[MAX_MERGED_OUT];
int           g_merged_count = 0;

// Scratch buffers for intersection merge (global to avoid MQL5 stack pressure)
MTFZoneItem   g_merge_items[MAX_MERGE_ITEMS];
MTFZoneItem   g_merge_dir_items[MAX_MERGE_ITEMS];
bool          g_clique_mem[MAX_MERGE_ITEMS][MAX_MERGE_ITEMS];
bool          g_clique_keep[MAX_MERGE_ITEMS];

datetime      g_last_m1_open      = 0;
datetime      g_last_closed_m1    = 0;
datetime      g_last_ema_draw_bar = 0;
bool          g_ema_initialized   = false;

int           g_h_ema_fast = INVALID_HANDLE;
int           g_h_ema_mid  = INVALID_HANDLE;
int           g_h_ema_slow = INVALID_HANDLE;

double        g_ema_fast_val = 0.0;
double        g_ema_mid_val  = 0.0;
double        g_ema_slow_val = 0.0;

//--- AMD PHASE TRACKER STATE (V7_HYBRID: Asia Box 00-06:59 UTC + M15 Fallback)
struct AMDAccBox
{
   int      box_id;
   datetime start_time;
   datetime end_time;
   double   low;
   double   high;
   int      bars_cnt;
   bool     is_closed;
   bool     is_asia;
};

struct AMDEvent
{
   int      event_id;
   int      event_type; // 1=SPRING, 2=UPTHRUST, 3=DIST_BULL, 4=DIST_BEAR, 5=SNIPER_BUY, 6=SNIPER_SELL
   datetime time;
   double   price;
   bool     has_mtf;
};

AMDAccBox     g_acc_boxes[MAX_AMD_BOXES];
int           g_acc_box_count   = 0;
AMDEvent      g_amd_events[MAX_AMD_EVENTS];
int           g_amd_event_count = 0;

int           g_amd_phase         = AMD_ACCUMULATION;
int           g_amd_bars_in_state = 0;
bool          g_amd_ema_ready     = false;
double        g_amd_ema8          = 0.0;
double        g_amd_ema21         = 0.0;
double        g_amd_ema125        = 0.0;
double        g_amd_m1_atr14      = 0.0;

// Causal M5 & M15 EMA(8,21,125) updated strictly on closed TF bars
bool          g_amd_m5_ready      = false;
double        g_amd_m5_ema8       = 0.0;
double        g_amd_m5_ema21      = 0.0;
double        g_amd_m5_ema125     = 0.0;
int           g_amd_m5_closed     = 0;

bool          g_amd_m15_ready     = false;
double        g_amd_m15_ema8      = 0.0;
double        g_amd_m15_ema21     = 0.0;
double        g_amd_m15_ema125    = 0.0;
double        g_amd_m15_atr14     = 0.0;
double        g_amd_m15_er20      = 0.5;
double        g_amd_m15_closes[32];
int           g_amd_m15_close_cnt = 0;
int           g_amd_m15_closed    = 0;
double        g_amd_m15_atr_hist[100];
int           g_amd_m15_atr_cnt   = 0;
int           g_amd_m15_atr_pos   = 0;
double        g_amd_m15_vol_ratio = 1.0;

// Causal H4 & D1 macro cursor (`EMA50` + slope + `H4 ER20` matching UnifiedPAC)
bool          g_amd_h4_has_bkt    = false;
long          g_amd_h4_bucket     = 0;
double        g_amd_h4_close      = 0.0;
bool          g_amd_h4_ready      = false;
double        g_amd_h4_ema50      = 0.0;
double        g_amd_h4_ema50_prev = 0.0;
double        g_amd_h4_closes[32];
int           g_amd_h4_close_cnt  = 0;
double        g_amd_h4_er20       = 0.0;
bool          g_amd_h4_bull       = false;
bool          g_amd_h4_bear       = false;

bool          g_amd_d1_has_bkt    = false;
long          g_amd_d1_bucket     = 0;
double        g_amd_d1_close      = 0.0;
bool          g_amd_d1_ready      = false;
double        g_amd_d1_ema50      = 0.0;
double        g_amd_d1_ema50_prev = 0.0;
bool          g_amd_d1_bull       = false;
bool          g_amd_d1_bear       = false;

int           g_amd_last_utc_hour = 0;
bool          g_amd_m5_freight_ok = true;
datetime      g_amd_last_sniper_t = 0;

// Causal Asian Session Box (00:00-06:59 UTC) & active M15 fallback box
long          g_amd_utc_offset_sec = 0;
long          g_asia_cur_day       = -1;
bool          g_asia_in_session    = false;
bool          g_asia_locked        = false;
bool          g_asia_consumed      = false;
int           g_asia_bars          = 0;
double        g_asia_low           = 0.0;
double        g_asia_high          = 0.0;
int           g_cur_asia_box_idx   = -1;
int           g_cur_m15_box_idx    = -1;
bool          g_m15_acc_active     = false;
double        g_m15_acc_low        = 0.0;
double        g_m15_acc_high       = 0.0;
int           g_m15_acc_bars       = 0;
string        g_amd_mode_str       = "INIT";

int           g_amd_sweep_dir      = 0; // -1=below Box_Low, +1=above Box_High
int           g_amd_sweep_m5_bars  = 0;
double        g_amd_sweep_ext      = 0.0;
datetime      g_amd_sweep_time     = 0;
double        g_amd_sweep_ref      = 0.0;

int           g_next_acc_id        = 1;
int           g_next_amd_ev_id     = 1;

void InitAMDState()
{
   g_acc_box_count      = 0;
   g_amd_event_count    = 0;
   g_amd_phase          = AMD_ACCUMULATION;
   g_amd_bars_in_state  = 0;
   g_amd_ema_ready      = false;
   g_amd_ema8           = 0.0;
   g_amd_ema21          = 0.0;
   g_amd_ema125         = 0.0;
   g_amd_m1_atr14       = 0.0;

   g_amd_m5_ready       = false;
   g_amd_m5_ema8        = 0.0;
   g_amd_m5_ema21       = 0.0;
   g_amd_m5_ema125      = 0.0;
   g_amd_m5_closed      = 0;

   g_amd_m15_ready      = false;
   g_amd_m15_ema8       = 0.0;
   g_amd_m15_ema21      = 0.0;
   g_amd_m15_ema125     = 0.0;
   g_amd_m15_atr14      = 0.0;
   g_amd_m15_er20       = 0.5;
   g_amd_m15_close_cnt  = 0;
   g_amd_m15_closed     = 0;
   g_amd_m15_atr_cnt    = 0;
   g_amd_m15_atr_pos    = 0;
   g_amd_m15_vol_ratio  = 1.0;

   g_amd_h4_has_bkt     = false;
   g_amd_h4_bucket      = 0;
   g_amd_h4_close       = 0.0;
   g_amd_h4_ready       = false;
   g_amd_h4_ema50       = 0.0;
   g_amd_h4_ema50_prev  = 0.0;
   g_amd_h4_close_cnt   = 0;
   g_amd_h4_er20        = 0.0;
   g_amd_h4_bull        = false;
   g_amd_h4_bear        = false;

   g_amd_d1_has_bkt     = false;
   g_amd_d1_bucket      = 0;
   g_amd_d1_close       = 0.0;
   g_amd_d1_ready       = false;
   g_amd_d1_ema50       = 0.0;
   g_amd_d1_ema50_prev  = 0.0;
   g_amd_d1_bull        = false;
   g_amd_d1_bear        = false;

   g_amd_last_utc_hour  = 0;
   g_amd_m5_freight_ok  = true;
   g_amd_last_sniper_t  = 0;

   datetime tc = TimeCurrent();
   datetime tg = TimeGMT();
   if(tc > 0 && tg > 0)
      g_amd_utc_offset_sec = (long)MathRound((double)((long)tc - (long)tg) / 3600.0) * 3600;
   else
      g_amd_utc_offset_sec = 0;

   g_asia_cur_day       = -1;
   g_asia_in_session    = false;
   g_asia_locked        = false;
   g_asia_consumed      = false;
   g_asia_bars          = 0;
   g_asia_low           = 0.0;
   g_asia_high          = 0.0;
   g_cur_asia_box_idx   = -1;
   g_cur_m15_box_idx    = -1;
   g_m15_acc_active     = false;
   g_m15_acc_low        = 0.0;
   g_m15_acc_high       = 0.0;
   g_m15_acc_bars       = 0;
   g_amd_mode_str       = "INIT";

   g_amd_sweep_dir      = 0;
   g_amd_sweep_m5_bars  = 0;
   g_amd_sweep_ext      = 0.0;
   g_amd_sweep_time     = 0;
   g_amd_sweep_ref      = 0.0;
   g_next_acc_id        = 1;
   g_next_amd_ev_id     = 1;
}

void FindNearestM15Bounds(double close_px, double atr14, bool &has_fl, double &best_fl, bool &has_rf, double &best_rf)
{
   has_fl  = false;
   has_rf  = false;
   best_fl = close_px;
   best_rf = close_px;
   double best_fl_hi = -1e18;
   double best_rf_lo =  1e18;
   double max_dist   = (atr14 > 0.0) ? (4.0 * atr14) : 10.0;

   int s = 15;
   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status == CTRL_EXPIRED) continue;
      double z_lo = MathMin(g_controls[s][i].proximal, g_controls[s][i].distal);
      double z_hi = MathMax(g_controls[s][i].proximal, g_controls[s][i].distal);
      if(g_controls[s][i].is_rbr)
      {
         if(z_lo < close_px && (close_px - z_lo) <= max_dist)
         {
            if(!has_fl || z_hi > best_fl_hi)
            {
               has_fl     = true;
               best_fl_hi = z_hi;
               best_fl    = z_lo;
            }
         }
      }
      else
      {
         if(z_hi > close_px && (z_hi - close_px) <= max_dist)
         {
            if(!has_rf || z_lo < best_rf_lo)
            {
               has_rf     = true;
               best_rf_lo = z_lo;
               best_rf    = z_hi;
            }
         }
      }
   }
}

void RecordAMDEvent(int ev_type, datetime t, double price, bool has_mtf = false)
{
   if(g_amd_event_count >= MAX_AMD_EVENTS)
   {
      int drop = MAX_AMD_EVENTS / 2;
      for(int i = 0; i < MAX_AMD_EVENTS - drop; i++)
         g_amd_events[i] = g_amd_events[i + drop];
      g_amd_event_count -= drop;
   }
   g_amd_events[g_amd_event_count].event_id   = g_next_amd_ev_id++;
   g_amd_events[g_amd_event_count].event_type = ev_type;
   g_amd_events[g_amd_event_count].time       = t;
   g_amd_events[g_amd_event_count].price      = price;
   g_amd_events[g_amd_event_count].has_mtf    = has_mtf;
   g_amd_event_count++;
}

int AllocAMDBox(datetime t_start, double lo, double hi, bool is_asia)
{
   if(g_acc_box_count >= MAX_AMD_BOXES)
   {
      int drop = MAX_AMD_BOXES / 2;
      for(int i = 0; i < MAX_AMD_BOXES - drop; i++)
         g_acc_boxes[i] = g_acc_boxes[i + drop];
      g_acc_box_count -= drop;
      if(g_cur_asia_box_idx >= 0) g_cur_asia_box_idx -= drop;
      if(g_cur_m15_box_idx  >= 0) g_cur_m15_box_idx  -= drop;
   }
   int idx = g_acc_box_count;
   g_acc_boxes[idx].box_id     = g_next_acc_id++;
   g_acc_boxes[idx].start_time = t_start;
   g_acc_boxes[idx].end_time   = t_start;
   g_acc_boxes[idx].low        = lo;
   g_acc_boxes[idx].high       = hi;
   g_acc_boxes[idx].bars_cnt   = 1;
   g_acc_boxes[idx].is_closed  = false;
   g_acc_boxes[idx].is_asia    = is_asia;
   g_acc_box_count++;
   return idx;
}

void StartNewM15AccBox(const E2Candle &m15_bar)
{
   double lo = m15_bar.low;
   double hi = m15_bar.high;
   bool has_fl = false, has_rf = false;
   double fl = 0.0, rf = 0.0;
   FindNearestM15Bounds(m15_bar.close, m15_bar.atr14, has_fl, fl, has_rf, rf);
   if(has_fl && fl < m15_bar.close) lo = MathMin(lo, fl);
   if(has_rf && rf > m15_bar.close) hi = MathMax(hi, rf);

   g_m15_acc_active  = true;
   g_m15_acc_low     = lo;
   g_m15_acc_high    = hi;
   g_m15_acc_bars    = 1;
   g_cur_m15_box_idx = AllocAMDBox(m15_bar.time, lo, hi, false);
}

bool HasActiveMTFS2Overlap(double ext_px, double ref_px, bool is_rbr, double tol)
{
   ComputeMTFIntersectionMerge();
   double lo_band = MathMin(ext_px, ref_px) - tol;
   double hi_band = MathMax(ext_px, ref_px) + tol;
   for(int m = 0; m < g_merged_count; m++)
   {
      if(g_merged[m].tf_count < 2) continue;
      if(g_merged[m].is_rbr != is_rbr) continue;
      if(MathMax(g_merged[m].low, lo_band) <= MathMin(g_merged[m].high, hi_band))
         return true;
   }
   return false;
}

void UpdateCausalH4Closed(double c_px)
{
   double a50 = 2.0 / 51.0;
   if(!g_amd_h4_ready)
   {
      g_amd_h4_ema50      = c_px;
      g_amd_h4_ema50_prev = c_px;
      g_amd_h4_ready      = true;
   }
   else
   {
      g_amd_h4_ema50_prev = g_amd_h4_ema50;
      g_amd_h4_ema50      = c_px * a50 + g_amd_h4_ema50 * (1.0 - a50);
   }
   if(g_amd_h4_close_cnt < 32)
      g_amd_h4_closes[g_amd_h4_close_cnt++] = c_px;
   else
   {
      for(int k = 0; k < 31; k++)
         g_amd_h4_closes[k] = g_amd_h4_closes[k + 1];
      g_amd_h4_closes[31] = c_px;
   }
   if(g_amd_h4_close_cnt > 20)
   {
      int last = g_amd_h4_close_cnt - 1;
      double net = MathAbs(g_amd_h4_closes[last] - g_amd_h4_closes[last - 20]);
      double tot = 0.0;
      for(int k = last - 19; k <= last; k++)
         tot += MathAbs(g_amd_h4_closes[k] - g_amd_h4_closes[k - 1]);
      g_amd_h4_er20 = (tot > 1e-9) ? (net / tot) : 0.0;
   }
   g_amd_h4_bull = (c_px > g_amd_h4_ema50 && g_amd_h4_ema50 >= g_amd_h4_ema50_prev);
   g_amd_h4_bear = (c_px < g_amd_h4_ema50 && g_amd_h4_ema50 <= g_amd_h4_ema50_prev);
}

void UpdateCausalD1Closed(double c_px)
{
   double a50 = 2.0 / 51.0;
   if(!g_amd_d1_ready)
   {
      g_amd_d1_ema50      = c_px;
      g_amd_d1_ema50_prev = c_px;
      g_amd_d1_ready      = true;
   }
   else
   {
      g_amd_d1_ema50_prev = g_amd_d1_ema50;
      g_amd_d1_ema50      = c_px * a50 + g_amd_d1_ema50 * (1.0 - a50);
   }
   g_amd_d1_bull = (c_px > g_amd_d1_ema50 && g_amd_d1_ema50 >= g_amd_d1_ema50_prev);
   g_amd_d1_bear = (c_px < g_amd_d1_ema50 && g_amd_d1_ema50 <= g_amd_d1_ema50_prev);
}

void SeedHTFMacroBeforeTime(datetime first_m1_time)
{
   MqlRates h4r[];
   ArraySetAsSeries(h4r, false);
   int ch4 = CopyRates(_Symbol, PERIOD_H4, 1, 90, h4r);
   for(int i = 0; i < ch4; i++)
   {
      if(h4r[i].time + 14400 <= first_m1_time)
         UpdateCausalH4Closed(h4r[i].close);
   }
   MqlRates d1r[];
   ArraySetAsSeries(d1r, false);
   int cd1 = CopyRates(_Symbol, PERIOD_D1, 1, 90, d1r);
   for(int i = 0; i < cd1; i++)
   {
      if(d1r[i].time + 86400 <= first_m1_time)
         UpdateCausalD1Closed(d1r[i].close);
   }
}

bool IsWinnerSniperZone(const MergedZone &mz)
{
   if(mz.tf_count < 3 || mz.max_tf_min < 5) return false;
   if(g_amd_last_utc_hour < 7 || g_amd_last_utc_hour > 19) return false;
   if(!g_amd_m5_ready || g_stream[5].atr14 <= 0.0) return false;
   if(g_amd_h4_er20 < 0.24) return false;
   if(g_amd_m15_atr_cnt == 0 || g_amd_m15_vol_ratio >= 1.45) return false;

   bool m5_bull = (g_amd_m5_ema8 > g_amd_m5_ema21 && g_amd_m5_ema21 > g_amd_m5_ema125);
   bool m5_bear = (g_amd_m5_ema8 < g_amd_m5_ema21 && g_amd_m5_ema21 < g_amd_m5_ema125);
   bool bull_ok = (mz.is_rbr && g_amd_phase == AMD_DIST_BULL && m5_bull && g_amd_d1_bull && g_amd_h4_bull);
   bool bear_ok = (!mz.is_rbr && g_amd_phase == AMD_DIST_BEAR && m5_bear && g_amd_d1_bear && g_amd_h4_bear);
   if(!bull_ok && !bear_ok) return false;

   double rib_lo = MathMin(g_amd_m5_ema8, g_amd_m5_ema21);
   double rib_hi = MathMax(g_amd_m5_ema8, g_amd_m5_ema21);
   double tol    = 0.50 * g_stream[5].atr14;
   return (MathMax(mz.low, rib_lo - tol) <= MathMin(mz.high, rib_hi + tol));
}

void StepAMDOnM1Bar(
   const MqlRates &m1,
   double atr14,
   bool m5_closed,
   const E2Candle &c5,
   bool m15_closed,
   const E2Candle &c15
)
{
   // 1. Causal M1 EMA (for Sniper ribbon tags) + M5/M15 EMAs
   if(!g_amd_ema_ready)
   {
      g_amd_ema8      = m1.close;
      g_amd_ema21     = m1.close;
      g_amd_ema125    = m1.close;
      g_amd_ema_ready = true;
   }
   else
   {
      double a8   = 2.0 / ((double)InpEMAFast + 1.0);
      double a21  = 2.0 / ((double)InpEMAMid  + 1.0);
      double a125 = 2.0 / ((double)InpEMASlow + 1.0);
      g_amd_ema8   = m1.close * a8   + g_amd_ema8   * (1.0 - a8);
      g_amd_ema21  = m1.close * a21  + g_amd_ema21  * (1.0 - a21);
      g_amd_ema125 = m1.close * a125 + g_amd_ema125 * (1.0 - a125);
   }
   g_amd_m1_atr14 = atr14;

   if(m5_closed)
   {
      g_amd_m5_closed++;
      if(!g_amd_m5_ready)
      {
         g_amd_m5_ema8   = c5.close;
         g_amd_m5_ema21  = c5.close;
         g_amd_m5_ema125 = c5.close;
         g_amd_m5_ready  = true;
      }
      else
      {
         g_amd_m5_ema8   = c5.close * (2.0 / 9.0)   + g_amd_m5_ema8   * (7.0 / 9.0);
         g_amd_m5_ema21  = c5.close * (2.0 / 22.0)  + g_amd_m5_ema21  * (20.0 / 22.0);
         g_amd_m5_ema125 = c5.close * (2.0 / 126.0) + g_amd_m5_ema125 * (124.0 / 126.0);
      }
      g_amd_m5_freight_ok = (g_stream[5].atr14 > 0.0) && ((c5.high - c5.low) <= 1.80 * g_stream[5].atr14);
   }

   if(m15_closed)
   {
      g_amd_m15_closed++;
      g_amd_m15_atr14 = c15.atr14;
      if(c15.atr14 > 0.0)
      {
         g_amd_m15_atr_hist[g_amd_m15_atr_pos] = c15.atr14;
         g_amd_m15_atr_pos = (g_amd_m15_atr_pos + 1) % 100;
         if(g_amd_m15_atr_cnt < 100) g_amd_m15_atr_cnt++;
         double sum_atr = 0.0;
         for(int k = 0; k < g_amd_m15_atr_cnt; k++) sum_atr += g_amd_m15_atr_hist[k];
         double mean_atr = sum_atr / (double)g_amd_m15_atr_cnt;
         g_amd_m15_vol_ratio = (mean_atr > 0.0) ? (c15.atr14 / mean_atr) : 1.0;
      }
      if(!g_amd_m15_ready)
      {
         g_amd_m15_ema8   = c15.close;
         g_amd_m15_ema21  = c15.close;
         g_amd_m15_ema125 = c15.close;
         g_amd_m15_ready  = true;
      }
      else
      {
         g_amd_m15_ema8   = c15.close * (2.0 / 9.0)   + g_amd_m15_ema8   * (7.0 / 9.0);
         g_amd_m15_ema21  = c15.close * (2.0 / 22.0)  + g_amd_m15_ema21  * (20.0 / 22.0);
         g_amd_m15_ema125 = c15.close * (2.0 / 126.0) + g_amd_m15_ema125 * (124.0 / 126.0);
      }
      if(g_amd_m15_close_cnt < 32)
         g_amd_m15_closes[g_amd_m15_close_cnt++] = c15.close;
      else
      {
         for(int k = 0; k < 31; k++)
            g_amd_m15_closes[k] = g_amd_m15_closes[k + 1];
         g_amd_m15_closes[31] = c15.close;
      }
      if(g_amd_m15_close_cnt > 20)
      {
         int last = g_amd_m15_close_cnt - 1;
         double net = MathAbs(g_amd_m15_closes[last] - g_amd_m15_closes[last - 20]);
         double tot = 0.0;
         for(int k = last - 19; k <= last; k++)
            tot += MathAbs(g_amd_m15_closes[k] - g_amd_m15_closes[k - 1]);
         g_amd_m15_er20 = (tot > 1e-9) ? (net / tot) : 0.0;
      }

      if(!g_m15_acc_active)
         StartNewM15AccBox(c15);
      else if(g_amd_phase == AMD_ACCUMULATION)
      {
         g_m15_acc_low  = MathMin(g_m15_acc_low, c15.low);
         g_m15_acc_high = MathMax(g_m15_acc_high, c15.high);
         g_m15_acc_bars++;
         if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count)
         {
            g_acc_boxes[g_cur_m15_box_idx].low      = g_m15_acc_low;
            g_acc_boxes[g_cur_m15_box_idx].high     = g_m15_acc_high;
            g_acc_boxes[g_cur_m15_box_idx].end_time = m1.time;
            g_acc_boxes[g_cur_m15_box_idx].bars_cnt = g_m15_acc_bars;
         }
      }
   }

   // 2. Causal H4/D1 & Asian Session Tracker (UTC aligned)
   long utc_min_epoch = ((long)m1.time - g_amd_utc_offset_sec) / 60;
   long utc_day       = utc_min_epoch / 1440;
   int  utc_hour      = (int)((utc_min_epoch % 1440) / 60);
   if(utc_hour < 0) utc_hour += 24;
   g_amd_last_utc_hour = utc_hour;

   long h4_bkt = (utc_min_epoch / 240) * 240;
   if(!g_amd_h4_has_bkt) { g_amd_h4_has_bkt = true; g_amd_h4_bucket = h4_bkt; g_amd_h4_close = m1.close; }
   else if(h4_bkt > g_amd_h4_bucket) { UpdateCausalH4Closed(g_amd_h4_close); g_amd_h4_bucket = h4_bkt; g_amd_h4_close = m1.close; }
   else { g_amd_h4_close = m1.close; }

   long d1_bkt = utc_day * 1440;
   if(!g_amd_d1_has_bkt) { g_amd_d1_has_bkt = true; g_amd_d1_bucket = d1_bkt; g_amd_d1_close = m1.close; }
   else if(d1_bkt > g_amd_d1_bucket) { UpdateCausalD1Closed(g_amd_d1_close); g_amd_d1_bucket = d1_bkt; g_amd_d1_close = m1.close; }
   else { g_amd_d1_close = m1.close; }

   // Plot M5 confirmed TREND_S3_H4_TR3_G visual entry marker when winner gate is active
   if(m5_closed && g_amd_m5_freight_ok && (g_amd_phase == AMD_DIST_BULL || g_amd_phase == AMD_DIST_BEAR) &&
      utc_hour >= 7 && utc_hour <= 19 && g_amd_h4_er20 >= 0.24 && g_amd_m15_atr_cnt > 0 && g_amd_m15_vol_ratio < 1.45)
   {
      ComputeMTFIntersectionMerge();
      for(int m = 0; m < g_merged_count; m++)
      {
         if(!IsWinnerSniperZone(g_merged[m])) continue;
         bool fired = g_merged[m].is_rbr
                      ? (c5.low <= g_merged[m].proximal && c5.close > g_merged[m].proximal && c5.close > c5.open)
                      : ((c5.high + c5.spread) >= g_merged[m].proximal && c5.close < g_merged[m].proximal && c5.close < c5.open);
         if(fired && c5.time > g_amd_last_sniper_t)
         {
            g_amd_last_sniper_t = c5.time;
            RecordAMDEvent(g_merged[m].is_rbr ? 5 : 6, c5.time, c5.close, true);
            break;
         }
      }
   }

   if(g_asia_cur_day < 0 || utc_day > g_asia_cur_day)
   {
      if(g_cur_asia_box_idx >= 0 && g_cur_asia_box_idx < g_acc_box_count)
         g_acc_boxes[g_cur_asia_box_idx].is_closed = true;

      g_asia_cur_day    = utc_day;
      g_asia_locked     = false;
      g_asia_consumed   = false;
      g_asia_bars       = 0;
      g_asia_low        = m1.low;
      g_asia_high       = m1.high;
      g_asia_in_session = (utc_hour < 7);
      if(g_asia_in_session)
      {
         g_asia_bars        = 1;
         g_cur_asia_box_idx = AllocAMDBox(m1.time, m1.low, m1.high, true);
      }
      else
         g_cur_asia_box_idx = -1;
   }
   else if(utc_hour < 7)
   {
      g_asia_in_session = true;
      if(g_asia_bars == 0)
      {
         g_asia_low         = m1.low;
         g_asia_high        = m1.high;
         g_cur_asia_box_idx = AllocAMDBox(m1.time, m1.low, m1.high, true);
      }
      else
      {
         g_asia_low  = MathMin(g_asia_low, m1.low);
         g_asia_high = MathMax(g_asia_high, m1.high);
      }
      g_asia_bars++;
      if(g_cur_asia_box_idx >= 0 && g_cur_asia_box_idx < g_acc_box_count)
      {
         g_acc_boxes[g_cur_asia_box_idx].low      = g_asia_low;
         g_acc_boxes[g_cur_asia_box_idx].high     = g_asia_high;
         g_acc_boxes[g_cur_asia_box_idx].end_time = m1.time;
         g_acc_boxes[g_cur_asia_box_idx].bars_cnt = g_asia_bars;
      }
   }
   else
   {
      g_asia_in_session = false;
      if(g_asia_bars >= 60 && g_asia_high > g_asia_low)
         g_asia_locked = true;
      if(g_cur_asia_box_idx >= 0 && g_cur_asia_box_idx < g_acc_box_count)
      {
         g_acc_boxes[g_cur_asia_box_idx].is_closed = true;
         if(utc_hour < 19 && !g_asia_consumed)
            g_acc_boxes[g_cur_asia_box_idx].end_time = m1.time;
      }
   }

   if(g_amd_m15_closed < 25 || g_amd_m15_atr14 <= 0.0 || g_amd_m5_closed < 30 || g_stream[5].atr14 <= 0.0)
   {
      g_amd_mode_str = StringFormat("WARMUP(M5=%d/30,M15=%d/25)", g_amd_m5_closed, g_amd_m15_closed);
      return;
   }

   double asia_span       = g_asia_high - g_asia_low;
   bool   asia_valid_size = (asia_span >= 0.30 * g_amd_m15_atr14 && asia_span <= 8.0 * g_amd_m15_atr14);
   bool   use_asia_box    = g_asia_in_session || (g_asia_locked && asia_valid_size && utc_hour >= 7 && utc_hour < 19 && !g_asia_consumed);

   double box_lo = use_asia_box ? g_asia_low  : g_m15_acc_low;
   double box_hi = use_asia_box ? g_asia_high : g_m15_acc_high;
   bool   box_ready = use_asia_box ? (g_asia_locked && asia_valid_size) : (g_m15_acc_active && g_m15_acc_bars >= 4);
   g_amd_mode_str = use_asia_box ? "ASIA_BOX" : "M15_BOX";

   bool m15_compressed = (g_amd_m15_er20 < 0.24) || (MathAbs(g_amd_m15_ema8 - g_amd_m15_ema21) <= 0.35 * g_amd_m15_atr14);
   bool m15_bull = (g_amd_m15_ema8 > g_amd_m15_ema21 && g_amd_m15_ema21 > g_amd_m15_ema125 && (g_amd_m15_ema8 - g_amd_m15_ema21) >= 0.25 * g_amd_m15_atr14);
   bool m15_bear = (g_amd_m15_ema8 < g_amd_m15_ema21 && g_amd_m15_ema21 < g_amd_m15_ema125 && (g_amd_m15_ema21 - g_amd_m15_ema8) >= 0.25 * g_amd_m15_atr14);

   g_amd_bars_in_state++;

   if(use_asia_box && g_asia_in_session)
   {
      g_amd_phase     = AMD_ACCUMULATION;
      g_amd_sweep_dir = 0;
      return;
   }

   double m5_atr = g_stream[5].atr14;
   double tol    = 0.50 * m5_atr;

   // 3. State Machine Transitions (AMD_V7_HYBRID W12_DIRECT, confirmed strictly on closed M5 / M15)
   if(g_amd_phase == AMD_ACCUMULATION)
   {
      if(!box_ready) return;

      // 3A. Evaluate transitions on previously closed M5 bar BEFORE updating sweep watch with new m1
      if(m5_closed)
      {
         if(g_amd_sweep_dir == -1)
         {
            g_amd_sweep_m5_bars++;
            if(c5.close >= g_amd_sweep_ref)
            {
               bool has_mtf = HasActiveMTFS2Overlap(g_amd_sweep_ext, g_amd_sweep_ref, true, tol);
               RecordAMDEvent(1, g_amd_sweep_time, g_amd_sweep_ext, has_mtf);
               g_amd_phase         = AMD_MANIP_SPRING;
               g_amd_bars_in_state = 1;
               g_amd_sweep_dir     = 0;
               return;
            }
            if(g_amd_sweep_m5_bars >= 12 || (m15_bear && c5.close < g_amd_sweep_ref - 0.25 * g_amd_m15_atr14))
            {
               if(use_asia_box) g_asia_consumed = true;
               if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count) g_acc_boxes[g_cur_m15_box_idx].is_closed = true;
               g_m15_acc_active = false;
               RecordAMDEvent(4, c5.time, c5.high);
               g_amd_phase         = AMD_DIST_BEAR;
               g_amd_bars_in_state = 1;
               g_amd_sweep_dir     = 0;
               return;
            }
         }
         else if(g_amd_sweep_dir == +1)
         {
            g_amd_sweep_m5_bars++;
            if(c5.close <= g_amd_sweep_ref)
            {
               bool has_mtf = HasActiveMTFS2Overlap(g_amd_sweep_ext, g_amd_sweep_ref, false, tol);
               RecordAMDEvent(2, g_amd_sweep_time, g_amd_sweep_ext, has_mtf);
               g_amd_phase         = AMD_MANIP_UPTHRUST;
               g_amd_bars_in_state = 1;
               g_amd_sweep_dir     = 0;
               return;
            }
            if(g_amd_sweep_m5_bars >= 12 || (m15_bull && c5.close > g_amd_sweep_ref + 0.25 * g_amd_m15_atr14))
            {
               if(use_asia_box) g_asia_consumed = true;
               if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count) g_acc_boxes[g_cur_m15_box_idx].is_closed = true;
               g_m15_acc_active = false;
               RecordAMDEvent(3, c5.time, c5.low);
               g_amd_phase         = AMD_DIST_BULL;
               g_amd_bars_in_state = 1;
               g_amd_sweep_dir     = 0;
               return;
            }
         }
         else if(m15_bull && c5.close > box_hi + 0.15 * g_amd_m15_atr14)
         {
            if(use_asia_box) g_asia_consumed = true;
            if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count) g_acc_boxes[g_cur_m15_box_idx].is_closed = true;
            g_m15_acc_active = false;
            RecordAMDEvent(3, c5.time, c5.low);
            g_amd_phase         = AMD_DIST_BULL;
            g_amd_bars_in_state = 1;
            return;
         }
         else if(m15_bear && c5.close < box_lo - 0.15 * g_amd_m15_atr14)
         {
            if(use_asia_box) g_asia_consumed = true;
            if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count) g_acc_boxes[g_cur_m15_box_idx].is_closed = true;
            g_m15_acc_active = false;
            RecordAMDEvent(4, c5.time, c5.high);
            g_amd_phase         = AMD_DIST_BEAR;
            g_amd_bars_in_state = 1;
            return;
         }
      }

      // 3B. Watch newly closed M1 bar extremes for sweeps in the active M5 bucket
      if(g_amd_sweep_dir == 0)
      {
         if(m1.low < box_lo)
         {
            g_amd_sweep_dir     = -1;
            g_amd_sweep_m5_bars = 0;
            g_amd_sweep_ext     = m1.low;
            g_amd_sweep_time    = m1.time;
            g_amd_sweep_ref     = box_lo;
         }
         else if(m1.high > box_hi)
         {
            g_amd_sweep_dir     = +1;
            g_amd_sweep_m5_bars = 0;
            g_amd_sweep_ext     = m1.high;
            g_amd_sweep_time    = m1.time;
            g_amd_sweep_ref     = box_hi;
         }
      }
      else if(g_amd_sweep_dir == -1)
      {
         if(m1.low < g_amd_sweep_ext) { g_amd_sweep_ext = m1.low; g_amd_sweep_time = m1.time; }
      }
      else if(g_amd_sweep_dir == +1)
      {
         if(m1.high > g_amd_sweep_ext) { g_amd_sweep_ext = m1.high; g_amd_sweep_time = m1.time; }
      }
   }
   else if(g_amd_phase == AMD_MANIP_SPRING || g_amd_phase == AMD_MANIP_UPTHRUST)
   {
      if(m5_closed)
      {
         if(c5.close > box_hi && g_amd_m15_ema21 > g_amd_m15_ema125)
         {
            if(use_asia_box) g_asia_consumed = true;
            if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count) g_acc_boxes[g_cur_m15_box_idx].is_closed = true;
            g_m15_acc_active = false;
            RecordAMDEvent(3, c5.time, c5.low);
            g_amd_phase         = AMD_DIST_BULL;
            g_amd_bars_in_state = 1;
            return;
         }
         if(c5.close < box_lo && g_amd_m15_ema21 < g_amd_m15_ema125)
         {
            if(use_asia_box) g_asia_consumed = true;
            if(g_cur_m15_box_idx >= 0 && g_cur_m15_box_idx < g_acc_box_count) g_acc_boxes[g_cur_m15_box_idx].is_closed = true;
            g_m15_acc_active = false;
            RecordAMDEvent(4, c5.time, c5.high);
            g_amd_phase         = AMD_DIST_BEAR;
            g_amd_bars_in_state = 1;
            return;
         }
         if(g_amd_bars_in_state >= 60 && m15_compressed)
         {
            g_amd_phase         = AMD_ACCUMULATION;
            g_amd_bars_in_state = 1;
         }
      }
   }
   else // AMD_DIST_BULL or AMD_DIST_BEAR
   {
      if(m15_closed)
      {
         if(g_amd_phase == AMD_DIST_BULL && (m15_bear || c15.close < g_amd_m15_ema125))
         {
            if(m15_bear)
            {
               RecordAMDEvent(4, c15.time, c15.high);
               g_amd_phase = AMD_DIST_BEAR;
            }
            else
            {
               g_amd_phase = AMD_ACCUMULATION;
               StartNewM15AccBox(c15);
            }
            g_amd_bars_in_state = 1;
            return;
         }
         if(g_amd_phase == AMD_DIST_BEAR && (m15_bull || c15.close > g_amd_m15_ema125))
         {
            if(m15_bull)
            {
               RecordAMDEvent(3, c15.time, c15.low);
               g_amd_phase = AMD_DIST_BULL;
            }
            else
            {
               g_amd_phase = AMD_ACCUMULATION;
               StartNewM15AccBox(c15);
            }
            g_amd_bars_in_state = 1;
            return;
         }
         if(g_amd_bars_in_state >= 90 && g_amd_m15_er20 < 0.20)
         {
            g_amd_phase = AMD_ACCUMULATION;
            StartNewM15AccBox(c15);
            g_amd_bars_in_state = 1;
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Helper: Initialize a single TF stream                            |
//+------------------------------------------------------------------+
void InitStream(int tf_min)
{
   g_stream[tf_min].tf_min          = tf_min;
   g_stream[tf_min].candle_count    = 0;
   g_stream[tf_min].total_bars      = 0;
   g_stream[tf_min].base_bar_index  = 0;
   g_stream[tf_min].pivot_count     = 0;
   g_stream[tf_min].ctrl_count      = 0;
   g_stream[tf_min].next_pid        = 1;
   g_stream[tf_min].next_cid        = 1;
   g_stream[tf_min].prev_floor_0_id = -1;
   g_stream[tf_min].prev_roof_0_id  = -1;
   g_stream[tf_min].has_bucket      = false;
   g_stream[tf_min].cur_bucket      = 0;
   g_stream[tf_min].cur_m1_count    = 0;
   g_stream[tf_min].has_prev_close  = false;
   g_stream[tf_min].prev_close      = 0.0;
   g_stream[tf_min].tr_seed_sum     = 0.0;
   g_stream[tf_min].tr_seed_count   = 0;
   g_stream[tf_min].atr14           = 0.0;
}

//+------------------------------------------------------------------+
//| Helper: Candle ratios & dominant body/wick (R22.1)               |
//+------------------------------------------------------------------+
void CandleRatios(const E2Candle &c, double &body_ratio, double &wick_ratio, double &rng)
{
   rng = c.high - c.low;
   if(rng <= 0.0)
   {
      body_ratio = 0.0;
      wick_ratio = 0.0;
      rng        = 0.0;
      return;
   }
   double body = MathAbs(c.close - c.open);
   body_ratio = body / rng;
   wick_ratio = (rng - body) / rng;
}

bool IsDomBody(const E2Candle &c)
{
   double br, wr, rng;
   CandleRatios(c, br, wr, rng);
   return (rng > 0.0 && br >= InpDomBodyRatio);
}

bool IsDomWick(const E2Candle &c)
{
   double br, wr, rng;
   CandleRatios(c, br, wr, rng);
   return (rng > 0.0 && wr >= InpDomWickRatio);
}

//+------------------------------------------------------------------+
//| Helper: Causal Wilder RMA ATR(14)                                |
//+------------------------------------------------------------------+
double UpdateStreamATR(int s, double hi, double lo, double cl)
{
   double tr = 0.0;
   if(!g_stream[s].has_prev_close)
   {
      tr = MathMax(0.0, hi - lo);
      g_stream[s].has_prev_close = true;
   }
   else
   {
      double pc = g_stream[s].prev_close;
      tr = MathMax(0.0, MathMax(hi - lo, MathMax(MathAbs(hi - pc), MathAbs(lo - pc))));
   }
   g_stream[s].prev_close = cl;

   int p = InpATRPeriod;
   if(g_stream[s].tr_seed_count < p)
   {
      g_stream[s].tr_seed_sum += tr;
      g_stream[s].tr_seed_count++;
      if(g_stream[s].tr_seed_count == p)
      {
         g_stream[s].atr14 = g_stream[s].tr_seed_sum / (double)p;
         return g_stream[s].atr14;
      }
      return 0.0;
   }
   g_stream[s].atr14 = (g_stream[s].atr14 * (double)(p - 1) + tr) / (double)p;
   return g_stream[s].atr14;
}

//+------------------------------------------------------------------+
//| Helper: O(1) Candle Lookup & Buffer Compaction                   |
//+------------------------------------------------------------------+
int GetCandlePos(int s, int bar_idx)
{
   int pos = bar_idx - g_stream[s].base_bar_index;
   if(pos < 0 || pos >= g_stream[s].candle_count)
      return -1;
   return pos;
}

void AppendCandle(int s, const E2Candle &c)
{
   if(g_stream[s].candle_count >= MAX_CANDLES)
   {
      int shift = MAX_CANDLES - KEEP_CANDLES;
      for(int i = 0; i < KEEP_CANDLES; i++)
         g_candles[s][i] = g_candles[s][i + shift];
      g_stream[s].candle_count    = KEEP_CANDLES;
      g_stream[s].base_bar_index += shift;
   }
   int pos = g_stream[s].candle_count;
   g_candles[s][pos] = c;
   g_stream[s].candle_count++;
   g_stream[s].total_bars++;
}

void CompactPivotsIfNeeded(int s)
{
   if(g_stream[s].pivot_count < MAX_PIVOTS - 4)
      return;
   int write_idx = 0;
   int keep_tail_from = g_stream[s].pivot_count - 48;
   for(int i = 0; i < g_stream[s].pivot_count; i++)
   {
      if(g_pivots[s][i].still_intact || i >= keep_tail_from)
      {
         g_pivots[s][write_idx] = g_pivots[s][i];
         write_idx++;
      }
   }
   g_stream[s].pivot_count = write_idx;
}

void CompactControlsIfNeeded(int s)
{
   if(g_stream[s].ctrl_count < MAX_CONTROLS - 2)
      return;
   // Keep all active controls plus up to 32 newest expired controls for visual audit
   int expired_indices[MAX_CONTROLS];
   int exp_cnt = 0;
   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status == CTRL_EXPIRED)
         expired_indices[exp_cnt++] = i;
   }
   int keep_exp_from = MathMax(0, exp_cnt - 32);
   int min_exp_keep_idx = (exp_cnt > 0) ? expired_indices[keep_exp_from] : MAX_CONTROLS;

   int write_idx = 0;
   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status != CTRL_EXPIRED || i >= min_exp_keep_idx)
      {
         g_controls[s][write_idx] = g_controls[s][i];
         write_idx++;
      }
   }
   if(write_idx >= MAX_CONTROLS - 4)
   {
      int drop = write_idx - (MAX_CONTROLS / 2);
      for(int i = 0; i < write_idx - drop; i++)
         g_controls[s][i] = g_controls[s][i + drop];
      write_idx -= drop;
   }
   g_stream[s].ctrl_count = write_idx;
}

bool HasPivotKey(int s, bool is_high, int c_ext_bar)
{
   for(int i = g_stream[s].pivot_count - 1; i >= 0; i--)
   {
      if(g_pivots[s][i].is_high == is_high && g_pivots[s][i].c_ext_bar == c_ext_bar)
         return true;
   }
   return false;
}

void AddInZoneBar(E2Control &ctrl, int bar_idx)
{
   if(ctrl.in_zone_count < MAX_INZONE_BARS)
   {
      ctrl.in_zone_bars[ctrl.in_zone_count] = bar_idx;
      ctrl.in_zone_count++;
   }
   else
   {
      for(int i = 0; i < MAX_INZONE_BARS - 1; i++)
         ctrl.in_zone_bars[i] = ctrl.in_zone_bars[i + 1];
      ctrl.in_zone_bars[MAX_INZONE_BARS - 1] = bar_idx;
   }
}

bool HasInZoneBar(const E2Control &ctrl, int bar_idx)
{
   for(int i = ctrl.in_zone_count - 1; i >= 0; i--)
   {
      if(ctrl.in_zone_bars[i] == bar_idx)
         return true;
   }
   return false;
}

//+------------------------------------------------------------------+
//| DetectPIVOT(window=5) - Exact Parity with detectors.py           |
//+------------------------------------------------------------------+
void DetectPivotsAtLatestBar(int s, int &added_indices[], int &added_count)
{
   added_count = 0;
   int pos = g_stream[s].candle_count - 1;
   if(pos < 4)
      return;
   E2Candle c0 = g_candles[s][pos];
   if(c0.bar_index < InpATRPeriod - 1 || c0.atr14 <= 0.0)
      return;

   E2Candle win[5];
   for(int k = 0; k < 5; k++)
      win[k] = g_candles[s][pos - 4 + k]; // [c4, c3, c2, c1, c0]
   E2Candle c1 = win[3];
   E2Candle c2 = win[2];

   // --- 1. Pivot HIGH ---
   double max_h = win[0].high;
   for(int k = 1; k < 5; k++)
      if(win[k].high > max_h) max_h = win[k].high;

   int off_h = 0;
   for(int b = 4; b >= 0; b--)
   {
      if(win[b].high == max_h)
      {
         off_h = 4 - b;
         break;
      }
   }
   E2Candle c_ext_h = win[4 - off_h];
   int pos_ext_h = pos - off_h;
   bool left_ok_h = true;
   if(off_h == 3 || off_h == 4)
   {
      for(int k = MathMax(0, pos_ext_h - 2); k < pos_ext_h; k++)
      {
         if(c_ext_h.high < g_candles[s][k].high)
         {
            left_ok_h = false;
            break;
         }
      }
   }
   bool dep_ok_h = (InpMinDepartureATR <= 0.0) || ((c_ext_h.high - c0.close) >= InpMinDepartureATR * c0.atr14);

   if(left_ok_h && dep_ok_h)
   {
      bool found_h = false;
      int jalur_h  = 0;
      if(off_h >= 2 && off_h <= 4)
      {
         if(InpJalurAStrict)
         {
            bool all_bear = true;
            for(int k = 5 - off_h; k < 5; k++)
               if(!(win[k].close < win[k].open)) { all_bear = false; break; }
            if(all_bear) { found_h = true; jalur_h = 1; }
         }
         else
         {
            int cnt_bear = 0;
            for(int k = 5 - off_h; k < 5; k++)
               if(win[k].close < win[k].open) cnt_bear++;
            if(c0.close < c0.open && cnt_bear >= 2) { found_h = true; jalur_h = 1; }
         }
      }
      if(!found_h && c0.close < c0.open && c0.close < c1.low)
      {
         bool c0_dom = IsDomBody(c0);
         if((off_h == 1 || off_h == 0) && (c0_dom || !InpR3RequireDomBody))
         {
            found_h = true; jalur_h = 2;
         }
         else if((off_h == 1 || off_h == 2) && c0_dom)
         {
            if(c2.close > c2.open && IsDomBody(c2) && c1.low > c2.open)
            {
               found_h = true; jalur_h = 2;
            }
         }
      }
      if(found_h && !HasPivotKey(s, true, c_ext_h.bar_index))
      {
         CompactPivotsIfNeeded(s);
         int pidx = g_stream[s].pivot_count;
         g_pivots[s][pidx].pivot_id     = g_stream[s].next_pid++;
         g_pivots[s][pidx].is_high      = true;
         g_pivots[s][pidx].c_ext_bar    = c_ext_h.bar_index;
         g_pivots[s][pidx].c0_bar       = c0.bar_index;
         g_pivots[s][pidx].time_ext     = c_ext_h.time;
         g_pivots[s][pidx].price        = c_ext_h.high;
         g_pivots[s][pidx].c_ext_high   = c_ext_h.high;
         g_pivots[s][pidx].c_ext_low    = c_ext_h.low;
         g_pivots[s][pidx].still_intact = true;
         g_pivots[s][pidx].jalur        = jalur_h;
         g_stream[s].pivot_count++;
         added_indices[added_count++] = pidx;
      }
   }

   // --- 2. Pivot LOW ---
   double min_l = win[0].low;
   for(int k = 1; k < 5; k++)
      if(win[k].low < min_l) min_l = win[k].low;

   int off_l = 0;
   for(int b = 4; b >= 0; b--)
   {
      if(win[b].low == min_l)
      {
         off_l = 4 - b;
         break;
      }
   }
   E2Candle c_ext_l = win[4 - off_l];
   int pos_ext_l = pos - off_l;
   bool left_ok_l = true;
   if(off_l == 3 || off_l == 4)
   {
      for(int k = MathMax(0, pos_ext_l - 2); k < pos_ext_l; k++)
      {
         if(c_ext_l.low > g_candles[s][k].low)
         {
            left_ok_l = false;
            break;
         }
      }
   }
   bool dep_ok_l = (InpMinDepartureATR <= 0.0) || ((c0.close - c_ext_l.low) >= InpMinDepartureATR * c0.atr14);

   if(left_ok_l && dep_ok_l)
   {
      bool found_l = false;
      int jalur_l  = 0;
      if(off_l >= 2 && off_l <= 4)
      {
         if(InpJalurAStrict)
         {
            bool all_bull = true;
            for(int k = 5 - off_l; k < 5; k++)
               if(!(win[k].close > win[k].open)) { all_bull = false; break; }
            if(all_bull) { found_l = true; jalur_l = 1; }
         }
         else
         {
            int cnt_bull = 0;
            for(int k = 5 - off_l; k < 5; k++)
               if(win[k].close > win[k].open) cnt_bull++;
            if(c0.close > c0.open && cnt_bull >= 2) { found_l = true; jalur_l = 1; }
         }
      }
      if(!found_l && c0.close > c0.open && c0.close > c1.high)
      {
         bool c0_dom = IsDomBody(c0);
         if((off_l == 1 || off_l == 0) && (c0_dom || !InpR3RequireDomBody))
         {
            found_l = true; jalur_l = 2;
         }
         else if((off_l == 1 || off_l == 2) && c0_dom)
         {
            if(c2.close < c2.open && IsDomBody(c2) && c1.high < c2.open)
            {
               found_l = true; jalur_l = 2;
            }
         }
      }
      if(found_l && !HasPivotKey(s, false, c_ext_l.bar_index))
      {
         CompactPivotsIfNeeded(s);
         int pidx = g_stream[s].pivot_count;
         g_pivots[s][pidx].pivot_id     = g_stream[s].next_pid++;
         g_pivots[s][pidx].is_high      = false;
         g_pivots[s][pidx].c_ext_bar    = c_ext_l.bar_index;
         g_pivots[s][pidx].c0_bar       = c0.bar_index;
         g_pivots[s][pidx].time_ext     = c_ext_l.time;
         g_pivots[s][pidx].price        = c_ext_l.low;
         g_pivots[s][pidx].c_ext_high   = c_ext_l.high;
         g_pivots[s][pidx].c_ext_low    = c_ext_l.low;
         g_pivots[s][pidx].still_intact = true;
         g_pivots[s][pidx].jalur        = jalur_l;
         g_stream[s].pivot_count++;
         added_indices[added_count++] = pidx;
      }
   }
}

//+------------------------------------------------------------------+
//| DetectControl (Multi-Candle S&D: Leg-In 1..3 + Base 1..5 + Out 1..3)
//+------------------------------------------------------------------+
bool HasOverlappingSameDirBase(int s, bool is_rbr, int base_start_bar, int base_end_bar)
{
   for(int i = g_stream[s].ctrl_count - 1; i >= 0; i--)
   {
      if(g_controls[s][i].is_rbr != is_rbr) continue;
      if(g_controls[s][i].base_end_bar < base_start_bar) continue;
      if(g_controls[s][i].base_start_bar <= base_end_bar && g_controls[s][i].base_end_bar >= base_start_bar)
         return true;
   }
   return false;
}

void DetectControlAtLatestBar(int s)
{
   int pos = g_stream[s].candle_count - 1;
   if(pos < 2)
      return;
   E2Candle c0 = g_candles[s][pos];
   if(c0.bar_index < InpATRPeriod - 1 || c0.atr14 <= 0.0)
      return;

   bool is_rbr = false;
   if(c0.close > c0.open)
      is_rbr = true;
   else if(c0.close < c0.open)
      is_rbr = false;
   else
      return;

   int max_lo = MathMax(1, MathMin(3, InpMaxLegOutCandles));
   int min_b  = MathMax(1, InpMinBaseCandles);
   int max_b  = MathMax(min_b, MathMin(5, InpMaxBaseCandles));
   int max_li = MathMax(1, MathMin(3, InpMaxLegInCandles));

   for(int lo_len = 1; lo_len <= max_lo; lo_len++)
   {
      int lo_start_pos = pos - lo_len + 1;
      if(lo_start_pos < min_b + 1)
         break;

      double lo_min_body = (lo_len == 1) ? InpDomBodyRatio : InpMultiLegMinBodyRatio;
      bool lo_ok = true;
      double lo_high = -1e12;
      double lo_low  =  1e12;
      for(int k = lo_start_pos; k <= pos; k++)
      {
         E2Candle ck = g_candles[s][k];
         double br, wr, rng;
         CandleRatios(ck, br, wr, rng);
         if(rng <= 0.0 || br < lo_min_body) { lo_ok = false; break; }
         if(is_rbr && !(ck.close > ck.open)) { lo_ok = false; break; }
         if(!is_rbr && !(ck.close < ck.open)) { lo_ok = false; break; }
         if(k > lo_start_pos)
         {
            if(is_rbr && ck.close <= g_candles[s][k - 1].close) { lo_ok = false; break; }
            if(!is_rbr && ck.close >= g_candles[s][k - 1].close) { lo_ok = false; break; }
         }
         if(ck.high > lo_high) lo_high = ck.high;
         if(ck.low  < lo_low)  lo_low  = ck.low;
      }
      if(!lo_ok)
         continue;

      double lo_span = lo_high - lo_low;
      double lo_disp = is_rbr ? (c0.close - g_candles[s][lo_start_pos].open)
                              : (g_candles[s][lo_start_pos].open - c0.close);
      if(lo_span < InpMinLegOutATR * c0.atr14 || lo_disp <= 0.0)
         continue;

      for(int base_len = min_b; base_len <= max_b; base_len++)
      {
         int base_end_pos   = lo_start_pos - 1;
         int base_start_pos = lo_start_pos - base_len;
         if(base_start_pos < 1)
            break;

         int b_start_bar = g_candles[s][base_start_pos].bar_index;
         int b_end_bar   = g_candles[s][base_end_pos].bar_index;
         if(HasOverlappingSameDirBase(s, is_rbr, b_start_bar, b_end_bar))
            continue;

         double base_high      = -1e12;
         double base_low       =  1e12;
         double base_body_high = -1e12;
         double base_body_low  =  1e12;
         for(int b = base_start_pos; b <= base_end_pos; b++)
         {
            E2Candle bc = g_candles[s][b];
            double body_hi = MathMax(bc.open, bc.close);
            double body_lo = MathMin(bc.open, bc.close);
            if(bc.high > base_high)      base_high      = bc.high;
            if(bc.low  < base_low)       base_low       = bc.low;
            if(body_hi > base_body_high) base_body_high = body_hi;
            if(body_lo < base_body_low)  base_body_low  = body_lo;
         }

         double base_height = base_high - base_low;
         if(base_height <= 0.0)
            continue;
         if(is_rbr && c0.close <= base_high)
            continue;
         if(!is_rbr && c0.close >= base_low)
            continue;
         if(lo_span < InpMinDepartureBaseMult * base_height)
            continue;

         for(int li_len = 1; li_len <= max_li; li_len++)
         {
            int li_end_pos   = base_start_pos - 1;
            int li_start_pos = base_start_pos - li_len;
            if(li_start_pos < 0)
               break;

            double li_min_body = (li_len == 1) ? InpDomBodyRatio : InpMultiLegMinBodyRatio;
            bool li_ok = true;
            double li_high = -1e12;
            double li_low  =  1e12;
            for(int k = li_start_pos; k <= li_end_pos; k++)
            {
               E2Candle lk = g_candles[s][k];
               double br, wr, rng;
               CandleRatios(lk, br, wr, rng);
               if(rng <= 0.0 || br < li_min_body) { li_ok = false; break; }
               if(is_rbr && !(lk.close > lk.open)) { li_ok = false; break; }
               if(!is_rbr && !(lk.close < lk.open)) { li_ok = false; break; }
               if(lk.high > li_high) li_high = lk.high;
               if(lk.low  < li_low)  li_low  = lk.low;
            }
            if(!li_ok)
               continue;

            double li_span = li_high - li_low;
            double li_disp = is_rbr ? (g_candles[s][li_end_pos].close - g_candles[s][li_start_pos].open)
                                    : (g_candles[s][li_start_pos].open - g_candles[s][li_end_pos].close);
            if(li_span < InpMinLegInATR * c0.atr14 || li_disp <= 0.0)
               continue;

            E2Candle li_start = g_candles[s][li_start_pos];
            if(is_rbr && base_low <= li_start.open)
               continue;
            if(!is_rbr && base_high >= li_start.open)
               continue;
            if(InpLegOutBreakLegIn)
            {
               if(is_rbr && c0.close <= li_high) continue;
               if(!is_rbr && c0.close >= li_low) continue;
            }

            // Verify every Base candle meets Hybrid Base (DomWick OR Small Base)
            double min_leg_span = MathMin(li_span, lo_span);
            bool base_candles_ok = true;
            for(int b = base_start_pos; b <= base_end_pos; b++)
            {
               E2Candle bc = g_candles[s][b];
               double bc_rng = bc.high - bc.low;
               double bc_atr = (bc.atr14 > 0.0) ? bc.atr14 : c0.atr14;
               bool small_ok = (InpBaseAllowSmall && bc_rng > 0.0 && bc_atr > 0.0 && min_leg_span > 0.0 &&
                                bc_rng <= InpBaseMaxATR * bc_atr &&
                                bc_rng <= InpBaseMaxLegRatio * min_leg_span);
               if(!IsDomWick(bc) && !small_ok) { base_candles_ok = false; break; }
            }
            if(!base_candles_ok)
               continue;

            double proximal = 0.0;
            double distal   = 0.0;
            if(is_rbr)
            {
               proximal = (InpProximalMode == PROX_BASE_BODY) ? base_body_high : base_high;
               distal   = InpBasePlusLegOutDistal ? MathMin(base_low, lo_low) : base_low;
            }
            else
            {
               proximal = (InpProximalMode == PROX_BASE_BODY) ? base_body_low : base_low;
               distal   = InpBasePlusLegOutDistal ? MathMax(base_high, lo_high) : base_high;
            }

            double bwidth = MathAbs(proximal - distal);
            if(bwidth <= 0.0)
               continue;

            // Register ControlZone (+ Closely check strictly before Leg-In start bar)
            CompactControlsIfNeeded(s);
            int cidx = g_stream[s].ctrl_count;
            ZeroMemory(g_controls[s][cidx]);
            g_controls[s][cidx].control_id      = g_stream[s].next_cid++;
            g_controls[s][cidx].is_rbr          = is_rbr;
            g_controls[s][cidx].status          = CTRL_CANDIDATE;
            g_controls[s][cidx].birth_bar       = c0.bar_index;
            g_controls[s][cidx].leg_in_bar      = li_start.bar_index;
            g_controls[s][cidx].base_start_bar  = b_start_bar;
            g_controls[s][cidx].base_end_bar    = b_end_bar;
            g_controls[s][cidx].leg_in_cnt      = li_len;
            g_controls[s][cidx].base_cnt        = base_len;
            g_controls[s][cidx].leg_out_cnt     = lo_len;
            g_controls[s][cidx].birth_time      = c0.time;
            g_controls[s][cidx].leg_in_time     = li_start.time;
            g_controls[s][cidx].base_start_time = g_candles[s][base_start_pos].time;
            g_controls[s][cidx].base_end_time   = g_candles[s][base_end_pos].time;
            g_controls[s][cidx].expired_time    = 0;
            g_controls[s][cidx].leg_in_high     = li_high;
            g_controls[s][cidx].leg_in_low      = li_low;
            g_controls[s][cidx].leg_out_high    = lo_high;
            g_controls[s][cidx].leg_out_low     = lo_low;
            g_controls[s][cidx].proximal        = proximal;
            g_controls[s][cidx].distal          = distal;
            g_controls[s][cidx].point           = distal;
            g_controls[s][cidx].base_width      = bwidth;
            g_controls[s][cidx].atr_birth       = c0.atr14;
            g_controls[s][cidx].last_touch_bar  = -1;
            g_controls[s][cidx].visit_start_bar = -1;
            g_controls[s][cidx].pending_piv_id  = -1;
            g_controls[s][cidx].proving_piv_id  = -1;
            g_controls[s][cidx].r4_pending_c0   = -1;
            g_controls[s][cidx].r4_ready_bar    = -1;

            if(InpEnableClosely)
            {
               bool target_high = !is_rbr;
               for(int p = g_stream[s].pivot_count - 1; p >= 0; p--)
               {
                  if(g_pivots[s][p].is_high != target_high) continue;
                  if(g_pivots[s][p].c_ext_bar >= li_start.bar_index) continue;
                  if(!g_pivots[s][p].still_intact) continue;
                  bool more_ext = is_rbr ? (g_pivots[s][p].price < distal) : (g_pivots[s][p].price > distal);
                  if(more_ext)
                  {
                     bool blocked = false;
                     for(int ex = 0; ex < cidx; ex++)
                     {
                        if(g_controls[s][ex].status == CTRL_EXPIRED || g_controls[s][ex].is_rbr != is_rbr) continue;
                        if(is_rbr && g_pivots[s][p].price < g_controls[s][ex].distal && g_controls[s][ex].distal < distal) { blocked = true; break; }
                        if(!is_rbr && distal < g_controls[s][ex].distal && g_controls[s][ex].distal < g_pivots[s][p].price) { blocked = true; break; }
                     }
                     if(!blocked)
                     {
                        g_controls[s][cidx].has_closely   = true;
                        g_controls[s][cidx].closely_price = g_pivots[s][p].price;
                        g_controls[s][cidx].point         = g_pivots[s][p].price;
                     }
                  }
                  break;
               }
            }

            g_stream[s].ctrl_count++;
            return;
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Select Layer [0] Floor & Roof (R23.3)                            |
//+------------------------------------------------------------------+
void SelectLayer0(int s, double close_price, int &floor0_idx, int &roof0_idx)
{
   floor0_idx = -1;
   roof0_idx  = -1;
   double best_f_prox = -1e12;
   int    best_f_birth = -1;
   double best_r_prox =  1e12;
   int    best_r_birth = -1;

   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status != CTRL_PROVEN) continue;
      if(g_controls[s][i].is_rbr)
      {
         if(g_controls[s][i].distal < close_price || g_controls[s][i].in_zone)
         {
            if(g_controls[s][i].proximal > best_f_prox ||
               (g_controls[s][i].proximal == best_f_prox && g_controls[s][i].birth_bar > best_f_birth))
            {
               best_f_prox  = g_controls[s][i].proximal;
               best_f_birth = g_controls[s][i].birth_bar;
               floor0_idx   = i;
            }
         }
      }
      else
      {
         if(g_controls[s][i].distal > close_price || g_controls[s][i].in_zone)
         {
            if(g_controls[s][i].proximal < best_r_prox ||
               (g_controls[s][i].proximal == best_r_prox && g_controls[s][i].birth_bar > best_r_birth))
            {
               best_r_prox  = g_controls[s][i].proximal;
               best_r_birth = g_controls[s][i].birth_bar;
               roof0_idx    = i;
            }
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Run 5-Step Causal Engine 2 Loop on Latest Closed Bar of Stream s |
//+------------------------------------------------------------------+
void StepEngine2Stream(int s)
{
   int pos = g_stream[s].candle_count - 1;
   if(pos < 0) return;
   E2Candle c = g_candles[s][pos];

   // Step 1: Update pivot intactness
   for(int p = 0; p < g_stream[s].pivot_count; p++)
   {
      if(!g_pivots[s][p].still_intact) continue;
      if(c.bar_index <= g_pivots[s][p].c_ext_bar) continue;
      if(g_pivots[s][p].is_high && c.high > g_pivots[s][p].price)
         g_pivots[s][p].still_intact = false;
      else if(!g_pivots[s][p].is_high && c.low < g_pivots[s][p].price)
         g_pivots[s][p].still_intact = false;
   }

   // Current [0] layers
   int f0_idx = -1, r0_idx = -1;
   SelectLayer0(s, c.close, f0_idx, r0_idx);
   int f0_id = (f0_idx >= 0) ? g_controls[s][f0_idx].control_id : -1;
   int r0_id = (r0_idx >= 0) ? g_controls[s][r0_idx].control_id : -1;

   // Step 2: Early Expiry BEFORE PROVEN promotion (R17.5A / R23.1)
   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status == CTRL_EXPIRED) continue;
      bool is_rbr = g_controls[s][i].is_rbr;
      bool is_0   = (g_controls[s][i].control_id == f0_id || g_controls[s][i].control_id == r0_id);
      double ref_lvl = is_0 ? g_controls[s][i].point : g_controls[s][i].distal;

      if(is_rbr)
      {
         if(c.close < ref_lvl || (InpWickStrict && c.low < ref_lvl))
         {
            g_controls[s][i].status       = CTRL_EXPIRED;
            g_controls[s][i].in_zone      = false;
            g_controls[s][i].expired_time = c.time;
            continue;
         }
      }
      else
      {
         if(c.close > ref_lvl || (InpWickStrict && c.high > ref_lvl))
         {
            g_controls[s][i].status       = CTRL_EXPIRED;
            g_controls[s][i].in_zone      = false;
            g_controls[s][i].expired_time = c.time;
            continue;
         }
      }
      if(g_controls[s][i].status == CTRL_PROVEN &&
         g_controls[s][i].physical_touch >= InpMaxTouch &&
         !g_controls[s][i].in_zone)
      {
         g_controls[s][i].status       = CTRL_EXPIRED;
         g_controls[s][i].expired_time = c.time;
      }
   }

   // Step 3: Visit State Machine
   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status == CTRL_EXPIRED) continue;
      if(c.bar_index < g_controls[s][i].birth_bar + 1) continue;

      bool is_rbr  = g_controls[s][i].is_rbr;
      bool touched = is_rbr ? (c.low <= g_controls[s][i].proximal) : (c.high >= g_controls[s][i].proximal);
      bool r4_blk  = (g_controls[s][i].r4_ready_bar >= 0 && c.bar_index < g_controls[s][i].r4_ready_bar);

      if(touched && !g_controls[s][i].in_zone && !r4_blk)
      {
         g_controls[s][i].in_zone         = true;
         g_controls[s][i].visit_start_bar = c.bar_index;
         g_controls[s][i].last_touch_bar  = c.bar_index;
         g_controls[s][i].physical_touch++;
      }

      if(g_controls[s][i].in_zone)
      {
         AddInZoneBar(g_controls[s][i], c.bar_index);

         bool should_reset = false;
         if(InpResetRule == RESET_R1)
            should_reset = is_rbr ? (c.low > g_controls[s][i].proximal) : (c.high < g_controls[s][i].proximal);
         else if(InpResetRule == RESET_R2)
            should_reset = is_rbr ? ((c.close - g_controls[s][i].proximal) >= g_controls[s][i].base_width)
                                  : ((g_controls[s][i].proximal - c.close) >= g_controls[s][i].base_width);
         else if(InpResetRule == RESET_R3)
            should_reset = is_rbr ? ((c.close - g_controls[s][i].proximal) >= c.atr14)
                                  : ((g_controls[s][i].proximal - c.close) >= c.atr14);
         else // RESET_R4
         {
            bool target_high = !is_rbr;
            for(int p = g_stream[s].pivot_count - 1; p >= 0; p--)
            {
               if(g_pivots[s][p].c0_bar == c.bar_index - 1 && g_pivots[s][p].is_high == target_high)
               {
                  if(g_controls[s][i].visit_start_bar < 0 || g_pivots[s][p].c_ext_bar >= g_controls[s][i].visit_start_bar)
                  {
                     if(g_pivots[s][p].c0_bar > g_controls[s][i].r4_pending_c0)
                        g_controls[s][i].r4_pending_c0 = g_pivots[s][p].c0_bar;
                  }
               }
            }
            if(g_controls[s][i].r4_pending_c0 >= 0 && c.bar_index > g_controls[s][i].r4_pending_c0)
            {
               bool outside = is_rbr ? (c.close > g_controls[s][i].proximal) : (c.close < g_controls[s][i].proximal);
               if(outside)
               {
                  should_reset = true;
                  g_controls[s][i].r4_ready_bar  = c.bar_index + 1;
                  g_controls[s][i].r4_pending_c0 = -1;
               }
            }
         }
         if(should_reset)
            g_controls[s][i].in_zone = false;
      }

      if(g_controls[s][i].status == CTRL_PROVEN &&
         g_controls[s][i].physical_touch >= InpMaxTouch &&
         !g_controls[s][i].in_zone)
      {
         g_controls[s][i].status       = CTRL_EXPIRED;
         g_controls[s][i].expired_time = c.time;
      }
   }

   // Step 4: DetectPIVOT + Promote CANDIDATE -> PROVEN (M1_STRICT_OVERLAP + R22.4)
   int new_piv_idx[4];
   int new_piv_cnt = 0;
   DetectPivotsAtLatestBar(s, new_piv_idx, new_piv_cnt);

   for(int i = 0; i < g_stream[s].ctrl_count; i++)
   {
      if(g_controls[s][i].status != CTRL_CANDIDATE) continue;
      bool is_rbr = g_controls[s][i].is_rbr;
      bool close_outside = is_rbr ? (c.close > g_controls[s][i].proximal) : (c.close < g_controls[s][i].proximal);

      if(g_controls[s][i].pending_piv_id >= 0)
      {
         bool ext_broken = is_rbr ? (c.low < g_controls[s][i].pending_piv_ext)
                                  : (c.high > g_controls[s][i].pending_piv_ext);
         if(ext_broken)
         {
            g_controls[s][i].pending_piv_id  = -1;
            g_controls[s][i].pending_piv_ext = 0.0;
         }
         else if(close_outside)
         {
            g_controls[s][i].status         = CTRL_PROVEN;
            g_controls[s][i].proving_piv_id = g_controls[s][i].pending_piv_id;
            g_controls[s][i].pending_piv_id = -1;
            continue;
         }
      }

      bool target_high = !is_rbr;
      for(int k = 0; k < new_piv_cnt; k++)
      {
         E2Pivot pv = g_pivots[s][new_piv_idx[k]];
         if(pv.is_high != target_high) continue;
         if(pv.c_ext_bar < g_controls[s][i].birth_bar + 1) continue;
         if(g_controls[s][i].last_touch_bar < 0 || pv.c_ext_bar < g_controls[s][i].last_touch_bar) continue;

         bool in_active = HasInZoneBar(g_controls[s][i], pv.c_ext_bar);
         double z_lo = MathMin(g_controls[s][i].proximal, g_controls[s][i].distal);
         double z_hi = MathMax(g_controls[s][i].proximal, g_controls[s][i].distal);
         bool overlaps = (pv.c_ext_low <= z_hi && pv.c_ext_high >= z_lo);

         if(in_active || overlaps)
         {
            if(close_outside)
            {
               g_controls[s][i].status         = CTRL_PROVEN;
               g_controls[s][i].proving_piv_id = pv.pivot_id;
               g_controls[s][i].pending_piv_id = -1;
            }
            else
            {
               g_controls[s][i].pending_piv_id  = pv.pivot_id;
               g_controls[s][i].pending_piv_ext = pv.price;
            }
            break;
         }
      }
   }

   // Step 5: DetectControl
   DetectControlAtLatestBar(s);
}

//+------------------------------------------------------------------+
//| Push Closed M1 Bar Across All Active M1..M15 Streams             |
//+------------------------------------------------------------------+
void ProcessClosedM1Bar(const MqlRates &m1)
{
   long minute_epoch = (long)(m1.time / 60);
   double sp_pts = (double)m1.spread * _Point;
   if(sp_pts <= 0.0) sp_pts = SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID);
   if(sp_pts <= 0.0) sp_pts = 0.20;

   int tf_lo = ACTIVE_MTF_MIN;
   int tf_hi = ACTIVE_MTF_MAX;
   double latest_m1_atr = 0.0;
   bool m5_just_closed = false;
   bool m15_just_closed = false;
   E2Candle closed_m5_c;
   E2Candle closed_m15_c;
   ZeroMemory(closed_m5_c);
   ZeroMemory(closed_m15_c);

   for(int s = tf_lo; s <= tf_hi; s++)
   {
      if(s == 1)
      {
         double atr = UpdateStreamATR(1, m1.high, m1.low, m1.close);
         latest_m1_atr = atr;
         E2Candle c;
         c.bar_index    = g_stream[1].total_bars;
         c.time         = m1.time;
         c.minute_epoch = minute_epoch;
         c.open         = m1.open;
         c.high         = m1.high;
         c.low          = m1.low;
         c.close        = m1.close;
         c.spread       = sp_pts;
         c.atr14        = atr;
         AppendCandle(1, c);
         StepEngine2Stream(1);
         continue;
      }

      long bucket = (minute_epoch / (long)s) * (long)s;
      if(!g_stream[s].has_bucket)
      {
         g_stream[s].has_bucket     = true;
         g_stream[s].cur_bucket     = bucket;
         g_stream[s].cur_time       = (datetime)(bucket * 60);
         g_stream[s].cur_open       = m1.open;
         g_stream[s].cur_high       = m1.high;
         g_stream[s].cur_low        = m1.low;
         g_stream[s].cur_close      = m1.close;
         g_stream[s].cur_spread_sum = sp_pts;
         g_stream[s].cur_m1_count   = 1;
         continue;
      }

      if(bucket > g_stream[s].cur_bucket)
      {
         double atr = UpdateStreamATR(s, g_stream[s].cur_high, g_stream[s].cur_low, g_stream[s].cur_close);
         E2Candle c;
         c.bar_index    = g_stream[s].total_bars;
         c.time         = g_stream[s].cur_time;
         c.minute_epoch = g_stream[s].cur_bucket;
         c.open         = g_stream[s].cur_open;
         c.high         = g_stream[s].cur_high;
         c.low          = g_stream[s].cur_low;
         c.close        = g_stream[s].cur_close;
         c.spread       = g_stream[s].cur_spread_sum / (double)MathMax(1, g_stream[s].cur_m1_count);
         c.atr14        = atr;
         AppendCandle(s, c);
         StepEngine2Stream(s);
         if(s == 5)  { m5_just_closed  = true; closed_m5_c  = c; }
         if(s == 15) { m15_just_closed = true; closed_m15_c = c; }

         // Start new bucket
         g_stream[s].cur_bucket     = bucket;
         g_stream[s].cur_time       = (datetime)(bucket * 60);
         g_stream[s].cur_open       = m1.open;
         g_stream[s].cur_high       = m1.high;
         g_stream[s].cur_low        = m1.low;
         g_stream[s].cur_close      = m1.close;
         g_stream[s].cur_spread_sum = sp_pts;
         g_stream[s].cur_m1_count   = 1;
      }
      else
      {
         if(m1.high > g_stream[s].cur_high) g_stream[s].cur_high = m1.high;
         if(m1.low  < g_stream[s].cur_low)  g_stream[s].cur_low  = m1.low;
         g_stream[s].cur_close       = m1.close;
         g_stream[s].cur_spread_sum += sp_pts;
         g_stream[s].cur_m1_count++;
      }
   }

   // Run causal AMD_V7_HYBRID classifier after all M1..M15 streams have stepped
   StepAMDOnM1Bar(m1, latest_m1_atr, m5_just_closed, closed_m5_c, m15_just_closed, closed_m15_c);
}

//+------------------------------------------------------------------+
//| Exact 1D Maximal-Clique Intersection Merge & Strength Scoring    |
//+------------------------------------------------------------------+
void ComputeMTFIntersectionMerge()
{
   g_merged_count = 0;

   int n_items = 0;

   int tf_lo = ACTIVE_MTF_MIN;
   int tf_hi = ACTIVE_MTF_MAX;

   for(int s = tf_lo; s <= tf_hi; s++)
   {
      for(int i = 0; i < g_stream[s].ctrl_count; i++)
      {
         if(g_controls[s][i].status == CTRL_EXPIRED) continue;
         if(!InpIncludeCandidates && g_controls[s][i].status != CTRL_PROVEN) continue;
         double z_lo = MathMin(g_controls[s][i].proximal, g_controls[s][i].distal);
         double z_hi = MathMax(g_controls[s][i].proximal, g_controls[s][i].distal);
         if(z_hi <= z_lo + EPS_PRICE) continue;
         if(n_items >= MAX_MERGE_ITEMS) break;

         g_merge_items[n_items].tf_min          = s;
         g_merge_items[n_items].control_id      = g_controls[s][i].control_id;
         g_merge_items[n_items].is_rbr          = g_controls[s][i].is_rbr;
         g_merge_items[n_items].status          = g_controls[s][i].status;
         g_merge_items[n_items].base_start_time = (g_controls[s][i].base_start_time > 0) ? g_controls[s][i].base_start_time : g_controls[s][i].birth_time;
         g_merge_items[n_items].low             = z_lo;
         g_merge_items[n_items].high            = z_hi;
         n_items++;
      }
   }

   int next_mid = 1;
   for(int dir = 0; dir < 2; dir++)
   {
      bool want_rbr = (dir == 0);
      int dn = 0;
      for(int k = 0; k < n_items; k++)
      {
         if(g_merge_items[k].is_rbr == want_rbr)
            g_merge_dir_items[dn++] = g_merge_items[k];
      }
      if(dn == 0) continue;

      // Sort by low asc, high asc, tf_min asc
      for(int a = 0; a < dn - 1; a++)
      {
         for(int b = a + 1; b < dn; b++)
         {
            if(g_merge_dir_items[b].low < g_merge_dir_items[a].low ||
               (g_merge_dir_items[b].low == g_merge_dir_items[a].low && g_merge_dir_items[b].high < g_merge_dir_items[a].high))
            {
               MTFZoneItem tmp = g_merge_dir_items[a];
               g_merge_dir_items[a] = g_merge_dir_items[b];
               g_merge_dir_items[b] = tmp;
            }
         }
      }

      // Build C(x = g_merge_dir_items[i].low) membership rows
      for(int i = 0; i < dn; i++)
      {
         g_clique_keep[i] = false;
         double x = g_merge_dir_items[i].low;
         int cnt = 0;
         for(int j = 0; j < dn; j++)
         {
            bool in_c = (g_merge_dir_items[j].low <= x + EPS_PRICE && g_merge_dir_items[j].high > x + EPS_PRICE);
            g_clique_mem[i][j] = in_c;
            if(in_c) cnt++;
         }
         if(cnt > 0) g_clique_keep[i] = true;
      }

      // Deduplicate identical rows & drop proper subsets
      for(int i = 0; i < dn; i++)
      {
         if(!g_clique_keep[i]) continue;
         for(int k = 0; k < dn; k++)
         {
            if(i == k || !g_clique_keep[k]) continue;
            bool i_sub_k = true;
            bool equal_ik = true;
            for(int j = 0; j < dn; j++)
            {
               if(g_clique_mem[i][j] && !g_clique_mem[k][j]) { i_sub_k = false; break; }
               if(g_clique_mem[i][j] != g_clique_mem[k][j]) equal_ik = false;
            }
            if(equal_ik && k < i) { g_clique_keep[i] = false; break; }
            if(i_sub_k && !equal_ik) { g_clique_keep[i] = false; break; }
         }
      }

      // Build MergedZones
      for(int i = 0; i < dn; i++)
      {
         if(!g_clique_keep[i]) continue;
         if(g_merged_count >= MAX_MERGED_OUT) break;

         double inter_lo = -1e12;
         double inter_hi =  1e12;
         datetime start_t = 0;
         bool tf_seen[MAX_STREAMS];
         bool tf_proven[MAX_STREAMS];
         ArrayInitialize(tf_seen, false);
         ArrayInitialize(tf_proven, false);
         int prov_cnt = 0;
         int cand_cnt = 0;

         for(int j = 0; j < dn; j++)
         {
            if(!g_clique_mem[i][j]) continue;
            if(g_merge_dir_items[j].low  > inter_lo) inter_lo = g_merge_dir_items[j].low;
            if(g_merge_dir_items[j].high < inter_hi) inter_hi = g_merge_dir_items[j].high;
            if(g_merge_dir_items[j].base_start_time > start_t)
               start_t = g_merge_dir_items[j].base_start_time;

            int tfm = g_merge_dir_items[j].tf_min;
            tf_seen[tfm] = true;
            if(g_merge_dir_items[j].status == CTRL_PROVEN)
            {
               tf_proven[tfm] = true;
               prov_cnt++;
            }
            else
               cand_cnt++;
         }

         if(inter_hi <= inter_lo + EPS_PRICE) continue;

         int tf_cnt = 0;
         int max_tfm = 0;
         string tf_str = "";
         for(int m = 1; m <= 15; m++)
         {
            if(!tf_seen[m]) continue;
            tf_cnt++;
            max_tfm = m;
            if(tf_str != "") tf_str += "+";
            tf_str += "M" + IntegerToString(m);
         }

         if(tf_cnt < 1) continue;

         double score = (double)tf_cnt;
         string tier = "WEAK";
         if(tf_cnt >= 7)      tier = "INSTITUTIONAL";
         else if(tf_cnt >= 4) tier = "STRONG";
         else if(tf_cnt >= 2) tier = "MODERATE";

         g_merged[g_merged_count].merge_id        = next_mid++;
         g_merged[g_merged_count].is_rbr          = want_rbr;
         g_merged[g_merged_count].start_time      = start_t;
         g_merged[g_merged_count].low             = inter_lo;
         g_merged[g_merged_count].high            = inter_hi;
         g_merged[g_merged_count].proximal        = want_rbr ? inter_hi : inter_lo;
         g_merged[g_merged_count].distal          = want_rbr ? inter_lo : inter_hi;
         g_merged[g_merged_count].tf_count        = tf_cnt;
         g_merged[g_merged_count].proven_count    = prov_cnt;
         g_merged[g_merged_count].candidate_count = cand_cnt;
         g_merged[g_merged_count].max_tf_min      = max_tfm;
         g_merged[g_merged_count].strength_score  = score;
         g_merged[g_merged_count].strength_tier   = tier;
         g_merged[g_merged_count].tf_list_str     = tf_str;
         g_merged_count++;
      }
   }

   // Sort strongest first
   for(int a = 0; a < g_merged_count - 1; a++)
   {
      for(int b = a + 1; b < g_merged_count; b++)
      {
         if(g_merged[b].strength_score > g_merged[a].strength_score ||
            (g_merged[b].strength_score == g_merged[a].strength_score && g_merged[b].tf_count > g_merged[a].tf_count))
         {
            MergedZone tmp = g_merged[a];
            g_merged[a] = g_merged[b];
            g_merged[b] = tmp;
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Visual Drawing Helpers                                           |
//+------------------------------------------------------------------+
void DrawRect(string name, datetime t1, double p1, datetime t2, double p2, color clr, bool filled, int width, ENUM_LINE_STYLE style)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_RECTANGLE, 0, t1, p1, t2, p2);
   else
   {
      ObjectMove(0, name, 0, t1, p1);
      ObjectMove(0, name, 1, t2, p2);
   }
   ObjectSetInteger(0, name, OBJPROP_COLOR, clr);
   ObjectSetInteger(0, name, OBJPROP_FILL, filled);
   ObjectSetInteger(0, name, OBJPROP_BACK, filled);
   ObjectSetInteger(0, name, OBJPROP_WIDTH, width);
   ObjectSetInteger(0, name, OBJPROP_STYLE, style);
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
}

void DrawTrendSeg(string name, datetime t1, double p1, datetime t2, double p2, color clr, int width, ENUM_LINE_STYLE style)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_TREND, 0, t1, p1, t2, p2);
   else
   {
      ObjectMove(0, name, 0, t1, p1);
      ObjectMove(0, name, 1, t2, p2);
   }
   ObjectSetInteger(0, name, OBJPROP_COLOR, clr);
   ObjectSetInteger(0, name, OBJPROP_WIDTH, width);
   ObjectSetInteger(0, name, OBJPROP_STYLE, style);
   ObjectSetInteger(0, name, OBJPROP_RAY_RIGHT, false);
   ObjectSetInteger(0, name, OBJPROP_BACK, true);
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
}

void DrawTextLabel(string name, datetime t, double p, string text, color clr, int font_size)
{
   if(ObjectFind(0, name) < 0)
      ObjectCreate(0, name, OBJ_TEXT, 0, t, p);
   else
      ObjectMove(0, name, 0, t, p);
   ObjectSetString(0, name, OBJPROP_TEXT, text);
   ObjectSetInteger(0, name, OBJPROP_COLOR, clr);
   ObjectSetInteger(0, name, OBJPROP_FONTSIZE, font_size);
   ObjectSetString(0, name, OBJPROP_FONT, "Consolas");
   ObjectSetInteger(0, name, OBJPROP_ANCHOR, ANCHOR_LEFT);
   ObjectSetInteger(0, name, OBJPROP_SELECTABLE, false);
}

void DeleteObjectsBySubPrefix(string sub_prefix)
{
   ObjectsDeleteAll(0, PAC2_PREFIX + sub_prefix);
}

bool IsValidEMAVal(double v)
{
   return (v > 0.0 && v < 1e100 && MathIsValidNumber(v));
}

void DrawEMAOverlay()
{
   if(!SHOW_EMA_OVERLAY) return;
   if(g_h_ema_fast == INVALID_HANDLE || g_h_ema_mid == INVALID_HANDLE || g_h_ema_slow == INVALID_HANDLE)
      return;

   datetime ema_bar0 = iTime(_Symbol, InpEMATimeframe, 0);
   if(ema_bar0 == 0 || (ema_bar0 == g_last_ema_draw_bar && g_ema_initialized))
      return;

   int calc_f = BarsCalculated(g_h_ema_fast);
   int calc_m = BarsCalculated(g_h_ema_mid);
   int calc_s = BarsCalculated(g_h_ema_slow);
   if(calc_f < 2 || calc_m < 2 || calc_s < 2)
      return;

   int avail = iBars(_Symbol, InpEMATimeframe) - 2;
   int want_bars = g_ema_initialized ? MathMin(4, avail) : MathMin(InpMaxChartBarsDraw, avail);
   if(want_bars < 2) return;

   double buf_f[], buf_m[], buf_s[];
   datetime times[];
   ArraySetAsSeries(buf_f, true);
   ArraySetAsSeries(buf_m, true);
   ArraySetAsSeries(buf_s, true);
   ArraySetAsSeries(times, true);

   if(CopyBuffer(g_h_ema_fast, 0, 1, want_bars, buf_f) < want_bars) return;
   if(CopyBuffer(g_h_ema_mid,  0, 1, want_bars, buf_m) < want_bars) return;
   if(CopyBuffer(g_h_ema_slow, 0, 1, want_bars, buf_s) < want_bars) return;
   if(CopyTime(_Symbol, InpEMATimeframe, 1, want_bars, times) < want_bars) return;

   if(IsValidEMAVal(buf_f[0])) g_ema_fast_val = buf_f[0];
   if(IsValidEMAVal(buf_m[0])) g_ema_mid_val  = buf_m[0];
   if(IsValidEMAVal(buf_s[0])) g_ema_slow_val = buf_s[0];

   if(!g_ema_initialized)
      DeleteObjectsBySubPrefix("EMA_");

   for(int i = 0; i < want_bars - 1; i++)
   {
      string ts_key = IntegerToString((long)times[i]);
      if(IsValidEMAVal(buf_f[i]) && IsValidEMAVal(buf_f[i + 1]))
         DrawTrendSeg(PAC2_PREFIX + "EMA_F_" + ts_key, times[i + 1], buf_f[i + 1], times[i], buf_f[i], InpColorEMAFast, 1, STYLE_SOLID);
      if(IsValidEMAVal(buf_m[i]) && IsValidEMAVal(buf_m[i + 1]))
         DrawTrendSeg(PAC2_PREFIX + "EMA_M_" + ts_key, times[i + 1], buf_m[i + 1], times[i], buf_m[i], InpColorEMAMid,  2, STYLE_SOLID);
      if(IsValidEMAVal(buf_s[i]) && IsValidEMAVal(buf_s[i + 1]))
         DrawTrendSeg(PAC2_PREFIX + "EMA_S_" + ts_key, times[i + 1], buf_s[i + 1], times[i], buf_s[i], InpColorEMASlow, 2, STYLE_SOLID);
   }

   int per_sec = MathMax(60, PeriodSeconds(InpEMATimeframe));
   datetime lbl_t = times[0] + (datetime)(2 * per_sec);
   if(IsValidEMAVal(g_ema_fast_val))
      DrawTextLabel(PAC2_PREFIX + "EMA_LBL_F", lbl_t, g_ema_fast_val, StringFormat("EMA%d", InpEMAFast), InpColorEMAFast, 7);
   if(IsValidEMAVal(g_ema_mid_val))
      DrawTextLabel(PAC2_PREFIX + "EMA_LBL_M", lbl_t, g_ema_mid_val,  StringFormat("EMA%d", InpEMAMid),  InpColorEMAMid,  7);
   if(IsValidEMAVal(g_ema_slow_val))
      DrawTextLabel(PAC2_PREFIX + "EMA_LBL_S", lbl_t, g_ema_slow_val, StringFormat("EMA%d", InpEMASlow), InpColorEMASlow, 7);

   g_ema_initialized   = true;
   g_last_ema_draw_bar = ema_bar0;
}

void RedrawAllVisuals()
{
   datetime now_t   = iTime(_Symbol, PERIOD_CURRENT, 0);
   int      per_sec = MathMax(60, PeriodSeconds(PERIOD_CURRENT));
   datetime right_t = now_t + (datetime)(InpExtendBarsRight * per_sec);
   datetime merge_left = now_t - (datetime)(30 * per_sec);

   // 1. Primary Visual TF Zones & Pivots & TradingArea
   int vis_tf = PRIMARY_VIS_TF;
   DeleteObjectsBySubPrefix("ZONE_");
   DeleteObjectsBySubPrefix("PIV_");
   DeleteObjectsBySubPrefix("TA_");

   if(InpShowSingleTFZones)
   {
      datetime min_vis_t = now_t - (datetime)(InpMaxChartBarsDraw * per_sec);
      for(int i = 0; i < g_stream[vis_tf].ctrl_count; i++)
      {
         E2Control ctrl = g_controls[vis_tf][i];
         bool is_exp = (ctrl.status == CTRL_EXPIRED);
         if(is_exp && !InpShowExpiredZones) continue;
         if(is_exp && ctrl.expired_time > 0 && ctrl.expired_time < min_vis_t) continue;

         bool is_prov = (ctrl.status == CTRL_PROVEN);
         color clr = is_exp
                     ? InpColorExpiredZone
                     : (ctrl.is_rbr
                        ? (is_prov ? InpColorRBRProven : InpColorRBRCandidate)
                        : (is_prov ? InpColorDBDProven : InpColorDBDCandidate));

         string zname = PAC2_PREFIX + "ZONE_" + IntegerToString(ctrl.control_id);
         datetime box_right = is_exp
                              ? MathMax(ctrl.expired_time, ctrl.birth_time)
                              : right_t;

         // Active zones are rendered via the unified S=1/S=2+ Merge layer to avoid duplicate labels
         if(is_exp || !InpShowMergedZones)
         {
            datetime box_left = (ctrl.base_start_time > 0) ? ctrl.base_start_time : ctrl.birth_time;
            ENUM_LINE_STYLE lstyle = is_prov ? STYLE_SOLID : STYLE_DOT;
            int lwidth = is_prov ? 2 : 1;

            DrawRect(zname, box_left, ctrl.proximal, box_right, ctrl.distal, clr, false, lwidth, lstyle);

            string st_str = is_exp ? "EXP" : (is_prov ? "PROVEN" : "CAND");
            string lbl = StringFormat("M%d %s #%d [%d-%d-%d] %s (T%d)",
                                      vis_tf,
                                      ctrl.is_rbr ? "RBR" : "DBD",
                                      ctrl.control_id,
                                      ctrl.leg_in_cnt,
                                      ctrl.base_cnt,
                                      ctrl.leg_out_cnt,
                                      st_str,
                                      ctrl.physical_touch);
            DrawTextLabel(zname + "_L", box_right, ctrl.proximal, lbl, clr, 7);
         }

         if(InpShowCandleMarkers && ctrl.leg_in_time >= min_vis_t)
         {
            double li_y = ctrl.is_rbr ? ctrl.leg_in_low : ctrl.leg_in_high;
            double lo_y = ctrl.is_rbr ? ctrl.leg_out_high : ctrl.leg_out_low;
            DrawTextLabel(zname + "_LI", ctrl.leg_in_time, li_y,
                          StringFormat("LI#%d", ctrl.control_id), clr, 7);
            DrawTextLabel(zname + "_LO", ctrl.birth_time, lo_y,
                          StringFormat("LO#%d", ctrl.control_id), clr, 7);
         }
      }
   }

   if(InpShowPivots)
   {
      int drawn_p = 0;
      for(int p = g_stream[vis_tf].pivot_count - 1; p >= 0 && drawn_p < 40; p--)
      {
         E2Pivot pv = g_pivots[vis_tf][p];
         if(pv.time_ext < now_t - (datetime)(InpMaxChartBarsDraw * per_sec)) break;
         string pname = PAC2_PREFIX + "PIV_" + IntegerToString(pv.pivot_id);
         color pclr = pv.is_high ? clrOrangeRed : clrLimeGreen;
         DrawTextLabel(pname, pv.time_ext, pv.price, pv.is_high ? "v PH" : "^ PL", pclr, 8);
         drawn_p++;
      }
   }

   if(InpShowTradingArea && g_stream[vis_tf].candle_count > 0)
   {
      double cur_close = g_candles[vis_tf][g_stream[vis_tf].candle_count - 1].close;
      int f0 = -1, r0 = -1;
      SelectLayer0(vis_tf, cur_close, f0, r0);
      if(f0 >= 0 && r0 >= 0)
      {
         double fp = g_controls[vis_tf][f0].point;
         double rp = g_controls[vis_tf][r0].point;
         if(fp < rp)
         {
            double w = rp - fp;
            double buy_top  = fp + 0.25 * w;
            double eq50     = fp + 0.50 * w;
            double sell_bot = fp + 0.75 * w;
            datetime ta_left = now_t - (datetime)(10 * per_sec);
            DrawTrendSeg(PAC2_PREFIX + "TA_F0",   ta_left, fp,       right_t, fp,       InpColorRBRProven,   2, STYLE_SOLID);
            DrawTrendSeg(PAC2_PREFIX + "TA_B25",  ta_left, buy_top,  right_t, buy_top,  InpColorRBRProven,   1, STYLE_DASH);
            DrawTrendSeg(PAC2_PREFIX + "TA_EQ50", ta_left, eq50,     right_t, eq50,     InpColorTradingArea, 2, STYLE_DASHDOT);
            DrawTrendSeg(PAC2_PREFIX + "TA_S75",  ta_left, sell_bot, right_t, sell_bot, InpColorDBDProven,   1, STYLE_DASH);
            DrawTrendSeg(PAC2_PREFIX + "TA_R0",   ta_left, rp,       right_t, rp,       InpColorDBDProven,   2, STYLE_SOLID);
            DrawTextLabel(PAC2_PREFIX + "TA_LBL_50", right_t, eq50, StringFormat("TA 50%% (M%d)", vis_tf), InpColorTradingArea, 8);
         }
      }
   }

   // 2. Merged MTF Intersection Zones (S=1 solo outline, S>=2 merged filled + Winner Sniper Tag)
   DeleteObjectsBySubPrefix("MERGE_");
   if(InpShowMergedZones)
   {
      int draw_m = MathMin(g_merged_count, 48);
      for(int m = 0; m < draw_m; m++)
      {
         MergedZone mz = g_merged[m];
         bool is_merged = (mz.tf_count >= 2);
         bool is_sniper = IsWinnerSniperZone(mz);

         color mclr = is_sniper
                      ? (mz.is_rbr ? clrAqua : clrOrange)
                      : (is_merged
                         ? (mz.is_rbr ? InpColorMergedRBR : InpColorMergedDBD)
                         : (mz.is_rbr ? InpColorRBRProven : InpColorDBDProven));
         int width = is_sniper ? 3 : ((mz.tf_count >= 4) ? 3 : ((mz.tf_count >= 2) ? 2 : 1));
         datetime m_left = (mz.start_time > 0) ? mz.start_time : merge_left;
         string mname = PAC2_PREFIX + "MERGE_" + IntegerToString(mz.merge_id);
         DrawRect(mname, m_left, mz.high, right_t, mz.low, mclr, is_merged, width, STYLE_SOLID);
         string mlbl = StringFormat("%s%s%s [%s] S=%d",
                                    is_sniper ? "[SNIPER] " : "",
                                    is_merged ? "MERGE " : "",
                                    mz.is_rbr ? "RBR" : "DBD",
                                    mz.tf_list_str,
                                    mz.tf_count);
         DrawTextLabel(mname + "_L", right_t, (mz.high + mz.low) * 0.5, mlbl, (is_merged || is_sniper) ? clrWhite : mclr, 8);
      }
   }

   // 2B. AMD Asia Boxes, M15 Fallback Boxes & Manipulation / Distribution Markers
   DeleteObjectsBySubPrefix("ACC_");
   DeleteObjectsBySubPrefix("ASIA_");
   DeleteObjectsBySubPrefix("AMD_");
   datetime min_amd_t = now_t - (datetime)(InpMaxChartBarsDraw * per_sec);
   for(int b = 0; b < g_acc_box_count; b++)
   {
      AMDAccBox ab = g_acc_boxes[b];
      if(!ab.is_asia)
      {
         if(ab.is_closed && ab.bars_cnt < 4) continue;
         if(!ab.is_closed && ab.bars_cnt < 2) continue;
      }
      else
      {
         if(ab.bars_cnt < 30) continue;
      }
      if(ab.end_time < min_amd_t) continue;
      datetime ab_right = ab.is_closed ? ab.end_time : right_t;
      if(ab.is_asia)
      {
         string asname = PAC2_PREFIX + "ASIA_" + IntegerToString(ab.box_id);
         color  asclr  = clrDodgerBlue;
         DrawRect(asname, ab.start_time, ab.high, ab_right, ab.low, asclr, false, 2, STYLE_DASH);
         DrawTextLabel(asname + "_H", ab_right, ab.high,
                       StringFormat("ASIA AH %.2f", ab.high), asclr, 7);
         DrawTextLabel(asname + "_L", ab_right, ab.low,
                       StringFormat("ASIA AL %.2f", ab.low), asclr, 7);
      }
      else
      {
         string aname = PAC2_PREFIX + "ACC_" + IntegerToString(ab.box_id);
         color aclr = ab.is_closed ? clrSlateGray : clrKhaki;
         DrawRect(aname, ab.start_time, ab.high, ab_right, ab.low, aclr, false, ab.is_closed ? 1 : 2, STYLE_DOT);
         DrawTextLabel(aname + "_L", ab.start_time, ab.high,
                       StringFormat("M15 ACC#%d (%db)", ab.box_id, ab.bars_cnt), aclr, 7);
      }
   }
   for(int e = 0; e < g_amd_event_count; e++)
   {
      AMDEvent ev = g_amd_events[e];
      if(ev.time < min_amd_t) continue;
      string ename = PAC2_PREFIX + "AMD_" + IntegerToString(ev.event_id);
      string etxt  = "";
      color  eclr  = clrWhite;
      if(ev.event_type == 1)      { etxt = ev.has_mtf ? "^ SPRING [MTF S2+]" : "^ SPRING";     eclr = ev.has_mtf ? clrLime : clrAqua; }
      else if(ev.event_type == 2) { etxt = ev.has_mtf ? "v UPTHRUST [MTF S2+]" : "v UPTHRUST"; eclr = ev.has_mtf ? clrMagenta : clrOrange; }
      else if(ev.event_type == 3) { etxt = ">> DIST BULL";  eclr = clrLime; }
      else if(ev.event_type == 4) { etxt = ">> DIST BEAR";  eclr = clrTomato; }
      else if(ev.event_type == 5) { etxt = "* SNIPER BUY (TR3_G)";  eclr = clrAqua; }
      else                        { etxt = "* SNIPER SELL (TR3_G)"; eclr = clrOrange; }
      DrawTextLabel(ename, ev.time, ev.price, etxt, eclr, 8);
   }

   // 3. EMA Overlay
   DrawEMAOverlay();

   // 4. HUD Comment
   if(InpShowHUD)
   {
      string ema_bias = "MIXED";
      if(SHOW_EMA_OVERLAY && g_ema_fast_val > 0 && g_ema_mid_val > 0 && g_ema_slow_val > 0)
      {
         if(g_ema_fast_val > g_ema_mid_val && g_ema_mid_val > g_ema_slow_val) ema_bias = "BULL_STACK (8>21>125)";
         else if(g_ema_fast_val < g_ema_mid_val && g_ema_mid_val < g_ema_slow_val) ema_bias = "BEAR_STACK (8<21<125)";
      }

      string phase_str = "ACCUMULATION";
      string strat_str = "PAC_RANGE (Sideways)";
      if(g_amd_phase == AMD_MANIP_SPRING)       { phase_str = "MANIPULATION (SPRING)";   strat_str = "SNIPER_WATCH (Bull)"; }
      else if(g_amd_phase == AMD_MANIP_UPTHRUST){ phase_str = "MANIPULATION (UPTHRUST)"; strat_str = "SNIPER_WATCH (Bear)"; }
      else if(g_amd_phase == AMD_DIST_BULL)     { phase_str = "DISTRIBUTION (BULL)";     strat_str = "SNIPER_TREND (BUY Pullback)"; }
      else if(g_amd_phase == AMD_DIST_BEAR)     { phase_str = "DISTRIBUTION (BEAR)";     strat_str = "SNIPER_TREND (SELL Pullback)"; }

      string act_row1 = "";
      string act_row2 = "";
      for(int s = ACTIVE_MTF_MIN; s <= ACTIVE_MTF_MAX; s++)
      {
         int cnt = 0;
         for(int i = 0; i < g_stream[s].ctrl_count; i++) if(g_controls[s][i].status != CTRL_EXPIRED) cnt++;
         string item = StringFormat("M%d=%d", s, cnt);
         if(s <= 8)
            act_row1 += (act_row1 == "" ? "" : " ") + item;
         else
            act_row2 += (act_row2 == "" ? "" : " ") + item;
      }

      string hud = "=== ENGINE 2 PAC + AMD_V7_HYBRID [TREND_S3_H4_TR3_G] ===\n";
      string asia_str = (g_asia_bars > 0)
                        ? StringFormat("AL=%.2f..AH=%.2f (%s, %db)", g_asia_low, g_asia_high, (g_asia_locked ? (g_asia_consumed ? "CONSUMED" : "LOCKED") : "BUILDING"), g_asia_bars)
                        : "NO_ASIA_YET";
      string m15_str  = (g_amd_m15_ready && g_amd_m15_closed >= 25)
                        ? StringFormat("M15 %s | ER20=%.2f | 21=%.2f/125=%.2f",
                                       (g_amd_m15_ema21 >= g_amd_m15_ema125 ? "BULL" : "BEAR"),
                                       g_amd_m15_er20, g_amd_m15_ema21, g_amd_m15_ema125)
                        : StringFormat("M15 WARMUP (%d/25)", g_amd_m15_closed);
      string d1_dir   = g_amd_d1_bull ? "BULL" : (g_amd_d1_bear ? "BEAR" : "MIX");
      string h4_dir   = g_amd_h4_bull ? "BULL" : (g_amd_h4_bear ? "BEAR" : "MIX");
      bool   sess_ok  = (g_amd_last_utc_hour >= 7 && g_amd_last_utc_hour <= 19);
      bool   er_ok    = (g_amd_h4_er20 >= 0.24);
      bool   vol_ok   = (g_amd_m15_atr_cnt > 0 && g_amd_m15_vol_ratio < 1.45);
      bool   gate_ok  = (sess_ok && er_ok && vol_ok && g_amd_m5_freight_ok &&
                         ((g_amd_phase == AMD_DIST_BULL && g_amd_d1_bull && g_amd_h4_bull) ||
                          (g_amd_phase == AMD_DIST_BEAR && g_amd_d1_bear && g_amd_h4_bear)));
      hud += StringFormat(">> PHASE: %s (%db) | BOX: %s | STRAT: %s\n", phase_str, g_amd_bars_in_state, g_amd_mode_str, strat_str);
      hud += StringFormat("Asia(00-07 UTC, ofs=%+dh): %s\n", (int)(g_amd_utc_offset_sec / 3600), asia_str);
      hud += StringFormat("Macro Gate: D1=%s H4=%s ER=%.2f(%s) Vol=%.2fx(%s) Sess=%02dUTC(%s) -> %s\n",
                          d1_dir, h4_dir, g_amd_h4_er20, (er_ok ? "OK" : "CHOP"),
                          g_amd_m15_vol_ratio, (vol_ok ? "OK" : "SPIKE"),
                          g_amd_last_utc_hour, (sess_ok ? "ON" : "OFF"),
                          (gate_ok ? "SNIPER READY" : "WAIT"));
      hud += StringFormat("HTF M15: %s\n", m15_str);
      hud += StringFormat("Chart: M%d | Zones(S>=1): %d\n", vis_tf, g_merged_count);
      hud += StringFormat("Active [M1-M8]: %s\n", act_row1);
      if(act_row2 != "")
         hud += StringFormat("Active [M9-M15]: %s\n", act_row2);
      if(SHOW_EMA_OVERLAY)
         hud += StringFormat("EMA(%d/%d/%d): %.2f / %.2f / %.2f | %s\n",
                             InpEMAFast, InpEMAMid, InpEMASlow,
                             g_ema_fast_val, g_ema_mid_val, g_ema_slow_val, ema_bias);

      int top_show = MathMin(8, g_merged_count);
      for(int m = 0; m < top_show; m++)
      {
         hud += StringFormat("  #%d %s [%.2f..%.2f] S=%d [%s]\n",
                             m + 1,
                             g_merged[m].is_rbr ? "RBR" : "DBD",
                             g_merged[m].low, g_merged[m].high,
                             g_merged[m].tf_count,
                             g_merged[m].tf_list_str);
      }
      Comment(hud);
   }
}

//+------------------------------------------------------------------+
//| Expert initialization function                                   |
//+------------------------------------------------------------------+
int OnInit()
{
   ObjectsDeleteAll(0, PAC2_PREFIX);

   for(int s = 1; s <= 15; s++)
      InitStream(s);

   InitAMDState();

   g_ema_initialized   = false;
   g_last_ema_draw_bar = 0;

   if(SHOW_EMA_OVERLAY)
   {
      TesterHideIndicators(true); // We draw colored EMA lines cleanly via OBJ_TREND
      g_h_ema_fast = iMA(_Symbol, InpEMATimeframe, InpEMAFast, 0, MODE_EMA, PRICE_CLOSE);
      g_h_ema_mid  = iMA(_Symbol, InpEMATimeframe, InpEMAMid,  0, MODE_EMA, PRICE_CLOSE);
      g_h_ema_slow = iMA(_Symbol, InpEMATimeframe, InpEMASlow, 0, MODE_EMA, PRICE_CLOSE);
   }

   // Preload closed historical M1 bars (+ causal D1/H4 macro seed strictly prior)
   int avail = iBars(_Symbol, PERIOD_M1) - 1;
   int want  = MathMin(InpPreloadM1Bars, avail);
   if(want > 0)
   {
      MqlRates m1_rates[];
      ArraySetAsSeries(m1_rates, false);
      int copied = CopyRates(_Symbol, PERIOD_M1, 1, want, m1_rates);
      if(copied > 0)
         SeedHTFMacroBeforeTime(m1_rates[0].time);
      for(int i = 0; i < copied; i++)
      {
         ProcessClosedM1Bar(m1_rates[i]);
         g_last_closed_m1 = m1_rates[i].time;
      }
   }
   else
   {
      datetime t_now = iTime(_Symbol, PERIOD_M1, 0);
      if(t_now > 0) SeedHTFMacroBeforeTime(t_now);
   }
   g_last_m1_open = iTime(_Symbol, PERIOD_M1, 0);

   ComputeMTFIntersectionMerge();
   RedrawAllVisuals();

   PrintFormat("[PAC_Engine2_Visual] Initialized %s | Preloaded %d M1 bars | Merged Zones=%d",
               _Symbol, want, g_merged_count);
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                 |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   ObjectsDeleteAll(0, PAC2_PREFIX);
   Comment("");
   if(g_h_ema_fast != INVALID_HANDLE) IndicatorRelease(g_h_ema_fast);
   if(g_h_ema_mid  != INVALID_HANDLE) IndicatorRelease(g_h_ema_mid);
   if(g_h_ema_slow != INVALID_HANDLE) IndicatorRelease(g_h_ema_slow);
}

//+------------------------------------------------------------------+
//| Expert tick function                                             |
//+------------------------------------------------------------------+
void OnTick()
{
   datetime cur_m1_open = iTime(_Symbol, PERIOD_M1, 0);
   if(cur_m1_open <= 0 || cur_m1_open <= g_last_m1_open)
      return;
   g_last_m1_open = cur_m1_open;

   MqlRates recent[];
   ArraySetAsSeries(recent, false);
   int copied = CopyRates(_Symbol, PERIOD_M1, 1, 32, recent);
   bool any_new = false;
   for(int i = 0; i < copied; i++)
   {
      if(recent[i].time > g_last_closed_m1)
      {
         ProcessClosedM1Bar(recent[i]);
         g_last_closed_m1 = recent[i].time;
         any_new = true;
      }
   }

   if(any_new)
   {
      ComputeMTFIntersectionMerge();
      RedrawAllVisuals();
   }
}
//+------------------------------------------------------------------+
