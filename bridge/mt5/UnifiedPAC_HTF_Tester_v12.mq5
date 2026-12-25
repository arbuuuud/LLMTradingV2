//+------------------------------------------------------------------+
//|                                   UnifiedPAC_HTF_Tester_v12.mq5  |
//|   Multi-Asset HTF Unified PAC v1.2 (5-Module: PIV+PDHL+CTRL)     |
//|   Adds M15_CTRL (RBR/DBD RR2.0) + M30_CTRL (RBR/DBD Trail 3.0x)  |
//|   Keeps v1.0 (tag unified-pac-htf-v1.0) & v1.1 untouched.        |
//+------------------------------------------------------------------+
#property copyright "LLMTradingV2"
#property link      "https://github.com/arbuuuud/LLMTradingV2"
#property version   "1.20"
#property description "Unified PAC HTF v1.2: M15_CTRL + M30_CTRL (RBR/DBD Fadli, exact unified_pac.py parity) + M15_PIV + M30_PIV + H1_PDHL + Wick>=0.30(PIV/PDHL) + EUDST (magic=2005)."

#include <Trade\Trade.mqh>
#include <Trade\PositionInfo.mqh>

//--- Inputs
input group "=== Execution & Portfolio ==="
input double InpRiskPct           = 0.50;   // Risk Per Trade (% Equity)
input ulong  InpMagic             = 2005;   // Unified PAC HTF v1.2 Magic Number
input int    InpBrokerUTCOffset   = 2;      // Broker Winter UTC Offset (Hours, EET=2)
input bool   InpUseEUDST          = true;   // Apply EU DST (+1h Summer Mar-Oct, historical-safe in Tester)
input bool   InpUseAutoUTCOffset  = false;  // Auto UTC Offset (Live Only; keep false in Strategy Tester!)
input int    InpMaxPerDirection   = 2;      // Max Open Positions Per Direction (MAX_2_PER_DIR)
input int    InpCooldownBarsSL    = 2;      // Post-SL Cooldown (TF Bars)
input int    InpSlippagePoints    = 30;     // Max Deviation (Points)

input group "=== Module Toggles ==="
input bool   InpEnableM15Piv      = true;   // Enable M15 PAC Pivot Sweep (mod 1, Trail)
input bool   InpEnableM30Piv      = true;   // Enable M30 PAC Pivot Sweep (mod 2, Trail)
input bool   InpEnableH1PDHL      = true;   // Enable H1 PDH/PDL Sweep (mod 3, Trail)
input bool   InpEnableM15Ctrl     = true;   // Enable M15 RBR/DBD Control E3 (mod 4, Fixed RR 2.0)
input bool   InpEnableM30Ctrl     = true;   // Enable M30 RBR/DBD Control E3 (mod 5, Trail 3.0x)

input group "=== v1.1 Quality Guards (PIV/PDHL) ==="
input double InpMinWickFav        = 0.30;   // PIV/PDHL Min Favorable Wick / Bar Range (0.0 = v1.0 Off)
input double InpTrailATRMult      = 3.00;   // Monotonic Trailing Stop x TF ATR14 (M15/M30_PIV, H1_PDHL, M30_CTRL)
input bool   InpCtrlUseWickFilter = false;  // Also Apply MinWickFav to RBR/DBD Control (false = exact parity)

input group "=== RBR/DBD Control Parameters (Unified PAC Frozen) ==="
input double InpCtrlLegOutATR     = 1.20;   // Control Min Leg-Out Range / ATR(14)
input double InpCtrlDomBodyRatio  = 0.60;   // Control Dominant Body Ratio (Leg-In & Leg-Out)
input double InpCtrlDomWickRatio  = 0.60;   // Control Dominant Wick Ratio (Base candles 1..3)
input int    InpMaxControlAgeBars = 240;    // Max Active Control Age (TF Bars)
input int    InpCtrlMaxTouch      = 2;      // Max Physical Touches Allowed for Entry (<=2)
input double InpCtrlSLATR         = 1.50;   // Control Min Initial SL Distance (x ATR14)
input double InpM15CtrlRR         = 2.00;   // M15_CTRL Fixed TP R-Multiple (2.0 = unified_pac.py)
input int    InpCtrlSessStartUTC  = 7;      // Control Session Start Hour (UTC, inclusive)
input int    InpCtrlSessEndUTC    = 19;     // Control Session End Hour (UTC, inclusive)

input group "=== Macro & Anti-Chop Guards (Unified PAC Frozen) ==="
input int    InpH4EMAPeriod       = 50;     // H4 EMA Period
input int    InpD1EMAPeriod       = 50;     // D1 EMA Period
input int    InpH4ERPeriod        = 20;     // H4 Kaufman ER Period
input double InpH4ERMin           = 0.24;   // H4 Min Efficiency Ratio
input double InpFreightATRMult    = 1.80;   // Max Signal Bar Range / ATR(14)
input double InpATRShockRatioMax  = 1.45;   // Max ATR(14) / ATR100_Mean
input int    InpSessionStartUTC   = 7;      // PIV/PDHL Session Start Hour (UTC, inclusive)
input int    InpSessionEndUTC     = 16;     // PIV/PDHL Session End Hour (UTC, inclusive)

input group "=== Pivot Geometry & SL (Scale-Invariant ATR) ==="
input double InpPivMinDepATR      = 1.50;   // Pivot Min Departure / ATR(14)
input double InpMaxPivSweepATR    = 1.50;   // Max Sweep Depth / ATR(14)
input int    InpMaxPivotAgeBars   = 200;    // Max Intact Pivot Age (TF Bars)
input double InpPivSLATR          = 2.00;   // Pivot/PDHL Min Initial SL Distance (x ATR14)
input double InpMinRiskATR        = 0.80;   // Min Valid Risk Distance (x ATR14)
input bool   InpShowHUD           = true;   // Show Compact HUD via Comment()

//--- Constants & Structs
#define MAX_PIVOTS   96
#define MAX_KEEP     64
#define MAX_CTRLS    64
#define MAX_CTRL_K   48
#define ATR_MEAN_WIN 100
#define MAX_TMETA    64

struct BarLite
{
   datetime time_utc;
   int      bar_idx;
   double   open;
   double   high;
   double   low;
   double   close;
   double   atr14;
};

struct PivotItem
{
   bool   active;
   bool   swept;
   bool   is_high;
   int    c_ext_bar;
   int    c0_bar;
   double price;
};

struct ControlItem
{
   bool   active;
   bool   used;
   bool   is_rbr;          // true=RBR (BUY), false=DBD (SELL)
   int    birth_bar;
   double proximal;
   double distal;
   bool   in_zone;
   int    physical_touch;
   int    last_touch_bar;
};

struct TFState
{
   ENUM_TIMEFRAMES tf;
   string          label;
   int             mod_id;         // 1=M15_PIV, 2=M30_PIV, 3=H1_PDHL
   int             ctrl_mod_id;    // 4=M15_CTRL, 5=M30_CTRL, 0=none
   datetime        last_srv;
   int             bar_cnt;
   double          atr14;
   double          prev_close;
   int             atr_seed_cnt;
   double          atr_seed_sum;
   double          atr_hist[ATR_MEAN_WIN];
   int             atr_hist_len;
   int             atr_hist_pos;
   BarLite         win[5];
   int             win_len;
   PivotItem       pivs[MAX_PIVOTS];
   int             piv_cnt;
   ControlItem     ctrls[MAX_CTRLS];
   int             ctrl_cnt;
   int             cd_buy_bar;
   int             cd_sell_bar;
   int             cd_cbuy_bar;
   int             cd_csell_bar;
};

//--- Globals
CTrade        g_trade;
CPositionInfo g_pos;

TFState  g_m15, g_m30, g_h1;
int      g_h4_ema_handle = INVALID_HANDLE;
int      g_d1_ema_handle = INVALID_HANDLE;
datetime g_last_h4_srv   = 0;
datetime g_last_d1_srv   = 0;

bool   g_h4_bull = false, g_h4_bear = false;
double g_h4_er20 = 0.0;
bool   g_d1_bull = false, g_d1_bear = false;

// H1 PDH/PDL tracking
int    g_pd_day = -1;
double g_day_hi = -1e18, g_day_lo = 1e18;
bool   g_has_pd = false;
double g_pdh = 0.0, g_pdl = 0.0;

// Track per-position metadata keyed by DEAL_POSITION_ID (survives SL-close comment overwrite)
struct TicketMeta
{
   ulong  pos_id;
   int    mod_id;
   int    dir;
   double best_px;
};
TicketMeta g_tmeta[MAX_TMETA];
int    g_stat_orders = 0;
int    g_stat_ctrl   = 0;
string g_last_desc   = "NONE";

//--- Time helpers (historical EU/EET DST for Strategy Tester accuracy)
bool IsEUSummer(datetime srv_ts)
{
   MqlDateTime dt;
   TimeToStruct(srv_ts, dt);
   if(dt.mon > 3 && dt.mon < 10) return true;
   if(dt.mon < 3 || dt.mon > 10) return false;
   int last_sun = 31 - ((dt.day_of_week + (31 - dt.day)) % 7);
   if(dt.mon == 3)
      return (dt.day > last_sun) || (dt.day == last_sun && dt.hour >= 3);
   return (dt.day < last_sun) || (dt.day == last_sun && dt.hour < 4);
}

int GetUTCOffsetSec(datetime srv_ts)
{
   if(InpUseAutoUTCOffset && !MQLInfoInteger(MQL_TESTER))
      return (int)(TimeTradeServer() - TimeGMT());
   int hrs = InpBrokerUTCOffset + ((InpUseEUDST && IsEUSummer(srv_ts)) ? 1 : 0);
   return hrs * 3600;
}

datetime ToUTC(datetime srv_ts) { return srv_ts - GetUTCOffsetSec(srv_ts); }
int UTCDay(datetime utc_ts)     { return (int)((long)utc_ts / 86400); }
int UTCHour(datetime utc_ts)    { return (int)(((long)utc_ts % 86400) / 3600); }

//--- Candle ratio helpers
double WickFavRatio(const BarLite &b, int dir)
{
   double rng = b.high - b.low;
   if(rng <= 1e-9) return 0.0;
   if(dir == 1)
      return (MathMin(b.open, b.close) - b.low) / rng;
   return (b.high - MathMax(b.open, b.close)) / rng;
}

bool IsDomBody(const BarLite &b, double min_ratio)
{
   double rng = b.high - b.low;
   return (rng > 0.0 && MathAbs(b.close - b.open) / rng >= min_ratio);
}

bool IsDomWick(const BarLite &b, double min_ratio)
{
   double rng = b.high - b.low;
   if(rng <= 0.0) return false;
   double body = MathAbs(b.close - b.open);
   return ((rng - body) / rng >= min_ratio);
}

//--- ATR14 Wilder RMA + rolling ATR100 mean
void UpdateATR(TFState &st, const BarLite &b)
{
   double tr = (st.prev_close <= 0.0)
               ? MathMax(0.0, b.high - b.low)
               : MathMax(b.high - b.low, MathMax(MathAbs(b.high - st.prev_close), MathAbs(b.low - st.prev_close)));
   st.prev_close = b.close;
   if(st.atr_seed_cnt < 14)
   {
      st.atr_seed_sum += tr;
      st.atr_seed_cnt++;
      st.atr14 = st.atr_seed_sum / (double)st.atr_seed_cnt;
   }
   else
   {
      st.atr14 = (st.atr14 * 13.0 + tr) / 14.0;
   }

   st.atr_hist[st.atr_hist_pos] = st.atr14;
   st.atr_hist_pos = (st.atr_hist_pos + 1) % ATR_MEAN_WIN;
   if(st.atr_hist_len < ATR_MEAN_WIN) st.atr_hist_len++;
}

double GetATR100Mean(const TFState &st)
{
   if(st.atr_hist_len == 0) return 0.0;
   double s = 0.0;
   for(int i = 0; i < st.atr_hist_len; i++) s += st.atr_hist[i];
   return s / (double)st.atr_hist_len;
}

void PushWindowBar(TFState &st, const BarLite &b)
{
   if(st.win_len < 5)
   {
      st.win[st.win_len] = b;
      st.win_len++;
   }
   else
   {
      for(int i = 0; i < 4; i++) st.win[i] = st.win[i + 1];
      st.win[4] = b;
   }
}

//--- Pivot registry
bool HasPivotKey(const TFState &st, bool is_high, int c_ext_bar)
{
   for(int i = 0; i < st.piv_cnt; i++)
      if(st.pivs[i].is_high == is_high && st.pivs[i].c_ext_bar == c_ext_bar)
         return true;
   return false;
}

void AddPivot(TFState &st, bool is_high, int c_ext_bar, int c0_bar, double price)
{
   if(HasPivotKey(st, is_high, c_ext_bar)) return;
   if(st.piv_cnt >= MAX_PIVOTS - 2)
   {
      int w = 0;
      for(int i = 0; i < st.piv_cnt; i++)
         if(st.pivs[i].active && !st.pivs[i].swept)
            st.pivs[w++] = st.pivs[i];
      if(w > MAX_KEEP)
      {
         int drop_n = w - MAX_KEEP;
         for(int i = drop_n; i < w; i++) st.pivs[i - drop_n] = st.pivs[i];
         w = MAX_KEEP;
      }
      st.piv_cnt = w;
   }
   int idx = st.piv_cnt++;
   st.pivs[idx].active    = true;
   st.pivs[idx].swept     = false;
   st.pivs[idx].is_high   = is_high;
   st.pivs[idx].c_ext_bar = c_ext_bar;
   st.pivs[idx].c0_bar    = c0_bar;
   st.pivs[idx].price     = price;
}

void UpdatePivotIntactness(TFState &st, const BarLite &b)
{
   for(int i = 0; i < st.piv_cnt; i++)
   {
      if(!st.pivs[i].active) continue;
      if(b.bar_idx <= st.pivs[i].c_ext_bar) continue;
      if(st.pivs[i].is_high && b.high > st.pivs[i].price) st.pivs[i].active = false;
      if(!st.pivs[i].is_high && b.low < st.pivs[i].price) st.pivs[i].active = false;
   }
}

void DetectAndAddPivots(TFState &st, const BarLite &c0)
{
   if(st.win_len < 5 || st.atr14 <= 0.0) return;
   BarLite c1 = st.win[3], c2 = st.win[2];

   double max_h = st.win[0].high;
   for(int k = 1; k < 5; k++) if(st.win[k].high > max_h) max_h = st.win[k].high;
   int off_h = 0;
   for(int b = 4; b >= 0; b--) if(st.win[b].high == max_h) { off_h = 4 - b; break; }
   BarLite ext_h = st.win[4 - off_h];
   if((ext_h.high - c0.close) >= InpPivMinDepATR * st.atr14)
   {
      bool ok = false;
      if(off_h >= 2 && off_h <= 4)
      {
         ok = true;
         for(int k = 5 - off_h; k < 5; k++) if(!(st.win[k].close < st.win[k].open)) ok = false;
      }
      if(!ok && c0.close < c0.open && c0.close < c1.low && IsDomBody(c0, 0.60))
         ok = (off_h <= 1) || (off_h == 2 && c2.close > c2.open && IsDomBody(c2, 0.60) && c1.low > c2.open);
      if(ok) AddPivot(st, true, ext_h.bar_idx, c0.bar_idx, ext_h.high);
   }

   double min_l = st.win[0].low;
   for(int k = 1; k < 5; k++) if(st.win[k].low < min_l) min_l = st.win[k].low;
   int off_l = 0;
   for(int b = 4; b >= 0; b--) if(st.win[b].low == min_l) { off_l = 4 - b; break; }
   BarLite ext_l = st.win[4 - off_l];
   if((c0.close - ext_l.low) >= InpPivMinDepATR * st.atr14)
   {
      bool ok = false;
      if(off_l >= 2 && off_l <= 4)
      {
         ok = true;
         for(int k = 5 - off_l; k < 5; k++) if(!(st.win[k].close > st.win[k].open)) ok = false;
      }
      if(!ok && c0.close > c0.open && c0.close > c1.high && IsDomBody(c0, 0.60))
         ok = (off_l <= 1) || (off_l == 2 && c2.close < c2.open && IsDomBody(c2, 0.60) && c1.high < c2.open);
      if(ok) AddPivot(st, false, ext_l.bar_idx, c0.bar_idx, ext_l.low);
   }
}

//--- RBR/DBD Control registry (exact parity with src/engine2/detectors.py + registry.py W_LOOSE / R3)
void AddControl(TFState &st, bool is_rbr, int birth_bar, double proximal, double distal)
{
   if(st.ctrl_cnt >= MAX_CTRLS - 2)
   {
      int w = 0;
      for(int i = 0; i < st.ctrl_cnt; i++)
      {
         if(st.ctrls[i].active && !st.ctrls[i].used && (birth_bar - st.ctrls[i].birth_bar) <= InpMaxControlAgeBars)
            st.ctrls[w++] = st.ctrls[i];
      }
      if(w > MAX_CTRL_K)
      {
         int drop_n = w - MAX_CTRL_K;
         for(int i = drop_n; i < w; i++) st.ctrls[i - drop_n] = st.ctrls[i];
         w = MAX_CTRL_K;
      }
      st.ctrl_cnt = w;
   }
   int idx = st.ctrl_cnt++;
   st.ctrls[idx].active         = true;
   st.ctrls[idx].used           = false;
   st.ctrls[idx].is_rbr         = is_rbr;
   st.ctrls[idx].birth_bar      = birth_bar;
   st.ctrls[idx].proximal       = proximal;
   st.ctrls[idx].distal         = distal;
   st.ctrls[idx].in_zone        = false;
   st.ctrls[idx].physical_touch = 0;
   st.ctrls[idx].last_touch_bar = -1;
}

void StepControlsBeforeEntry(TFState &st, const BarLite &c)
{
   for(int i = 0; i < st.ctrl_cnt; i++)
   {
      if(!st.ctrls[i].active) continue;
      // 1. Early expiry on close beyond distal (W_LOOSE, CANDIDATE/reserve rule R17.5A)
      if(st.ctrls[i].is_rbr)
      {
         if(c.close < st.ctrls[i].distal) { st.ctrls[i].active = false; continue; }
      }
      else
      {
         if(c.close > st.ctrls[i].distal) { st.ctrls[i].active = false; continue; }
      }
      if((c.bar_idx - st.ctrls[i].birth_bar) > InpMaxControlAgeBars)
      {
         st.ctrls[i].active = false;
         continue;
      }
      // 2. Visit state machine (R3 reset rule: close >= 1.0*ATR beyond proximal)
      if(c.bar_idx < st.ctrls[i].birth_bar + 1) continue;
      bool touched = st.ctrls[i].is_rbr ? (c.low <= st.ctrls[i].proximal) : (c.high >= st.ctrls[i].proximal);
      if(touched && !st.ctrls[i].in_zone)
      {
         st.ctrls[i].in_zone = true;
         st.ctrls[i].last_touch_bar = c.bar_idx;
         st.ctrls[i].physical_touch++;
      }
      if(st.ctrls[i].in_zone)
      {
         bool reset = st.ctrls[i].is_rbr
                      ? ((c.close - st.ctrls[i].proximal) >= st.atr14)
                      : ((st.ctrls[i].proximal - c.close) >= st.atr14);
         if(reset) st.ctrls[i].in_zone = false;
      }
   }
}

void DetectAndAddControl(TFState &st, const BarLite &c0)
{
   if(st.win_len < 5 || st.atr14 <= 0.0) return;
   double lo_rng = c0.high - c0.low;
   if(lo_rng <= 0.0 || !IsDomBody(c0, InpCtrlDomBodyRatio)) return;
   if(lo_rng < InpCtrlLegOutATR * st.atr14) return;
   if(c0.close == c0.open) return;

   bool is_rbr = (c0.close > c0.open);
   // R1: shortest base (1 -> 2 -> 3) wins; win[4] = leg_out = c0
   for(int base_len = 1; base_len <= 3; base_len++)
   {
      int li_pos = 4 - base_len - 1;
      if(li_pos < 0 || st.win_len < base_len + 2) break;
      int win_offset = 5 - st.win_len;
      int real_li = li_pos;
      if(real_li < win_offset) break;

      BarLite leg_in = st.win[real_li];
      if(!IsDomBody(leg_in, InpCtrlDomBodyRatio)) continue;

      bool base_ok = true;
      double base_hi = -1e18, base_lo = 1e18;
      for(int k = real_li + 1; k < 4; k++)
      {
         if(!IsDomWick(st.win[k], InpCtrlDomWickRatio)) { base_ok = false; break; }
         if(st.win[k].high > base_hi) base_hi = st.win[k].high;
         if(st.win[k].low  < base_lo) base_lo = st.win[k].low;
      }
      if(!base_ok || base_hi <= base_lo) continue;

      double proximal = 0.0, distal = 0.0;
      if(is_rbr)
      {
         if(!(leg_in.close > leg_in.open)) continue;
         if(!(base_lo > leg_in.open && c0.close > base_hi)) continue;
         proximal = base_hi;
         distal   = base_lo;
      }
      else
      {
         if(!(leg_in.close < leg_in.open)) continue;
         if(!(base_hi < leg_in.open && c0.close < base_lo)) continue;
         proximal = base_lo;
         distal   = base_hi;
      }
      if(MathAbs(proximal - distal) <= 0.0) continue;
      AddControl(st, is_rbr, c0.bar_idx, proximal, distal);
      return;
   }
}

void UpdateMacroRegime()
{
   datetime srv_h4 = iTime(_Symbol, PERIOD_H4, 1);
   if(srv_h4 > 0 && srv_h4 != g_last_h4_srv)
   {
      g_last_h4_srv = srv_h4;
      double ema_buf[2];
      if(CopyBuffer(g_h4_ema_handle, 0, 1, 2, ema_buf) == 2)
      {
         double c_now = iClose(_Symbol, PERIOD_H4, 1);
         g_h4_bull = (c_now > ema_buf[1]) && (ema_buf[1] >= ema_buf[0]);
         g_h4_bear = (c_now < ema_buf[1]) && (ema_buf[1] <= ema_buf[0]);
      }
      MqlRates r[];
      ArraySetAsSeries(r, true);
      int need = InpH4ERPeriod + 1;
      if(CopyRates(_Symbol, PERIOD_H4, 1, need, r) == need)
      {
         double net = MathAbs(r[0].close - r[InpH4ERPeriod].close);
         double tot = 0.0;
         for(int i = 0; i < InpH4ERPeriod; i++)
            tot += MathAbs(r[i].close - r[i + 1].close);
         g_h4_er20 = (tot > 1e-12) ? (net / tot) : 0.0;
      }
   }

   datetime srv_d1 = iTime(_Symbol, PERIOD_D1, 1);
   if(srv_d1 > 0 && srv_d1 != g_last_d1_srv)
   {
      g_last_d1_srv = srv_d1;
      double ema_buf[2];
      if(CopyBuffer(g_d1_ema_handle, 0, 1, 2, ema_buf) == 2)
      {
         double c_now = iClose(_Symbol, PERIOD_D1, 1);
         g_d1_bull = (c_now > ema_buf[1]) && (ema_buf[1] >= ema_buf[0]);
         g_d1_bear = (c_now < ema_buf[1]) && (ema_buf[1] <= ema_buf[0]);
      }
   }
}

int CountOpenDir(int dir)
{
   int cnt = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || (ulong)g_pos.Magic() != InpMagic) continue;
      if(dir == 1 && g_pos.PositionType() == POSITION_TYPE_BUY) cnt++;
      if(dir == -1 && g_pos.PositionType() == POSITION_TYPE_SELL) cnt++;
   }
   return cnt;
}

bool HasOpenModDir(int mod_id, int dir)
{
   string tag = StringFormat("UP12_M%d_", mod_id);
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || (ulong)g_pos.Magic() != InpMagic) continue;
      if(StringFind(g_pos.Comment(), tag) != 0) continue;
      if(dir == 1 && g_pos.PositionType() == POSITION_TYPE_BUY) return true;
      if(dir == -1 && g_pos.PositionType() == POSITION_TYPE_SELL) return true;
   }
   return false;
}

double CalcRiskLots(double entry_px, double sl_px)
{
   double risk_money = AccountInfoDouble(ACCOUNT_EQUITY) * (InpRiskPct / 100.0);
   double dist = MathAbs(entry_px - sl_px);
   if(risk_money <= 0.0 || dist <= 0.0) return 0.0;
   double tick_sz  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tick_val = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tick_val <= 0.0) tick_val = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double min_lot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double max_lot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double step    = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   if(tick_sz <= 0.0 || tick_val <= 0.0 || step <= 0.0) return min_lot;

   double loss_per_lot = (dist / tick_sz) * tick_val;
   if(loss_per_lot <= 0.0) return min_lot;
   double raw = risk_money / loss_per_lot;
   double norm = MathFloor(raw / step) * step;
   norm = MathMax(min_lot, MathMin(max_lot, norm));
   int vol_digits = (step >= 1.0) ? 0 : (step >= 0.1 ? 1 : (step >= 0.01 ? 2 : 3));
   return NormalizeDouble(norm, vol_digits);
}

int FindTicketMeta(ulong pos_id)
{
   for(int i = 0; i < MAX_TMETA; i++)
      if(g_tmeta[i].pos_id == pos_id && pos_id != 0)
         return i;
   return -1;
}

void RegisterTicketMeta(ulong pos_id, int mod_id, int dir, double entry_px)
{
   int slot = FindTicketMeta(pos_id);
   if(slot < 0)
   {
      for(int i = 0; i < MAX_TMETA; i++)
         if(g_tmeta[i].pos_id == 0) { slot = i; break; }
   }
   if(slot < 0) slot = 0;
   g_tmeta[slot].pos_id  = pos_id;
   g_tmeta[slot].mod_id  = mod_id;
   g_tmeta[slot].dir     = dir;
   g_tmeta[slot].best_px = entry_px;
}

void UpdateTrailing(int mod_id, double tf_atr)
{
   // M15_CTRL (mod 4) uses fixed RR=2.0, NEVER trailing!
   if(mod_id == 4 || InpTrailATRMult <= 0.0 || tf_atr <= 0.0) return;
   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   double stops_lvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   string tag = StringFormat("UP12_M%d_", mod_id);

   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || (ulong)g_pos.Magic() != InpMagic) continue;
      if(StringFind(g_pos.Comment(), tag) != 0) continue;

      ulong ticket  = g_pos.Ticket();
      ulong pos_id  = (ulong)g_pos.Identifier();
      double cur_sl = g_pos.StopLoss();
      double cur_tp = g_pos.TakeProfit();
      int dir       = (g_pos.PositionType() == POSITION_TYPE_BUY) ? 1 : -1;

      int slot = FindTicketMeta(pos_id);
      if(slot < 0) { RegisterTicketMeta(pos_id, mod_id, dir, g_pos.PriceOpen()); continue; }

      if(dir == 1)
      {
         if(bid > g_tmeta[slot].best_px) g_tmeta[slot].best_px = bid;
         double nsl = NormalizeDouble(g_tmeta[slot].best_px - InpTrailATRMult * tf_atr, digits);
         if(nsl > cur_sl + _Point && nsl < bid - MathMax(stops_lvl, 2 * _Point))
            g_trade.PositionModify(ticket, nsl, cur_tp);
      }
      else
      {
         if(ask < g_tmeta[slot].best_px) g_tmeta[slot].best_px = ask;
         double nsl = NormalizeDouble(g_tmeta[slot].best_px + InpTrailATRMult * tf_atr, digits);
         if((cur_sl <= 0.0 || nsl < cur_sl - _Point) && nsl > ask + MathMax(stops_lvl, 2 * _Point))
            g_trade.PositionModify(ticket, nsl, cur_tp);
      }
   }
}

bool OpenOrderMod(int mod_id, string mod_label, int bar_cnt, double tf_atr, int dir, double sl_raw, double fixed_rr, bool &mark_used)
{
   mark_used = false;
   if(CountOpenDir(dir) >= InpMaxPerDirection) return false;
   if(HasOpenModDir(mod_id, dir)) return false;

   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   double stops_lvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   if(ask <= 0.0 || bid <= 0.0) return false;

   double entry_px = (dir == 1) ? ask : bid;
   double sl_px = NormalizeDouble(sl_raw, digits);
   double risk = (dir == 1) ? (entry_px - sl_px) : (sl_px - entry_px);
   double min_buf = MathMax(stops_lvl, 2 * _Point);
   if(risk < InpMinRiskATR * tf_atr || risk <= min_buf)
   {
      mark_used = true;  // valid setup rejected by risk floor (matches Python)
      return false;
   }

   double tp_px = 0.0;
   if(fixed_rr > 0.0)
      tp_px = NormalizeDouble((dir == 1) ? (entry_px + fixed_rr * risk) : (entry_px - fixed_rr * risk), digits);

   double lots = CalcRiskLots(entry_px, sl_px);
   if(lots <= 0.0) return false;

   string cmt = StringFormat("UP12_M%d_%s_%d", mod_id, (dir == 1 ? "B" : "S"), bar_cnt);
   if(StringLen(cmt) > 31) cmt = StringSubstr(cmt, 0, 31);
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpSlippagePoints);

   bool ok = (dir == 1)
             ? g_trade.Buy(lots, _Symbol, entry_px, sl_px, tp_px, cmt)
             : g_trade.Sell(lots, _Symbol, entry_px, sl_px, tp_px, cmt);
   if(ok)
   {
      mark_used = true;
      g_stat_orders++;
      if(mod_id == 4 || mod_id == 5) g_stat_ctrl++;
      ulong ord_tk  = g_trade.ResultOrder();
      ulong deal_tk = g_trade.ResultDeal();
      ulong pos_id  = ord_tk;
      if(deal_tk > 0 && HistoryDealSelect(deal_tk))
      {
         ulong pid = (ulong)HistoryDealGetInteger(deal_tk, DEAL_POSITION_ID);
         if(pid > 0) pos_id = pid;
      }
      RegisterTicketMeta(pos_id, mod_id, dir, entry_px);
      g_last_desc = StringFormat("%s %s %.2fL @%.*f SL:%.*f%s",
                                 mod_label, (dir==1?"BUY":"SELL"), lots, digits, entry_px, digits, sl_px,
                                 (fixed_rr > 0.0 ? StringFormat(" TP:%.*f", digits, tp_px) : ""));
      Print("[UP12] OPEN ", g_last_desc, " [", cmt, "]");
      return true;
   }
   Print("[UP12] FAILED ", mod_label, " ret=", g_trade.ResultRetcode(), " ", g_trade.ResultRetcodeDescription());
   return false;
}

void EvaluateTFBar(TFState &st, const BarLite &c, bool allow_trade)
{
   UpdateATR(st, c);
   PushWindowBar(st, c);

   // Trail open positions belonging to this TF
   UpdateTrailing(st.mod_id, st.atr14);
   if(st.ctrl_mod_id == 5) UpdateTrailing(5, st.atr14);

   double atr100 = GetATR100Mean(st);
   bool ready = (st.atr_hist_len >= ATR_MEAN_WIN && st.atr14 > 0.0 && atr100 > 0.0);

   if(st.mod_id == 3)
   {
      int d = UTCDay(c.time_utc);
      if(g_pd_day < 0 || d > g_pd_day)
      {
         if(g_pd_day >= 0 && g_day_hi > g_day_lo)
         {
            g_pdh = g_day_hi; g_pdl = g_day_lo; g_has_pd = true;
         }
         g_pd_day = d; g_day_hi = c.high; g_day_lo = c.low;
      }
      else
      {
         if(c.high > g_day_hi) g_day_hi = c.high;
         if(c.low  < g_day_lo) g_day_lo = c.low;
      }
   }

   // Update Control state machine before entry checks (exact parity with unified_pac.py)
   if(st.ctrl_mod_id > 0)
      StepControlsBeforeEntry(st, c);

   if(allow_trade && ready)
   {
      int hr = UTCHour(c.time_utc);
      bool common_ok = ((c.high - c.low) <= InpFreightATRMult * st.atr14 &&
                        (st.atr14 / atr100) < InpATRShockRatioMax &&
                        g_h4_er20 >= InpH4ERMin);
      bool allow_buy  = g_d1_bull && g_h4_bull;
      bool allow_sell = g_d1_bear && g_h4_bear;
      double spread = SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID);

      bool fired_ctrl_buy  = false;
      bool fired_ctrl_sell = false;

      // Priority 1: RBR/DBD Control E3 (M15_CTRL RR=2.0, M30_CTRL Trail 3.0x)
      if(common_ok && st.ctrl_mod_id > 0 && hr >= InpCtrlSessStartUTC && hr <= InpCtrlSessEndUTC)
      {
         bool ctrl_on = (st.ctrl_mod_id == 4) ? InpEnableM15Ctrl : InpEnableM30Ctrl;
         double ctrl_rr = (st.ctrl_mod_id == 4) ? InpM15CtrlRR : 0.0;
         string ctrl_lbl = (st.ctrl_mod_id == 4) ? "M15_CTRL" : "M30_CTRL";
         if(ctrl_on)
         {
            for(int i = 0; i < st.ctrl_cnt; i++)
            {
               if(!st.ctrls[i].active || st.ctrls[i].used) continue;
               if(st.ctrls[i].last_touch_bar != c.bar_idx) continue;
               if(st.ctrls[i].physical_touch > InpCtrlMaxTouch) continue;
               if((c.bar_idx - st.ctrls[i].birth_bar) > InpMaxControlAgeBars) continue;

               double prox = st.ctrls[i].proximal;
               double dist = st.ctrls[i].distal;
               if(st.ctrls[i].is_rbr && allow_buy && !fired_ctrl_buy && c.bar_idx >= st.cd_cbuy_bar &&
                  c.low <= prox && c.close > prox && c.close > c.open &&
                  (!InpCtrlUseWickFilter || WickFavRatio(c, 1) >= InpMinWickFav))
               {
                  double sl = MathMin(MathMin(dist, c.low) - 0.20 * st.atr14, c.close - InpCtrlSLATR * st.atr14);
                  bool mark_u = false;
                  OpenOrderMod(st.ctrl_mod_id, ctrl_lbl, st.bar_cnt, st.atr14, 1, sl, ctrl_rr, mark_u);
                  if(mark_u) { st.ctrls[i].used = true; fired_ctrl_buy = true; }
               }
               else if(!st.ctrls[i].is_rbr && allow_sell && !fired_ctrl_sell && c.bar_idx >= st.cd_csell_bar &&
                       c.high >= prox && c.close < prox && c.close < c.open &&
                       (!InpCtrlUseWickFilter || WickFavRatio(c, -1) >= InpMinWickFav))
               {
                  double sl = MathMax(MathMax(dist, c.high) + spread + 0.20 * st.atr14, c.close + spread + InpCtrlSLATR * st.atr14);
                  bool mark_u = false;
                  OpenOrderMod(st.ctrl_mod_id, ctrl_lbl, st.bar_cnt, st.atr14, -1, sl, ctrl_rr, mark_u);
                  if(mark_u) { st.ctrls[i].used = true; fired_ctrl_sell = true; }
               }
            }
         }
      }

      // Priority 2: PIVOT Sweep-Reclaim / H1 PDHL (Control > Pivot dedup on same bar & dir)
      if(common_ok && hr >= InpSessionStartUTC && hr <= InpSessionEndUTC)
      {
         if(st.mod_id == 1 || st.mod_id == 2)
         {
            bool piv_on = (st.mod_id == 1) ? InpEnableM15Piv : InpEnableM30Piv;
            if(piv_on)
            {
               for(int i = 0; i < st.piv_cnt; i++)
               {
                  if(!st.pivs[i].active || st.pivs[i].swept) continue;
                  if((c.bar_idx - st.pivs[i].c0_bar) > InpMaxPivotAgeBars) continue;
                  double p = st.pivs[i].price;
                  if(!st.pivs[i].is_high && allow_buy && !fired_ctrl_buy && c.bar_idx >= st.cd_buy_bar &&
                     c.low < p && c.close > p && c.close > c.open &&
                     (p - c.low) <= InpMaxPivSweepATR * st.atr14 &&
                     WickFavRatio(c, 1) >= InpMinWickFav)
                  {
                     double sl = MathMin(c.low - 0.30 * st.atr14, c.close - InpPivSLATR * st.atr14);
                     bool mark_sw = false;
                     OpenOrderMod(st.mod_id, st.label, st.bar_cnt, st.atr14, 1, sl, 0.0, mark_sw);
                     if(mark_sw) st.pivs[i].swept = true;
                     break;
                  }
                  if(st.pivs[i].is_high && allow_sell && !fired_ctrl_sell && c.bar_idx >= st.cd_sell_bar &&
                     c.high > p && c.close < p && c.close < c.open &&
                     (c.high - p) <= InpMaxPivSweepATR * st.atr14 &&
                     WickFavRatio(c, -1) >= InpMinWickFav)
                  {
                     double sl = MathMax(c.high + spread + 0.30 * st.atr14, c.close + spread + InpPivSLATR * st.atr14);
                     bool mark_sw = false;
                     OpenOrderMod(st.mod_id, st.label, st.bar_cnt, st.atr14, -1, sl, 0.0, mark_sw);
                     if(mark_sw) st.pivs[i].swept = true;
                     break;
                  }
               }
            }
         }
         else if(st.mod_id == 3 && InpEnableH1PDHL && g_has_pd)
         {
            bool dummy = false;
            if(allow_buy && c.bar_idx >= st.cd_buy_bar &&
               c.low < g_pdl && c.close > g_pdl && c.close > c.open &&
               WickFavRatio(c, 1) >= InpMinWickFav)
            {
               double sl = MathMin(c.low - 0.30 * st.atr14, c.close - InpPivSLATR * st.atr14);
               OpenOrderMod(3, "H1_PDHL", st.bar_cnt, st.atr14, 1, sl, 0.0, dummy);
            }
            else if(allow_sell && c.bar_idx >= st.cd_sell_bar &&
                    c.high > g_pdh && c.close < g_pdh && c.close < c.open &&
                    WickFavRatio(c, -1) >= InpMinWickFav)
            {
               double sl = MathMax(c.high + spread + 0.30 * st.atr14, c.close + spread + InpPivSLATR * st.atr14);
               OpenOrderMod(3, "H1_PDHL", st.bar_cnt, st.atr14, -1, sl, 0.0, dummy);
            }
         }
      }
   }

   // Detect new Controls & update/add Pivots strictly at bar close (matches unified_pac.py)
   if(st.ctrl_mod_id > 0)
      DetectAndAddControl(st, c);
   if(st.mod_id == 1 || st.mod_id == 2)
   {
      UpdatePivotIntactness(st, c);
      DetectAndAddPivots(st, c);
   }
}

void InitTF(TFState &st, ENUM_TIMEFRAMES tf, string label, int mod_id, int ctrl_mod_id)
{
   st.tf = tf; st.label = label; st.mod_id = mod_id; st.ctrl_mod_id = ctrl_mod_id;
   st.last_srv = 0; st.bar_cnt = 0;
   st.atr14 = 0.0; st.prev_close = 0.0; st.atr_seed_cnt = 0; st.atr_seed_sum = 0.0;
   st.atr_hist_len = 0; st.atr_hist_pos = 0;
   st.win_len = 0; st.piv_cnt = 0; st.ctrl_cnt = 0;
   st.cd_buy_bar = -999; st.cd_sell_bar = -999;
   st.cd_cbuy_bar = -999; st.cd_csell_bar = -999;
   for(int i = 0; i < MAX_PIVOTS; i++) { st.pivs[i].active = false; st.pivs[i].swept = false; }
   for(int i = 0; i < MAX_CTRLS;  i++) { st.ctrls[i].active = false; st.ctrls[i].used = false; }

   MqlRates rates[];
   ArraySetAsSeries(rates, false);
   int copied = CopyRates(_Symbol, tf, 1, 220, rates);
   for(int i = 0; i < copied; i++)
   {
      BarLite b;
      b.time_utc = ToUTC(rates[i].time);
      b.bar_idx  = st.bar_cnt++;
      b.open     = rates[i].open;
      b.high     = rates[i].high;
      b.low      = rates[i].low;
      b.close    = rates[i].close;
      b.atr14    = 0.0;
      EvaluateTFBar(st, b, false);
      st.last_srv = rates[i].time;
   }
}

void OnTradeTransaction(const MqlTradeTransaction &trans, const MqlTradeRequest &req, const MqlTradeResult &res)
{
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;
   if(!HistoryDealSelect(trans.deal)) return;
   if((ulong)HistoryDealGetInteger(trans.deal, DEAL_MAGIC) != InpMagic) return;
   if(HistoryDealGetInteger(trans.deal, DEAL_ENTRY) != DEAL_ENTRY_OUT) return;

   double net_pnl = HistoryDealGetDouble(trans.deal, DEAL_PROFIT)
                  + HistoryDealGetDouble(trans.deal, DEAL_SWAP)
                  + HistoryDealGetDouble(trans.deal, DEAL_COMMISSION);
   ulong  pos_id  = (ulong)HistoryDealGetInteger(trans.deal, DEAL_POSITION_ID);
   long   dtype   = HistoryDealGetInteger(trans.deal, DEAL_TYPE);
   int    dir     = (dtype == DEAL_TYPE_SELL) ? 1 : -1;

   int mod_id = 0;
   int slot = FindTicketMeta(pos_id);
   if(slot >= 0)
   {
      mod_id = g_tmeta[slot].mod_id;
      dir    = g_tmeta[slot].dir;
      g_tmeta[slot].pos_id = 0;
   }
   else
   {
      string cmt = HistoryDealGetString(trans.deal, DEAL_COMMENT);
      if(StringFind(cmt, "UP12_M1_") == 0) mod_id = 1;
      else if(StringFind(cmt, "UP12_M2_") == 0) mod_id = 2;
      else if(StringFind(cmt, "UP12_M3_") == 0) mod_id = 3;
      else if(StringFind(cmt, "UP12_M4_") == 0) mod_id = 4;
      else if(StringFind(cmt, "UP12_M5_") == 0) mod_id = 5;
   }

   if(net_pnl < 0.0 && mod_id > 0)
   {
      if(mod_id == 1)      { if(dir == 1) g_m15.cd_buy_bar  = g_m15.bar_cnt + InpCooldownBarsSL; else g_m15.cd_sell_bar  = g_m15.bar_cnt + InpCooldownBarsSL; }
      else if(mod_id == 2) { if(dir == 1) g_m30.cd_buy_bar  = g_m30.bar_cnt + InpCooldownBarsSL; else g_m30.cd_sell_bar  = g_m30.bar_cnt + InpCooldownBarsSL; }
      else if(mod_id == 3) { if(dir == 1) g_h1.cd_buy_bar   = g_h1.bar_cnt  + InpCooldownBarsSL; else g_h1.cd_sell_bar   = g_h1.bar_cnt  + InpCooldownBarsSL; }
      else if(mod_id == 4) { if(dir == 1) g_m15.cd_cbuy_bar = g_m15.bar_cnt + InpCooldownBarsSL; else g_m15.cd_csell_bar = g_m15.bar_cnt + InpCooldownBarsSL; }
      else if(mod_id == 5) { if(dir == 1) g_m30.cd_cbuy_bar = g_m30.bar_cnt + InpCooldownBarsSL; else g_m30.cd_csell_bar = g_m30.bar_cnt + InpCooldownBarsSL; }
   }
}

void StepTFIfNew(TFState &st)
{
   datetime srv = iTime(_Symbol, st.tf, 1);
   if(srv <= 0 || srv == st.last_srv) return;
   st.last_srv = srv;
   MqlRates r[1];
   if(CopyRates(_Symbol, st.tf, 1, 1, r) != 1) return;
   BarLite b;
   b.time_utc = ToUTC(r[0].time);
   b.bar_idx  = st.bar_cnt++;
   b.open     = r[0].open;
   b.high     = r[0].high;
   b.low      = r[0].low;
   b.close    = r[0].close;
   b.atr14    = 0.0;
   EvaluateTFBar(st, b, true);
}

void UpdateHUD()
{
   if(!InpShowHUD) return;
   string macro_s = (g_d1_bull && g_h4_bull) ? "BULL" : ((g_d1_bear && g_h4_bear) ? "BEAR" : "WAIT");
   Comment(StringFormat(
      "=== UnifiedPAC HTF v1.2 (%s | Magic %I64u) ===\n"
      "Wick>=%.2f(PIV) Trail=%.2fx | CTRL: M15=%s(RR%.1f) M30=%s\n"
      "Macro D1+H4: %s | H4 ER20: %.3f (min %.2f)\n"
      "M15 Piv:%d Ctrl:%d | M30 Piv:%d Ctrl:%d | H1 PDH:%.2f PDL:%.2f\n"
      "Open B:%d S:%d | Orders:%d (Ctrl:%d) | Last:%s",
      _Symbol, InpMagic,
      InpMinWickFav, InpTrailATRMult,
      (InpEnableM15Ctrl ? "ON" : "OFF"), InpM15CtrlRR, (InpEnableM30Ctrl ? "ON" : "OFF"),
      macro_s, g_h4_er20, InpH4ERMin,
      g_m15.piv_cnt, g_m15.ctrl_cnt, g_m30.piv_cnt, g_m30.ctrl_cnt, g_pdh, g_pdl,
      CountOpenDir(1), CountOpenDir(-1), g_stat_orders, g_stat_ctrl, g_last_desc
   ));
}

int OnInit()
{
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpSlippagePoints);
   g_trade.SetTypeFillingBySymbol(_Symbol);
   for(int i = 0; i < MAX_TMETA; i++) g_tmeta[i].pos_id = 0;

   g_h4_ema_handle = iMA(_Symbol, PERIOD_H4, InpH4EMAPeriod, 0, MODE_EMA, PRICE_CLOSE);
   g_d1_ema_handle = iMA(_Symbol, PERIOD_D1, InpD1EMAPeriod, 0, MODE_EMA, PRICE_CLOSE);
   if(g_h4_ema_handle == INVALID_HANDLE || g_d1_ema_handle == INVALID_HANDLE)
      return INIT_FAILED;

   InitTF(g_m15, PERIOD_M15, "M15_PIV", 1, 4);
   InitTF(g_m30, PERIOD_M30, "M30_PIV", 2, 5);
   InitTF(g_h1,  PERIOD_H1,  "H1_PDHL", 3, 0);
   UpdateMacroRegime();

   Print("[UP12] Initialized on ", _Symbol,
         " | Wick>=", DoubleToString(InpMinWickFav, 2),
         " Trail=", DoubleToString(InpTrailATRMult, 2),
         " M15C=", (InpEnableM15Ctrl ? "ON" : "OFF"), "(RR", DoubleToString(InpM15CtrlRR, 1), ")",
         " M30C=", (InpEnableM30Ctrl ? "ON" : "OFF"),
         " EUDST=", (InpUseEUDST ? "ON" : "OFF"),
         " | Magic=", InpMagic);
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   if(g_h4_ema_handle != INVALID_HANDLE) IndicatorRelease(g_h4_ema_handle);
   if(g_d1_ema_handle != INVALID_HANDLE) IndicatorRelease(g_d1_ema_handle);
   if(InpShowHUD) Comment("");
}

void OnTick()
{
   UpdateMacroRegime();
   StepTFIfNew(g_m15);
   StepTFIfNew(g_m30);
   StepTFIfNew(g_h1);
   UpdateHUD();
}
//+------------------------------------------------------------------+
