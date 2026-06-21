#!~/silvering/silver/zen/venv/bin/python3
"""
OWL Trading Engine - Mean Reversion Perp Bot
Usage: python3 owl.py <command>

Commands:
  run          - Full trading cycle (check + manage + entry)
  positions    - List open positions
  health       - Portfolio health
  status       - Show current signals without trading
  logs         - Show recent log entries
  reset        - Reset runtime state
"""

import argparse
import json
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
import pymysql
import pymysql.cursors
from dotenv import load_dotenv

load_dotenv(os.path.expanduser("~/silvering/silver/.env"))

# ─── Configuration ───────────────────────────────────────────────────────────

ASSETS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ZEC", "SUI"]
GAPS = ["15m", "30m", "1h"]

# Hyperliquid leverage ranges (min, max) per asset
# Short leverage capped at 12x to reduce stop-out risk in trends
LEVERAGE_RANGES = {
    "BTC":  (10, 12),
    "ETH":  (10, 12),
    "SOL":  (10, 12),
    "XRP":  (10, 12),
    "DOGE": (8, 10),
    "ZEC":  (7, 10),
    "SUI":  (7, 10),
}

# Short leverage hard cap (applied after calculate_leverage)
MAX_SHORT_LEVERAGE = 12

# Assets where x is inverted (BTC only)
X_INVERTED_ASSETS = {"BTC"}

# Deviation percentile threshold (top 20% = entry signal)
DEV_PERCENTILE = 80

# Rolling window for sigma average and deviation threshold
ROLLING_WINDOW = 200

# Max hold time in candles per gap
MAX_HOLD_CANDLES = {
    "15m": 15,
    "30m": 10,
    "1h": 3,
}

# Sigma thresholds
SIGMA_DROP_CLOSE = 0.7
SIGMA_SPIKE_CLOSE = 1.5
STOP_LOSS_SIGMA_MULT = 3.0

# Base leverage per asset
BASE_LEVERAGE_OVERRIDE = {
    "BTC":  15,
    "ETH":  22,
    "SOL":  16,
    "XRP":  19,
    "DOGE": 9,
    "ZEC":  8,
    "SUI":  8,
}

# Budget allocation per position (fraction of available balance)
# Strong signals (>=0.7) use full budget, weak-qualified (0.5-0.7) use half
POSITION_BUDGET_PCT_STRONG = 0.50
POSITION_BUDGET_PCT_WEAK = 0.25
# Minimum notional value per position (USD) — skip entries too small to manage
MIN_POSITION_NOTIONAL = 20
# Minimum deviation per asset (asset-specific, checked before entry)
MIN_DEVIATION_PER_ASSET = {"DOGE": 0.008}
# Minimum usable balance to open new positions (USDC)
MIN_BALANCE_TO_OPEN = 2.00
# After closing, balance must be >= this to proceed with new entry
MIN_BALANCE_AFTER_CLOSE = 2.00
LOG_DIR = Path(os.path.expanduser("~/silvering/silver/owl_logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)


# ─── Database ────────────────────────────────────────────────────────────────

def get_db():
    return pymysql.connect(
        host=os.getenv("MYSQL_HOST", "localhost"),
        user=os.getenv("MYSQL_USER", ""),
        password=os.getenv("MYSQL_PASS", ""),
        database=os.getenv("MYSQL_DB", "vautim"),
        cursorclass=pymysql.cursors.DictCursor,
    )


def fetch_latest_rows(asset, gap, limit=ROLLING_WINDOW):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT timestamp, deviation, sigma, x, close "
                "FROM st WHERE asset=%s AND gap=%s "
                "ORDER BY timestamp DESC LIMIT %s",
                (asset, gap, limit),
            )
            rows = list(cur.fetchall())
            # Note: rows are in descending order (most recent first)
            return rows
    finally:
        conn.close()


def get_sigma_avg(asset, gap):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT AVG(sigma) as avg_sigma FROM ("
                "  SELECT sigma FROM st WHERE asset=%s AND gap=%s "
                "  ORDER BY timestamp DESC LIMIT %s"
                ") t",
                (asset, gap, ROLLING_WINDOW),
            )
            row = cur.fetchone()
            return float(row["avg_sigma"]) if row and row["avg_sigma"] else None
    finally:
        conn.close()


def is_uptrend(asset, gap):
    """Check if asset is in an uptrend: latest close > SMA20.
    Used to filter out short entries in trending markets.
    Returns True if uptrend (price > sma20), False otherwise, or None if no data.
    """
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT close FROM st WHERE asset=%s AND gap=%s "
                "ORDER BY timestamp DESC LIMIT 20",
                (asset, gap),
            )
            rows = cur.fetchall()
            if len(rows) < 20:
                return None
            # rows are DESC, so rows[0] is latest
            closes = [float(r["close"]) for r in reversed(rows)]  # oldest first
            latest_close = closes[-1]
            sma20 = sum(closes) / len(closes)
            return latest_close > sma20
    finally:
        conn.close()


def get_deviation_threshold(asset, gap):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT deviation FROM st WHERE asset=%s AND gap=%s "
                "ORDER BY timestamp DESC LIMIT %s",
                (asset, gap, ROLLING_WINDOW),
            )
            rows = cur.fetchall()
            if len(rows) < 20:
                return None
            abs_devs = sorted([abs(float(r["deviation"])) for r in rows])
            idx = int(len(abs_devs) * DEV_PERCENTILE / 100)
            return abs_devs[min(idx, len(abs_devs) - 1)]
    finally:
        conn.close()


# ─── Signal Calculation ─────────────────────────────────────────────────────

def calculate_signal(asset, gap):
    rows = fetch_latest_rows(asset, gap)
    if not rows or len(rows) < 5:
        return None

    latest = rows[0]   # most recent row
    deviation = float(latest.get("deviation") or 0)
    sigma = float(latest.get("sigma") or 0)
    x = float(latest.get("x") or 0)

    threshold = get_deviation_threshold(asset, gap)
    avg_sigma = get_sigma_avg(asset, gap)

    if threshold is None or avg_sigma is None or avg_sigma <= 0:
        return None

    if abs(deviation) < threshold:
        return {
            "side": None,
            "deviation": deviation,
            "deviation_threshold": threshold,
            "x": x,
            "sigma": sigma,
            "avg_sigma": avg_sigma,
            "x_confirmed": False,
            "signal_strength": 0.0,
            "reason": "deviation within normal range",
        }

    side = "SHORT" if deviation > 0 else "LONG"

    is_inverted = asset in X_INVERTED_ASSETS
    if is_inverted:
        x_confirmed = (x < 0 and side == "SHORT") or (x > 0 and side == "LONG")
    else:
        x_confirmed = (x > 0 and side == "SHORT") or (x < 0 and side == "LONG")

    strength = min(abs(deviation) / (threshold * 2), 1.0)

    return {
        "side": side,
        "deviation": deviation,
        "deviation_threshold": threshold,
        "x": x,
        "sigma": sigma,
        "avg_sigma": avg_sigma,
        "x_confirmed": x_confirmed,
        "signal_strength": strength,
        "reason": f"deviation {deviation:.6f} > threshold {threshold:.6f}, x {'confirmed' if x_confirmed else 'NOT confirmed'}",
    }


def calculate_leverage(asset, sigma, avg_sigma, side=None):
    min_lev, max_lev = LEVERAGE_RANGES.get(asset, (8, 10))
    base = BASE_LEVERAGE_OVERRIDE.get(asset, min_lev)
    if avg_sigma and avg_sigma > 0 and sigma > 0:
        leverage = base / (sigma / avg_sigma)
    else:
        leverage = base
    leverage = max(min_lev, min(leverage, max_lev))
    # Cap short leverage
    if side == "SHORT" and leverage > MAX_SHORT_LEVERAGE:
        leverage = MAX_SHORT_LEVERAGE
    return int(round(leverage))


# ─── Hyperliquid Functions (copied exactly from zen.py) ──────────────────────

def _safe_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return float(default)


def _get_user_state():
    try:
        import requests
        requests.packages.urllib3.disable_warnings()
        from hyperliquid.info import Info
        from hyperliquid.utils import constants
        address = os.getenv("MAIN_ADDRESS", "")
        if not address:
            return {}
        info = Info(constants.MAINNET_API_URL, skip_ws=True)
        for attempt in range(3):
            try:
                return info.user_state(address)
            except Exception:
                if attempt < 2:
                    time.sleep(2)
                    continue
                return {}
    except Exception:
        return {}


def _resolve_available_balance_from_state(state):
    if not state or not isinstance(state, dict):
        return 0.0
    withdrawable = _safe_float(state.get("withdrawable", 0.0), 0.0)
    if withdrawable > 0:
        return round(withdrawable, 6)
    margin_summary = state.get("marginSummary", {}) or {}
    account_value = _safe_float(margin_summary.get("accountValue", 0.0), 0.0)
    total_margin_used = _safe_float(margin_summary.get("totalMarginUsed", 0.0), 0.0)
    derived_available = account_value - total_margin_used
    if derived_available > 0:
        return round(derived_available, 6)
    cross_summary = state.get("crossMarginSummary", {}) or {}
    cross_account_value = _safe_float(cross_summary.get("accountValue", 0.0), 0.0)
    cross_margin_used = _safe_float(cross_summary.get("totalMarginUsed", 0.0), 0.0)
    cross_available = cross_account_value - cross_margin_used
    if cross_available > 0:
        return round(cross_available, 6)
    total_raw_usd = _safe_float(margin_summary.get("totalRawUsd", 0.0), 0.0)
    return round(max(total_raw_usd, 0.0), 6)


def _get_spot_balance():
    try:
        import requests
        requests.packages.urllib3.disable_warnings()
        from hyperliquid.utils import constants
        address = os.getenv("MAIN_ADDRESS", "")
        if not address:
            return 0.0
        resp = requests.post(
            f"{constants.MAINNET_API_URL}/info",
            json={"type": "spotClearinghouseState", "user": address},
            timeout=10,
        )
        data = resp.json()
        balances = data.get("balances", []) if isinstance(data, dict) else []
        for b in balances:
            if isinstance(b, dict) and b.get("coin") == "USDC":
                total = _safe_float(b.get("total", 0.0), 0.0)
                hold = _safe_float(b.get("hold", 0.0), 0.0)
                available = total - hold
                if available > 0:
                    return round(available, 6)
        return 0.0
    except Exception:
        return 0.0


def get_account_balance():
    """Query deployable Hyperliquid balance. Checks perp first, then spot."""
    state = _get_user_state()
    perp_balance = _resolve_available_balance_from_state(state)
    if perp_balance > 0:
        return perp_balance
    return _get_spot_balance()


def get_open_positions():
    """Fetch current open positions from Hyperliquid."""
    try:
        import requests
        requests.packages.urllib3.disable_warnings()
        from hyperliquid.info import Info
        from hyperliquid.utils import constants
        address = os.getenv("MAIN_ADDRESS", "")
        if not address:
            return []
        info = Info(constants.MAINNET_API_URL, skip_ws=True)
        for attempt in range(3):
            try:
                state = info.user_state(address)
                break
            except Exception:
                if attempt < 2:
                    time.sleep(2)
                    continue
                return []
        positions = []
        if state and isinstance(state, dict):
            asset_positions = state.get("assetPositions", [])
            for pos in asset_positions:
                if isinstance(pos, dict):
                    position = pos.get("position", {})
                    if not position:
                        continue
                    coin = position.get("coin", "")
                    szi = float(position.get("szi", 0))
                    if szi == 0:
                        continue
                    position_value = float(position.get("positionValue", 0))
                    current_price = abs(position_value / szi) if szi != 0 else 0
                    entry_price = float(position.get("entryPx", 0))
                    margin_used = float(position.get("marginUsed", 0))
                    unrealized_pnl = float(position.get("unrealizedPnl", 0))
                    asset = coin
                    if asset.startswith("k") and len(asset) > 1:
                        asset = asset[1:]
                    positions.append({
                        "asset": asset,
                        "market": coin,
                        "side": "LONG" if szi > 0 else "SHORT",
                        "size": abs(szi),
                        "entry_price": entry_price,
                        "current_price": current_price,
                        "margin_used": margin_used,
                        "unrealized_pnl": unrealized_pnl,
                    })
        return positions
    except Exception:
        return []


# ─── Trade Execution (copied exactly from zen.py) ────────────────────────────

HL_ASSET_SYMBOL_MAP = {
    "PEPE": "kPEPE",
    "LUNC": "kLUNC",
}
HL_SYMBOL_ASSET_MAP = {v: k for k, v in HL_ASSET_SYMBOL_MAP.items()}


def to_hl_market_symbol(asset: str) -> str:
    return HL_ASSET_SYMBOL_MAP.get(str(asset or "").upper(), str(asset or "").upper())


def to_strategy_asset(asset: str) -> str:
    upper_asset = str(asset or "").upper()
    return HL_SYMBOL_ASSET_MAP.get(upper_asset, upper_asset)


def _fetch_mid_price(exchange, asset):
    coin = str(asset or "")
    try:
        coin = exchange.info.name_to_coin.get(asset, asset)
        dex = coin.split(":")[0] if ":" in coin else ""
        mids = exchange.info.all_mids(dex)
        raw_mid = mids.get(coin) or mids.get(asset)
        if raw_mid is not None:
            mid = float(raw_mid)
            if mid > 0:
                return mid
    except Exception:
        pass
    try:
        all_mids = exchange.info.all_mids("")
        raw_mid = all_mids.get(coin) or all_mids.get(asset)
        if raw_mid is not None:
            mid = float(raw_mid)
            if mid > 0:
                return mid
        prefixed = f"xyz:{coin}" if ":" not in coin else None
        if prefixed:
            raw_mid = all_mids.get(prefixed) or all_mids.get(f"xyz:{asset}")
            if raw_mid is not None:
                mid = float(raw_mid)
                if mid > 0:
                    return mid
    except Exception:
        pass
    try:
        meta_ctxs = exchange.info.meta_and_asset_ctxs()
        for asset_ctx in meta_ctxs:
            ctx_coin = asset_ctx.get("coin", "") if isinstance(asset_ctx, dict) else ""
            if ctx_coin == coin or ctx_coin == asset:
                mid_val = asset_ctx.get("midPx") or asset_ctx.get("mark") or asset_ctx.get("oraclePx")
                if mid_val is not None:
                    mid = float(mid_val)
                    if mid > 0:
                        return mid
    except Exception:
        pass
    return None


def _exchange_user_address(exchange):
    address = exchange.wallet.address
    if getattr(exchange, "account_address", None):
        address = exchange.account_address
    if getattr(exchange, "vault_address", None):
        address = exchange.vault_address
    return address


def _asset_sz_decimals(exchange, asset):
    coin = exchange.info.name_to_coin.get(asset, asset)
    asset_id = exchange.info.coin_to_asset[coin]
    return exchange.info.asset_to_sz_decimals[asset_id]


def _normalize_order_size(exchange, asset, raw_size):
    try:
        size = float(raw_size)
    except Exception:
        return None
    if size <= 0:
        return None
    try:
        sz_decimals = _asset_sz_decimals(exchange, asset)
        factor = 10 ** sz_decimals
        normalized = math.floor(size * factor) / factor
        min_step = 1 / factor
        if normalized < min_step:
            normalized = min_step
        return normalized
    except Exception:
        return None


def _resolve_limit_price(exchange, asset, is_buy, price=None):
    def _normalize(px):
        try:
            coin = exchange.info.name_to_coin.get(asset, asset)
            asset_id = exchange.info.coin_to_asset[coin]
            sz_decimals = exchange.info.asset_to_sz_decimals[asset_id]
            is_spot = asset_id >= 10_000
            max_decimals = (8 if is_spot else 6) - sz_decimals
            rounded = round(float(f"{float(px):.5g}"), max_decimals)
            return rounded if rounded > 0 else None
        except Exception:
            return None
    try:
        if price is not None and float(price) > 0:
            normalized = _normalize(price)
            if normalized is not None:
                return normalized
    except Exception:
        pass
    mid = _fetch_mid_price(exchange, asset)
    if mid is None:
        return None
    edge = 0.0002
    raw = mid * (1 + edge if is_buy else 1 - edge)
    normalized = _normalize(raw)
    if normalized is not None:
        return normalized
    try:
        return exchange._slippage_price(asset, is_buy, edge, px=mid)
    except Exception:
        return None


def _extract_exchange_error(result):
    try:
        if isinstance(result, dict):
            if result.get("status") not in (None, "ok"):
                return str(result.get("status"))
            payload = result.get("response", {})
            data = payload.get("data", {}) if isinstance(payload, dict) else {}
            statuses = data.get("statuses", []) if isinstance(data, dict) else []
            for status_item in statuses:
                if isinstance(status_item, dict) and status_item.get("error"):
                    return str(status_item.get("error"))
    except Exception:
        return None
    return None


def _place_limit_order(exchange, asset, is_buy, size, reduce_only=False, price=None, tif="Gtc"):
    limit_px = _resolve_limit_price(exchange, asset, is_buy, price)
    if limit_px is None:
        if reduce_only:
            return exchange.market_close(asset, size if size and size > 0 else None)
        return exchange.market_open(asset, is_buy, size)
    return exchange.order(
        asset, is_buy, size, limit_px,
        order_type={"limit": {"tif": tif}},
        reduce_only=reduce_only,
    )


def _place_limit_close(exchange, asset, side=None, size=None, price=None):
    close_size = size if size and size > 0 else None
    close_is_buy = side.upper() == "SHORT" if side else None
    inferred_size, inferred_is_buy = _get_position_size_and_close_side(exchange, asset)
    if close_size is None:
        close_size = inferred_size
    if close_is_buy is None:
        close_is_buy = inferred_is_buy
    if close_is_buy is None or close_size is None or close_size <= 0:
        return exchange.market_close(asset)
    return _place_limit_order(exchange, asset, close_is_buy, close_size, reduce_only=True, price=price, tif="Ioc")


def _get_position_size_and_close_side(exchange, asset):
    try:
        address = _exchange_user_address(exchange)
        dex = asset.split(":")[0] if ":" in asset else ""
        state = exchange.info.user_state(address, dex)
        for pos in state.get("assetPositions", []):
            item = pos.get("position", {})
            if item.get("coin") != asset:
                continue
            szi = float(item.get("szi", 0) or 0)
            if szi == 0:
                continue
            return abs(szi), (szi < 0)
    except Exception:
        return None, None
    return None, None


def _order_has_fill(result):
    try:
        if not isinstance(result, dict):
            return False
        payload = result.get("response", {})
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        statuses = data.get("statuses", []) if isinstance(data, dict) else []
        for status_item in statuses:
            if isinstance(status_item, dict) and status_item.get("filled"):
                return True
    except Exception:
        return False
    return False


def _confirm_position_closed(exchange, asset, retries=4, delay_s=0.35):
    for _ in range(retries):
        snapshot = _get_position_snapshot(exchange, asset)
        if not snapshot or abs(float(snapshot.get("size", 0) or 0)) <= 0:
            return True
        time.sleep(delay_s)
    return False


def _get_position_snapshot(exchange, asset):
    try:
        address = _exchange_user_address(exchange)
        dex = asset.split(":")[0] if ":" in asset else ""
        state = exchange.info.user_state(address, dex)
        for pos in state.get("assetPositions", []):
            item = pos.get("position", {})
            if item.get("coin") != asset:
                continue
            szi = float(item.get("szi", 0) or 0)
            lev_data = item.get("leverage", {}) if isinstance(item.get("leverage"), dict) else {}
            lev_raw = lev_data.get("value", 0)
            try:
                lev_val = int(float(lev_raw or 0))
            except Exception:
                lev_val = 0
            lev_type = lev_data.get("type")
            return {"size": szi, "leverage": lev_val if lev_val > 0 else None, "leverage_type": lev_type}
    except Exception:
        return None
    return None


def _is_cross_mode(lev_type):
    if lev_type is None:
        return None
    txt = str(lev_type).strip().lower()
    if "cross" in txt:
        return True
    if "isolated" in txt:
        return False
    return None


def _apply_leverage_setting(exchange, asset, leverage_val, isolated):
    update_result = exchange.update_leverage(leverage_val, asset, is_cross=(not isolated))
    update_error = _extract_exchange_error(update_result)
    if update_error:
        detail = str(update_result)[:240] if update_result is not None else ""
        if detail and detail != update_error:
            return False, f"update_leverage_failed:{update_error}:{detail}"
        return False, f"update_leverage_failed:{update_error}"
    return True, None


def _confirm_position_leverage(exchange, asset, leverage_val, isolated, retries=6, delay_s=0.35):
    for _ in range(retries):
        snapshot = _get_position_snapshot(exchange, asset)
        if snapshot and abs(float(snapshot.get("size", 0) or 0)) > 0:
            observed_lev = snapshot.get("leverage")
            observed_cross = _is_cross_mode(snapshot.get("leverage_type"))
            lev_ok = observed_lev == leverage_val
            mode_ok = (observed_cross is None) or (observed_cross == (not isolated))
            if lev_ok and mode_ok:
                return True, None
            ok, err = _apply_leverage_setting(exchange, asset, leverage_val, isolated)
            if not ok:
                return False, err
        time.sleep(delay_s)
    snapshot = _get_position_snapshot(exchange, asset)
    if snapshot and abs(float(snapshot.get("size", 0) or 0)) > 0:
        observed_lev = snapshot.get("leverage")
        observed_cross = _is_cross_mode(snapshot.get("leverage_type"))
        return False, f"leverage_mismatch requested={leverage_val} observed={observed_lev} mode_cross={observed_cross}"
    return True, None


def clamp_leverage_for_asset(asset, leverage):
    min_lev, max_lev = LEVERAGE_RANGES.get(asset, (8, 10))
    if leverage is None:
        return min_lev
    try:
        lev = int(leverage)
    except Exception:
        lev = min_lev
    return max(min_lev, min(lev, max_lev))


def execute_trade(asset, action, side, size, order_type="MARKET", price=None, reduce_only=False, leverage=None, isolated=True, size_in_usd=False):
    """Execute trade on Hyperliquid (copied exactly from zen.py)."""
    try:
        import requests
        requests.packages.urllib3.disable_warnings()
        from hyperliquid.exchange import Exchange
        from hyperliquid.utils import constants
        import eth_account

        secret = os.getenv("HL_SECRET", "")
        if not secret:
            return {"status": "error", "error": "HL_SECRET not set"}

        account = eth_account.Account.from_key(secret)
        account_address = os.getenv("HL_ACCOUNT_ADDRESS") or os.getenv("MAIN_ADDRESS") or None
        vault_address = os.getenv("HL_VAULT_ADDRESS") or None
        exchange_kwargs = {}
        if account_address:
            exchange_kwargs["account_address"] = account_address
        if vault_address:
            exchange_kwargs["vault_address"] = vault_address
        exchange = Exchange(account, constants.MAINNET_API_URL, **exchange_kwargs)

        strategy_asset = to_strategy_asset(asset)
        market_asset = to_hl_market_symbol(strategy_asset)

        is_buy = side.upper() == "LONG" if side else False
        trade_size = float(size) if size is not None else 0.0

        leverage_val = clamp_leverage_for_asset(strategy_asset, leverage) if leverage is not None else None
        leverage_configured = False
        leverage_warning = None

        if action in ["MARKET_OPEN", "LIMIT_OPEN", "REVERSE"] and size_in_usd:
            mid = _fetch_mid_price(exchange, market_asset)
            if mid is None or mid <= 0:
                return {"status": "error", "error": "Cannot resolve mid price for sizing"}
            trade_size = trade_size / mid

        if action in ["MARKET_OPEN", "LIMIT_OPEN", "REVERSE", "TP"]:
            normalized_size = _normalize_order_size(exchange, market_asset, trade_size)
            if normalized_size is None:
                return {"status": "error", "error": "Invalid normalized order size"}
            trade_size = normalized_size
        elif action in ["MARKET_CLOSE", "LIMIT_CLOSE"] and trade_size > 0:
            normalized_size = _normalize_order_size(exchange, market_asset, trade_size)
            if normalized_size is None:
                return {"status": "error", "error": "Invalid normalized close size"}
            trade_size = normalized_size

        for attempt in range(3):
            try:
                if action in ["MARKET_OPEN", "LIMIT_OPEN"]:
                    if leverage_val is not None and not leverage_configured:
                        ok, err = _apply_leverage_setting(exchange, market_asset, leverage_val, isolated)
                        if not ok:
                            leverage_warning = err
                        else:
                            leverage_configured = True
                    if order_type == "MARKET":
                        result = exchange.market_open(market_asset, is_buy, trade_size)
                    else:
                        result = _place_limit_order(exchange, market_asset, is_buy, trade_size, reduce_only=reduce_only, price=price, tif="Ioc")

                elif action in ["MARKET_CLOSE", "LIMIT_CLOSE"]:
                    if order_type == "MARKET":
                        result = exchange.market_close(market_asset, trade_size if trade_size and trade_size > 0 else None)
                    else:
                        result = _place_limit_close(exchange, market_asset, side=side, size=trade_size, price=price)

                elif action == "ADD_MARGIN":
                    result = exchange.update_isolated_margin(size, market_asset)

                elif action == "REDUCE_MARGIN":
                    result = exchange.update_isolated_margin(-abs(size), market_asset)

                elif action in ("ADD_LEVERAGE", "REDUCE_LEVERAGE"):
                    requested = leverage if leverage is not None else (int(size) if size else 10)
                    leverage_val = clamp_leverage_for_asset(strategy_asset, requested)
                    ok, err = _apply_leverage_setting(exchange, market_asset, leverage_val, isolated)
                    if not ok:
                        return {"status": "error", "error": err}
                    confirm_ok, confirm_err = _confirm_position_leverage(exchange, market_asset, leverage_val, isolated)
                    if not confirm_ok:
                        return {"status": "error", "error": confirm_err}
                    result = {"status": "ok", "response": {"type": "default"}}

                elif action == "REVERSE":
                    if order_type == "MARKET":
                        exchange.market_close(market_asset)
                    else:
                        _place_limit_close(exchange, market_asset, side=side)
                    new_is_buy = not is_buy
                    if leverage_val is not None and not leverage_configured:
                        ok, err = _apply_leverage_setting(exchange, market_asset, leverage_val, isolated)
                        if not ok:
                            leverage_warning = err
                        else:
                            leverage_configured = True
                    if order_type == "MARKET":
                        result = exchange.market_open(market_asset, new_is_buy, trade_size)
                    else:
                        result = _place_limit_order(exchange, market_asset, new_is_buy, trade_size, price=price, tif="Ioc")

                elif action == "TP":
                    result = _place_limit_close(exchange, market_asset, side=side, size=trade_size, price=price)

                elif action == "SL":
                    result = exchange.market_close(market_asset, trade_size if trade_size and trade_size > 0 else None)

                else:
                    return {"status": "error", "error": f"Unknown action: {action}"}

                exchange_error = _extract_exchange_error(result)
                if exchange_error:
                    return {"status": "error", "error": exchange_error, "response": str(result)[:200] if result else "N/A"}

                if action in ["MARKET_OPEN", "LIMIT_OPEN", "REVERSE"] and leverage_val is not None:
                    filled = True if order_type == "MARKET" else _order_has_fill(result)
                    if filled:
                        confirm_ok, confirm_err = _confirm_position_leverage(exchange, market_asset, leverage_val, isolated)
                        if not confirm_ok:
                            leverage_warning = f"{leverage_warning}; {confirm_err}" if leverage_warning else confirm_err

                filled = True
                if action in ["LIMIT_OPEN", "REVERSE", "TP"] and order_type != "MARKET":
                    filled = _order_has_fill(result)
                elif action in ["MARKET_CLOSE", "LIMIT_CLOSE"]:
                    order_filled = True if order_type == "MARKET" else _order_has_fill(result)
                    filled = order_filled and _confirm_position_closed(exchange, market_asset)

                payload = {"status": "success", "filled": filled, "used_leverage": leverage_val, "response": str(result)[:200] if result else "OK"}
                if leverage_warning:
                    payload["warning"] = leverage_warning
                return payload

            except Exception as e:
                if attempt < 2 and "SSL" in str(e):
                    time.sleep(2)
                    continue
                return {"status": "error", "error": str(e)[:100]}

        return {"status": "error", "error": "Max retries"}

    except Exception as e:
        return {"status": "error", "error": str(e)[:100]}


# ─── Close Condition Checks ─────────────────────────────────────────────────

def check_close_conditions(position, current_sigma, current_deviation):
    entry_sigma = position.get("entry_sigma", 0)
    entry_deviation = position.get("entry_deviation", 0)
    candles_held = position.get("candles_held", 0)
    max_candles = position.get("max_candles", 15)
    stop_loss_price = position.get("stop_loss_price", 0)
    current_price = position.get("current_price", 0)
    side = position.get("side", "")

    # 1. Stop loss hit
    if stop_loss_price > 0 and current_price > 0:
        if side == "LONG" and current_price <= stop_loss_price:
            return True, "stop_loss", "MARKET", 1.0
        if side == "SHORT" and current_price >= stop_loss_price:
            return True, "stop_loss", "MARKET", 1.0

    # 2. Deviation crossed zero (full mean reversion) → close all
    if entry_deviation != 0:
        if (entry_deviation > 0 and current_deviation <= 0) or (entry_deviation < 0 and current_deviation >= 0):
            return True, "deviation_zero", "LIMIT", 1.0

    # 3. Deviation mean-reverted 50% → close 100% (full profit take)
    if entry_deviation != 0:
        half_deviation = abs(entry_deviation) * 0.5
        current_abs = abs(current_deviation)
        if current_abs <= half_deviation:
            return True, "deviation_50pct_mean_revert", "LIMIT", 1.0

    # 3.5 Early kill: no mean reversion progress after 5 candles
    # If position hasn't moved at all toward mean reversion, kill it before time_limit
    if candles_held >= 5 and candles_held < max_candles:
        if entry_deviation != 0:
            progress = 1.0 - (abs(current_deviation) / abs(entry_deviation))
            # No progress at all (price moved away or stayed flat)
            if progress <= 0:
                return True, "early_kill_no_progress", "MARKET", 1.0

    # 3.6 Per-position unrealized PnL stop with time-based tolerance
    # Early (1-5 candles): allow -7% drawdown (normal noise)
    # Mid (5-15 candles): tighten to -5% (should see some reversion)
    # Late (15+ candles): tighten to -3% (either working or not)
    # Also check for bounce recovery: if PnL was worse and recovered, don't close
    unrealized_pnl_pct = position.get("unrealized_pnl_pct", 0)
    prev_pnl_pct = position.get("prev_unrealized_pnl_pct", unrealized_pnl_pct)
    if candles_held <= 5:
        pnl_stop_threshold = -7.0
    elif candles_held <= 15:
        pnl_stop_threshold = -5.0
    else:
        pnl_stop_threshold = -3.0
    if unrealized_pnl_pct <= pnl_stop_threshold:
        # Check bounce recovery: if PnL improved >2% from its worst point, hold
        pnl_bounce = unrealized_pnl_pct - prev_pnl_pct
        if pnl_bounce > 2.0:
            return False, "hold_pnl_bounce", "NONE", 0
        return True, f"pnl_stop_{pnl_stop_threshold:.0f}pct", "MARKET", 1.0

    # 4. Sigma dropped 30% (move losing energy)
    if entry_sigma > 0 and current_sigma > 0:
        if current_sigma < entry_sigma * SIGMA_DROP_CLOSE:
            return True, "sigma_drop_30pct", "LIMIT", 1.0

    # 5. Sigma spiked 50% (volatility explosion) — only close if position is losing
    #    If winning, the spike may be the move we want; don't kill winners
    if entry_sigma > 0 and current_sigma > 0:
        if current_sigma > entry_sigma * SIGMA_SPIKE_CLOSE:
            entry_price = position.get("entry_price", 0)
            unrealized_pnl_pct = position.get("unrealized_pnl_pct", 0)
            # Only sigma-spike-close if losing or flat; let winners run
            if unrealized_pnl_pct <= 0:
                return True, "sigma_spike_50pct", "MARKET", 1.0

    # 6. Time limit reached — always extend, never force-close on time alone
    if candles_held >= max_candles:
        if entry_deviation != 0:
            progress = 1.0 - (abs(current_deviation) / abs(entry_deviation))
            # If any mean reversion is happening (>5% progress), extend up to 3x
            if progress > 0.05 and candles_held < max_candles * 3:
                return False, "hold", "NONE", 0
            # If no progress at all and held 3x max, give up
            if progress <= 0 and candles_held >= max_candles * 3:
                return True, "time_limit_stalled", "MARKET", 1.0
        # If deviation already crossed zero, deviation_zero caught above
        # If we hit 2x max with no clear signal, extend once more to 3x
        if candles_held < max_candles * 3:
            return False, "hold", "NONE", 0
        # Absolute max: close to free capital
        return True, "time_limit", "MARKET", 1.0

    return False, "hold", "NONE", 0


# ─── Logging ─────────────────────────────────────────────────────────────────

def load_runtime():
    runtime_file = LOG_DIR / "runtime.json"
    if runtime_file.exists():
        with open(runtime_file) as f:
            return json.load(f)
    return {"positions": {}, "stats": {"total_trades": 0, "wins": 0, "losses": 0, "total_pnl": 0.0}}


def save_runtime(runtime):
    runtime_file = LOG_DIR / "runtime.json"
    with open(runtime_file, "w") as f:
        json.dump(runtime, f, indent=2, default=str)


def log_run(log_data):
    today = datetime.now().strftime("%Y-%m-%d")
    log_file = LOG_DIR / f"owl_{today}.jsonl"
    with open(log_file, "a") as f:
        f.write(json.dumps(log_data, default=str) + "\n")


def log_close(position, close_reason, close_price, gross_pnl, fee, net_pnl):
    today = datetime.now().strftime("%Y-%m-%d")
    log_file = LOG_DIR / f"closes_{today}.jsonl"
    entry = {
        "timestamp": datetime.now().isoformat(),
        "asset": position.get("asset"),
        "side": position.get("side"),
        "entry_price": position.get("entry_price"),
        "close_price": close_price,
        "size": position.get("size"),
        "leverage": position.get("leverage"),
        "gross_pnl": round(gross_pnl, 4),
        "fee": round(fee, 4),
        "net_pnl": round(net_pnl, 4),
        "close_reason": close_reason,
        "hold_time_candles": position.get("candles_held", 0),
        "entry_deviation": position.get("entry_deviation"),
        "entry_sigma": position.get("entry_sigma"),
    }
    with open(log_file, "a") as f:
        f.write(json.dumps(entry, default=str) + "\n")


# ─── Main Cycle ─────────────────────────────────────────────────────────────

def run_cycle(dry_run=False):
    run_start = time.time()
    now = datetime.now().isoformat()
    log_data = {
        "timestamp": now,
        "dry_run": dry_run,
        "signals": {},
        "actions": [],
        "errors": [],
    }

    runtime = load_runtime()
    balance = get_account_balance()

    open_positions = get_open_positions()
    # Build open_asset_map from API positions, but enrich with runtime metadata (gap, entry data, candles_held)
    open_asset_map = {}
    for p in open_positions:
        if 'error' not in p:
            asset = p['asset']
            # Start with API position data
            enriched_pos = p.copy()
            # Try to find matching runtime position for this asset across all gaps
            runtime_pos = None
            runtime_gap = None
            for gap in GAPS:
                pos_key = f'{asset}_{gap}'
                if pos_key in runtime.get('positions', {}):
                    runtime_pos = runtime['positions'][pos_key]
                    runtime_gap = gap
                    break
            if runtime_pos:
                # Merge: keep API fields (current_price, size, side) but take entry data from runtime
                for key in ['entry_price', 'entry_sigma', 'entry_deviation', 'candles_held', 'stop_loss_price', 'leverage', 'gap']:
                    if key in runtime_pos:
                        enriched_pos[key] = runtime_pos[key]
                # Ensure gap is set from runtime
                enriched_pos['gap'] = runtime_gap
            else:
                # Fallback: use position's gap if available, otherwise default to 15m and initialize missing fields
                enriched_pos.setdefault('gap', '15m')
                enriched_pos.setdefault('entry_price', 0.0)
                enriched_pos.setdefault('entry_sigma', 0.0)
                enriched_pos.setdefault('entry_deviation', 0.0)
                enriched_pos.setdefault('candles_held', 0)
                enriched_pos.setdefault('stop_loss_price', 0.0)
                enriched_pos.setdefault('leverage', 0)
            
            # Set max_candles based on gap
            pos_gap = enriched_pos.get('gap', '15m')
            enriched_pos['max_candles'] = MAX_HOLD_CANDLES.get(pos_gap, 15)
            
            open_asset_map[asset] = enriched_pos

    log_data['open_positions'] = open_asset_map

    # ── Step 1: Manage existing positions ──
    for asset, pos in list(open_asset_map.items()):
        gap = pos.get('gap', '15m')
        current_price = pos.get('current_price', 0)

        rows = fetch_latest_rows(asset, gap, limit=5)
        if not rows:
            continue

        latest = rows[0]   # most recent row
        current_sigma = float(latest.get('sigma') or 0)
        current_deviation = float(latest.get('deviation') or 0)

        pos['current_price'] = float(latest.get('close') or current_price)
        # Increment candles_held and persist it back to runtime
        pos['candles_held'] = pos.get('candles_held', 0) + 1
        # Persist updated candles_held (and ensure other runtime fields are present)
        pos_key = f'{asset}_{gap}'
        if pos_key not in runtime['positions']:
            runtime['positions'][pos_key] = {}
        runtime['positions'][pos_key]['candles_held'] = pos['candles_held']

        entry_price = pos.get("entry_price", 0)
        size = pos.get("size", 0)
        if entry_price > 0 and size > 0:
            # Save previous PnL for bounce detection
            pos["prev_unrealized_pnl_pct"] = pos.get("unrealized_pnl_pct", 0)
            if pos["side"] == "LONG":
                pos["unrealized_pnl_pct"] = (pos["current_price"] - entry_price) / entry_price * 100
            else:
                pos["unrealized_pnl_pct"] = (entry_price - pos["current_price"]) / entry_price * 100

        should_close, close_reason, close_type, close_pct = check_close_conditions(pos, current_sigma, current_deviation)

        if should_close:
            action = "MARKET_CLOSE" if close_type == "MARKET" else "LIMIT_CLOSE"
            close_size = pos.get("size", 0) * close_pct if close_pct < 1.0 else pos.get("size", 0)
            log_entry = {
                "asset": asset,
                "action": action,
                "reason": close_reason,
                "side": pos["side"],
                "entry_price": pos.get("entry_price"),
                "current_price": pos.get("current_price"),
                "unrealized_pnl_pct": pos.get("unrealized_pnl_pct", 0),
                "candles_held": pos.get("candles_held", 0),
                "close_pct": close_pct,
            }

            if not dry_run:
                # For LIMIT close: retry twice within same run before falling back to MARKET_CLOSE
                close_succeeded = False
                if action == "LIMIT_CLOSE":
                    for close_attempt in range(3):
                        result = execute_trade(
                            asset=pos["market"],
                            action="LIMIT_CLOSE",
                            side=pos["side"],
                            size=close_size,
                            order_type="LIMIT",
                        )
                        log_entry["result"] = result
                        if result.get("status") == "success":
                            # Verify position actually closed
                            time.sleep(10)
                            snap = get_open_positions()
                            still_open = any(p["asset"] == asset for p in snap)
                            if not still_open:
                                close_succeeded = True
                                break
                        # If first attempt failed, wait and retry
                        if close_attempt == 0:
                            time.sleep(10)
                    # If both limit attempts failed, force market close
                    if not close_succeeded:
                        result = execute_trade(
                            asset=pos["market"],
                            action="MARKET_CLOSE",
                            side=pos["side"],
                            size=close_size,
                            order_type="MARKET",
                        )
                        log_entry["result"] = result
                        log_entry["fallback"] = "market_close_after_3_limit_fails"
                else:
                    result = execute_trade(
                        asset=pos["market"],
                        action=action,
                        side=pos["side"],
                        size=close_size,
                        order_type=close_type,
                    )
                    log_entry["result"] = result

                if result.get("status") == "success":
                    entry_price = pos.get("entry_price", 0)
                    close_price = pos.get("current_price", 0)
                    closed_size = close_size
                    if pos["side"] == "LONG":
                        gross_pnl = (close_price - entry_price) * closed_size
                    else:
                        gross_pnl = (entry_price - close_price) * closed_size
                    if close_type == "MARKET":
                        fee = (entry_price + close_price) * closed_size * 0.00034
                    else:
                        fee = (entry_price + close_price) * closed_size * 0.00010
                    net_pnl = gross_pnl - fee

                    log_close(pos, close_reason, close_price, gross_pnl, fee, net_pnl)

                    if close_pct >= 1.0:
                        runtime["stats"]["total_trades"] += 1
                        runtime["stats"]["total_pnl"] += net_pnl
                        if net_pnl > 0:
                            runtime["stats"]["wins"] += 1
                        else:
                            runtime["stats"]["losses"] += 1
                        pos_key = f"{asset}_{gap}"
                        runtime["positions"].pop(pos_key, None)
                    else:
                        pos["size"] = pos.get("size", 0) - close_size
                        pos_key = f"{asset}_{gap}"
                        if pos_key in runtime["positions"]:
                            runtime["positions"][pos_key]["size"] = pos["size"]

            log_data["actions"].append(log_entry)

        else:
            # Check add leverage
            entry_sigma = pos.get("entry_sigma", 0)
            unrealized_pnl_pct = pos.get("unrealized_pnl_pct", 0)

            if unrealized_pnl_pct > 0.5 and current_sigma > entry_sigma * 1.1:
                current_lev = pos.get("leverage", 0)
                min_lev, max_lev = LEVERAGE_RANGES.get(asset, (8, 10))
                new_lev = min(current_lev + 1, max_lev)
                if new_lev > current_lev:
                    log_entry = {"asset": asset, "action": "ADD_LEVERAGE", "reason": "winning_and_sigma_expanding", "current_lev": current_lev, "new_lev": new_lev, "unrealized_pnl_pct": unrealized_pnl_pct}
                    if not dry_run:
                        result = execute_trade(asset=pos["market"], action="ADD_LEVERAGE", side=pos["side"], size=0, leverage=new_lev)
                        log_entry["result"] = result
                        if result.get("status") == "success":
                            pos["leverage"] = new_lev
                    log_data["actions"].append(log_entry)

            # Check reduce leverage
            if current_sigma < entry_sigma * 0.8 and pos.get("leverage", 0) > LEVERAGE_RANGES.get(asset, (8, 10))[0]:
                current_lev = pos.get("leverage", 0)
                new_lev = max(current_lev - 2, LEVERAGE_RANGES.get(asset, (8, 10))[0])
                log_entry = {"asset": asset, "action": "REDUCE_LEVERAGE", "reason": "sigma_dropping", "current_lev": current_lev, "new_lev": new_lev}
                if not dry_run:
                    result = execute_trade(asset=pos["market"], action="REDUCE_LEVERAGE", side=pos["side"], size=0, leverage=new_lev)
                    log_entry["result"] = result
                    if result.get("status") == "success":
                        pos["leverage"] = new_lev
                log_data["actions"].append(log_entry)

    # ── Step 2: Look for new entries (with reversal logic) ──
    # Balance check is handled inside the entry logic below
        # First: check for reversals — existing positions with opposite signal
        for asset, pos in list(open_asset_map.items()):
            gap = pos.get("gap", "15m")
            signal = calculate_signal(asset, gap)
            if not signal or not signal["side"]:
                continue
            # Check if new signal is opposite to existing position
            existing_side = pos.get("side", "")
            new_side = signal["side"]
            if existing_side == new_side:
                continue  # Same direction, skip
            # Opposite direction — check reversal conditions
            unrealized_pnl = pos.get("unrealized_pnl", 0)
            candles_held = pos.get("candles_held", 0)
            signal_strength = signal.get("signal_strength", 0)
            # Only reverse if: losing, held for 3+ candles, strong signal
            if unrealized_pnl < 0 and candles_held >= 3 and signal_strength > 0.6:
                log_entry = {
                    "asset": asset,
                    "action": "REVERSE",
                    "reason": f"opposite_signal_strength_{signal_strength:.2f}",
                    "existing_side": existing_side,
                    "new_side": new_side,
                    "unrealized_pnl": unrealized_pnl,
                    "candles_held": candles_held,
                }
                if not dry_run:
                    # Close old position
                    close_result = execute_trade(
                        asset=pos["market"],
                        action="MARKET_CLOSE",
                        side=pos["side"],
                        size=pos.get("size", 0),
                        order_type="MARKET",
                    )
                    log_entry["close_result"] = close_result
                    if close_result.get("status") == "success":
                        # Open new position in signal direction
                        new_size_usd = balance * POSITION_BUDGET_PCT_STRONG
                        new_sigma = signal.get("sigma", 0)
                        new_avg_sigma = signal.get("avg_sigma", 0)
                        new_leverage = calculate_leverage(asset, new_sigma, new_avg_sigma, side=new_side)
                        rows = fetch_latest_rows(asset, gap, 1)
                        if rows:
                            current_price = float(rows[-1].get("close") or 0)
                            if current_price > 0:
                                new_size = new_size_usd * new_leverage / current_price
                                open_result = execute_trade(
                                    asset=pos["market"],
                                    action="MARKET_OPEN",
                                    side=new_side,
                                    size=new_size,
                                    order_type="MARKET",
                                    leverage=new_leverage,
                                )
                                log_entry["open_result"] = open_result
                                if open_result.get("status") == "success":
                                    pos_key = f"{asset}_{gap}"
                                    runtime["positions"][pos_key] = {
                                        "asset": asset,
                                        "market": pos["market"],
                                        "side": new_side,
                                        "gap": gap,
                                        "size": new_size,
                                        "entry_price": current_price,
                                        "stop_loss_price": current_price * (1 - new_sigma * STOP_LOSS_SIGMA_MULT) if new_side == "LONG" else current_price * (1 + new_sigma * STOP_LOSS_SIGMA_MULT),
                                        "leverage": new_leverage,
                                        "entry_deviation": signal.get("deviation", 0),
                                        "entry_sigma": new_sigma,
                                        "candles_held": 0,
                                        "current_price": current_price,
                                        "entry_time": now,
                                        "max_candles": MAX_HOLD_CANDLES.get(gap, 15),
                                    }
                                    open_asset_map[asset] = runtime["positions"][pos_key]
                log_data["actions"].append(log_entry)

        # Second: normal new entries (skip assets already in position)
        # Check usable balance — skip all entries if balance too low
        if balance < MIN_BALANCE_TO_OPEN:
            # Check if closing any losing position would free enough balance
            balance_freed_by_close = False
            for asset, pos in list(open_asset_map.items()):
                unrealized_pnl = pos.get("unrealized_pnl", 0)
                if unrealized_pnl < 0:
                    # Estimate margin that would be freed by closing this position
                    margin_used = pos.get("margin_used", 0)
                    if margin_used > 0 and (balance + margin_used) >= MIN_BALANCE_AFTER_CLOSE:
                        # Close this losing position first
                        close_result = execute_trade(
                            asset=pos["market"],
                            action="MARKET_CLOSE",
                            side=pos["side"],
                            size=pos.get("size", 0),
                            order_type="MARKET",
                        )
                        if close_result.get("status") == "success":
                            balance += margin_used
                            balance_freed_by_close = True
                            pos_key = f"{asset}_{pos.get('gap','15m')}"
                            runtime["positions"].pop(pos_key, None)
                            open_asset_map.pop(asset, None)
                            log_data["actions"].append({
                                "asset": asset, "action": "MARKET_CLOSE",
                                "reason": "free_balance_for_new_entry",
                                "unrealized_pnl": unrealized_pnl,
                            })
                            break
            if not balance_freed_by_close or balance < MIN_BALANCE_TO_OPEN:
                log_data["errors"].append(
                    f"Balance {balance:.2f} < {MIN_BALANCE_TO_OPEN}, skipping entries"
                )
                # Skip to signal logging
                for asset in ASSETS:
                    asset_signals = {}
                    for gap in GAPS:
                        sig = calculate_signal(asset, gap)
                        if sig:
                            asset_signals[gap] = {
                                "side": sig.get("side"),
                                "deviation": round(sig.get("deviation", 0), 6),
                                "threshold": round(sig.get("deviation_threshold", 0), 6),
                                "x_confirmed": sig.get("x_confirmed", False),
                                "strength": round(sig.get("signal_strength", 0), 3),
                                "sigma": round(sig.get("sigma", 0), 6),
                                "avg_sigma": round(sig.get("avg_sigma", 0), 6),
                            }
                    log_data["signals"][asset] = asset_signals
                save_runtime(runtime)
                log_data["runtime_stats"] = runtime["stats"]
                log_data["cycle_time_ms"] = round((time.time() - run_start) * 1000, 1)
                log_run(log_data)
                return log_data

        candidates = []
        for asset in ASSETS:
            if asset in open_asset_map:
                continue
            for gap in GAPS:
                signal = calculate_signal(asset, gap)
                if signal and signal["side"] and signal["x_confirmed"] and signal["signal_strength"] > 0.5:
                    # Asset-specific minimum deviation check
                    min_dev = MIN_DEVIATION_PER_ASSET.get(asset, 0.005)
                    if abs(signal["deviation"]) < min_dev:
                        continue
                    candidates.append({"asset": asset, "gap": gap, **signal})

        candidates.sort(key=lambda c: c["signal_strength"], reverse=True)

        for candidate in candidates:
            asset = candidate["asset"]
            gap = candidate["gap"]
            side = candidate["side"]
            sigma = candidate["sigma"]
            avg_sigma = candidate["avg_sigma"]

            leverage = calculate_leverage(asset, sigma, avg_sigma, side=side)

            # Dynamic position sizing based on signal strength
            if candidate["signal_strength"] >= 0.7:
                budget = balance * POSITION_BUDGET_PCT_STRONG
            else:
                budget = balance * POSITION_BUDGET_PCT_WEAK

            rows = fetch_latest_rows(asset, gap, 1)
            if not rows:
                continue
            current_price = float(rows[0].get("close") or 0)
            if current_price <= 0:
                continue

            size_usd = budget * leverage
            size = size_usd / current_price

            if size_usd < MIN_POSITION_NOTIONAL:
                continue

            stop_distance = sigma * STOP_LOSS_SIGMA_MULT * current_price
            if side == "LONG":
                stop_loss_price = current_price - stop_distance
            else:
                stop_loss_price = current_price + stop_distance

            log_entry = {
                "asset": asset,
                "action": "MARKET_OPEN",
                "side": side,
                "gap": gap,
                "size": round(size, 6),
                "size_usd": round(size_usd, 2),
                "leverage": leverage,
                "entry_price": current_price,
                "stop_loss_price": round(stop_loss_price, 6),
                "deviation": candidate["deviation"],
                "deviation_threshold": candidate["deviation_threshold"],
                "sigma": sigma,
                "avg_sigma": avg_sigma,
                "signal_strength": candidate["signal_strength"],
            }

            if not dry_run:
                market_asset = to_hl_market_symbol(asset)
                result = execute_trade(
                    asset=market_asset,
                    action="MARKET_OPEN",
                    side=side,
                    size=size,
                    order_type="MARKET",
                    leverage=leverage,
                )
                log_entry["result"] = result

                if result.get("status") == "success":
                    pos_key = f"{asset}_{gap}"
                    runtime["positions"][pos_key] = {
                        "asset": asset,
                        "market": market_asset,
                        "side": side,
                        "gap": gap,
                        "size": size,
                        "entry_price": current_price,
                        "stop_loss_price": stop_loss_price,
                        "leverage": leverage,
                        "entry_deviation": candidate["deviation"],
                        "entry_sigma": sigma,
                        "candles_held": 0,
                        "current_price": current_price,
                        "entry_time": now,
                        "max_candles": MAX_HOLD_CANDLES.get(gap, 15),
                    }
                    open_asset_map[asset] = runtime["positions"][pos_key]
            else:
                log_entry["dry_run"] = True

            log_data["actions"].append(log_entry)

    # ── Step 3: Log signals ──
    for asset in ASSETS:
        asset_signals = {}
        for gap in GAPS:
            sig = calculate_signal(asset, gap)
            if sig:
                asset_signals[gap] = {
                    "side": sig.get("side"),
                    "deviation": round(sig.get("deviation", 0), 6),
                    "threshold": round(sig.get("deviation_threshold", 0), 6),
                    "x_confirmed": sig.get("x_confirmed", False),
                    "strength": round(sig.get("signal_strength", 0), 3),
                    "sigma": round(sig.get("sigma", 0), 6),
                    "avg_sigma": round(sig.get("avg_sigma", 0), 6),
                }
        log_data["signals"][asset] = asset_signals

    save_runtime(runtime)
    log_data["runtime_stats"] = runtime["stats"]
    log_data["cycle_time_ms"] = round((time.time() - run_start) * 1000, 1)
    log_run(log_data)

    return log_data


# ─── CLI ─────────────────────────────────────────────────────────────────────

def cmd_run(args):
    dry_run = getattr(args, "dry_run", False)
    result = run_cycle(dry_run=dry_run)
    print(json.dumps(result, indent=2, default=str))


def cmd_positions(args):
    positions = get_open_positions()
    print(json.dumps(positions, indent=2))


def cmd_health(args):
    balance = get_account_balance()
    runtime = load_runtime()
    print(json.dumps({
        "stats": runtime["stats"],
        "open_positions_in_runtime": len(runtime["positions"]),
    }, indent=2, default=str))


def cmd_status(args):
    print("=" * 60)
    print("OWL Signal Status")
    print("=" * 60)
    for asset in ASSETS:
        print(f"\n{asset}:")
        for gap in GAPS:
            sig = calculate_signal(asset, gap)
            if sig:
                side = sig.get("side") or "NONE"
                strength = sig.get("signal_strength", 0)
                dev = sig.get("deviation", 0)
                thresh = sig.get("deviation_threshold", 0)
                x_ok = "OK" if sig.get("x_confirmed") else "NO"
                print(f"  {gap:>5}: side={side:>5}  strength={strength:.2f}  dev={dev:.6f}  thresh={thresh:.6f}  x={x_ok}")


def cmd_logs(args):
    today = datetime.now().strftime("%Y-%m-%d")
    if args.closes:
        log_file = LOG_DIR / f"closes_{today}.jsonl"
        label = "Closed positions"
    else:
        log_file = LOG_DIR / f"owl_{today}.jsonl"
        label = "Run logs"
    if not log_file.exists():
        print(f"No log file found: {log_file}")
        return
    with open(log_file) as f:
        lines = f.readlines()
    if not lines:
        print(f"Log file is empty: {log_file}")
        return
    recent = lines[-args.lines:]
    print(f"\n=== {label} (last {len(recent)} of {len(lines)} entries) ===\n")
    for line in recent:
        try:
            data = json.loads(line.strip())
            print(json.dumps(data, indent=2, default=str))
            print("---")
        except json.JSONDecodeError:
            print(f"[corrupted line]: {line[:100]}")


def cmd_reset(args):
    runtime_file = LOG_DIR / "runtime.json"
    if runtime_file.exists():
        runtime_file.unlink()
    print("Runtime state reset.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OWL Trading Engine")
    subparsers = parser.add_subparsers(dest="command")
    run_parser = subparsers.add_parser("run", help="Run one trading cycle")
    run_parser.add_argument("--dry-run", action="store_true", help="Don't execute trades")
    subparsers.add_parser("positions", help="List open positions")
    subparsers.add_parser("health", help="Portfolio health")
    subparsers.add_parser("status", help="Show signals without trading")
    subparsers.add_parser("reset", help="Reset runtime state")
    logs_parser = subparsers.add_parser("logs", help="Show recent log entries")
    logs_parser.add_argument("--lines", type=int, default=5, help="Number of recent entries")
    logs_parser.add_argument("--closes", action="store_true", help="Show closed position logs")
    args = parser.parse_args()

    if args.command == "run":
        cmd_run(args)
    elif args.command == "positions":
        cmd_positions(args)
    elif args.command == "health":
        cmd_health(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "reset":
        cmd_reset(args)
    elif args.command == "logs":
        cmd_logs(args)
    else:
        parser.print_help()
