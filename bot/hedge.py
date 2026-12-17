"""v2.93.0 — Daily put-spread hedge ADVISOR (observational; never places an order).

Reads a small JSON hedge snapshot the scheduled session gathers AFTER every one of the cycle's
equity executions is complete, and returns:

  * the market signal (Green / Amber / Red) from the underlying's close vs. its 50/200-day SMAs
    and the VIX close, confirmed only after two consecutive closes agree;
  * one suggested action per open put spread (HOLD / TAKE PROFIT / ROLL / CLOSE / LET EXPIRE),
    plus an OPEN or ADD suggestion when the signal calls for more protection than is held;
  * exact legs (expiry, strikes, buy/sell, contracts) and a suggested net limit price for the
    owner to enter BY HAND in the Robinhood app.

Nothing here touches a broker, state files, the trade journal, or any equity-trading decision.
Its output goes only into the email (CLAUDE.md Step 9, "Hedge Advisor"). The design it implements
is the 2026-12-17 options hedging plan: defined-risk debit put spreads only, premium capped at a
percent of account value per calendar quarter.

hedge snapshot schema (all prices per share):
{
  "current_date": "YYYY-MM-DD",
  "account_value": 127880.31,                 # get_portfolio total_value
  "underlying_price": 638.85,                 # latest QQQ price
  "signal_history": [                         # oldest -> newest, last 3+ completed sessions
    {"date": "...", "close": 640.1, "sma50": 682.0, "sma200": 686.0, "vix": 21.5}, ...],
  "premium_spent_this_quarter": 0.0,          # net debits paid opening hedges since quarter start
  "expirations": ["2027-02-19", "2027-03-19", ...],   # underlying's chain expirations
  "option_legs": [                            # get_option_positions (nonzero) on the underlying
    {"expiration": "2027-03-19", "strike": 600, "type": "put", "side": "long",
     "quantity": 1, "average_price": 19.21, "mark": 18.40}, ...],
  "put_quotes": [                             # optional; see needs_quotes
    {"expiration": "2027-03-19", "strike": 600, "bid": 19.01, "ask": 19.21}, ...]
}
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Optional

GREEN, AMBER, RED = "Green", "Amber", "Red"


@dataclass
class HedgeConfig:
    enabled: bool = True
    underlying: str = "QQQ"
    green_vix_below: float = 18.0
    red_vix_above: float = 25.0
    confirm_days: int = 2
    min_dte: int = 60
    max_dte: int = 100
    target_dte: int = 80
    long_strike_otm_percent: float = 6.0
    short_strike_otm_percent: float = 15.0
    strike_step: float = 5.0
    contracts_amber: int = 1
    contracts_red: int = 2
    quarter_budget_percent_amber: float = 1.0
    quarter_budget_percent_red: float = 1.5
    take_profit_percent_of_width: float = 70.0
    roll_at_dte: int = 30
    close_if_worth_over_dollars: float = 100.0


def load_hedge_config(repo_dir: str | Path) -> HedgeConfig:
    """`hedge_config.json` at the repo root overrides the defaults above; absent = defaults."""
    path = Path(repo_dir) / "hedge_config.json"
    if not path.exists():
        return HedgeConfig()
    raw = json.loads(path.read_text())
    known = set(HedgeConfig.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"hedge_config.json: unknown key(s) {sorted(unknown)}")
    return HedgeConfig(**raw)


def day_state(row: dict, cfg: HedgeConfig) -> str:
    close, sma200, vix = row["close"], row["sma200"], row["vix"]
    if close < sma200 and vix > cfg.red_vix_above:
        return RED
    if close > sma200 and vix < cfg.green_vix_below:
        return GREEN
    return AMBER


def confirmed_state(history: list[dict], cfg: HedgeConfig) -> tuple[Optional[str], list[str]]:
    """Newest state that held for `confirm_days` consecutive closes. None if no run that long
    exists in the history supplied (the caller then treats the signal as unconfirmed)."""
    states = [day_state(r, cfg) for r in history]
    n = max(1, cfg.confirm_days)
    for end in range(len(states), n - 1, -1):
        window = states[end - n:end]
        if len(set(window)) == 1:
            return window[0], states
    return None, states


@dataclass
class Spread:
    expiration: str
    long_strike: float
    short_strike: float
    quantity: int
    open_debit: Optional[float]   # per share
    mark: Optional[float]         # per share, current net value

    @property
    def width(self) -> float:
        return self.long_strike - self.short_strike


def pair_spreads(legs: list[dict]) -> tuple[list[Spread], list[dict]]:
    """Pair long and short puts with the same expiry into debit put spreads (long strike above
    short). Anything that can't be paired is returned as unmatched so the email flags it."""
    longs = sorted([dict(l) for l in legs if l.get("type") == "put" and l.get("side") == "long"],
                   key=lambda l: (l["expiration"], -float(l["strike"])))
    shorts = [dict(l) for l in legs if l.get("type") == "put" and l.get("side") == "short"]
    others = [l for l in legs if l.get("type") != "put"]
    spreads: list[Spread] = []
    for lg in longs:
        cands = [s for s in shorts if s["expiration"] == lg["expiration"]
                 and float(s["strike"]) < float(lg["strike"]) and float(s["quantity"]) > 0]
        if not cands or float(lg["quantity"]) <= 0:
            continue
        sh = max(cands, key=lambda s: float(s["strike"]))
        q = int(min(float(lg["quantity"]), float(sh["quantity"])))
        if q <= 0:
            continue
        debit = None
        if lg.get("average_price") is not None and sh.get("average_price") is not None:
            debit = float(lg["average_price"]) - float(sh["average_price"])
        mark = None
        if lg.get("mark") is not None and sh.get("mark") is not None:
            mark = float(lg["mark"]) - float(sh["mark"])
        spreads.append(Spread(lg["expiration"], float(lg["strike"]), float(sh["strike"]), q, debit, mark))
        lg["quantity"] = float(lg["quantity"]) - q
        sh["quantity"] = float(sh["quantity"]) - q
    unmatched = [l for l in longs + shorts if float(l["quantity"]) > 1e-9] + others
    return spreads, unmatched


def _dte(exp: str, today: date) -> int:
    return (date.fromisoformat(exp) - today).days


def pick_expiration(expirations: list[str], today: date, cfg: HedgeConfig) -> Optional[str]:
    ok = [e for e in expirations if cfg.min_dte <= _dte(e, today) <= cfg.max_dte]
    if not ok:
        return None
    return min(ok, key=lambda e: (abs(_dte(e, today) - cfg.target_dte), e))


def _round_step(x: float, step: float) -> float:
    return round(x / step) * step


def target_strikes(price: float, cfg: HedgeConfig) -> tuple[float, float]:
    long_k = _round_step(price * (1 - cfg.long_strike_otm_percent / 100), cfg.strike_step)
    short_k = _round_step(price * (1 - cfg.short_strike_otm_percent / 100), cfg.strike_step)
    if short_k >= long_k:
        short_k = long_k - cfg.strike_step
    return long_k, short_k


def _neighbors(k: float, step: float) -> list[float]:
    return [k - step, k, k + step]


@dataclass
class Advice:
    signal_today: Optional[str] = None
    signal_confirmed: Optional[str] = None
    daily_states: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    needs_quotes: Optional[dict] = None
    notes: list = field(default_factory=list)
    budget: dict = field(default_factory=dict)


def _open_legs(snap: dict, cfg: HedgeConfig, today: date, contracts: int, budget_left: float,
               label: str, advice: Advice, below_strike: Optional[float] = None) -> Optional[dict]:
    """Build an OPEN/ADD/ROLL-into suggestion, or record what quotes are still needed."""
    exp = pick_expiration(snap.get("expirations", []), today, cfg)
    if exp is None:
        advice.notes.append(f"No {cfg.underlying} expiration between {cfg.min_dte} and "
                            f"{cfg.max_dte} days out; cannot suggest a new spread today.")
        return None
    long_t, short_t = target_strikes(float(snap["underlying_price"]), cfg)
    if below_strike is not None and long_t >= below_strike:  # re-open one band lower after a take-profit
        shift = long_t - below_strike + cfg.strike_step
        long_t, short_t = long_t - shift, short_t - shift
    quotes = {float(q["strike"]): q for q in snap.get("put_quotes", []) if q.get("expiration") == exp
              and q.get("bid") is not None and q.get("ask") is not None}
    want = sorted(set(_neighbors(long_t, cfg.strike_step) + _neighbors(short_t, cfg.strike_step)))
    have_long = [k for k in _neighbors(long_t, cfg.strike_step) if k in quotes]
    have_short = [k for k in _neighbors(short_t, cfg.strike_step) if k in quotes]
    if not have_long or not have_short:
        advice.needs_quotes = {"expiration": exp, "type": "put", "strikes": want}
        return None
    long_k = min(have_long, key=lambda k: (abs(k - long_t), -k))
    below = [k for k in have_short if k < long_k]
    if not below:
        advice.needs_quotes = {"expiration": exp, "type": "put", "strikes": want}
        return None
    short_k = min(below, key=lambda k: (abs(k - short_t), k))
    lq, sq = quotes[long_k], quotes[short_k]
    worst_debit = float(lq["ask"]) - float(sq["bid"])
    mid_debit = (float(lq["bid"]) + float(lq["ask"])) / 2 - (float(sq["bid"]) + float(sq["ask"])) / 2
    limit = round(max(mid_debit, 0.01), 2)
    width = long_k - short_k
    per_contract = worst_debit * 100
    affordable = int(budget_left // per_contract) if per_contract > 0 else 0
    qty = min(contracts, affordable)
    if qty <= 0:
        advice.actions.append({
            "action": "SKIP", "why": f"{label} wanted, but one spread at the ask (${per_contract:,.0f}) "
            f"exceeds this quarter's remaining hedge budget (${budget_left:,.0f})."})
        return None
    return {
        "action": label, "expiration": exp, "dte": _dte(exp, today), "contracts": qty,
        "legs": [{"side": "BUY to open", "type": "put", "strike": long_k},
                 {"side": "SELL to open", "type": "put", "strike": short_k}],
        "suggested_limit_debit": limit,
        "max_loss_dollars": round(limit * 100 * qty, 2),
        "max_gain_dollars": round((width - limit) * 100 * qty, 2),
        "breakeven": round(long_k - limit, 2),
        "worst_case_debit": round(worst_debit, 2),
    }


def advise(snap: dict, cfg: HedgeConfig) -> Advice:
    advice = Advice()
    today = date.fromisoformat(snap["current_date"])
    hist = snap.get("signal_history") or []
    if not hist:
        advice.notes.append("No signal history supplied; no suggestion today.")
        return advice
    advice.signal_today = day_state(hist[-1], cfg)
    advice.signal_confirmed, states = confirmed_state(hist, cfg)
    advice.daily_states = [{"date": r["date"], "state": s} for r, s in zip(hist, states)]
    signal = advice.signal_confirmed
    if signal is None:
        advice.notes.append("Signal not confirmed by consecutive closes; holding positions as they are.")

    acct = float(snap["account_value"])
    pct = cfg.quarter_budget_percent_red if signal == RED else cfg.quarter_budget_percent_amber
    cap = acct * pct / 100
    spent = float(snap.get("premium_spent_this_quarter") or 0.0)
    budget_left = max(0.0, cap - spent)
    advice.budget = {"quarter_cap": round(cap, 2), "spent": round(spent, 2), "left": round(budget_left, 2),
                     "cap_percent": pct}

    spreads, unmatched = pair_spreads(snap.get("option_legs") or [])
    for u in unmatched:
        advice.notes.append(f"Unpaired option leg on {cfg.underlying}: {u.get('side')} {u.get('quantity')} "
                            f"{u.get('expiration')} {u.get('strike')} {u.get('type')}. Review by hand; "
                            "the advisor only manages debit put spreads.")

    price = float(snap["underlying_price"])
    held_after = 0
    reopen_below: Optional[float] = None
    for sp in spreads:
        dte = _dte(sp.expiration, today)
        base = {"expiration": sp.expiration, "dte": dte, "contracts": sp.quantity,
                "legs": [{"side": "SELL to close", "type": "put", "strike": sp.long_strike},
                         {"side": "BUY to close", "type": "put", "strike": sp.short_strike}],
                "mark": sp.mark, "open_debit": sp.open_debit}
        if sp.mark is not None and sp.open_debit is not None:
            base["unrealized_dollars"] = round((sp.mark - sp.open_debit) * 100 * sp.quantity, 2)
        worth = (sp.mark or 0.0) * 100 * sp.quantity
        if dte <= 0:
            advice.actions.append({**base, "action": "EXPIRED", "why": "At or past expiry; check the app for settlement."})
            continue
        if sp.mark is not None and (sp.mark >= sp.width * cfg.take_profit_percent_of_width / 100
                                    or price <= sp.short_strike):
            advice.actions.append({**base, "action": "TAKE PROFIT",
                                   "why": f"Worth ${sp.mark:.2f} of a ${sp.width:.0f} max, or {cfg.underlying} "
                                          f"is at/below the short strike {sp.short_strike:g}."})
            reopen_below = sp.short_strike
            continue
        if signal == GREEN:
            if worth > cfg.close_if_worth_over_dollars:
                advice.actions.append({**base, "action": "CLOSE", "why": f"Signal is Green; sell the remaining "
                                       f"${worth:,.0f} of value rather than let it decay."})
            else:
                advice.actions.append({**base, "action": "LET EXPIRE", "why": "Signal is Green and the "
                                       "spread is worth too little to be worth closing."})
            continue
        if dte <= cfg.roll_at_dte and signal in (AMBER, RED):
            advice.actions.append({**base, "action": "ROLL (close this leg pair)",
                                   "why": f"{dte} days left; roll at {cfg.roll_at_dte}. Open the replacement below."})
            new = _open_legs(snap, cfg, today, sp.quantity, budget_left, "ROLL (open replacement)", advice)
            if new:
                advice.actions.append({**new, "why": "Replacement for the rolled spread."})
                budget_left -= new["max_loss_dollars"]
                held_after += new["contracts"]
            continue
        advice.actions.append({**base, "action": "HOLD", "why": "Inside its rules; nothing to do."})
        held_after += sp.quantity

    want = {AMBER: cfg.contracts_amber, RED: cfg.contracts_red}.get(signal, 0)
    if reopen_below is not None and signal != RED:
        want = min(want, held_after)  # only Red re-opens a band lower the same day as a take-profit
        advice.notes.append("Profit taken. If the signal is still Amber next cycle, a fresh spread "
                            "will be suggested then (only Red re-opens one band lower the same day).")
    if want > held_after:
        label = "OPEN" if held_after == 0 else "ADD"
        new = _open_legs(snap, cfg, today, want - held_after, budget_left, label, advice, reopen_below)
        if new:
            new["why"] = f"Signal is {signal}: hold {want} spread(s), {held_after} held."
            advice.actions.append(new)
    if not advice.actions and advice.needs_quotes is None:
        advice.actions.append({"action": "NONE", "why": f"Signal is {signal or 'unconfirmed'}; no hedge needed and none held."})
    return advice


def _f(x: Optional[float], money: bool = True) -> str:
    if x is None:
        return "—"
    return f"${x:,.2f}" if money else f"{x:,.2f}"


def render_markdown(adv: Advice, snap: dict, cfg: HedgeConfig) -> str:
    last = (snap.get("signal_history") or [{}])[-1]
    lines = [
        "## Hedge Advisor (v2.93.0, suggestions only — place any order yourself)",
        "",
        f"**Signal:** {adv.signal_confirmed or 'unconfirmed'} (today's close reads {adv.signal_today}). "
        f"{cfg.underlying} {_f(last.get('close'), False)} vs 50-day {_f(last.get('sma50'), False)} / "
        f"200-day {_f(last.get('sma200'), False)}; VIX {_f(last.get('vix'), False)}.",
        "",
        f"**Hedge budget this quarter:** {_f(adv.budget.get('quarter_cap'))} cap "
        f"({adv.budget.get('cap_percent')}% of account), {_f(adv.budget.get('spent'))} spent, "
        f"{_f(adv.budget.get('left'))} left.",
        "",
        "| Action | Expiry (days) | Contracts | Legs | Price | Max loss / max gain | Breakeven | Why |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for a in adv.actions:
        legs = "; ".join(f"{l['side']} {l['strike']:g} put" for l in a.get("legs", []))
        if "suggested_limit_debit" in a:
            price = f"limit debit {_f(a['suggested_limit_debit'])} (ask-side {_f(a['worst_case_debit'])})"
            risk = f"{_f(a['max_loss_dollars'])} / {_f(a['max_gain_dollars'])}"
            be = _f(a["breakeven"], False)
        else:
            price = f"mark {_f(a.get('mark'))}" if a.get("legs") else ""
            if a.get("unrealized_dollars") is not None:
                price += f", P&L {_f(a['unrealized_dollars'])}"
            risk, be = "", ""
        exp = f"{a['expiration']} ({a['dte']})" if a.get("expiration") else ""
        lines.append(f"| **{a['action']}** | {exp} | {a.get('contracts', '')} | {legs} | {price} | {risk} | {be} | {a.get('why', '')} |")
    for n in adv.notes:
        lines.append("")
        lines.append(f"- {n}")
    lines += ["", "_Debit put spreads only; the most any suggestion can lose is the debit paid. Place "
              "multi-leg orders as one spread order with a limit price, never as a market order._"]
    return "\n".join(lines)


def run(snapshot_path: str, repo_dir: str) -> dict:
    cfg = load_hedge_config(repo_dir)
    snap = json.loads(Path(snapshot_path).read_text())
    if not cfg.enabled:
        return {"enabled": False, "markdown": "", "actions": []}
    _check_underlying_not_a_target(cfg, repo_dir)
    adv = advise(snap, cfg)
    out = {
        "enabled": True,
        "underlying": cfg.underlying,
        "signal_today": adv.signal_today,
        "signal_confirmed": adv.signal_confirmed,
        "daily_states": adv.daily_states,
        "budget": adv.budget,
        "actions": adv.actions,
        "notes": adv.notes,
        "needs_quotes": adv.needs_quotes,
    }
    if adv.needs_quotes is None:
        out["markdown"] = render_markdown(adv, snap, cfg)
    return out


def _check_underlying_not_a_target(cfg: HedgeConfig, repo_dir: str) -> None:
    """Options on a symbol the bot trades would interact with its wash-sale guard; refuse."""
    path = Path(repo_dir) / "portfolio_targets.json"
    if not path.exists():
        return
    targets = json.loads(path.read_text()).get("targets", {})
    if cfg.underlying in targets:
        raise ValueError(f"hedge underlying {cfg.underlying} is one of the bot's own targets; "
                         "options on it would interact with the wash-sale guard. Pick an index ETF.")
