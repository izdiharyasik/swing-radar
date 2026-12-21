"""Monthly DCA + drift rebalance bot for a Trading 212 account (best: a Stocks ISA).

Once a month (first weekday on or after DCA_DAY) it:
  1. checks the account has DCA_GBP of free cash (your standing order pays it in);
     if not, it pings you and tries again on the next weekday run that month
  2. invests that cash toward the target weights (new money goes to whatever is
     underweight, so it rarely needs to sell)
  3. if any holding is more than DRIFT (5 percentage points) away from target after
     that, it sells the overweight one back to target and buys the underweight one
  4. sends a Telegram summary (your record of it: the repo is public, so no amounts
     or holdings are committed; only the month it last ran)

Targets live in dca.json. Default 60/40: VWRP (Vanguard FTSE All-World, GBP line)
and AGBP (iShares Global Aggregate Bond, GBP-hedged). Both are GBP lines, so no FX fee.

Safety: it only places orders when DCA_MODE=trade. Otherwise it reads the account and
sends you the plan it *would* trade. DCA_ENV=live uses the real account, else the demo.
"""
from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import notify
from trader import T212

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "dca.json"
STATE = ROOT / "docs" / "dca_state.json"
MIN_ORDER_GBP = 1.0


# ── pure maths (tested) ──────────────────────────────────────────────────────
def to_gbp(price: float, currency: str) -> float:
    return price / 100 if currency in ("GBX", "GBp") else price


def plan_orders(values: dict[str, float], targets: dict[str, float], cash: float, drift: float) -> dict[str, float]:
    """GBP to buy (+) or sell (-) per symbol: new cash toward targets, then a drift fix."""
    total = sum(values.values()) + cash
    if total <= 0:
        return {}
    deficits = {s: max(0.0, targets[s] * total - values.get(s, 0.0)) for s in targets}
    need = sum(deficits.values())
    if need > 0:
        trade = {s: cash * deficits[s] / need for s in targets}
    else:
        trade = {s: cash * targets[s] for s in targets}
    after = {s: values.get(s, 0.0) + trade[s] for s in targets}
    if any(abs(after[s] / total - targets[s]) > drift for s in targets):
        trade = {s: targets[s] * total - values.get(s, 0.0) for s in targets}
    return {s: round(v, 2) for s, v in trade.items() if abs(v) >= MIN_ORDER_GBP}


def due(state: dict, now: datetime, day: int) -> bool:
    month = now.strftime("%Y-%m")
    return state.get("done_month") != month and now.day >= day and now.weekday() < 5


# ── broker glue ──────────────────────────────────────────────────────────────
def find_instruments(api, symbols: list[str]) -> dict[str, dict]:
    """Symbol -> T212 instrument, preferring the GBP/GBX London line."""
    found = {}
    for i in api.instruments() or []:
        sym = (i.get("shortName") or "").upper()
        if sym in symbols and i.get("currencyCode") in ("GBP", "GBX"):
            found.setdefault(sym, i)
    missing = [s for s in symbols if s not in found]
    if missing:
        raise RuntimeError(f"not found on Trading 212 as a GBP/GBX line: {missing}")
    return found


def live_price_gbp(symbol: str) -> float:
    import yfinance as yf
    t = yf.Ticker(f"{symbol}.L")
    px = float(t.fast_info["last_price"])
    return to_gbp(px, t.fast_info.get("currency") or "GBP")


def main() -> int:
    key, secret = os.environ.get("T212_DCA_API_KEY", ""), os.environ.get("T212_DCA_API_SECRET", "")
    if not key or not secret:
        print("DCA: no T212_DCA_API_KEY / T212_DCA_API_SECRET, skipping.")
        return 0
    cfg = json.loads(CONFIG.read_text())
    targets = {k.upper(): float(v) for k, v in cfg["targets"].items()}
    assert abs(sum(targets.values()) - 1) < 1e-6, "dca.json targets must add up to 1"
    amount = float(os.environ.get("DCA_GBP") or cfg.get("monthly_gbp", 0))
    reserve = float(os.environ.get("DCA_RESERVE_GBP") or cfg.get("reserve_gbp", 0))  # cash the bot never spends
    day = int(os.environ.get("DCA_DAY") or cfg.get("day", 1))
    drift = float(cfg.get("drift", 0.05))
    env = "live" if os.environ.get("DCA_ENV", "").lower() == "live" else "demo"
    mode = "trade" if os.environ.get("DCA_MODE", "").lower() == "trade" else "plan"
    now = datetime.now(timezone.utc)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    force = os.environ.get("DCA_FORCE") == "true"
    if not (due(state, now, day) or force):
        print(f"DCA: not due (done {state.get('done_month')}, day {day}).")
        return 0

    api = T212(key, secret, env)
    title = f"DCA bot · {env} · {mode}"
    try:
        inst = find_instruments(api, list(targets))
        summary = api.summary() or {}
        cash = float((summary.get("cash") or {}).get("availableToTrade") or 0)
        held = {p["instrument"]["ticker"] if "instrument" in p else p.get("ticker"): p
                for p in (api.positions() or [])}
        values, prices = {}, {}
        for s, i in inst.items():
            p = held.get(i["ticker"])
            if p and p.get("currentPrice"):
                prices[s] = to_gbp(float(p["currentPrice"]), i["currencyCode"])
            else:
                prices[s] = live_price_gbp(s)
            values[s] = float(p["quantity"]) * prices[s] if p else 0.0
        if cash - reserve + 0.01 < amount:
            notify.send(title, [f"⏳ Waiting for your deposit: £{cash:.2f} cash, £{reserve:.2f} kept as reserve, "
                                f"need £{amount:.2f} on top. I'll retry next weekday."])
            print(f"DCA: only £{cash:.2f} free, need £{amount:.2f}")
            return 0
        orders = plan_orders(values, targets, amount, drift)
    except Exception as e:  # noqa: BLE001
        notify.send(f"{title} FAILED", [str(e)[:300]])
        raise

    today = now.strftime("%Y-%m-%d")
    rows, lines = [], []
    for s, gbp in sorted(orders.items(), key=lambda kv: kv[1]):  # sells first
        qty = math.floor(abs(gbp) / prices[s] * 1e4) / 1e4 * (1 if gbp > 0 else -1)
        if qty == 0:
            continue
        note = ""
        if mode == "trade":
            try:
                api.market(inst[s]["ticker"], qty)
            except Exception as e:  # noqa: BLE001
                note = f"refused: {str(e)[:120]}"
        rows.append({"date": today, "mode": mode, "action": "buy" if qty > 0 else "sell", "symbol": s,
                     "qty": qty, "price_gbp": round(prices[s], 4), "value_gbp": gbp, "note": note})
        lines.append(f"{'🟢 Buy' if qty > 0 else '🔴 Sell'} {s} £{abs(gbp):.2f} ({abs(qty)} sh){' ⚠️ ' + note if note else ''}")

    total = sum(values.values()) + cash
    sent = {r["symbol"]: r["value_gbp"] for r in rows if not r["note"]}  # refused orders don't count
    after = {s: values[s] + sent.get(s, 0) for s in targets}
    invested = sum(after.values()) or 1
    lines += ["", f"Account ≈ £{total:.2f} · invested £{invested:.2f} · cash left £{total - invested:.2f}"] + [
        f"{s}: {after[s] / invested:.0%} of invested (target {targets[s]:.0%})" for s in targets]
    if mode == "plan":
        lines.append("Plan only: no orders sent. Set DCA_MODE=trade to go live.")
    notify.send(title, lines)
    print("\n".join(lines))
    if not any(r["note"] for r in rows):  # plan mode too: one plan message a month
        state["done_month"] = now.strftime("%Y-%m")
    state["last_run"] = today
    STATE.write_text(json.dumps(state, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
