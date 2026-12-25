//+------------------------------------------------------------------+
//|                                       UnifiedPAC_HTF_Tester.mq5  |
//|   Multi-Asset HTF Unified PAC Strategy Tester EA (M15/M30/H1)    |
//|                       LLMTradingV2 Autonomous Architecture       |
//+------------------------------------------------------------------+
#property copyright "LLMTradingV2"
#property link      "https://github.com/arbuuuud/LLMTradingV2"
#property version   "1.00"
#property description "Unified PAC HTF Sweep-Reclaim EA: M15_PIV + M30_PIV + H1_PDHL (D1+H4 EMA50 Macro, H4 ER>=0.24, Freight-Train Guard, Scale-Invariant Multi-Asset, magic=2003)"

#include <Trade\Trade.mqh>
#include <Trade\PositionInfo.mqh>

//--- Inputs
input group "=== Execution & Portfolio ==="
input double InpRiskPct           = 0.50;   // Risk Per Trade (% Equity)
input ulong  InpMagic             = 2003;   // Unified PAC HTF Magic Number
input int    InpBrokerUTCOffset   = 2;      // Broker Server UTC Offset (Hours, e.g. 2=Winter/3=Summer EET)
input bool   InpUseAutoUTCOffset  = false;  // Auto UTC Offset (Live Only; keep false in Strategy Tester!)
input int    InpMaxPerDirection   = 2;      // Max Open Positions Per Direction (MAX_2_PER_DIR)
input int    InpCooldownBarsSL    = 2;      // Post-SL Cooldown (TF Bars)
input int    InpSlippagePoints    = 30;     // Max Deviation (Points)

input group "=== Module Toggles ==="
input bool   InpEnableM15Piv      = true;   // Enable M15 PAC Pivot Sweep (IS PF 1.60)
input bool   InpEnableM30Piv      = true;   // Enable M30 PAC Pivot Sweep (IS PF 1.67)
input bool   InpEnableH1PDHL      = true;   // Enable H1 PDH/PDL Sweep (IS PF 1.64)

input group "=== Macro & Anti-Chop Guards (Unified PAC Frozen) ==="
input int    InpH4EMAPeriod       = 50;     // H4 EMA Period
input int    InpD1EMAPeriod       = 50;     // D1 EMA Period
input int    InpH4ERPeriod        = 20;     // H4 Kaufman ER Period
input double InpH4ERMin           = 0.24;   // H4 Min Efficiency Ratio
input double InpFreightATRMult    = 1.80;   // Max Signal Bar Range / ATR(14)
input double InpATRShockRatioMax  = 1.45;   // Max ATR(14) / ATR100_Mean
input int    InpSessionStartUTC   = 7;      // Session Start Hour (UTC, inclusive)
input int    InpSessionEndUTC     = 16;     // Session End Hour (UTC, inclusive)

input group "=== Geometry, SL & Exit (Scale-Invariant ATR) ==="
input double InpPivMinDepATR      = 1.50;   // Pivot Min Departure / ATR(14)
input double InpMaxPivSweepATR    = 1.50;   // Max Sweep Depth / ATR(14)
input int    InpMaxPivotAgeBars   = 200;    // Max Intact Pivot Age (TF Bars)
input double InpPivSLATR          = 2.00;   // Min Initial SL Distance (x ATR14)
input double InpMinRiskATR        = 0.80;   // Min Valid Risk Distance (x ATR14)
input double InpTrailATRMult      = 3.00;   // Monotonic Trailing Stop (x TF ATR14, 0=Off)
input double InpFixedTPR          = 0.0;    // Fixed TP R-Multiple (0 = Trailing Only)
input bool   InpShowHUD           = true;   // Show Compact HUD via Comment()

//--- Constants & Structs
#define MAX_PIVOTS 96
#define MAX_KEEP   64
#define ATR_MEAN_WIN 100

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

struct TFState
{
   ENUM_TIMEFRAMES tf;
   string          label;
   int             mod_id;      // 1=M15_PIV, 2=M30_PIV, 3=H1_PDHL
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
   int             cd_buy_bar;
   int             cd_sell_bar;
};

//--- Globals
CTrade        g_trade;
CPositionInfo g_pos;

TFState g_m15, g_m30, g_h1;
int     g_h4_ema_handle = INVALID_HANDLE;
int     g_d1_ema_handle = INVALID_HANDLE;
datetime g_last_h4_srv = 0;
datetime g_last_d1_srv = 0;

bool   g_h4_bull = false, g_h4_bear = false;
double g_h4_er20 = 0.0;
bool   g_d1_bull = false, g_d1_bear = false;

// H1 PDH/PDL tracking
int    g_pd_day = -1;
double g_day_hi = -1e18, g_day_lo = 1e18;
bool   g_has_pd = false;
double g_pdh = 0.0, g_pdl = 0.0;

// Track per-ticket best favorable price & module TF for trailing
struct TicketMeta
{
   ulong  ticket;
   int    mod_id;
   int    dir;
   double best_px;
   double last_sl;
};
TicketMeta g_tmeta[32];
int g_stat_orders = 0;
string g_last_desc = "NONE";

//--- Time helpers
int GetUTCOffsetSec()
{
   if(InpUseAutoUTCOffset && !MQLInfoInteger(MQL_TESTER))
      return (int)(TimeTradeServer() - TimeGMT());
   return InpBrokerUTCOffset * 3600;
}

datetime ToUTC(datetime srv_ts) { return srv_ts - GetUTCOffsetSec(); }
int UTCDay(datetime utc_ts)     { return (int)((long)utc_ts / 86400); }
int UTCHour(datetime utc_ts)    { return (int)(((long)utc_ts % 86400) / 3600); }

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
   // Guaranteed bounded compaction (never overflows!)
   if(st.piv_cnt >= MAX_PIVOTS - 2)
   {
      int w = 0;
      for(int i = 0; i < st.piv_cnt; i++)
      {
         if(st.pivs[i].active && !st.pivs[i].swept)
            st.pivs[w++] = st.pivs[i];
      }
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

bool IsDomBody(const BarLite &b)
{
   double rng = b.high - b.low;
   return (rng > 0.0 && MathAbs(b.close - b.open) / rng >= 0.60);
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

   // Pivot HIGH (matches Engine 2 DetectPIVOT window=5 Jalur A strict + Jalur B)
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
      if(!ok && c0.close < c0.open && c0.close < c1.low && IsDomBody(c0))
         ok = (off_h <= 1) || (off_h == 2 && c2.close > c2.open && IsDomBody(c2) && c1.low > c2.open);
      if(ok) AddPivot(st, true, ext_h.bar_idx, c0.bar_idx, ext_h.high);
   }

   // Pivot LOW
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
      if(!ok && c0.close > c0.open && c0.close > c1.high && IsDomBody(c0))
         ok = (off_l <= 1) || (off_l == 2 && c2.close < c2.open && IsDomBody(c2) && c1.high < c2.open);
      if(ok) AddPivot(st, false, ext_l.bar_idx, c0.bar_idx, ext_l.low);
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
      // Causal Kaufman ER(20) on closed H4 bars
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
   string tag = StringFormat("UPAC_M%d_", mod_id);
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

void RegisterTicketMeta(ulong ticket, int mod_id, int dir, double entry_px, double sl_px)
{
   int slot = -1;
   for(int i = 0; i < 32; i++) if(g_tmeta[i].ticket == 0) { slot = i; break; }
   if(slot < 0) slot = 0;
   g_tmeta[slot].ticket  = ticket;
   g_tmeta[slot].mod_id  = mod_id;
   g_tmeta[slot].dir     = dir;
   g_tmeta[slot].best_px = entry_px;
   g_tmeta[slot].last_sl = sl_px;
}

void UpdateTrailing(int mod_id, double tf_atr)
{
   if(InpTrailATRMult <= 0.0 || tf_atr <= 0.0) return;
   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   double stops_lvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);

   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || (ulong)g_pos.Magic() != InpMagic) continue;
      string tag = StringFormat("UPAC_M%d_", mod_id);
      if(StringFind(g_pos.Comment(), tag) != 0) continue;

      ulong ticket = g_pos.Ticket();
      double cur_sl = g_pos.StopLoss();
      double cur_tp = g_pos.TakeProfit();
      int dir = (g_pos.PositionType() == POSITION_TYPE_BUY) ? 1 : -1;

      int slot = -1;
      for(int k = 0; k < 32; k++) if(g_tmeta[k].ticket == ticket) { slot = k; break; }
      if(slot < 0) { RegisterTicketMeta(ticket, mod_id, dir, g_pos.PriceOpen(), cur_sl); continue; }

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

void OpenUnifiedOrder(TFState &st, int dir, double sl_raw)
{
   if(CountOpenDir(dir) >= InpMaxPerDirection) return;
   if(HasOpenModDir(st.mod_id, dir)) return;
   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   double stops_lvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   if(ask <= 0.0 || bid <= 0.0) return;

   double entry_px = (dir == 1) ? ask : bid;
   double sl_px = NormalizeDouble(sl_raw, digits);
   double risk = (dir == 1) ? (entry_px - sl_px) : (sl_px - entry_px);
   double min_buf = MathMax(stops_lvl, 2 * _Point);
   if(risk < InpMinRiskATR * st.atr14 || risk <= min_buf) return;

   double tp_px = 0.0;
   if(InpFixedTPR > 0.0)
      tp_px = NormalizeDouble((dir == 1) ? (entry_px + InpFixedTPR * risk) : (entry_px - InpFixedTPR * risk), digits);

   double lots = CalcRiskLots(entry_px, sl_px);
   if(lots <= 0.0) return;

   string cmt = StringFormat("UPAC_M%d_%s_%d", st.mod_id, (dir == 1 ? "B" : "S"), st.bar_cnt);
   if(StringLen(cmt) > 31) cmt = StringSubstr(cmt, 0, 31);
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpSlippagePoints);

   bool ok = (dir == 1)
             ? g_trade.Buy(lots, _Symbol, entry_px, sl_px, tp_px, cmt)
             : g_trade.Sell(lots, _Symbol, entry_px, sl_px, tp_px, cmt);
   if(ok)
   {
      g_stat_orders++;
      ulong tk = g_trade.ResultOrder();
      RegisterTicketMeta(tk, st.mod_id, dir, entry_px, sl_px);
      g_last_desc = StringFormat("%s %s %.2fL @%.*f SL:%.*f", st.label, (dir==1?"BUY":"SELL"), lots, digits, entry_px, digits, sl_px);
      Print("[UPAC] OPEN ", g_last_desc, " [", cmt, "]");
   }
   else
   {
      Print("[UPAC] FAILED ", st.label, " ret=", g_trade.ResultRetcode(), " ", g_trade.ResultRetcodeDescription());
   }
}

void EvaluateTFBar(TFState &st, const BarLite &c, bool allow_trade)
{
   UpdateATR(st, c);
   PushWindowBar(st, c);
   UpdateTrailing(st.mod_id, st.atr14);

   double atr100 = GetATR100Mean(st);
   bool ready = (st.atr_hist_len >= ATR_MEAN_WIN && st.atr14 > 0.0 && atr100 > 0.0);

   if(st.mod_id == 3)
   {
      // H1 PDH/PDL tracking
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

   if(allow_trade && ready)
   {
      int hr = UTCHour(c.time_utc);
      bool sess_ok = (hr >= InpSessionStartUTC && hr <= InpSessionEndUTC);
      bool guard_ok = ((c.high - c.low) <= InpFreightATRMult * st.atr14 &&
                       (st.atr14 / atr100) < InpATRShockRatioMax &&
                       g_h4_er20 >= InpH4ERMin);
      bool allow_buy  = g_d1_bull && g_h4_bull;
      bool allow_sell = g_d1_bear && g_h4_bear;
      double spread = SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID);

      if(sess_ok && guard_ok)
      {
         if(st.mod_id == 1 || st.mod_id == 2)
         {
            bool mod_on = (st.mod_id == 1) ? InpEnableM15Piv : InpEnableM30Piv;
            if(mod_on)
            {
               for(int i = 0; i < st.piv_cnt; i++)
               {
                  if(!st.pivs[i].active || st.pivs[i].swept) continue;
                  if((c.bar_idx - st.pivs[i].c0_bar) > InpMaxPivotAgeBars) continue;
                  double p = st.pivs[i].price;
                  if(!st.pivs[i].is_high && allow_buy && c.bar_idx >= st.cd_buy_bar &&
                     c.low < p && c.close > p && c.close > c.open &&
                     (p - c.low) <= InpMaxPivSweepATR * st.atr14)
                  {
                     double sl = MathMin(c.low - 0.30 * st.atr14, c.close - InpPivSLATR * st.atr14);
                     OpenUnifiedOrder(st, 1, sl);
                     st.pivs[i].swept = true;
                     break;
                  }
                  if(st.pivs[i].is_high && allow_sell && c.bar_idx >= st.cd_sell_bar &&
                     c.high > p && c.close < p && c.close < c.open &&
                     (c.high - p) <= InpMaxPivSweepATR * st.atr14)
                  {
                     double sl = MathMax(c.high + spread + 0.30 * st.atr14, c.close + spread + InpPivSLATR * st.atr14);
                     OpenUnifiedOrder(st, -1, sl);
                     st.pivs[i].swept = true;
                     break;
                  }
               }
            }
         }
         else if(st.mod_id == 3 && InpEnableH1PDHL && g_has_pd)
         {
            if(allow_buy && c.bar_idx >= st.cd_buy_bar && c.low < g_pdl && c.close > g_pdl && c.close > c.open)
            {
               double sl = MathMin(c.low - 0.30 * st.atr14, c.close - InpPivSLATR * st.atr14);
               OpenUnifiedOrder(st, 1, sl);
            }
            else if(allow_sell && c.bar_idx >= st.cd_sell_bar && c.high > g_pdh && c.close < g_pdh && c.close < c.open)
            {
               double sl = MathMax(c.high + spread + 0.30 * st.atr14, c.close + spread + InpPivSLATR * st.atr14);
               OpenUnifiedOrder(st, -1, sl);
            }
         }
      }
   }

   if(st.mod_id == 1 || st.mod_id == 2)
   {
      UpdatePivotIntactness(st, c);
      DetectAndAddPivots(st, c);
   }
}

void InitTF(TFState &st, ENUM_TIMEFRAMES tf, string label, int mod_id)
{
   st.tf = tf; st.label = label; st.mod_id = mod_id;
   st.last_srv = 0; st.bar_cnt = 0;
   st.atr14 = 0.0; st.prev_close = 0.0; st.atr_seed_cnt = 0; st.atr_seed_sum = 0.0;
   st.atr_hist_len = 0; st.atr_hist_pos = 0;
   st.win_len = 0; st.piv_cnt = 0;
   st.cd_buy_bar = -999; st.cd_sell_bar = -999;
   for(int i = 0; i < MAX_PIVOTS; i++) { st.pivs[i].active = false; st.pivs[i].swept = false; }

   // Preload up to 220 closed historical bars for instant day-1 readiness!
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

   double profit = HistoryDealGetDouble(trans.deal, DEAL_PROFIT);
   string cmt    = HistoryDealGetString(trans.deal, DEAL_COMMENT);
   long dtype    = HistoryDealGetInteger(trans.deal, DEAL_TYPE);
   // Closing SELL deal closes a BUY position; closing BUY deal closes a SELL position
   bool was_buy = (dtype == DEAL_TYPE_SELL);
   if(profit < 0.0)
   {
      if(StringFind(cmt, "UPAC_M1_") == 0) { if(was_buy) g_m15.cd_buy_bar = g_m15.bar_cnt + InpCooldownBarsSL; else g_m15.cd_sell_bar = g_m15.bar_cnt + InpCooldownBarsSL; }
      if(StringFind(cmt, "UPAC_M2_") == 0) { if(was_buy) g_m30.cd_buy_bar = g_m30.bar_cnt + InpCooldownBarsSL; else g_m30.cd_sell_bar = g_m30.bar_cnt + InpCooldownBarsSL; }
      if(StringFind(cmt, "UPAC_M3_") == 0) { if(was_buy) g_h1.cd_buy_bar  = g_h1.bar_cnt  + InpCooldownBarsSL; else g_h1.cd_sell_bar  = g_h1.bar_cnt  + InpCooldownBarsSL; }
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
      "=== UnifiedPAC HTF (%s | Magic %I64u) ===\n"
      "Macro D1+H4: %s | H4 ER20: %.3f (min %.2f)\n"
      "M15 ATR:%.5f Piv:%d | M30 ATR:%.5f Piv:%d | H1 PDH:%.5f PDL:%.5f\n"
      "Open B:%d S:%d | Orders:%d | Last:%s",
      _Symbol, InpMagic, macro_s, g_h4_er20, InpH4ERMin,
      g_m15.atr14, g_m15.piv_cnt, g_m30.atr14, g_m30.piv_cnt, g_pdh, g_pdl,
      CountOpenDir(1), CountOpenDir(-1), g_stat_orders, g_last_desc
   ));
}

int OnInit()
{
   g_trade.SetExpertMagicNumber(InpMagic);
   g_trade.SetDeviationInPoints(InpSlippagePoints);
   g_trade.SetTypeFillingBySymbol(_Symbol);
   for(int i = 0; i < 32; i++) g_tmeta[i].ticket = 0;

   g_h4_ema_handle = iMA(_Symbol, PERIOD_H4, InpH4EMAPeriod, 0, MODE_EMA, PRICE_CLOSE);
   g_d1_ema_handle = iMA(_Symbol, PERIOD_D1, InpD1EMAPeriod, 0, MODE_EMA, PRICE_CLOSE);
   if(g_h4_ema_handle == INVALID_HANDLE || g_d1_ema_handle == INVALID_HANDLE)
      return INIT_FAILED;

   InitTF(g_m15, PERIOD_M15, "M15_PIV", 1);
   InitTF(g_m30, PERIOD_M30, "M30_PIV", 2);
   InitTF(g_h1,  PERIOD_H1,  "H1_PDHL", 3);
   UpdateMacroRegime();

   Print("[UPAC] Initialized on ", _Symbol, " | M15:", g_m15.bar_cnt, " M30:", g_m30.bar_cnt, " H1:", g_h1.bar_cnt, " preloaded | Magic=", InpMagic);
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
