"""
DCA Momentum Strategy -- Spot Account
======================================
Local analysis + execution tool for Binance spot trading.
Ranks coins by risk-adjusted momentum and rebalances your portfolio.

Usage:
  python dca_momentum.py scan        -- Show top coins ranked by momentum
  python dca_momentum.py holdings    -- Show current spot holdings
  python dca_momentum.py recommend   -- Show what to buy/sell/hold
  python dca_momentum.py rebalance   -- Execute rebalance (sells old, buys new)

Setup:
  1. pip install -r requirements.txt
  2. Create .env file with BINANCE_API_KEY and BINANCE_API_SECRET
  3. python dca_momentum.py scan
"""

import os, sys, time, math, hmac, hashlib, json
from datetime import datetime, timezone
from urllib.parse import urlencode
from dotenv import load_dotenv
import requests as http_requests

# Fix Windows console encoding
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

load_dotenv()
API_KEY = os.getenv("BINANCE_API_KEY")
API_SECRET = os.getenv("BINANCE_API_SECRET")
SPOT_BASE = "https://api.binance.com"

if not API_KEY or not API_SECRET:
    print("ERROR: Set BINANCE_API_KEY and BINANCE_API_SECRET in .env file")
    sys.exit(1)

# === CONFIG ===
TOP_N = 50          # universe: top 50 by volume
HOLD_SLOTS = 5      # hold top 5 coins
MIN_ORDER_USD = 6   # Binance spot minimum ~$5, use $6 for safety
MIN_VOLUME_USD = 10_000_000  # minimum 24h volume to consider
CASH_FILTER = True  # if momentum < 0, stay in USDT

STABLECOINS = {"USDT", "USDC", "BUSD", "TUSD", "DAI", "FDUSD", "USDP", "PYUSD"}
EXCLUDED = {"USDCUSDT", "BUSDUSDT", "TUSDUSDT", "DAIUSDT", "FDUSDUSDT", "USDPUSDT"}


# === API ===

def signed_request(method, path, params=None):
    params = params or {}
    params["timestamp"] = int(time.time() * 1000)
    query = urlencode(params)
    signature = hmac.new(API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    query += "&signature=" + signature
    url = SPOT_BASE + path + "?" + query
    headers = {"X-MBX-APIKEY": API_KEY}
    r = getattr(http_requests, method.lower())(url, headers=headers, timeout=10)
    return r.json()


def public_get(path, params=None):
    url = SPOT_BASE + path
    r = http_requests.get(url, params=params, timeout=10)
    return r.json()


# === HELPERS ===

_exchange_info_cache = {"data": None, "ts": 0}

def get_symbol_info(symbol):
    now = time.time()
    if _exchange_info_cache["data"] is None or now - _exchange_info_cache["ts"] > 300:
        r = public_get("/api/v3/exchangeInfo")
        _exchange_info_cache["data"] = r
        _exchange_info_cache["ts"] = now
    for s in _exchange_info_cache["data"]["symbols"]:
        if s["symbol"] == symbol and s["status"] == "TRADING":
            filters = {f["filterType"]: f for f in s["filters"]}
            lot = filters["LOT_SIZE"]
            price_f = filters.get("PRICE_FILTER", {})
            notional = filters.get("NOTIONAL", filters.get("MIN_NOTIONAL", {}))
            min_notional = float(notional.get("minNotional", "5"))
            return {
                "symbol": symbol,
                "stepSize": float(lot["stepSize"]),
                "minQty": float(lot["minQty"]),
                "minNotional": min_notional,
                "tickSize": float(price_f.get("tickSize", 0.01)),
                "baseAsset": s["baseAsset"],
                "quoteAsset": s["quoteAsset"],
            }
    return None


def floor_step(value, step):
    if step <= 0:
        return value
    precision = len(str(step).rstrip("0").split(".")[-1]) if "." in str(step) else 0
    return round(math.floor(value / step) * step, precision)


def get_spot_balance():
    result = signed_request("GET", "/api/v3/account")
    if not isinstance(result, dict) or "balances" not in result:
        print("ERROR fetching account:", result)
        return {}
    balances = {}
    for b in result["balances"]:
        free = float(b["free"])
        locked = float(b["locked"])
        total = free + locked
        if total > 0:
            balances[b["asset"]] = {"free": free, "locked": locked, "total": total}
    return balances


def get_all_prices():
    data = public_get("/api/v3/ticker/price")
    if not isinstance(data, list):
        return {}
    return {d["symbol"]: float(d["price"]) for d in data}


def get_klines(symbol, interval, limit):
    data = public_get("/api/v3/klines", {
        "symbol": symbol, "interval": interval, "limit": limit,
    })
    if not isinstance(data, list):
        return None
    return data


# === MOMENTUM SCORING ===

def calc_momentum_score(symbol):
    """
    Momentum scoring with 4 improvements over simple average returns:
    1. Skip recent 7 days (mean-reversion zone) -- measure from 7 days ago
    2. Weight recent periods more: 14d=4x, 30d=3x, 60d=2x, 90d=1x
    3. Risk-adjusted: divide return by volatility (Sharpe-like ratio)
    4. Acceleration: linear regression slope of weekly returns
    """
    candles = get_klines(symbol, "1d", 98)
    if not candles or len(candles) < 15:
        return None

    closes = [float(c[4]) for c in candles]
    current_idx = len(closes) - 1
    skip_idx = current_idx - 7

    if skip_idx < 1:
        return None

    price_7d_ago = closes[skip_idx]

    # Weighted returns measured from 7 days ago
    periods = [14, 30, 60, 90]
    weights = [4, 3, 2, 1]
    raw_returns = {}
    weighted_sum = 0
    weight_total = 0

    for p, w in zip(periods, weights):
        past_idx = skip_idx - p
        if past_idx < 0:
            continue
        past_price = closes[past_idx]
        if past_price <= 0:
            continue
        ret = (price_7d_ago - past_price) / past_price
        raw_returns[p] = ret
        weighted_sum += ret * w
        weight_total += w

    if weight_total == 0:
        return None

    weighted_momentum = weighted_sum / weight_total

    # Volatility: std dev of daily returns over last 90 days
    daily_returns = []
    start = max(0, current_idx - 90)
    for i in range(start + 1, current_idx + 1):
        if closes[i - 1] > 0:
            daily_returns.append((closes[i] - closes[i - 1]) / closes[i - 1])

    if len(daily_returns) < 10:
        return None

    mean_dr = sum(daily_returns) / len(daily_returns)
    variance = sum((r - mean_dr) ** 2 for r in daily_returns) / len(daily_returns)
    volatility = variance ** 0.5

    # Risk-adjusted momentum
    risk_adj_momentum = weighted_momentum / volatility if volatility > 0.001 else weighted_momentum

    # Acceleration: slope of weekly returns
    weekly_returns = []
    for i in range(current_idx - 7, max(0, current_idx - 63), -7):
        if i - 7 >= 0 and closes[i - 7] > 0:
            wr = (closes[i] - closes[i - 7]) / closes[i - 7]
            weekly_returns.append(wr)

    accel = 0
    if len(weekly_returns) >= 3:
        n = len(weekly_returns)
        weekly_returns.reverse()
        x_mean = (n - 1) / 2
        y_mean = sum(weekly_returns) / n
        num = sum((i - x_mean) * (weekly_returns[i] - y_mean) for i in range(n))
        den = sum((i - x_mean) ** 2 for i in range(n))
        accel = num / den if den > 0 else 0

    # Final score: risk-adjusted momentum + acceleration bonus
    score = risk_adj_momentum + accel * 2

    # Display returns (from current price, for readability)
    current = closes[-1]
    display_returns = {}
    for p in [7, 30, 60, 90]:
        idx = current_idx - p
        if idx >= 0 and closes[idx] > 0:
            display_returns[str(p) + "d"] = round((current - closes[idx]) / closes[idx] * 100, 1)

    return {
        "symbol": symbol,
        "score": score,
        "price": current,
        "returns": display_returns,
        "volatility": round(volatility * 100, 2),
        "acceleration": round(accel * 100, 2),
    }


def get_top_coins_by_mcap():
    tickers = public_get("/api/v3/ticker/24hr")
    if not isinstance(tickers, list):
        print("ERROR fetching tickers")
        return []

    coins = []
    for t in tickers:
        sym = t["symbol"]
        if not sym.endswith("USDT") or sym in EXCLUDED or "_" in sym:
            continue
        if not sym.isascii():
            continue
        base = sym.replace("USDT", "")
        if base in STABLECOINS:
            continue
        vol = float(t.get("quoteVolume", 0))
        if vol < MIN_VOLUME_USD:
            continue
        coins.append((sym, vol))

    coins.sort(key=lambda x: x[1], reverse=True)
    return [c[0] for c in coins[:TOP_N]]


# === COMMANDS ===

def cmd_scan():
    print("Scanning top", TOP_N, "coins by volume...")
    coins = get_top_coins_by_mcap()
    print("Found", len(coins), "coins. Calculating momentum scores...\n")

    scores = []
    for i, sym in enumerate(coins):
        score = calc_momentum_score(sym)
        if score:
            scores.append(score)
        if (i + 1) % 10 == 0:
            print(f"  ...{i+1}/{len(coins)}")
        time.sleep(0.05)

    scores.sort(key=lambda x: x["score"], reverse=True)

    print(f"\n{'Rank':<5} {'Coin':<12} {'Score':>8} {'7d':>8} {'30d':>8} {'60d':>8} {'90d':>8} {'Vol%':>7} {'Accel':>7} {'Price':>12}")
    print("-" * 95)
    for i, s in enumerate(scores):
        r = s["returns"]
        cash = " [CASH]" if CASH_FILTER and s["score"] < 0 else ""
        marker = " <<<" if i < HOLD_SLOTS and not cash else ""
        vol = s.get("volatility", 0)
        acc = s.get("acceleration", 0)
        print(f"{i+1:<5} {s['symbol']:<12} {s['score']:>7.1f} {r.get('7d','n/a'):>7}% {r.get('30d','n/a'):>7}% {r.get('60d','n/a'):>7}% {r.get('90d','n/a'):>7}% {vol:>6.1f}% {acc:>+6.1f}% {s['price']:>11.4f}{cash}{marker}")

    top = [s for s in scores[:HOLD_SLOTS] if not (CASH_FILTER and s["score"] < 0)]
    print(f"\nRecommended holdings ({len(top)}/{HOLD_SLOTS} slots):")
    for s in top:
        print(f"  {s['symbol']} (score: {s['score']:+.1f})")
    if len(top) < HOLD_SLOTS:
        print(f"  {HOLD_SLOTS - len(top)} slot(s) -> USDT (negative momentum)")

    return scores


def cmd_holdings():
    print("Fetching spot balances...\n")
    balances = get_spot_balance()
    prices = get_all_prices()

    holdings = []
    total_usd = 0

    for asset, bal in balances.items():
        if bal["total"] < 1e-8:
            continue
        if asset in STABLECOINS or asset == "USDT":
            usd_val = bal["total"]
        else:
            sym = asset + "USDT"
            price = prices.get(sym, 0)
            usd_val = bal["total"] * price
        if usd_val < 0.01:
            continue
        holdings.append({
            "asset": asset,
            "qty": bal["total"],
            "free": bal["free"],
            "usd": usd_val,
        })
        total_usd += usd_val

    holdings.sort(key=lambda x: x["usd"], reverse=True)

    print(f"{'Asset':<10} {'Quantity':>15} {'USD Value':>12} {'% Port':>8}")
    print("-" * 50)
    for h in holdings:
        pct = (h["usd"] / total_usd * 100) if total_usd > 0 else 0
        print(f"{h['asset']:<10} {h['qty']:>15.6f} ${h['usd']:>10.2f} {pct:>7.1f}%")
    print("-" * 50)
    print(f"{'TOTAL':<10} {'':<15} ${total_usd:>10.2f}")

    return holdings, total_usd


def cmd_recommend():
    print("=== MOMENTUM REBALANCE RECOMMENDATION ===\n")

    balances = get_spot_balance()
    prices = get_all_prices()

    current_coins = {}
    usdt_balance = 0
    total_usd = 0

    for asset, bal in balances.items():
        if bal["total"] < 1e-8:
            continue
        if asset == "USDT" or asset in STABLECOINS:
            usdt_balance += bal["total"]
            total_usd += bal["total"]
        else:
            sym = asset + "USDT"
            price = prices.get(sym, 0)
            usd_val = bal["total"] * price
            if usd_val >= 1:
                current_coins[sym] = {"asset": asset, "qty": bal["total"], "usd": usd_val}
                total_usd += usd_val

    print(f"Portfolio: ${total_usd:.2f} | USDT: ${usdt_balance:.2f} | Holdings: {len(current_coins)} coins\n")

    print("Calculating momentum scores...")
    coins = get_top_coins_by_mcap()
    scores = []
    for i, sym in enumerate(coins):
        score = calc_momentum_score(sym)
        if score:
            scores.append(score)
        if (i + 1) % 10 == 0:
            print(f"  ...{i+1}/{len(coins)}")
        time.sleep(0.05)

    scores.sort(key=lambda x: x["score"], reverse=True)

    targets = []
    for s in scores[:HOLD_SLOTS]:
        if CASH_FILTER and s["score"] < 0:
            continue
        targets.append(s["symbol"])

    target_set = set(targets)
    current_set = set(current_coins.keys())

    to_sell = current_set - target_set
    to_buy = target_set - current_set
    to_hold = current_set & target_set

    target_alloc = total_usd / HOLD_SLOTS if HOLD_SLOTS > 0 else 0
    cash_slots = HOLD_SLOTS - len(targets)

    print(f"\nTarget allocation: ${target_alloc:.2f} per slot ({HOLD_SLOTS} slots)")
    if cash_slots > 0:
        print(f"Cash slots: {cash_slots} (${target_alloc * cash_slots:.2f} stays in USDT)")

    print(f"\n--- SELL ({len(to_sell)}) ---")
    for sym in to_sell:
        info = current_coins[sym]
        print(f"  {sym}: sell ${info['usd']:.2f} ({info['qty']:.6f})")

    print(f"\n--- HOLD ({len(to_hold)}) ---")
    for sym in to_hold:
        info = current_coins[sym]
        diff = target_alloc - info["usd"]
        action = f"buy ${abs(diff):.2f} more" if diff > MIN_ORDER_USD else \
                 f"sell ${abs(diff):.2f}" if diff < -MIN_ORDER_USD else "keep as-is"
        print(f"  {sym}: ${info['usd']:.2f} -> ${target_alloc:.2f} ({action})")

    print(f"\n--- BUY ({len(to_buy)}) ---")
    for sym in to_buy:
        s = next((x for x in scores if x["symbol"] == sym), None)
        mom = f" (score: {s['score']:+.1f})" if s else ""
        print(f"  {sym}: buy ${target_alloc:.2f}{mom}")

    print(f"\nAfter rebalance: {len(targets)} coins + ${target_alloc * cash_slots:.2f} USDT")
    return targets, to_sell, to_buy, to_hold, target_alloc, scores


def cmd_rebalance():
    targets, to_sell, to_buy, to_hold, target_alloc, scores = cmd_recommend()

    print("\n" + "=" * 50)
    print("EXECUTING REBALANCE")
    print("=" * 50)

    balances = get_spot_balance()
    prices = get_all_prices()

    # Step 1: Sell coins not in target list
    for sym in to_sell:
        asset = sym.replace("USDT", "")
        bal = balances.get(asset, {})
        free_qty = bal.get("free", 0)
        if free_qty <= 0:
            print(f"  SKIP {sym}: no free balance")
            continue

        info = get_symbol_info(sym)
        if not info:
            print(f"  SKIP {sym}: no symbol info")
            continue

        sell_qty = floor_step(free_qty, info["stepSize"])
        if sell_qty < info["minQty"]:
            print(f"  SKIP {sym}: qty {sell_qty} < minQty {info['minQty']}")
            continue

        price = prices.get(sym, 0)
        notional = sell_qty * price
        if notional < info["minNotional"]:
            print(f"  SKIP {sym}: notional ${notional:.2f} < min ${info['minNotional']}")
            continue

        print(f"  SELL {sym}: {sell_qty} @ ~${price:.4f} (~${notional:.2f})")
        result = signed_request("POST", "/api/v3/order", {
            "symbol": sym, "side": "SELL", "type": "MARKET", "quantity": sell_qty,
        })
        if "orderId" in result:
            fills = result.get("fills", [])
            avg = sum(float(f["price"]) * float(f["qty"]) for f in fills) / sum(float(f["qty"]) for f in fills) if fills else price
            print(f"    SOLD @ ${avg:.4f}")
        else:
            print(f"    ERROR: {result}")
        time.sleep(0.3)

    # Step 1b: Sell excess from held coins
    for sym in to_hold:
        asset = sym.replace("USDT", "")
        bal = balances.get(asset, {})
        free_qty = bal.get("free", 0)
        price = prices.get(sym, 0)
        current_usd = free_qty * price
        excess = current_usd - target_alloc

        if excess < MIN_ORDER_USD:
            continue

        info = get_symbol_info(sym)
        if not info:
            continue

        sell_qty = floor_step(excess / price, info["stepSize"])
        if sell_qty < info["minQty"]:
            continue
        notional = sell_qty * price
        if notional < info["minNotional"]:
            continue

        print(f"  TRIM {sym}: sell {sell_qty} (~${notional:.2f} excess)")
        result = signed_request("POST", "/api/v3/order", {
            "symbol": sym, "side": "SELL", "type": "MARKET", "quantity": sell_qty,
        })
        if "orderId" in result:
            print(f"    TRIMMED")
        else:
            print(f"    ERROR: {result}")
        time.sleep(0.3)

    # Refresh USDT balance after sells
    time.sleep(1)
    balances = get_spot_balance()
    usdt_free = balances.get("USDT", {}).get("free", 0)
    print(f"\n  Available USDT after sells: ${usdt_free:.2f}")

    # Step 2: Buy new coins + top up held coins
    buy_targets = []
    for sym in to_buy:
        buy_targets.append((sym, target_alloc))
    for sym in to_hold:
        asset = sym.replace("USDT", "")
        bal = balances.get(asset, {})
        price = prices.get(sym, 0)
        current_usd = bal.get("total", 0) * price
        deficit = target_alloc - current_usd
        if deficit >= MIN_ORDER_USD:
            buy_targets.append((sym, deficit))

    # Scale buys to available USDT
    total_buy = sum(b[1] for b in buy_targets)
    if total_buy > usdt_free and total_buy > 0:
        scale = usdt_free / total_buy
        buy_targets = [(sym, amt * scale) for sym, amt in buy_targets]
        print(f"  Scaling buys to {scale*100:.0f}% (want ${total_buy:.2f}, have ${usdt_free:.2f})")

    for sym, usd_amount in buy_targets:
        if usd_amount < MIN_ORDER_USD:
            print(f"  SKIP {sym}: ${usd_amount:.2f} < min ${MIN_ORDER_USD}")
            continue

        info = get_symbol_info(sym)
        if not info:
            print(f"  SKIP {sym}: no symbol info")
            continue

        price = prices.get(sym, 0)
        if price <= 0:
            continue

        qty = floor_step(usd_amount / price, info["stepSize"])
        if qty < info["minQty"]:
            print(f"  SKIP {sym}: qty too small")
            continue
        notional = qty * price
        if notional < info["minNotional"]:
            print(f"  SKIP {sym}: notional ${notional:.2f} < min")
            continue

        s = next((x for x in scores if x["symbol"] == sym), None)
        mom = f" score={s['score']:+.1f}" if s else ""
        print(f"  BUY {sym}: {qty} @ ~${price:.4f} (~${notional:.2f}){mom}")
        result = signed_request("POST", "/api/v3/order", {
            "symbol": sym, "side": "BUY", "type": "MARKET", "quantity": qty,
        })
        if "orderId" in result:
            fills = result.get("fills", [])
            avg = sum(float(f["price"]) * float(f["qty"]) for f in fills) / sum(float(f["qty"]) for f in fills) if fills else price
            print(f"    BOUGHT @ ${avg:.4f}")
        else:
            print(f"    ERROR: {result}")
        time.sleep(0.3)

    print("\n" + "=" * 50)
    print("REBALANCE COMPLETE")
    print("=" * 50)
    cmd_holdings()


# === MAIN ===

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)

    command = sys.argv[1].lower()
    if command == "scan":
        cmd_scan()
    elif command == "holdings":
        cmd_holdings()
    elif command == "recommend":
        cmd_recommend()
    elif command == "rebalance":
        cmd_rebalance()
    else:
        print("Unknown command:", command)
        print("Available: scan, holdings, recommend, rebalance")
