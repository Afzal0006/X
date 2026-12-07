//@version=5
strategy("Clean Liquidity Sweep", shorttitle="LiqSweep", overlay=true,
     initial_capital=10000, default_qty_type=strategy.percent_of_equity, default_qty_value=10,
     commission_type=strategy.commission.percent, commission_value=0.05, slippage=2,
     pyramiding=0, max_lines_count=100, max_labels_count=200)

// ───────── Inputs ─────────
swingLen = input.int(10, "Swing length", minval=2)
wickMult = input.float(0.5, "Min rejection wick (x ATR)", step=0.1)
slBuf    = input.float(0.2, "SL buffer (x ATR)", step=0.05)
rr       = input.float(2.0, "Risk : Reward", step=0.1)
trendLen = input.int(0, "Trend EMA filter (0 = off)", minval=0)
allowLong  = input.bool(true, "Longs")
allowShort = input.bool(true, "Shorts")

atr = ta.atr(14)
trendEma = trendLen > 0 ? ta.ema(close, trendLen) : na
okLong  = trendLen == 0 or close > trendEma
okShort = trendLen == 0 or close < trendEma

// ───────── Swing liquidity levels ─────────
ph = ta.pivothigh(high, swingLen, swingLen)
pl = ta.pivotlow(low,  swingLen, swingLen)

var float lastPH = na
var float lastPL = na
var bool  phLive = false
var bool  plLive = false
var line  phLine = na
var line  plLine = na

if not na(ph)
    if phLive
        line.delete(phLine)
    lastPH := ph
    phLive := true
    phLine := line.new(bar_index - swingLen, ph, bar_index, ph, color=color.new(color.red, 40), style=line.style_dashed)
if not na(pl)
    if plLive
        line.delete(plLine)
    lastPL := pl
    plLive := true
    plLine := line.new(bar_index - swingLen, pl, bar_index, pl, color=color.new(color.green, 40), style=line.style_dashed)

if phLive
    line.set_x2(phLine, bar_index)
if plLive
    line.set_x2(plLine, bar_index)

// ───────── Sweep detection (wick takes liquidity, close rejects back) ─────────
upperWick = high - math.max(open, close)
lowerWick = math.min(open, close) - low

bullSweep = plLive and low < lastPL and close > lastPL and close > open and lowerWick >= atr * wickMult
bearSweep = phLive and high > lastPH and close < lastPH and close < open and upperWick >= atr * wickMult

// level is consumed once price trades through it
if plLive and low < lastPL
    plLive := false
if phLive and high > lastPH
    phLive := false

plotshape(bullSweep, "Buy",  shape.triangleup,   location.belowbar, color.new(color.lime, 0), size=size.small)
plotshape(bearSweep, "Sell", shape.triangledown, location.abovebar, color.new(color.red, 0),  size=size.small)

// ───────── Trades ─────────
var float slL = na
var float tpL = na
var float slS = na
var float tpS = na

if bullSweep and allowLong and okLong and strategy.position_size == 0
    slL := low - atr * slBuf
    tpL := close + (close - slL) * rr
    strategy.entry("Long", strategy.long)

if bearSweep and allowShort and okShort and strategy.position_size == 0
    slS := high + atr * slBuf
    tpS := close - (slS - close) * rr
    strategy.entry("Short", strategy.short)

if strategy.position_size > 0
    strategy.exit("Long Exit", "Long", stop=slL, limit=tpL)
if strategy.position_size < 0
    strategy.exit("Short Exit", "Short", stop=slS, limit=tpS)

alertcondition(bullSweep, "Liquidity Sweep BUY",  "BUY sweep on {{ticker}} @ {{close}}")
alertcondition(bearSweep, "Liquidity Sweep SELL", "SELL sweep on {{ticker}} @ {{close}}")
