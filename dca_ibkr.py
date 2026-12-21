"""Paper shadow of the DCA bot on Interactive Brokers.

It follows the same plan as dca.py (targets and monthly amount from dca.json / DCA_GBP,
same day of the month) but buys in the IBKR PAPER account. It's a dress rehearsal for
Sep 2027, when the real DCA moves from the Trading 212 ISA to IBKR, so the code has
months of history behind it before real money touches it.

Differences from the Trading 212 version, because IBKR works differently:
  - London UCITS ETFs trade in WHOLE shares here, so it buys as many whole shares as
    the money covers and carries the rest to next month (carry_gbp in the state file).
  - Each order has a client order id per symbol and month (DCA-VWRP-2027-01), so a
    re-run in the same month can't buy twice: IBKR rejects a repeated id.
  - Prices come from Yahoo (VWRP.L), so a GBX/GBP quote mix-up can't size an order.

SAFETY: paper only. If the IBKR login is a real-money account (id not starting "DU"),
it refuses unless the repository variable IBKR_ENV is exactly "live". It runs only
when the IBKR_* secrets exist. The shared paper account may also hold the swing bot's
US trades; this bot only looks at its own ETF positions.

State (docs/dca_ibkr_state.json, paper numbers only): done_month, carry_gbp,
contributed_gbp, retry.
"""
from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import notify
from dca import CONFIG, due, live_price_gbp, plan_orders

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "docs" / "dca_ibkr_state.json"


def whole_shares(orders: dict[str, float], prices: dict[str, float]) -> dict[str, int]:
    """GBP per symbol -> whole shares (buys round down so they never overspend)."""
    out = {}
    for s, gbp in orders.items():
        q = math.floor(abs(gbp) / prices[s] + 1e-9)
        if q:
            out[s] = q if gbp > 0 else -q
    return out


def run(api, cfg: dict, state: dict, now: datetime, prices: dict[str, float] | None = None,
        force: bool = False, price_fn=live_price_gbp) -> list[str] | None:
    """One run. Returns the Telegram lines, or None when there's nothing to do."""
    targets = {k.upper(): float(v) for k, v in cfg["targets"].items()}
    amount = float(os.environ.get("DCA_IBKR_GBP") or os.environ.get("DCA_GBP") or cfg.get("monthly_gbp", 0))
    day = int(os.environ.get("DCA_DAY") or cfg.get("day", 1))
    drift = float(cfg.get("drift", 0.05))
    retry = state.get("retry") or {}
    is_due = due(state, now, day) or force
    if not (is_due or (retry and now.weekday() < 5)):
        print(f"IBKR DCA: not due (done {state.get('done_month')}, day {day}).")
        return None

    conids = {s: api.conid_on(s) for s in targets}
    held = api.positions()
    prices = prices or {s: price_fn(s) for s in targets}
    qty_held = {s: float((held.get(c) or {}).get("qty") or 0) for s, c in conids.items()}
    values = {s: qty_held[s] * prices[s] for s in targets}
    month = now.strftime("%Y-%m")

    carry = float(state.get("carry_gbp") or 0)
    if is_due:
        budget = amount + carry
        orders = plan_orders(values, targets, budget, drift)
    else:  # finish last run's refused orders
        budget = sum(v for v in retry.values() if v > 0)
        orders = {k: float(v) for k, v in retry.items() if k in targets}
    shares = whole_shares(orders, prices)

    lines, refused, spent = [], {}, 0.0
    for s, q in sorted(shares.items(), key=lambda kv: kv[1]):  # sells first
        side = "B" if q > 0 else "S"
        try:
            if q > 0:
                api.market_buy(conids[s], q, f"DCA-{s}-{month}-{side}")
            else:
                api.market_sell(conids[s], -q, f"DCA-{s}-{month}-{side}")
        except Exception as e:  # noqa: BLE001
            refused[s] = orders[s]
            lines.append(f"⚠️ {s} {abs(q)} sh refused: {str(e)[:120]}")
            continue
        spent += q * prices[s]
        qty_held[s] += q
        lines.append(f"{'🟢 Buy' if q > 0 else '🔴 Sell'} {s} {abs(q)} sh (~£{abs(q) * prices[s]:.2f})")

    if not shares:
        lines.append(f"Nothing bought: £{budget:.2f} is less than one share. Carried to next month.")

    if is_due and (not refused or len(refused) < len(shares) or not shares):
        state["done_month"] = month
        state["contributed_gbp"] = round(float(state.get("contributed_gbp") or 0) + amount, 2)
        state["carry_gbp"] = round(budget - spent - sum(v for v in refused.values() if v > 0), 2)
    elif not is_due and len(refused) < len(shares):
        state["carry_gbp"] = round(carry + budget - spent - sum(v for v in refused.values() if v > 0), 2)
    state["retry"] = refused
    state["last_run"] = now.strftime("%Y-%m-%d")

    worth = sum(qty_held[s] * prices[s] for s in targets)
    put_in = float(state.get("contributed_gbp") or 0)
    held_txt = ", ".join(f"{int(qty_held[s])} {s}" for s in targets)
    gain = f" ({(worth + state.get('carry_gbp', 0)) / put_in - 1:+.1%})" if put_in else ""
    lines += ["", f"Paper: {held_txt} ≈ £{worth:.2f} + £{state.get('carry_gbp', 0):.2f} carried · "
                  f"put in £{put_in:.2f}{gain}"]
    return lines


def main() -> int:
    from trader_ibkr import IBKR, secrets_present
    if not secrets_present():
        print("IBKR DCA: OAuth secrets not set, skipping.")
        return 0
    api = IBKR()
    env = "paper" if api.is_paper else "live"
    if env == "live" and os.environ.get("IBKR_ENV", "").strip().lower() != "live":
        print("IBKR DCA: this is a REAL-MONEY account and IBKR_ENV is not 'live'. Refusing to trade.")
        return 1
    cfg = json.loads(CONFIG.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    title = f"DCA bot · IBKR {env}"
    try:
        lines = run(api, cfg, state, datetime.now(timezone.utc), force=os.environ.get("DCA_FORCE") == "true")
    except Exception as e:  # noqa: BLE001
        notify.send(f"{title} FAILED", [str(e)[:300]])
        raise
    if lines is None:
        return 0
    STATE.write_text(json.dumps(state, indent=1))
    notify.send(title, lines)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
