# OWL Trading Algorithm — Current State

## Overview

OWL is a mean-reversion perpetual futures trading bot on Hyperliquid. It opens positions when price deviation from mean is statistically extreme, confirms with multiple signals weighted by per-asset correlation strength, and closes when mean reversion completes or risk limits are hit.

---

## ENTRY — What it takes to open a position

A position opens only when ALL hard gates pass. Confirmation score then determines priority and sizing.

### Hard gates (all must pass)

#### 1. Deviation threshold (core signal)
- `abs(deviation)` must exceed `avg_sigma * SIGMA_THRESHOLD_MULT` (default 2.0)
- Sigma-based threshold adapts to current volatility — when vol drops, threshold drops with it
- Replaces old 80th percentile approach which stayed elevated after volatile periods

#### 2. x confirmation (secondary signal)
- For normal assets: SHORT requires `x > 0`, LONG requires `x < 0`
- For BTC (inverted): SHORT requires `x < 0`, LONG requires `x > 0`

#### 3. Signal strength
- `signal_strength = min(abs(deviation) / (threshold * 2), 1.0)` must be `> 0.5`

#### 4. Volatility regime filter
- `sigma >= avg_sigma * 1.5` — ensures enough volatility for a mean-reversion move
- Applied to both LONG and SHORT (not SHORT-only anymore)

#### 5. Spread gate
- If `abs(spread) > SPREAD_MAX_PER_ASSET` (default 1M, BTC 10M, ETH 5M, SOL 5M), skip entry
- Avoids bad execution during wide spread periods

#### 6. Asset-specific minimum deviation
- DOGE requires `abs(deviation) >= 0.008`
- Other assets: `abs(deviation) >= 0.005`

#### 7. LT higher-timeframe confirmation
- Queries `lt` table for same asset/gap
- LT deviation must agree: SHORT needs `lt_dev > 0`, LONG needs `lt_dev < 0`
- LT x confirmation NOT required (relaxed from previous version)

#### 8. Balance check
- Available balance must be >= $2.00 to open
- Balance checked from **spot USDC** first, falls back to **perp account balance** if spot returns 0

### Confirmation scoring (determines priority and sizing)

After hard gates pass, each signal gets a confirmation score:

| Confirmation | Points | Logic |
|-------------|--------|-------|
| vwap_confirmed | +2 | SHORT: close > vwap (price above vwap, revert down). LONG: close < vwap |
| lt_best_feature | +2 | Per-asset best feature from correlation analysis agrees with direction |
| ratio_confirmed | +1 | SHORT: ratio < 0. LONG: ratio > 0 |
| e_confirmed | +1 | SHORT: e > 0. LONG: e < 0 |
| klineacc_confirmed | +1 | SHORT: klineacc > 0. LONG: klineacc < 0 |

**Per-asset best features** (from correlation analysis, highest |corr| per asset):

| Asset | Best Feature | Table | Gap | Corr |
|-------|-------------|-------|-----|------|
| BTC | klineacc | lt | 4h | -0.71 |
| ETH | sigmalong | lt | 4h | -0.75 |
| SOL | klineacc | lt | 4h | -0.72 |
| XRP | e | st | 4h | -0.62 |
| DOGE | klineacc | lt | 4h | -0.67 |
| ZEC | sigmalong | lt | 2h | -0.78 |
| SUI | klineacc | st | 4h | -0.65 |

### Candidate ranking
- Sorted by `confirm_score` first (descending), then `signal_strength` (descending)
- More confirmations = higher priority regardless of raw strength

### Position sizing
- Strong (strength >= 0.7 AND confirm_score >= 4): 50% of available budget
- Weak (strength >= 0.5 AND confirm_score >= 2): 25% of available budget
- Marginal (passes hard gates but low confirmations): 12.5% of available budget
- If `|h| > 0.5`: budget halved (volatility regime filter)
- Minimum notional: $62 per position

### What was REMOVED
- **Trend filter (uptrend check)**: Removed. Correlation data showed mean-reversion works regardless of trend direction. The bot no longer skips SHORT entries just because price is above SMA20.
- **e_confirmed as hard gate**: Now a +1 confirmation point instead of a required gate. Entry can happen without e confirming.
- **LT x confirmation**: Only lt_dev direction required now. lt_x no longer blocks entry.

---

## CLOSE — What it takes to close a position

Close conditions are checked every cycle in priority order:

### 1. Stop loss (MARKET close)
- LONG: `current_price <= stop_loss_price`
- SHORT: `current_price >= stop_loss_price`
- Stop loss set at entry: `entry_price ± (sigma * 3.0 * entry_price)`

### 2. Deviation crossed zero — full mean reversion (LIMIT close)
- SHORT: `current_deviation <= 0` (was positive, now crossed zero)
- LONG: `current_deviation >= 0` (was negative, now crossed zero)
- Closes 100% of position

### 3. 50% mean reversion (LIMIT close)
- `abs(current_deviation) <= abs(entry_deviation) * 0.5`
- Closes 100% of position

### 4. Early kill — no progress (MARKET close)
- After 5 candles, if `progress <= 0` (price moved away or stayed flat)
- `progress = 1.0 - (abs(current_deviation) / abs(entry_deviation))`

### 5. PnL stop (MARKET close)
- Candles 1-5: close if PnL <= -7%
- Candles 5-15: close if PnL <= -5%
- Candles 15+: close if PnL <= -3%
- Exception: if PnL bounced >2% from worst point, hold (bounce recovery)

### 6. Sigma dropped 30% (LIMIT close)
- `current_sigma < entry_sigma * 0.7`
- Move losing energy

### 7. Sigma spiked 50% (MARKET close, losing only)
- `current_sigma > entry_sigma * 1.5`
- Only if position is losing or flat (PnL <= 0)
- Winners are allowed to ride the spike

### 8. Time limit (MARKET close, with extensions)
- Max hold: 15 candles (15m), 10 candles (30m), 6 candles (1h), 4 candles (2h), 3 candles (4h)
- Extended up to 3x if mean reversion progress > 5%
- Hard close at 3x max if no progress at all

### Close execution
- LIMIT close: tries 3 times, waiting 10s between each
- If all 3 limit attempts fail: falls back to MARKET_CLOSE
- MARKET close: executes immediately

---

## REVERSAL — When and how positions flip

### Detection
- Every cycle, for each open position, `calculate_signal()` runs on the same gap
- If the new signal direction is OPPOSITE to the existing position, reversal logic triggers

### Conditions to reverse (ALL must pass)
1. Position must be **losing** (`unrealized_pnl < 0`)
2. Position held for **3+ candles**
3. New signal strength **> 0.6**
4. ~~Trend filter removed~~ — no uptrend check on reversals

### Reversal execution
1. **Market close** the old position (immediate)
2. **Market open** a new position in the opposite direction
3. New position uses full `POSITION_BUDGET_PCT_STRONG` (50% of balance)
4. New leverage calculated from new signal's sigma

### Does reversal completely close and reopen?
**Yes.** The old position is fully market-closed first, then a new position is opened. This means:
- The old position is gone — it does NOT hold both directions
- If the market reverses back 5 minutes later, the new position captures that move
- There is no scenario where both old and new positions coexist
- The reversal is a full flip: close old → open new

### Important note on reversal vs close-then-enter
Reversal is separate from the normal close-then-enter flow. A reversal:
- Triggers on opposite signal while position is losing
- Always uses MARKET_CLOSE (not LIMIT)
- Always uses full strong budget (50%), regardless of signal strength
- Does NOT re-check ratio/e/spread/lt confirmation (uses raw signal only)

---

## LEVERAGE MANAGEMENT

### At entry
- `leverage = base_leverage / (sigma / avg_sigma)`
- Clamped to per-asset range (7-12x depending on asset)
- SHORT leverage hard-capped at 12x

### While open — leverage adjustment
- **Add leverage**: if PnL > 0.5% AND current sigma > 1.1x entry sigma → +1x (up to max)
- **Reduce leverage**: if current sigma < 0.8x entry sigma → -2x (down to min)

---

## DATA SOURCES

### st table (primary)
- Queried every cycle for signal calculation and close condition checks
- Columns used: `timestamp, deviation, sigma, x, close, ratio, e, h, spread, klineacc, vwap`
- 200-candle rolling window for sigma average

### lt table (confirmation)
- Queried once per candidate for higher-timeframe confirmation
- Columns used: `deviation, sigmalong, enob, hnob, klineacc`
- LT deviation must agree with st direction
- Per-asset best feature fetched at optimal gap (see table above)

---

## CONFIGURATION CONSTANTS

| Constant | Value | Purpose |
|----------|-------|---------|
| SIGMA_THRESHOLD_MULT | 2.0 | Deviation threshold = avg_sigma * this |
| ROLLING_WINDOW | 200 | Candle window for sigma average |
| SIGMA_DROP_CLOSE | 0.7 | Sigma drop triggers close |
| SIGMA_SPIKE_CLOSE | 1.5 | Sigma spike triggers close |
| STOP_LOSS_SIGMA_MULT | 3.0 | Stop loss distance in sigma |
| MAX_SHORT_LEVERAGE | 12 | Short leverage cap |
| MIN_POSITION_NOTIONAL | 62 | Minimum $ per position |
| MIN_BALANCE_TO_OPEN | 2.00 | Minimum balance to enter |
| SPREAD_MAX | 1000000 | Default spread gate |
| H_THRESHOLD | 0.5 | h threshold for size reduction |
| POSITION_BUDGET_PCT_STRONG | 0.50 | Budget for strong signals |
| POSITION_BUDGET_PCT_WEAK | 0.25 | Budget for weak signals |

### Max hold candles per gap
| Gap | Max Candles |
|-----|-------------|
| 15m | 15 |
| 30m | 10 |
| 1h | 6 |
| 2h | 4 |
| 4h | 3 |

### Leverage ranges per asset
| Asset | Min | Max | Base |
|-------|-----|-----|------|
| BTC | 10 | 12 | 15 |
| ETH | 10 | 12 | 22 |
| SOL | 10 | 12 | 16 |
| XRP | 10 | 12 | 19 |
| DOGE | 8 | 10 | 9 |
| ZEC | 7 | 10 | 8 |
| SUI | 7 | 10 | 8 |

### Spread limits per asset
| Asset | Spread Max |
|-------|-----------|
| BTC | 10,000,000 |
| ETH | 5,000,000 |
| SOL | 5,000,000 |
| Others | 1,000,000 |

---

## CYCLE FLOW

1. **Manage existing positions** (close conditions, leverage adjustment)
2. **Check reversals** (opposite signal on losing positions)
3. **Look for new entries** (signal → hard gates → confirmation scoring → ranking → execute)
4. **Log signals** (write to JSONL)

---

## CHANGELOG (2026-06-16)

### Major changes
- **Threshold**: 80th percentile → sigma * 2.0 (adaptive to current vol)
- **Gaps**: Added 2h and 4h (strongest correlations in analysis)
- **Trend filter**: Removed entirely (mean-reversion works in all trends)
- **e_confirmed**: Hard gate → +1 confirmation point
- **LT confirmation**: Removed lt_x requirement (dev only)
- **New confirmations**: vwap (+2), klineacc (+1), per-asset best feature (+2)
- **Ranking**: confirm_score primary, strength secondary
- **Sizing**: Requires minimum confirm_score for each tier
- **Spread**: Added SOL 5M limit
