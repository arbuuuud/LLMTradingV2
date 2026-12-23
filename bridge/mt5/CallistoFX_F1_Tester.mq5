//+------------------------------------------------------------------+
//|                                         CallistoFX_F1_Tester.mq5 |
//|   CallistoFX + CiSD + Fadli RBR/DBD Strategy Tester EA (F1)      |
//|                       LLMTradingV2 Autonomous Architecture       |
//+------------------------------------------------------------------+
#property copyright "LLMTradingV2"
#property link      "https://github.com/arbuuuud/LLMTradingV2"
#property version   "1.00"
#property description "CallistoFX Champion F1_SESS_08_16 Standalone Strategy Tester EA: Real MT5 Order Execution (Market, ATR-Gated SL, FIXED_3R TP, magic=2002)"

#include <Trade\Trade.mqh>
#include <Trade\PositionInfo.mqh>

//--- Enums
enum ENUM_CFX_BIAS
{
   CFX_NEUTRAL = 0,
   CFX_BULLISH = 1,
   CFX_BEARISH = -1
};

enum ENUM_CFX_EVENT
{
   CFX_EV_NONE       = 0,
   CFX_EV_BOS_BULL   = 1,
   CFX_EV_BOS_BEAR   = 2,
   CFX_EV_CHOCH_BULL = 3,
   CFX_EV_CHOCH_BEAR = 4
};

enum ENUM_CFX_ZONE_KIND
{
   CFX_ZONE_OB   = 0,
   CFX_ZONE_FVG  = 1,
   CFX_ZONE_IFVG = 2
};

//--- Inputs
input group "=== Execution & Risk (Frozen F1_SESS_08_16) ==="
input double InpRiskPct           = 0.50;   // Risk Per Trade (% Equity)
input ulong  InpMagic             = 2002;   // CallistoFX Magic Number (Isolated from 2001)
input int    InpBrokerUTCOffset   = 2;      // Broker Server UTC Offset (Hours, e.g. 2=Winter/3=Summer EET)
input bool   InpUseAutoUTCOffset  = false;  // Auto UTC Offset (Live Only; keep false in Strategy Tester!)
input double InpTPRMultiple       = 3.0;    // Fixed Take Profit R-Multiple (3.0 = F1 Champion)
input double InpSLATRMult         = 0.35;   // SL Buffer x M15 ATR(14) Beyond Sweep Wick
input double InpMinSLBufferPt     = 0.50;   // Min Broker SL Buffer (Price Units, RETROSPEKTIF)
input double InpMinSpreadMult     = 3.50;   // Min Risk >= X * Spread
input double InpMinM5ATRMult      = 0.60;   // Min Risk >= X * M5 ATR(14)
input double InpMinRiskAbs        = 1.00;   // Min Absolute Risk (Price Units)
input double InpDailyMaxLossPct   = -1.0;   // Daily Circuit Breaker (% Balance, -1.0 = halt at -1%)
input int    InpMaxConcurrent     = 1;      // Max Concurrent CallistoFX Positions
input int    InpCooldownMin       = 30;     // Cooldown Between Signals (Minutes)

input group "=== Session & Structure Settings ==="
input int    InpAsiaStartUTC      = 0;      // Asian Range Start Hour (UTC, inclusive)
input int    InpAsiaEndUTC        = 7;      // Asian Range End Hour (UTC, exclusive -> 00:00..06:59)
input int    InpSessionStartUTC   = 8;      // Execution Gate Start Hour (UTC, inclusive)
input int    InpSessionEndUTC     = 16;     // Execution Gate End Hour (UTC, inclusive -> 08:00..16:59)
input int    InpMinAsiaBars       = 60;     // Min M1 Bars to Lock Asian Range
input int    InpMaxSweepMin       = 90;     // Max Sweep->Reclaim->Trigger Window (Minutes)
input int    InpSwingLeftRight    = 2;      // Swing Fractal Left/Right Bars
input int    InpMaxChochBars      = 18;     // M5 CHoCH/BOS Recency Window (M5 Bars)
input double InpMinBodyRatio      = 0.55;   // Engulfing OB Min Body Ratio
input double InpMinFVGPts         = 0.15;   // Min FVG Gap Size (Price Units)
input double InpZoneOverlapTol    = 0.25;   // Zone Overlap Tolerance (Price Units)

input group "=== Fadli RBR/DBD Confluence ==="
input int    InpMinFadliCount     = 1;      // Min Overlapping Fadli RBR/DBD Zones (1 = F1 Champion)
input double InpFadliLegATR       = 1.20;   // Min Leg-Out Span / ATR(14)
input double InpFadliLegBaseMult  = 1.20;   // Min Leg-Out Span / Base Height
input double InpFadliBaseMaxATR   = 1.50;   // Max Base Height / ATR(14)

input group "=== Visuals & HUD ==="
input bool   InpShowHUD           = true;   // Show Compact HUD via Comment()
input bool   InpDrawAsiaBox       = true;   // Draw Asian Range Box (Visual Mode)
input bool   InpDrawSignalZones   = true;   // Draw Entry Signal Arrows & Zone Rects
input int    InpSlippagePoints    = 30;     // Max Deviation (Broker Points)

//--- Structs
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

struct TFStructState
{
   int            left;
   int            right;
   BarLite        buf[7];
   int            buf_len;
   bool           has_sh;
   double         last_sh_px;
   int            last_sh_bar;
   bool           has_sl;
   double         last_sl_px;
   int            last_sl_bar;
   int            sh_broken_bar;
   int            sl_broken_bar;
   ENUM_CFX_BIAS  bias;
   ENUM_CFX_EVENT last_ev;
   int            last_ev_bar;
   double         rng_lo;
   double         rng_hi;
   double         eq;
};

struct SMCZone
{
   bool               active;
   ENUM_CFX_ZONE_KIND kind;
   int                dir;      // 1 = BUY, -1 = SELL
   double             lo;
   double             hi;
   int                created_bar;
   bool               mitigated;
   bool               inverted;
};

struct FadliZone
{
   bool   active;
   int    dir;      // 1 = RBR (BUY), -1 = DBD (SELL)
   int    tf_min;
   double lo;
   double hi;
   int    created_bar;
};

//--- Globals
CTrade        g_trade;
CPositionInfo g_pos;

// Tracked closed bar timestamps for causal updates
datetime g_last_m1_srv    = 0;
datetime g_last_m5_srv    = 0;
datetime g_last_m15_srv   = 0;
datetime g_last_h1_srv    = 0;
datetime g_last_h4_srv    = 0;
bool     g_pending_m5_ev  = false;
BarLite  g_last_closed_m5;

// Bar counters (causal, monotonic)
int g_m1_cnt  = 0;
int g_m5_cnt  = 0;
int g_m15_cnt = 0;
int g_h1_cnt  = 0;
int g_h4_cnt  = 0;

// Wilder ATR14 states (strictly closed bars)
double g_atr_m5  = 0.0, g_prev_c_m5  = 0.0; int g_atr_seed_m5  = 0; double g_atr_sum_m5  = 0.0;
double g_atr_m15 = 0.0, g_prev_c_m15 = 0.0; int g_atr_seed_m15 = 0; double g_atr_sum_m15 = 0.0;
double g_atr_m1  = 0.0, g_prev_c_m1  = 0.0; int g_atr_seed_m1  = 0; double g_atr_sum_m1  = 0.0;

// Structure trackers
TFStructState g_st_h4, g_st_h1, g_st_m15, g_st_m5;

// SMC FVG/IFVG/OB pools
#define MAX_SMC_ZONES 48
SMCZone g_smc_m15[MAX_SMC_ZONES];
SMCZone g_smc_m5[MAX_SMC_ZONES];
BarLite g_hist_m15[4]; int g_hist_m15_len = 0;
BarLite g_hist_m5[4];  int g_hist_m5_len  = 0;

// Fadli RBR/DBD pool across M1, M5, M15
#define MAX_FADLI_ZONES 96
FadliZone g_fadli[MAX_FADLI_ZONES];
BarLite g_fb_m1[8];  int g_fb_m1_len  = 0;
BarLite g_fb_m5[8];  int g_fb_m5_len  = 0;
BarLite g_fb_m15[8]; int g_fb_m15_len = 0;

// CiSD M5 history buffer
#define MAX_CISD_BARS 24
BarLite g_cisd_m5[MAX_CISD_BARS];
int     g_cisd_m5_len = 0;
int     g_fired_bull_run[64]; int g_fired_bull_cnt = 0;
int     g_fired_bear_run[64]; int g_fired_bear_cnt = 0;

// Asian range state (UTC day)
int      g_asia_day       = -1;
bool     g_asia_locked    = false;
int      g_asia_bars      = 0;
double   g_asia_lo        = 0.0;
double   g_asia_hi        = 0.0;
datetime g_asia_start_srv = 0;
bool     g_swept_lo       = false;
bool     g_swept_hi       = false;
bool     g_recl_lo        = false;
bool     g_recl_hi        = false;
double   g_swp_lo_ext     = 0.0;
double   g_swp_hi_ext     = 0.0;
int      g_swp_lo_bar     = -1000000;
int      g_swp_hi_bar     = -1000000;

// Daily circuit breaker & cooldown
int      g_cb_day           = -1;
double   g_day_start_bal    = 0.0;
datetime g_last_signal_utc  = 0;

// Stats for HUD
int      g_stat_signals     = 0;
int      g_stat_orders      = 0;
string   g_last_sig_desc    = "NONE";
string   g_prefix           = "CFX1_";

//--- Helpers
int GetUTCOffsetSec()
{
   if(InpUseAutoUTCOffset && !MQLInfoInteger(MQL_TESTER))
      return (int)(TimeTradeServer() - TimeGMT());
   return InpBrokerUTCOffset * 3600;
}

datetime ToUTC(datetime srv_ts)
{
   return srv_ts - GetUTCOffsetSec();
}

int UTCDay(datetime utc_ts)
{
   return (int)((long)utc_ts / 86400);
}

int UTCHour(datetime utc_ts)
{
   return (int)(((long)utc_ts % 86400) / 3600);
}

void UpdateATR(const BarLite &b, double &atr, double &prev_c, int &seed_cnt, double &seed_sum)
{
   double tr = (prev_c <= 0.0)
               ? MathMax(0.0, b.high - b.low)
               : MathMax(b.high - b.low, MathMax(MathAbs(b.high - prev_c), MathAbs(b.low - prev_c)));
   prev_c = b.close;
   if(seed_cnt < 14)
   {
      seed_sum += tr;
      seed_cnt++;
      if(seed_cnt == 14)
         atr = seed_sum / 14.0;
      else
         atr = seed_sum / (double)seed_cnt;
   }
   else
   {
      atr = (atr * 13.0 + tr) / 14.0;
   }
}

void InitStructState(TFStructState &st, int lr)
{
   st.left          = MathMax(1, MathMin(3, lr));
   st.right         = st.left;
   st.buf_len       = 0;
   st.has_sh        = false;
   st.last_sh_px    = 0.0;
   st.last_sh_bar   = -1;
   st.has_sl        = false;
   st.last_sl_px    = 0.0;
   st.last_sl_bar   = -1;
   st.sh_broken_bar = -1;
   st.sl_broken_bar = -1;
   st.bias          = CFX_NEUTRAL;
   st.last_ev       = CFX_EV_NONE;
   st.last_ev_bar   = -1;
   st.rng_lo        = 0.0;
   st.rng_hi        = 0.0;
   st.eq            = 0.0;
}

void PushStructBar(TFStructState &st, const BarLite &b)
{
   int win = st.left + st.right + 1;
   if(st.buf_len < win)
   {
      st.buf[st.buf_len] = b;
      st.buf_len++;
   }
   else
   {
      for(int k = 0; k < win - 1; k++)
         st.buf[k] = st.buf[k + 1];
      st.buf[win - 1] = b;
   }

   if(st.buf_len == win)
   {
      BarLite cand = st.buf[st.left];
      bool is_sh = true;
      bool is_sl = true;
      for(int k = 0; k < win; k++)
      {
         if(k == st.left) continue;
         if(cand.high <= st.buf[k].high) is_sh = false;
         if(cand.low  >= st.buf[k].low)  is_sl = false;
      }
      if(is_sh)
      {
         st.has_sh      = true;
         st.last_sh_px  = cand.high;
         st.last_sh_bar = cand.bar_idx;
      }
      if(is_sl)
      {
         st.has_sl      = true;
         st.last_sl_px  = cand.low;
         st.last_sl_bar = cand.bar_idx;
      }
   }

   // Strictly body-close BOS / CHoCH
   if(st.has_sh && st.last_sh_bar != st.sh_broken_bar && b.close > st.last_sh_px)
   {
      st.last_ev       = (st.bias == CFX_BULLISH) ? CFX_EV_BOS_BULL : CFX_EV_CHOCH_BULL;
      st.bias          = CFX_BULLISH;
      st.last_ev_bar   = b.bar_idx;
      st.sh_broken_bar = st.last_sh_bar;
   }
   if(st.has_sl && st.last_sl_bar != st.sl_broken_bar && b.close < st.last_sl_px)
   {
      st.last_ev       = (st.bias == CFX_BEARISH) ? CFX_EV_BOS_BEAR : CFX_EV_CHOCH_BEAR;
      st.bias          = CFX_BEARISH;
      st.last_ev_bar   = b.bar_idx;
      st.sl_broken_bar = st.last_sl_bar;
   }

   if(st.has_sh && st.has_sl && st.last_sh_px > st.last_sl_px)
   {
      st.rng_lo = st.last_sl_px;
      st.rng_hi = st.last_sh_px;
      st.eq     = 0.5 * (st.rng_lo + st.rng_hi);
   }
}

void GetHTFBias(ENUM_CFX_BIAS &out_bias, int &out_bull, int &out_bear, double &out_eq)
{
   out_bull = 0; out_bear = 0;
   if(g_st_h4.bias  == CFX_BULLISH) out_bull++; else if(g_st_h4.bias  == CFX_BEARISH) out_bear++;
   if(g_st_h1.bias  == CFX_BULLISH) out_bull++; else if(g_st_h1.bias  == CFX_BEARISH) out_bear++;
   if(g_st_m15.bias == CFX_BULLISH) out_bull++; else if(g_st_m15.bias == CFX_BEARISH) out_bear++;

   if(out_bull >= 2)      out_bias = CFX_BULLISH;
   else if(out_bear >= 2) out_bias = CFX_BEARISH;
   else                   out_bias = CFX_NEUTRAL;

   if(g_st_h1.rng_hi > g_st_h1.rng_lo)       out_eq = g_st_h1.eq;
   else if(g_st_h4.rng_hi > g_st_h4.rng_lo)  out_eq = g_st_h4.eq;
   else if(g_st_m15.rng_hi > g_st_m15.rng_lo)out_eq = g_st_m15.eq;
   else                                       out_eq = 0.0;
}

void AddSMCZone(SMCZone &pool[], const SMCZone &z)
{
   int slot = -1;
   int oldest_bar = 2147483647;
   int oldest_idx = 0;
   for(int i = 0; i < MAX_SMC_ZONES; i++)
   {
      if(!pool[i].active) { slot = i; break; }
      if(pool[i].created_bar < oldest_bar) { oldest_bar = pool[i].created_bar; oldest_idx = i; }
   }
   if(slot < 0) slot = oldest_idx;
   pool[slot] = z;
   pool[slot].active = true;
}

void UpdateSMC(SMCZone &pool[], BarLite &hist[], int &hist_len, const BarLite &b)
{
   // 1. Update existing active zones & flip violated FVGs -> IFVG
   for(int i = 0; i < MAX_SMC_ZONES; i++)
   {
      if(!pool[i].active) continue;
      if(pool[i].dir == 1)
      {
         if(b.close < pool[i].lo)
         {
            if(pool[i].kind == CFX_ZONE_FVG && !pool[i].inverted)
            {
               SMCZone ifvg;
               ifvg.active      = true;
               ifvg.kind        = CFX_ZONE_IFVG;
               ifvg.dir         = -1;
               ifvg.lo          = pool[i].lo;
               ifvg.hi          = pool[i].hi;
               ifvg.created_bar = b.bar_idx;
               ifvg.mitigated   = false;
               ifvg.inverted    = true;
               pool[i].active   = false;
               AddSMCZone(pool, ifvg);
               continue;
            }
            pool[i].active = false;
            continue;
         }
         if(b.low <= pool[i].hi && b.bar_idx > pool[i].created_bar)
            pool[i].mitigated = true;
      }
      else
      {
         if(b.close > pool[i].hi)
         {
            if(pool[i].kind == CFX_ZONE_FVG && !pool[i].inverted)
            {
               SMCZone ifvg;
               ifvg.active      = true;
               ifvg.kind        = CFX_ZONE_IFVG;
               ifvg.dir         = 1;
               ifvg.lo          = pool[i].lo;
               ifvg.hi          = pool[i].hi;
               ifvg.created_bar = b.bar_idx;
               ifvg.mitigated   = false;
               ifvg.inverted    = true;
               pool[i].active   = false;
               AddSMCZone(pool, ifvg);
               continue;
            }
            pool[i].active = false;
            continue;
         }
         if(b.high >= pool[i].lo && b.bar_idx > pool[i].created_bar)
            pool[i].mitigated = true;
      }
   }

   // 2. Push bar to 4-bar history
   if(hist_len < 4)
   {
      hist[hist_len] = b;
      hist_len++;
   }
   else
   {
      hist[0] = hist[1]; hist[1] = hist[2]; hist[2] = hist[3]; hist[3] = b;
   }
   if(hist_len < 3) return;

   BarLite c2 = hist[hist_len - 3];
   BarLite c1 = hist[hist_len - 2];
   BarLite c0 = hist[hist_len - 1];

   // 3. Detect 3-bar FVG
   if((c0.low - c2.high) >= InpMinFVGPts)
   {
      SMCZone z; z.active = true; z.kind = CFX_ZONE_FVG; z.dir = 1;
      z.lo = c2.high; z.hi = c0.low; z.created_bar = c0.bar_idx; z.mitigated = false; z.inverted = false;
      AddSMCZone(pool, z);
   }
   else if((c2.low - c0.high) >= InpMinFVGPts)
   {
      SMCZone z; z.active = true; z.kind = CFX_ZONE_FVG; z.dir = -1;
      z.lo = c0.high; z.hi = c2.low; z.created_bar = c0.bar_idx; z.mitigated = false; z.inverted = false;
      AddSMCZone(pool, z);
   }

   // 4. Detect displacement engulfing OB
   double rng = c1.high - c1.low;
   double ratio = (rng > 0.0) ? (MathAbs(c1.close - c1.open) / rng) : 0.0;
   if(ratio >= InpMinBodyRatio)
   {
      if(c2.close < c2.open && c1.close > c1.open && c1.close > c2.high)
      {
         SMCZone z; z.active = true; z.kind = CFX_ZONE_OB; z.dir = 1;
         z.lo = c2.low; z.hi = c2.high; z.created_bar = c0.bar_idx; z.mitigated = false; z.inverted = false;
         AddSMCZone(pool, z);
      }
      else if(c2.close > c2.open && c1.close < c1.open && c1.close < c2.low)
      {
         SMCZone z; z.active = true; z.kind = CFX_ZONE_OB; z.dir = -1;
         z.lo = c2.low; z.hi = c2.high; z.created_bar = c0.bar_idx; z.mitigated = false; z.inverted = false;
         AddSMCZone(pool, z);
      }
   }
}

void AddFadliZone(int dir, int tf_min, double lo, double hi, int created_bar)
{
   int slot = -1;
   int oldest_bar = 2147483647;
   int oldest_idx = 0;
   for(int i = 0; i < MAX_FADLI_ZONES; i++)
   {
      if(!g_fadli[i].active) { slot = i; break; }
      if(g_fadli[i].created_bar < oldest_bar) { oldest_bar = g_fadli[i].created_bar; oldest_idx = i; }
   }
   if(slot < 0) slot = oldest_idx;
   g_fadli[slot].active      = true;
   g_fadli[slot].dir         = dir;
   g_fadli[slot].tf_min      = tf_min;
   g_fadli[slot].lo          = lo;
   g_fadli[slot].hi          = hi;
   g_fadli[slot].created_bar = created_bar;
}

void UpdateFadli(BarLite &buf[], int &len, int tf_min, const BarLite &b, double atr)
{
   // Expire zones broken cleanly by close beyond distal
   for(int i = 0; i < MAX_FADLI_ZONES; i++)
   {
      if(!g_fadli[i].active || g_fadli[i].tf_min != tf_min) continue;
      if(g_fadli[i].dir == 1 && b.close < g_fadli[i].lo) g_fadli[i].active = false;
      if(g_fadli[i].dir == -1 && b.close > g_fadli[i].hi) g_fadli[i].active = false;
   }

   if(len < 8)
   {
      buf[len] = b;
      len++;
   }
   else
   {
      for(int k = 0; k < 7; k++) buf[k] = buf[k + 1];
      buf[7] = b;
   }
   if(len < 3 || atr <= 0.0) return;

   // Causal RBR / DBD check: leg_in [len-3], base [len-2], leg_out [len-1]
   BarLite lin  = buf[len - 3];
   BarLite base = buf[len - 2];
   BarLite lout = buf[len - 1];

   double base_h = base.high - base.low;
   if(base_h <= 0.0 || base_h > InpFadliBaseMaxATR * atr) return;

   double lin_rng  = lin.high - lin.low;
   double lout_rng = lout.high - lout.low;
   double lout_br  = (lout_rng > 0.0) ? (MathAbs(lout.close - lout.open) / lout_rng) : 0.0;
   double lin_br   = (lin_rng > 0.0)  ? (MathAbs(lin.close  - lin.open)  / lin_rng)  : 0.0;
   if(lout_br < 0.50 || lin_br < 0.45) return;
   if(lout_rng < InpFadliLegATR * atr || lout_rng < InpFadliLegBaseMult * base_h) return;

   // RBR (Demand): bullish leg-in, small base, bullish leg-out closing above base.high
   if(lin.close > lin.open && lout.close > lout.open && lout.close > base.high)
      AddFadliZone(1, tf_min, base.low, base.high, b.bar_idx);
   // DBD (Supply): bearish leg-in, small base, bearish leg-out closing below base.low
   else if(lin.close < lin.open && lout.close < lout.open && lout.close < base.low)
      AddFadliZone(-1, tf_min, base.low, base.high, b.bar_idx);
}

void PushCiSDBar(const BarLite &b)
{
   if(g_cisd_m5_len < MAX_CISD_BARS)
   {
      g_cisd_m5[g_cisd_m5_len] = b;
      g_cisd_m5_len++;
   }
   else
   {
      for(int k = 0; k < MAX_CISD_BARS - 1; k++)
         g_cisd_m5[k] = g_cisd_m5[k + 1];
      g_cisd_m5[MAX_CISD_BARS - 1] = b;
   }
}

bool WasRunFired(const int &arr[], int cnt, int run_bar)
{
   for(int i = 0; i < cnt; i++)
      if(arr[i] == run_bar) return true;
   return false;
}

void MarkRunFired(int &arr[], int &cnt, int run_bar)
{
   if(cnt < 64)
   {
      arr[cnt] = run_bar;
      cnt++;
   }
   else
   {
      for(int i = 0; i < 63; i++) arr[i] = arr[i + 1];
      arr[63] = run_bar;
   }
}

bool CheckCiSD(int dir, double &out_level, double &out_ext)
{
   if(g_cisd_m5_len < 2) return false;
   BarLite latest = g_cisd_m5[g_cisd_m5_len - 1];
   int idx = g_cisd_m5_len - 2;

   if(dir == 1)
   {
      while(idx >= 0 && g_cisd_m5[idx].close >= g_cisd_m5[idx].open) idx--;
      if(idx < 0) return false;
      double ext = g_cisd_m5[idx].low;
      while(idx - 1 >= 0 && g_cisd_m5[idx - 1].close < g_cisd_m5[idx - 1].open)
      {
         idx--;
         if(g_cisd_m5[idx].low < ext) ext = g_cisd_m5[idx].low;
      }
      int run_start = g_cisd_m5[idx].bar_idx;
      double lvl = g_cisd_m5[idx].open;
      if(WasRunFired(g_fired_bull_run, g_fired_bull_cnt, run_start)) return false;
      if(latest.close > lvl && latest.close > latest.open)
      {
         MarkRunFired(g_fired_bull_run, g_fired_bull_cnt, run_start);
         out_level = lvl;
         out_ext   = ext;
         return true;
      }
   }
   else
   {
      while(idx >= 0 && g_cisd_m5[idx].close <= g_cisd_m5[idx].open) idx--;
      if(idx < 0) return false;
      double ext = g_cisd_m5[idx].high;
      while(idx - 1 >= 0 && g_cisd_m5[idx - 1].close > g_cisd_m5[idx - 1].open)
      {
         idx--;
         if(g_cisd_m5[idx].high > ext) ext = g_cisd_m5[idx].high;
      }
      int run_start = g_cisd_m5[idx].bar_idx;
      double lvl = g_cisd_m5[idx].open;
      if(WasRunFired(g_fired_bear_run, g_fired_bear_cnt, run_start)) return false;
      if(latest.close < lvl && latest.close < latest.open)
      {
         MarkRunFired(g_fired_bear_run, g_fired_bear_cnt, run_start);
         out_level = lvl;
         out_ext   = ext;
         return true;
      }
   }
   return false;
}

bool EvaluateZones(int dir, double probe_lo, double probe_hi, double eq_ref,
                   bool &has_ob, bool &has_fvg, bool &has_ifvg, int &fadli_cnt, bool &in_dp)
{
   double tol = InpZoneOverlapTol;
   double lo_b = MathMin(probe_lo, probe_hi) - tol;
   double hi_b = MathMax(probe_lo, probe_hi) + tol;
   double ref  = (dir == 1) ? probe_lo : probe_hi;

   if(eq_ref <= 0.0) in_dp = true;
   else if(dir == 1) in_dp = (ref <= eq_ref + tol);
   else              in_dp = (ref >= eq_ref - tol);

   has_ob = false; has_fvg = false; has_ifvg = false;
   for(int i = 0; i < MAX_SMC_ZONES; i++)
   {
      if(g_smc_m15[i].active && g_smc_m15[i].dir == dir && MathMax(g_smc_m15[i].lo, lo_b) <= MathMin(g_smc_m15[i].hi, hi_b))
      {
         if(g_smc_m15[i].kind == CFX_ZONE_OB)   has_ob   = true;
         if(g_smc_m15[i].kind == CFX_ZONE_FVG)  has_fvg  = true;
         if(g_smc_m15[i].kind == CFX_ZONE_IFVG) has_ifvg = true;
      }
      if(g_smc_m5[i].active && g_smc_m5[i].dir == dir && MathMax(g_smc_m5[i].lo, lo_b) <= MathMin(g_smc_m5[i].hi, hi_b))
      {
         if(g_smc_m5[i].kind == CFX_ZONE_OB)   has_ob   = true;
         if(g_smc_m5[i].kind == CFX_ZONE_FVG)  has_fvg  = true;
         if(g_smc_m5[i].kind == CFX_ZONE_IFVG) has_ifvg = true;
      }
   }

   fadli_cnt = 0;
   for(int i = 0; i < MAX_FADLI_ZONES; i++)
   {
      if(!g_fadli[i].active || g_fadli[i].dir != dir) continue;
      if(MathMax(g_fadli[i].lo, lo_b) <= MathMin(g_fadli[i].hi, hi_b))
         fadli_cnt++;
   }

   return (in_dp && (has_ob || has_fvg || has_ifvg) && (has_fvg || has_ifvg) && fadli_cnt >= InpMinFadliCount);
}

int CountOpenCallistoPositions()
{
   int cnt = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(g_pos.SelectByIndex(i))
      {
         if(g_pos.Symbol() == _Symbol && (ulong)g_pos.Magic() == InpMagic)
            cnt++;
      }
   }
   return cnt;
}

double CalcRiskLots(double entry_px, double sl_px)
{
   double risk_money = AccountInfoDouble(ACCOUNT_EQUITY) * (InpRiskPct / 100.0);
   double dist = MathAbs(entry_px - sl_px);
   if(risk_money <= 0.0 || dist <= 0.0) return 0.0;

   double tick_sz  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tick_val = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tick_val <= 0.0) tick_val = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   if(tick_sz <= 0.0 || tick_val <= 0.0) return SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);

   double loss_per_lot = (dist / tick_sz) * tick_val;
   if(loss_per_lot <= 0.0) return SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);

   double raw_lots = risk_money / loss_per_lot;
   double min_lot  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double max_lot  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double step     = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0.0) step = 0.01;

   double norm = MathFloor(raw_lots / step) * step;
   norm = MathMax(min_lot, MathMin(max_lot, norm));
   return NormalizeDouble(norm, 2);
}

string FormatComment(int dir, datetime utc_ts)
{
   MqlDateTime dt;
   TimeToStruct(utc_ts, dt);
   return StringFormat("CFX_F1_%s_%02d%02d%02d%02d", (dir == 1 ? "B" : "S"), dt.mon, dt.day, dt.hour, dt.min);
}

void DrawAsiaBox(datetime srv_end)
{
   if(!InpDrawAsiaBox || !g_asia_locked || g_asia_start_srv <= 0) return;
   string name = g_prefix + "ASIA_" + IntegerToString(g_asia_day);
   if(ObjectFind(0, name) < 0)
   {
      ObjectCreate(0, name, OBJ_RECTANGLE, 0, g_asia_start_srv, g_asia_hi, srv_end, g_asia_lo);
      ObjectSetInteger(0, name, OBJPROP_COLOR, clrDodgerBlue);
      ObjectSetInteger(0, name, OBJPROP_STYLE, STYLE_DOT);
      ObjectSetInteger(0, name, OBJPROP_BACK, true);
      ObjectSetInteger(0, name, OBJPROP_FILL, false);
   }
   else
   {
      ObjectSetDouble(0, name, OBJPROP_PRICE, 0, g_asia_hi);
      ObjectSetDouble(0, name, OBJPROP_PRICE, 1, g_asia_lo);
   }
}

void DrawSignalMarker(int dir, datetime srv_ts, double price, double sl, double tp)
{
   if(!InpDrawSignalZones) return;
   string base = g_prefix + "SIG_" + IntegerToString(g_stat_orders);
   ObjectCreate(0, base + "_ARR", (dir == 1 ? OBJ_ARROW_BUY : OBJ_ARROW_SELL), 0, srv_ts, price);
   ObjectSetInteger(0, base + "_ARR", OBJPROP_COLOR, (dir == 1 ? clrLime : clrTomato));
   ObjectCreate(0, base + "_SL", OBJ_TREND, 0, srv_ts, sl, srv_ts + 3600, sl);
   ObjectSetInteger(0, base + "_SL", OBJPROP_COLOR, clrRed);
   ObjectSetInteger(0, base + "_SL", OBJPROP_RAY_RIGHT, false);
   ObjectCreate(0, base + "_TP", OBJ_TREND, 0, srv_ts, tp, srv_ts + 3600, tp);
   ObjectSetInteger(0, base + "_TP", OBJPROP_COLOR, clrLimeGreen);
   ObjectSetInteger(0, base + "_TP", OBJPROP_RAY_RIGHT, false);
}

void UpdateHUD(datetime utc_now)
{
   if(!InpShowHUD) return;
   int hr = UTCHour(utc_now);
   bool in_gate = (hr >= InpSessionStartUTC && hr <= InpSessionEndUTC);
   ENUM_CFX_BIAS hb; int bull_c, bear_c; double eq;
   GetHTFBias(hb, bull_c, bear_c, eq);
   string htf_s = (hb == CFX_BULLISH ? "BULL" : (hb == CFX_BEARISH ? "BEAR" : "NEUT"));
   string msg = StringFormat(
      "=== CallistoFX F1_SESS_08_16 (Magic %I64u) ===\n"
      "UTC: %s | Gate[08-16]: %s\n"
      "Asia Locked: %s [%.2f - %.2f] | SwpL:%s SwpH:%s\n"
      "HTF 2/3: %s (B:%d S:%d) EQ:%.2f | M5ATR:%.2f M15ATR:%.2f\n"
      "Open:%d | Signals:%d | Orders:%d | Last:%s",
      InpMagic,
      TimeToString(utc_now, TIME_DATE | TIME_MINUTES),
      (in_gate ? "ACTIVE" : "WAIT"),
      (g_asia_locked ? "YES" : "NO"), g_asia_lo, g_asia_hi,
      (g_recl_lo ? "REC" : (g_swept_lo ? "SWP" : "-")),
      (g_recl_hi ? "REC" : (g_swept_hi ? "SWP" : "-")),
      htf_s, bull_c, bear_c, eq, g_atr_m5, g_atr_m15,
      CountOpenCallistoPositions(), g_stat_signals, g_stat_orders, g_last_sig_desc
   );
   Comment(msg);
}

bool LoadClosedBar(ENUM_TIMEFRAMES tf, int bar_idx, BarLite &out)
{
   MqlRates rates[1];
   if(CopyRates(_Symbol, tf, 1, 1, rates) != 1) return false;
   out.time_utc = ToUTC(rates[0].time);
   out.bar_idx  = bar_idx;
   out.open     = rates[0].open;
   out.high     = rates[0].high;
   out.low      = rates[0].low;
   out.close    = rates[0].close;
   out.atr14    = 0.0;
   return true;
}

void TryExecuteF1(const BarLite &c5, datetime m1_srv_ts, datetime m1_utc_ts)
{
   int hr = UTCHour(m1_utc_ts);
   if(hr < InpSessionStartUTC || hr > InpSessionEndUTC) return;
   if(!g_asia_locked) return;
   if(CountOpenCallistoPositions() >= InpMaxConcurrent) return;
   if(g_last_signal_utc > 0 && (m1_utc_ts - g_last_signal_utc) < InpCooldownMin * 60) return;

   // Daily circuit breaker
   int cur_day = UTCDay(m1_utc_ts);
   if(cur_day != g_cb_day)
   {
      g_cb_day = cur_day;
      g_day_start_bal = AccountInfoDouble(ACCOUNT_BALANCE);
   }
   if(g_day_start_bal > 0.0)
   {
      double d_pct = ((AccountInfoDouble(ACCOUNT_EQUITY) - g_day_start_bal) / g_day_start_bal) * 100.0;
      if(d_pct <= InpDailyMaxLossPct) return;
   }

   ENUM_CFX_BIAS htf_bias; int bull_c, bear_c; double htf_eq;
   GetHTFBias(htf_bias, bull_c, bear_c, htf_eq);
   double asia_eq = 0.5 * (g_asia_lo + g_asia_hi);
   double eq_use  = (htf_eq > 0.0) ? htf_eq : asia_eq;

   double m5_atr  = (g_atr_m5  > 0.0) ? g_atr_m5  : MathMax(0.5, c5.high - c5.low);
   double m15_atr = (g_atr_m15 > 0.0) ? g_atr_m15 : 1.5 * m5_atr;

   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   if(ask <= 0.0 || bid <= 0.0) return;
   double spread = ask - bid;
   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   double stops_lvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;

   // Check BUY then SELL
   for(int pass = 0; pass < 2; pass++)
   {
      int dir = (pass == 0) ? 1 : -1;
      bool swept_rec = (dir == 1)
                       ? (g_recl_lo && (g_m1_cnt - g_swp_lo_bar) <= InpMaxSweepMin)
                       : (g_recl_hi && (g_m1_cnt - g_swp_hi_bar) <= InpMaxSweepMin);
      if(!swept_rec) continue;
      if(dir == 1 && htf_bias != CFX_BULLISH) continue;
      if(dir == -1 && htf_bias != CFX_BEARISH) continue;

      double probe_lo = (dir == 1) ? g_swp_lo_ext : MathMin(c5.low, g_asia_hi);
      double probe_hi = (dir == 1) ? MathMax(c5.high, g_asia_lo) : g_swp_hi_ext;

      bool has_ob, has_fvg, has_ifvg, in_dp; int fadli_cnt;
      bool zone_ok = EvaluateZones(dir, probe_lo, probe_hi, eq_use, has_ob, has_fvg, has_ifvg, fadli_cnt, in_dp);
      if(!zone_ok) continue;

      double cisd_lvl = 0.0, cisd_ext = 0.0;
      bool cisd_ok = CheckCiSD(dir, cisd_lvl, cisd_ext);
      ENUM_CFX_EVENT choch_ev = (dir == 1) ? CFX_EV_CHOCH_BULL : CFX_EV_CHOCH_BEAR;
      ENUM_CFX_EVENT bos_ev   = (dir == 1) ? CFX_EV_BOS_BULL   : CFX_EV_BOS_BEAR;
      bool choch_ok = ((g_st_m5.last_ev == choch_ev || g_st_m5.last_ev == bos_ev) &&
                       g_st_m5.last_ev_bar >= c5.bar_idx - InpMaxChochBars);

      if(!(cisd_ok || choch_ok)) continue;

      // Build ATR-Gated SL & FIXED_3R TP anchored strictly to executable market price
      double buf      = MathMax(InpMinSLBufferPt, InpSLATRMult * m15_atr);
      double min_risk = MathMax(InpMinSpreadMult * MathMax(0.05, spread), MathMax(InpMinM5ATRMult * m5_atr, InpMinRiskAbs));
      double entry_px = (dir == 1) ? ask : bid;
      double sl_px = 0.0, tp_px = 0.0, risk = 0.0;

      if(dir == 1)
      {
         double ext = g_swp_lo_ext;
         if(cisd_ok && cisd_ext > 0.0 && cisd_ext < ext) ext = cisd_ext;
         sl_px = NormalizeDouble(ext - buf, digits);
         risk  = entry_px - sl_px;
         tp_px = NormalizeDouble(entry_px + InpTPRMultiple * risk, digits);
         // RETROSPEKTIF.md broker invariant check
         if(risk < min_risk || sl_px > entry_px - MathMax(InpMinSLBufferPt, stops_lvl) || tp_px < entry_px + MathMax(InpMinSLBufferPt, stops_lvl))
            continue;
      }
      else
      {
         double ext = g_swp_hi_ext;
         if(cisd_ok && cisd_ext > ext) ext = cisd_ext;
         sl_px = NormalizeDouble(ext + buf, digits);
         risk  = sl_px - entry_px;
         tp_px = NormalizeDouble(entry_px - InpTPRMultiple * risk, digits);
         if(risk < min_risk || sl_px < entry_px + MathMax(InpMinSLBufferPt, stops_lvl) || tp_px > entry_px - MathMax(InpMinSLBufferPt, stops_lvl))
            continue;
      }

      g_stat_signals++;
      double lots = CalcRiskLots(entry_px, sl_px);
      if(lots <= 0.0) continue;

      string cmt = FormatComment(dir, m1_utc_ts);
      g_trade.SetExpertMagicNumber(InpMagic);
      g_trade.SetDeviationInPoints(InpSlippagePoints);

      bool sent = (dir == 1)
                  ? g_trade.Buy(lots, _Symbol, entry_px, sl_px, tp_px, cmt)
                  : g_trade.Sell(lots, _Symbol, entry_px, sl_px, tp_px, cmt);

      if(sent)
      {
         g_stat_orders++;
         g_last_signal_utc = m1_utc_ts;
         g_last_sig_desc = StringFormat("%s %.2fL @%.2f SL:%.2f TP:%.2f", (dir==1?"BUY":"SELL"), lots, entry_px, sl_px, tp_px);
         DrawSignalMarker(dir, m1_srv_ts, entry_px, sl_px, tp_px);
         Print("[CALLISTO F1] OPEN ", g_last_sig_desc, " [", cmt, "] Fadli:", fadli_cnt, " CiSD:", cisd_ok, " CHoCH:", choch_ok);
         return;
      }
      else
      {
         Print("[CALLISTO F1] ORDER FAILED ret=", g_trade.ResultRetcode(), " desc=", g_trade.ResultRetcodeDescription());
      }
   }
}

void StepAsianTracker(const BarLite &m1, datetime srv_ts)
{
   int day = UTCDay(m1.time_utc);
   int hr  = UTCHour(m1.time_utc);

   if(g_asia_day < 0 || day > g_asia_day)
   {
      g_asia_day       = day;
      g_asia_locked    = false;
      g_asia_bars      = 0;
      g_asia_lo        = m1.low;
      g_asia_hi        = m1.high;
      g_asia_start_srv = srv_ts;
      g_swept_lo = false; g_swept_hi = false;
      g_recl_lo  = false; g_recl_hi  = false;
      g_swp_lo_ext = 0.0; g_swp_hi_ext = 0.0;
      g_swp_lo_bar = -1000000; g_swp_hi_bar = -1000000;
      if(hr >= InpAsiaStartUTC && hr < InpAsiaEndUTC)
         g_asia_bars = 1;
      return;
   }

   if(hr >= InpAsiaStartUTC && hr < InpAsiaEndUTC)
   {
      if(g_asia_bars == 0)
      {
         g_asia_lo = m1.low;
         g_asia_hi = m1.high;
         g_asia_start_srv = srv_ts;
      }
      else
      {
         if(m1.low  < g_asia_lo) g_asia_lo = m1.low;
         if(m1.high > g_asia_hi) g_asia_hi = m1.high;
      }
      g_asia_bars++;
      return;
   }

   if(!g_asia_locked && g_asia_bars >= InpMinAsiaBars && g_asia_hi > g_asia_lo)
   {
      g_asia_locked = true;
      DrawAsiaBox(srv_ts);
   }

   if(!g_asia_locked || hr < InpAsiaEndUTC || hr >= 20) return;

   // Sell-side sweep below Asian Low -> reclaim bullish trap
   if(m1.low < g_asia_lo)
   {
      if(!g_swept_lo)
      {
         g_swept_lo = true; g_recl_lo = false;
         g_swp_lo_ext = m1.low; g_swp_lo_bar = g_m1_cnt;
      }
      else
      {
         if(m1.low < g_swp_lo_ext) g_swp_lo_ext = m1.low;
         if(!g_recl_lo) g_swp_lo_bar = g_m1_cnt;
      }
   }
   if(g_swept_lo && !g_recl_lo && m1.close >= g_asia_lo && (g_m1_cnt - g_swp_lo_bar) <= InpMaxSweepMin)
      g_recl_lo = true;

   // Buy-side sweep above Asian High -> reclaim bearish trap
   if(m1.high > g_asia_hi)
   {
      if(!g_swept_hi)
      {
         g_swept_hi = true; g_recl_hi = false;
         g_swp_hi_ext = m1.high; g_swp_hi_bar = g_m1_cnt;
      }
      else
      {
         if(m1.high > g_swp_hi_ext) g_swp_hi_ext = m1.high;
         if(!g_recl_hi) g_swp_hi_bar = g_m1_cnt;
      }
   }
   if(g_swept_hi && !g_recl_hi && m1.close <= g_asia_hi && (g_m1_cnt - g_swp_hi_bar) <= InpMaxSweepMin)
      g_recl_hi = true;
}

int OnInit()
{
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpSlippagePoints);
   g_trade.SetTypeFillingBySymbol(_Symbol);

   InitStructState(g_st_h4,  InpSwingLeftRight);
   InitStructState(g_st_h1,  InpSwingLeftRight);
   InitStructState(g_st_m15, InpSwingLeftRight);
   InitStructState(g_st_m5,  InpSwingLeftRight);

   for(int i = 0; i < MAX_SMC_ZONES; i++)   { g_smc_m15[i].active = false; g_smc_m5[i].active = false; }
   for(int i = 0; i < MAX_FADLI_ZONES; i++) { g_fadli[i].active   = false; }

   g_day_start_bal = AccountInfoDouble(ACCOUNT_BALANCE);
   Print("[CALLISTO F1] Initialized on ", _Symbol, " | Magic=", InpMagic, " | Gate=", InpSessionStartUTC, "-", InpSessionEndUTC, " UTC | TP=", InpTPRMultiple, "R");
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   if(InpShowHUD) Comment("");
   if(InpDrawAsiaBox || InpDrawSignalZones)
      ObjectsDeleteAll(0, g_prefix);
}

void OnTick()
{
   // Closed HTF / LTF bar detection (strictly causal, zero lookahead)
   datetime srv_h4  = iTime(_Symbol, PERIOD_H4,  1);
   datetime srv_h1  = iTime(_Symbol, PERIOD_H1,  1);
   datetime srv_m15 = iTime(_Symbol, PERIOD_M15, 1);
   datetime srv_m5  = iTime(_Symbol, PERIOD_M5,  1);
   datetime srv_m1  = iTime(_Symbol, PERIOD_M1,  1);

   if(srv_h4 > 0 && srv_h4 != g_last_h4_srv)
   {
      g_last_h4_srv = srv_h4;
      BarLite b;
      if(LoadClosedBar(PERIOD_H4, g_h4_cnt++, b))
         PushStructBar(g_st_h4, b);
   }
   if(srv_h1 > 0 && srv_h1 != g_last_h1_srv)
   {
      g_last_h1_srv = srv_h1;
      BarLite b;
      if(LoadClosedBar(PERIOD_H1, g_h1_cnt++, b))
         PushStructBar(g_st_h1, b);
   }
   if(srv_m15 > 0 && srv_m15 != g_last_m15_srv)
   {
      g_last_m15_srv = srv_m15;
      BarLite b;
      if(LoadClosedBar(PERIOD_M15, g_m15_cnt++, b))
      {
         UpdateATR(b, g_atr_m15, g_prev_c_m15, g_atr_seed_m15, g_atr_sum_m15);
         b.atr14 = g_atr_m15;
         PushStructBar(g_st_m15, b);
         UpdateSMC(g_smc_m15, g_hist_m15, g_hist_m15_len, b);
         UpdateFadli(g_fb_m15, g_fb_m15_len, 15, b, g_atr_m15);
      }
   }

   BarLite closed_m5;
   if(srv_m5 > 0 && srv_m5 != g_last_m5_srv)
   {
      g_last_m5_srv = srv_m5;
      if(LoadClosedBar(PERIOD_M5, g_m5_cnt++, closed_m5))
      {
         UpdateATR(closed_m5, g_atr_m5, g_prev_c_m5, g_atr_seed_m5, g_atr_sum_m5);
         closed_m5.atr14 = g_atr_m5;
         PushStructBar(g_st_m5, closed_m5);
         UpdateSMC(g_smc_m5, g_hist_m5, g_hist_m5_len, closed_m5);
         UpdateFadli(g_fb_m5, g_fb_m5_len, 5, closed_m5, g_atr_m5);
         PushCiSDBar(closed_m5);
         g_last_closed_m5 = closed_m5;
         g_pending_m5_ev  = true;
      }
   }

   if(srv_m1 > 0 && srv_m1 != g_last_m1_srv)
   {
      g_last_m1_srv = srv_m1;
      BarLite closed_m1;
      if(LoadClosedBar(PERIOD_M1, g_m1_cnt++, closed_m1))
      {
         UpdateATR(closed_m1, g_atr_m1, g_prev_c_m1, g_atr_seed_m1, g_atr_sum_m1);
         closed_m1.atr14 = g_atr_m1;
         UpdateFadli(g_fb_m1, g_fb_m1_len, 1, closed_m1, g_atr_m1);
         StepAsianTracker(closed_m1, srv_m1);

         if(g_pending_m5_ev)
         {
            g_pending_m5_ev = false;
            TryExecuteF1(g_last_closed_m5, srv_m1, closed_m1.time_utc);
         }

         UpdateHUD(closed_m1.time_utc);
      }
   }
}
//+------------------------------------------------------------------+
