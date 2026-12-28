"""The ordered CLAUDE.md Execution Sequence, Steps 1-6, as separate functions called in strict
order by main.run_cycle(). Step 7 (journal/state-file writes/git/email) lives in
journal.py / gitops.py / notify.py and is orchestrated from main.py.

Each step function mutates the shared RunContext (models.py) — this mirrors the markdown spec's
own structure section-by-section, so you can read a step's code next to its CLAUDE.md section.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from .broker import BrokerClient
from .cost_basis import resolve_avg_cost_basis
from .fifo import (
    fifo_realized_profit,
    priced_lot_quantity,
    profitable_lot_quantity,
    round_sell_quantity,
)
from .indicators import daily_return_stdev, ema_series, rsi_series
from .models import (
    DeferredLossNote,
    DormantAsset,
    DriftResult,
    FifoSaleResult,
    LossOnlyAsset,
    MomentumScore,
    RunContext,
    SkippedTrade,
    TaxLot,
    TradeIntent,
)
from .state import AssetPriceState, load_transferred_basis

# Lookback for the leg1/leg2/leg3_price_change buy-guard and selling_price_change resell-guard
# (Step 2/4) — matches price_history/daily_bars.json's rolling ~90-day cache, so this reads
# whatever history is already there without requesting a wider window than the cache carries.
_PRICE_CHANGE_LOOKBACK_DAYS = 95

# v2.87.0: trailing trading days of daily returns used to scale leg1/leg2/leg3_price_change per
# asset (see _leg_scale_factors) — independent of _PRICE_CHANGE_LOOKBACK_DAYS above, which is
# just how much history is fetched; this is how much of it the volatility estimate looks at.
_LEG_VOLATILITY_LOOKBACK_DAYS = 20


def _trade_date_et(timestamp: str) -> date:
    """US/Eastern calendar date of a broker trade timestamp (UTC when it carries no offset)."""
    ts = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(ZoneInfo("America/New_York")).date()


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%d").date()


def _price_change_window(current_date: date) -> tuple[date, date]:
    end = current_date - timedelta(days=1)
    start = end - timedelta(days=_PRICE_CHANGE_LOOKBACK_DAYS)
    return start, end


def _is_loss(ctx: RunContext, sym: str) -> bool:
    """Whether `sym`'s current price sits below its avg_cost_basis — used to decide whether a
    liquidation/trim should arm the wash-sale buy-guard (ctx.loss_sale_symbols). Fails closed
    (False, i.e. not flagged as a loss) if cost basis is unresolved — same "can't evaluate ->
    don't assume" posture as the rest of the cost-basis-dependent gates."""
    pos = ctx.positions.get(sym)
    if not pos or pos.avg_cost_basis is None:
        return False
    return ctx.quotes[sym].last_trade_price < pos.avg_cost_basis


def _weighted_avg_lot_age_days(lots_consumed: List[dict], lots: List[TaxLot], current_date: date) -> float:
    """Quantity-weighted average age (in days) of the SPECIFIC lots a GET THE PROFITS sale
    actually consumes (`fifo.lots_consumed`, already post loss-lot exclusion) — v2.78.0's dynamic
    profit-threshold ramp measures "how long the profit-making lots have been held" against
    exactly this population, not the position's full lot history or its unconsumed lots.
    Returns 0.0 (the day-0 floor of the ramp) if there's nothing to weight, e.g. a not-fully-
    covered FIFO walk that consumed no lots — that case is already handled as a fail-closed skip
    by the caller regardless of what this returns."""
    if not lots_consumed:
        return 0.0
    open_dates = {lot.open_lot_id: lot.open_date for lot in lots}
    total_qty = sum(c["quantity"] for c in lots_consumed)
    if total_qty <= 0:
        return 0.0
    weighted_days = sum(
        c["quantity"] * (current_date - open_dates[c["open_lot_id"]]).days
        for c in lots_consumed
    )
    return weighted_days / total_qty


def _dynamic_profit_threshold(
    base: float, max_value: float, ramp_days: float, days_held: float,
    decay_days: float = 0, final_value: float | None = None,
) -> float:
    """v2.78.0: parabolic ramp from `base` (day 0) up to `max_value` (reached at `ramp_days`) —
    threshold(days) = base + (max_value - base) * min(1, days/ramp_days)**2.
    Applies independently to each leg of GET THE PROFITS' percent/dollar OR-gate; `ramp_days<=0`
    degenerates to the max (no ramp at all, i.e. already at the cap on day 0).

    v2.89.0: downward leg. Once the peak is reached, the threshold falls back along a mirrored
    parabola from `max_value` to `final_value` over the next `decay_days`, then holds flat at
    `final_value` — with e = days past the peak:
    threshold = final_value + (max_value - final_value) * (1 - min(1, e/decay_days))**2.
    The mirror of the upward leg played backwards: it drops fastest just after the peak and
    flattens out as it lands on `final_value`. `decay_days<=0` disables the downward leg (the
    pre-v2.89.0 behavior: held flat at the cap forever); `final_value=None` falls back to `base`."""
    peak_day = max(0.0, ramp_days)
    days = max(0.0, days_held)
    if days < peak_day:
        t = days / peak_day
        return base + (max_value - base) * t * t
    if decay_days <= 0:
        return max_value
    floor = base if final_value is None else final_value
    u = 1.0 - min(1.0, (days - peak_day) / decay_days)
    return floor + (max_value - floor) * u * u


def _profit_thresholds(meta, days_held: float) -> tuple[float, float]:
    """(percent, dollar) dynamic GET THE PROFITS thresholds for a sale whose consumed lots
    average `days_held` days old — each leg ramps up and back down on its own figures."""
    pct = _dynamic_profit_threshold(
        meta.materialize_profit_percentage, meta.materialize_profit_percentage_max,
        meta.profit_threshold_ramp_days, days_held,
        meta.profit_threshold_decay_days, meta.materialize_profit_percentage_final,
    )
    dollars = _dynamic_profit_threshold(
        meta.materialize_profit_in_dollars, meta.materialize_profit_in_dollars_max,
        meta.profit_threshold_ramp_days, days_held,
        meta.profit_threshold_decay_days, meta.materialize_profit_in_dollars_final,
    )
    return pct, dollars


def trailing_sale_levels(ctx: RunContext, sym: str) -> tuple[float, float, float]:
    """(high, arm_price, sell_price) of a held symbol's trailing sale: its highest price while held
    (this cycle's quote included), the price that high must reach to arm the sale, and the price
    at or below which an armed position sells. Needs a resolved avg_cost_basis."""
    meta = ctx.config.meta
    price = ctx.quotes[sym].last_trade_price
    st = ctx.price_state.get(sym, AssetPriceState())
    high = max(st.holdHighPrice or price, price)
    arm = ctx.positions[sym].avg_cost_basis * (1 + meta.trailing_sale_trigger_percent / 100)
    return high, arm, high * (1 - meta.trailing_sale_drop_percent / 100)


def _trailing_sale_gate(ctx: RunContext, sym: str) -> Optional[tuple[bool, str]]:
    """v2.96.0 — whether the trailing sale fires for a held symbol, and why, in words. None when
    trailing_sale_drop_percent is unset, in which case the dynamic thresholds decide instead."""
    if ctx.config.meta.trailing_sale_drop_percent is None:
        return None
    high, arm, sell_at = trailing_sale_levels(ctx, sym)
    price = ctx.quotes[sym].last_trade_price
    fires = high >= arm and price <= sell_at and price > ctx.positions[sym].avg_cost_basis
    return fires, (
        f"trailing sale: high while held ${high:,.2f} (arms at ${arm:,.2f}), "
        f"sells at or below ${sell_at:,.2f}, price ${price:,.2f}"
    )


def update_hold_highs(ctx: RunContext) -> None:
    """Maintains holdHighPrice/holdHighDate for every target once this cycle's trades are known:
    raised while held, restarted at the purchase price on a buy from zero shares, and cleared when
    nothing is held or after any sale (shares left by a partial sale start a fresh high)."""
    today = ctx.current_date.isoformat()
    bought = {t.symbol for t in ctx.buys}
    sold = _selling_symbols(ctx)
    for sym in ctx.config.targets:
        st = ctx.price_state.setdefault(sym, AssetPriceState())
        price = ctx.quotes[sym].last_trade_price
        pos = ctx.positions.get(sym)
        held = pos is not None and pos.quantity > 0
        if held and sym not in sold:
            if st.holdHighPrice is None or price > st.holdHighPrice:
                st.holdHighPrice, st.holdHighDate = price, today
        elif not held and sym in bought:
            st.holdHighPrice, st.holdHighDate = price, today
        else:
            st.holdHighPrice, st.holdHighDate = None, None


def _compute_tax_reserve(
    prior_years_base: float, current_year_gains: float, percent: float, total_paid_taxes: float
) -> float:
    """v2.80.0: `tax/paid_taxes_by_year.json` — the percentage-based reserve (unchanged formula:
    (prior_years_base + max(0, current_year_gains)) * percent / 100) is reduced dollar-for-dollar
    by every year's recorded actual tax payment, summed across ALL years on file (not just the
    current one — the underlying base already blends prior years and the current year together
    before applying `percent`, so paid taxes are netted out the same way). Floored at 0 — already-
    paid taxes can shrink the reserve to nothing, never go negative. `total_paid_taxes` is the
    sum of every entry in paid_taxes_by_year.json; see state.load_paid_taxes_by_year."""
    gross = (prior_years_base + max(0.0, current_year_gains)) * percent / 100
    return max(0.0, gross - total_paid_taxes)


def _sell_price_target_blocked(ctx: RunContext, sym: str, price: float, mechanism: str) -> bool:
    """target_price_to_sell (CLAUDE.md): blocks a sale that would otherwise fire, by ANY
    mechanism — including the emergency Drawdown Audit stop-loss and
    a blocked+forceSell liquidation, not just the routine profit-taking path — until
    `price` crosses (reaches or exceeds) the configured floor. Only call this once the caller has
    already determined the mechanism WOULD otherwise fire, so a SkippedTrade is only logged when
    it actually changes the outcome, not for every symbol that merely has a configured target."""
    if not ctx.config.sell_price_target_blocks(sym, price):
        return False
    target = ctx.config.target_price_to_sell[sym]
    ctx.skipped.append(SkippedTrade(
        sym,
        f"target_price_to_sell (${target:,.2f}) not yet crossed (current price ${price:,.2f})",
        mechanism,
    ))
    return True


# ============================================================================================
# Wash-sale guard input — the broker's own record of loss sales, across every account
# ============================================================================================

def arm_wash_guard_from_broker(ctx: RunContext, broker: BrokerClient) -> None:
    """v2.95.0 — arms the Step 2 wash-sale buy-guard from trades that actually filled, in EVERY
    account the owner holds. Run right after step1_fetch_state, before any state is written.

    The stamps `finalize` writes come from planned prices, so on their own they miss a profit sale
    that filled at a loss, a sale the owner placed by hand, a sale from a run that died before
    `finalize`, and any sale in another account (the IRS rule spans all of them). For every target
    symbol this moves lastLossSaleDate/Price forward to its most recent loss trade; it never moves
    them back. A trade with no realized figure yet counts as a loss of unknown size. Each loss is
    also kept in ctx.recent_loss_sales, so Step 2 can weigh the total against
    wash_sale_min_loss_dollars.

    Fails closed: if the traded account's history, or any listed account's, was not read, no buy
    is placed this cycle. Sells, emergency stops included, are never affected."""
    trades_by_account = broker.get_recent_closed_trades()
    unread = sorted(a for a, trades in trades_by_account.items() if trades is None)
    if ctx.account_number not in trades_by_account:
        unread.append(ctx.account_number)
    if unread:
        ctx.wash_history_buy_halt = (
            "closed-trade history missing for account(s) "
            + ", ".join(f"…{a[-4:]}" for a in unread)
            + " — the wash-sale guard cannot rule out a recent loss sale, so no buys this cycle"
        )

    for trades in trades_by_account.values():
        for trade in trades or []:
            sym = trade["symbol"]
            gain = trade.get("realized_gain")
            if sym not in ctx.config.targets or (gain not in (None, "") and float(gain) >= 0):
                continue
            sold = _trade_date_et(trade["timestamp"])
            loss = None if gain in (None, "") else -float(gain)
            ctx.recent_loss_sales.setdefault(sym, []).append((sold, loss))
            st = ctx.price_state.setdefault(sym, AssetPriceState())
            known = _parse_date(st.lastLossSaleDate)
            if known is None or sold > known:
                st.lastLossSaleDate = sold.isoformat()
                st.lastLossSalePrice = round(float(trade["price"]), 4)


def _wash_sale_block_reason(ctx: RunContext, sym: str, st: AssetPriceState) -> Optional[str]:
    """Why the wash-sale guard blocks new buys of `sym` this cycle, or None if it doesn't.

    v2.95.0: adds up every loss inside the last `wash_sale_lookback_days` — loss sales in any
    account (ctx.recent_loss_sales) plus the losing lots of a net-gain exit (lastNettedLoss*) — and
    blocks only when the total is more than `wash_sale_min_loss_dollars`. Losses are added up so
    several small ones can't slip under the bar one at a time. Each one leaves the total when its
    own window ends. A loss whose size isn't known always blocks. Date-only otherwise: the IRS rule
    is a flat calendar window, not a momentum/price test."""
    meta = ctx.config.meta

    def in_window(d: Optional[date]) -> bool:
        return d is not None and (ctx.current_date - d).days <= meta.wash_sale_lookback_days

    history = ctx.recent_loss_sales.get(sym, [])
    losses = [(d, loss) for d, loss in history if in_window(d)]
    stamped = _parse_date(st.lastLossSaleDate)
    if in_window(stamped) and not any(d >= stamped for d, _ in history):
        losses.append((stamped, None))  # recorded by `finalize`, not in the broker's history
    netted = _parse_date(st.lastNettedLossDate)
    if in_window(netted):
        losses.append((netted, st.lastNettedLossDollars))
    if not losses:
        return None

    total = sum(loss for _, loss in losses if loss is not None)
    size_unknown = any(loss is None for _, loss in losses)
    if not size_unknown and total <= meta.wash_sale_min_loss_dollars:
        return None
    latest = max(d for d, _ in losses)
    amount = f"${total:,.2f}" + (" plus a loss of unknown size" if size_unknown else "")
    return (
        f"Wash-sale buy-guard: {amount} of losses in the last {meta.wash_sale_lookback_days}d "
        f"(latest {latest.isoformat()}, {(ctx.current_date - latest).days}d ago) — over the "
        f"${meta.wash_sale_min_loss_dollars:,.2f} minimum, so no new buys"
    )


# ============================================================================================
# Step 1 — Fetch State & Track Trailing Drawdowns
# ============================================================================================

def step1_fetch_state(ctx: RunContext, broker: BrokerClient, repo_dir: str = ".") -> None:
    cfg = ctx.config
    symbols = list(cfg.targets.keys())

    ctx.positions = broker.get_positions(ctx.account_number)
    ctx.quotes = broker.get_quotes(symbols)

    # avg_cost_basis waterfall (primary -> tax-lots -> transferred_basis.json -> fail closed)
    transferred_basis = load_transferred_basis(f"{repo_dir}/transferred_basis.json")
    for sym, pos in ctx.positions.items():
        if sym not in cfg.targets or pos.avg_cost_basis is not None or pos.quantity <= 0:
            continue
        lots = broker.get_tax_lots(ctx.account_number, sym)
        pos.avg_cost_basis = resolve_avg_cost_basis(sym, pos.quantity, None, lots, transferred_basis)
        if pos.avg_cost_basis is None:
            ctx.skipped.append(SkippedTrade(sym, "cost basis pending transfer (fail-closed)", "any sell"))

    # `account_cash`/`current_cash` = buying_power — NOT the raw cash ledger. With limited margin
    # enabled on this account, buying_power already reflects unsettled sale proceeds immediately,
    # so no settlement-reserve buffer/bridging is needed.
    ctx.account_cash = broker.get_buying_power(ctx.account_number)
    ctx.account_cash_ledger = broker.get_cash_ledger(ctx.account_number)
    ctx.current_cash = min(ctx.account_cash, cfg.meta.cap_on_total_cash_balance_to_use)

    equity_value = sum(
        (ctx.positions[sym].quantity if sym in ctx.positions else 0.0) * ctx.quotes[sym].last_trade_price
        for sym in symbols
    )
    ctx.account_balance = equity_value + ctx.current_cash

    # --- `blocked` list: exempt from ALL buy/sell this cycle (drawdown audit included), except
    # when the same symbol is ALSO in `forceSell` and currently held — in that one case, liquidate
    # the full position instead of freezing it. Computed before the Drawdown Audit loop below so a
    # blocked (non-exception) symbol is skipped there too, and before has_any_breach() so a
    # blocked+forceSell+held liquidation alone is enough to keep the cycle from taking the NO
    # TRADES early exit.
    for sym in cfg.blocked:
        if sym not in cfg.targets:
            continue  # stale/unknown symbol in the blocked list — nothing to do
        pos = ctx.positions.get(sym)
        held = pos is not None and pos.quantity > 0
        price = ctx.quotes[sym].last_trade_price
        if held and cfg.force_sell_active(sym, price) and cfg.sell_price_target_blocks(sym, price):
            # target_price_to_sell overrides even forceSell+blocked — "by any means" — so this
            # liquidation stays frozen instead of firing until price crosses the floor.
            target = cfg.target_price_to_sell[sym]
            ctx.blocked_symbols[sym] = (
                f"blocked + forceSell active, but target_price_to_sell (${target:,.2f}) not yet "
                f"crossed (currently ${price:,.2f}) — staying frozen this cycle"
            )
        elif held and cfg.force_sell_active(sym, price):
            ctx.blocked_symbols[sym] = "blocked, but forceSell + currently held — liquidating full position instead of freezing"
            ctx.blocked_liquidations.append(sym)
            if _is_loss(ctx, sym):
                ctx.loss_sale_symbols.append(sym)
        elif held and sym in cfg.force_sell:
            # Listed in forceSell but its triggerPrice hasn't been cleared yet this cycle —
            # stays frozen (not liquidated) until price recovers above the trigger.
            trigger = cfg.force_sell[sym].trigger_price
            ctx.blocked_symbols[sym] = (
                f"blocked; forceSell trigger not yet met (needs price > ${trigger:,.2f}, "
                f"currently ${price:,.2f}) — staying frozen this cycle"
            )
        else:
            ctx.blocked_symbols[sym] = "blocked — exempt from all buy/sell activity this cycle"

    # --- Drawdown Audit: BOTH the peak leg AND the cost-basis leg must breach simultaneously ---
    drawdown_pct = cfg.meta.max_trailing_drawdown_percentage
    for sym in symbols:
        if sym in ctx.blocked_symbols:
            continue  # blocked -> exempt even from the drawdown stop-loss (the forceSell+held
                       # exception is handled unconditionally via blocked_liquidations above)
        pos = ctx.positions.get(sym)
        if not pos or pos.quantity <= 0 or pos.avg_cost_basis is None:
            continue
        st = ctx.price_state.get(sym, AssetPriceState())
        price = ctx.quotes[sym].last_trade_price
        peak = st.peakPrice if st.peakPrice else price  # null peak -> assume current price is the peak
        drop_vs_peak = (peak - price) / peak * 100 if peak else 0.0
        drop_vs_cost = (pos.avg_cost_basis - price) / pos.avg_cost_basis * 100
        if drop_vs_peak >= drawdown_pct and drop_vs_cost >= drawdown_pct:
            if _sell_price_target_blocked(ctx, sym, price, "Drawdown Audit liquidation"):
                continue  # target_price_to_sell overrides even this emergency stop — "any means"
            ctx.drawdown_liquidations.append(sym)  # overrides target weights + lock_in_period
            ctx.loss_sale_symbols.append(sym)  # drop_vs_cost >= drawdown_pct guarantees a loss

    # --- v2.92.0: portfolio-wide unrealized loss (feeds Step 3's total_unrealized_losses_threshold
    # buy halt). Only positions currently underwater count; a position in profit does not offset
    # them. A held position with an unresolved cost basis can't be measured and is left out, and
    # so is every `blocked` (exempt) symbol — operator decision 2026-11-19.
    ctx.total_unrealized_losses = sum(
        max(0.0, (pos.avg_cost_basis - ctx.quotes[sym].last_trade_price) * pos.quantity)
        for sym, pos in ctx.positions.items()
        if sym in cfg.targets and sym not in cfg.blocked
        and pos.quantity > 0 and pos.avg_cost_basis is not None
    )

    # --- Per-asset drift (weight units) ---
    for sym in symbols:
        pos = ctx.positions.get(sym)
        qty = pos.quantity if pos else 0.0
        price = ctx.quotes[sym].last_trade_price
        mv = qty * price
        current_pct = (mv / ctx.account_balance * 100) if ctx.account_balance else 0.0
        actual_weight = current_pct / 100 * cfg.sum_of_weights
        target_weight = cfg.targets[sym].weight
        ctx.drift_results[sym] = DriftResult(
            symbol=sym,
            current_percentage=current_pct,
            actual_weight=actual_weight,
            target_weight=target_weight,
            target_percentage=cfg.target_percentage(sym),
            drift=abs(target_weight - actual_weight),
            asset_drift_tolerance=cfg.drift_tolerance(sym),
            market_value=mv,
        )

    # --- Tax reserve: pretrade placeholder (finalized again in Step 6 after this cycle's sells) ---
    year_start = date(ctx.current_date.year, 1, 1)
    ctx.net_realized_gains_ytd_pretrade = broker.get_realized_pnl_ytd(
        ctx.account_number, year_start, ctx.current_date
    )
    prior_years_base = sum(v for y, v in ctx.tax_by_year.items() if int(y) < ctx.current_date.year)
    total_paid_taxes = sum(ctx.paid_taxes_by_year.values())
    ctx.tax_reserve = _compute_tax_reserve(
        prior_years_base, ctx.net_realized_gains_ytd_pretrade,
        cfg.meta.keep_aside_profits_for_tax_percent, total_paid_taxes,
    )


def has_any_breach(ctx: RunContext) -> bool:
    """Step 1's early-exit condition: no breach, no drawdown, and no pending blocked+forceSell
    liquidation -> log status & terminate."""
    return (
        bool(ctx.drawdown_liquidations)
        or bool(ctx.blocked_liquidations)
        or any(d.breached for d in ctx.drift_results.values())
    )


# ============================================================================================
# Step 2 — Rules and Guardrails (in-play exclusions; places no trades itself)
# ============================================================================================

def _leg_scale_factors(
    cfg, broker: BrokerClient, hist_start: date, hist_end: date, closes_by_symbol: Dict[str, List[float]]
) -> Dict[str, float]:
    """v2.87.0: per-asset volatility scaling for the buy-timing guard's three legs — each
    target's own trailing `_LEG_VOLATILITY_LOOKBACK_DAYS`-day daily-return stdev, relative to the
    PORTFOLIO-AVERAGE stdev across every target with enough history (not the benchmark: a
    benchmark-relative scale would come out > 1 for literally every target in a high-beta book,
    widening every symbol's legs uniformly instead of properly separating the calm ones from the
    volatile ones). Populates `closes_by_symbol` as a side effect so the caller's per-symbol loop
    doesn't re-fetch the same daily closes a second time. A target with insufficient history for
    a stable stdev (fewer than 5 trailing daily returns) simply has no entry here — the caller
    falls back to scale 1.0 (the flat global legs, unscaled) for it. That's a deliberately softer
    fallback than fail-closed: the buy-timing guard's own per-leg missing-history check (using
    the same closes, but needing only 3 specific closes rather than 5+ returns) is what actually
    fails closed on a true missing-history case — this scale factor only calibrates the bar for a
    symbol the guard can otherwise evaluate."""
    stdevs: Dict[str, float] = {}
    for sym in cfg.targets:
        closes = broker.get_daily_closes(sym, hist_start, hist_end)
        closes_by_symbol[sym] = closes
        sd = daily_return_stdev(closes, _LEG_VOLATILITY_LOOKBACK_DAYS)
        if sd is not None:
            stdevs[sym] = sd
    if not stdevs:
        return {}
    portfolio_avg = sum(stdevs.values()) / len(stdevs)
    if portfolio_avg <= 0:
        return {}
    return {sym: sd / portfolio_avg for sym, sd in stdevs.items()}


def step2_guardrails(ctx: RunContext, broker: BrokerClient) -> None:
    cfg = ctx.config
    hist_start, hist_end = _price_change_window(ctx.current_date)
    closes_by_symbol: Dict[str, List[float]] = {}
    leg_scale = _leg_scale_factors(cfg, broker, hist_start, hist_end, closes_by_symbol)

    for sym in cfg.targets:
        st = ctx.price_state.get(sym, AssetPriceState())
        price = ctx.quotes[sym].last_trade_price

        # Liquidation recovery gate — excludes the symbol from ALL drift/rebalance play.
        # Only applies while NOT currently held: once repurchased (quantity > 0), the position
        # is back in normal play regardless of a stale liquidatedPrice/liquidatedDate left over
        # from before the repurchase — peak/prices.json has no field that clears these on
        # repurchase (unlike profitSellPrice/profitSellDate for the buy-guard below), so this
        # check must gate on live position state, not just presence of the stored fields.
        pos = ctx.positions.get(sym)
        currently_held = pos is not None and pos.quantity > 0
        if st.liquidatedPrice not in (None, "") and not currently_held:
            liquidated_price = float(st.liquidatedPrice)
            recovered = (
                (price - liquidated_price) / liquidated_price * 100 >= cfg.meta.min_recovery_price_percentage
            )
            liq_date = _parse_date(st.liquidatedDate)
            cooled_down = (
                (ctx.current_date - liq_date).days >= cfg.meta.cool_down_period_after_lquidation
                if liq_date else False
            )
            if not (recovered and cooled_down):
                ctx.excluded_symbols[sym] = (
                    f"liquidated {st.liquidatedDate} @ {liquidated_price} — "
                    f"recovery ({cfg.meta.min_recovery_price_percentage}%) or "
                    f"cooldown ({cfg.meta.cool_down_period_after_lquidation}d) not yet met"
                )
                continue  # nothing more to check — fully excluded

        # Buy-timing guard (v2.71.0: UNIVERSAL — applies to every in-play symbol before ANY buy
        # this cycle, not just a profit-sell repurchase: an
        # Underweight allocation and a profit-sell repurchase are both gated by the same
        # three-leg dip-then-turn confirmation. v2.41.0: the profit-sell-specific cooldown
        # (sold_asset_repurchase_days) still applies uniformly to partial AND full profit-sells,
        # but only when the symbol actually HAS a recorded profit-sell — it's meaningless without
        # one and never blocks a never-sold symbol. v2.72.0: the pullback check compares raw
        # daily-close percentage price changes directly (against the live current price as the
        # denominator) instead of Z-scores — see leg1_price_change / leg2_price_change /
        # leg3_price_change. v2.87.0: those three globals are now scaled per-asset by this
        # symbol's own trailing volatility (see _leg_scale_factors) unless the target sets its
        # own override (PortfolioConfig.leg_thresholds) — a flat 0.2%/-0.05%/0.15% treats a 3x
        # leveraged ETF and a slow utility identically, which is exactly backwards.
        closes = closes_by_symbol[sym]
        scale = leg_scale.get(sym, 1.0)
        leg1_thr, leg2_thr, leg3_thr = cfg.leg_thresholds(
            sym,
            (cfg.meta.leg1_price_change * scale, cfg.meta.leg2_price_change * scale, cfg.meta.leg3_price_change * scale),
        )
        # closes[-1] is yesterday (ascending-date, cache trails one session), so 1 trading
        # session further back is closes[-2], and 2 sessions further back is closes[-3].
        close_yesterday = closes[-1] if closes else None
        close_1day_back = closes[-2] if len(closes) >= 2 else None
        close_2day_back = closes[-3] if len(closes) >= 3 else None
        leg1_change = (
            (close_2day_back - close_1day_back) * 100 / price
            if close_2day_back is not None and close_1day_back is not None else None
        )
        leg2_change = (
            (close_1day_back - close_yesterday) * 100 / price
            if close_1day_back is not None and close_yesterday is not None else None
        )
        leg3_change = (
            (price - close_yesterday) * 100 / price
            if close_yesterday is not None else None
        )
        # Missing/insufficient history fails closed — pulled_back stays False (guard active)
        # rather than silently letting a symbol we can't evaluate slip back into play.
        # Three-part confirmation: (1) an earlier downward leg already happened between 2
        # sessions back and 1 session back (close_2day_back well above close_1day_back), AND (2)
        # a real dip continued between the session before yesterday and yesterday (close_1day_back
        # well above close_yesterday), AND (3) today shows the price ticking back up off that dip
        # (today's live price above close_yesterday by at least the smaller leg3_price_change
        # bar) — i.e. wait for a confirmed downtrend AND the start of a turn, not just "still
        # below where it was." All three legs are measured as a percentage of the live current
        # price, so they're directly comparable regardless of the symbol's own price level.
        pulled_back = (
            leg1_change is not None and leg2_change is not None and leg3_change is not None
            and leg1_change > leg1_thr
            and leg2_change > leg2_thr
            and leg3_change > leg3_thr
        )
        cooled_down = True
        days_since_sell: Optional[int] = None
        if st.profitSellDate:
            sell_date = _parse_date(st.profitSellDate)
            days_since_sell = (ctx.current_date - sell_date).days if sell_date else 0
            cooled_down = days_since_sell >= cfg.meta.sold_asset_repurchase_days
        if not (pulled_back and cooled_down):
            pos = ctx.positions.get(sym)
            is_full_exit = st.profitSellPrice is not None and (not pos or pos.quantity <= 0)
            # Report exactly which sub-condition hasn't cleared yet, so the journal/email
            # doesn't just say "buy-guard active" with no way to tell whether it's waiting on
            # the calendar, the earlier dip, the dip, or the upturn.
            unmet: List[str] = []
            if st.profitSellDate and not cooled_down:
                unmet.append(
                    f"cooldown not met ({days_since_sell}d/{cfg.meta.sold_asset_repurchase_days}d "
                    f"required)"
                )
            if leg1_change is None or leg2_change is None or leg3_change is None:
                unmet.append("insufficient price history to compute leg price changes")
            else:
                if not (leg1_change > leg1_thr):
                    unmet.append(
                        f"earlier dip not confirmed (leg1 close_2d_back→close_1d_back change="
                        f"{leg1_change:+.3f}%, need > {leg1_thr:.3f}% [asset-scaled, x{scale:.2f}])"
                    )
                if not (leg2_change > leg2_thr):
                    unmet.append(
                        f"dip not confirmed (leg2 close_1d_back→close_yesterday change="
                        f"{leg2_change:+.3f}%, need > {leg2_thr:.3f}% [asset-scaled, x{scale:.2f}])"
                    )
                if not (leg3_change > leg3_thr):
                    unmet.append(
                        f"upturn not confirmed (leg3 close_yesterday→today change="
                        f"{leg3_change:+.3f}%, need > {leg3_thr:.3f}% [asset-scaled, x{scale:.2f}])"
                    )
            if st.profitSellPrice is not None and st.profitSellDate:
                prefix = (
                    f"Profit-sell buy-guard: profit-sold {st.profitSellDate} @ {st.profitSellPrice} "
                    f"({'full exit' if is_full_exit else 'partial, remainder still held'})"
                )
            else:
                prefix = "Buy-timing guard"
            reason = f"{prefix} — blocked because: {'; '.join(unmet)}"
            # Gates every new buy of this symbol this cycle — an Underweight allocation and a
            # same-symbol profit-sell repurchase alike.
            ctx.buy_guarded_symbols.setdefault(sym, []).append(reason)
            if is_full_exit:
                # Zero position AND buy-guarded on a recorded profit-sell => fully out of play,
                # same treatment as a liquidation. A never-sold symbol that merely fails the
                # buy-timing pattern stays fully in play for everything except new buys.
                ctx.excluded_symbols[sym] = reason

        # Wash-sale buy-guard: blocks a NEW BUY of this symbol while its recent losses are large
        # enough to matter (see _wash_sale_block_reason). Independent of, and can stack with, the
        # buy-timing guard above. Does NOT block the emergency stop itself from firing (the
        # Drawdown Audit stays unconditional, CLAUDE.md Step 1) — it only blocks the REPURCHASE
        # afterward, which is where the actual wash-sale risk lives for an active trading bot.
        wash_reason = _wash_sale_block_reason(ctx, sym, st)
        if wash_reason:
            ctx.buy_guarded_symbols.setdefault(sym, []).append(wash_reason)

        # Buy price target gate (target_price_to_buy): blocks a NEW BUY of this symbol — an
        # Underweight allocation or a profit-sell repurchase alike ("by any means") — while
        # `price` is still above the configured ceiling.
        if cfg.buy_price_target_blocks(sym, price):
            target = cfg.target_price_to_buy[sym]
            reason = (
                f"target_price_to_buy (${target:,.2f}) not yet met (current price ${price:,.2f}) "
                f"— blocked from any buy"
            )
            ctx.buy_guarded_symbols.setdefault(sym, []).append(reason)


def in_play_symbols(ctx: RunContext) -> List[str]:
    return [s for s in ctx.config.targets if s not in ctx.excluded_symbols and s not in ctx.blocked_symbols]


# ============================================================================================
# Step 3 — Rank Underweight Targets by Momentum_Score & Size Buys (top-down full fills)
# ============================================================================================

def step3_underweight_buys(ctx: RunContext, broker: BrokerClient) -> Dict[str, float]:
    """Computes Momentum_Score for every in-play symbol, then sizes this cycle's buys: the
    qualifying Underweight candidates are ranked by Momentum_Score descending and filled
    TOP-DOWN, each to its FULL drift gap (target_percentage/100 * account_balance − market
    value) — NOT pro-rated or momentum-weighted — until `base_deployable_cash` runs out.
    Returns the PLANNED buy-dollar allocation {symbol: dollars} — Step 6 does the actual placing.

    A candidate must be in-play, drift-breached, Underweight, not buy-guarded (every Step 2 buy
    guard applies to every buy — buy-timing legs, sold_asset_repurchase_days, wash-sale window,
    target_price_to_buy), and clear `min_momentum_score_to_fill_underweight` on its
    Momentum_Score. A candidate below that floor — or with no computable score — is fully
    excluded this cycle (logged SKIPPED).

    Each fill is capped by `_headroom()` — the asset's own `max_allocation_percent` override if
    set, else the global `max_portfolio_percentage` — so a symbol's total planned allocation can
    never push its market value past its per-asset concentration cap. A lower-ranked candidate
    is only funded from whatever cash the higher-ranked fills left over; once cash is exhausted,
    every remaining candidate is logged SKIPPED. Buys are funded from deployable cash only —
    there is no Overweight-trim harvesting to raise extra cash (sells are GET THE PROFITS only).

    Finally, every allocation is subject to `max_sector_percentage` — see the sector-cap pass at
    the end of this function — so a single correlated theme (`sector_groups` in
    portfolio_targets.json) can't be over-concentrated across several simultaneously-funded
    symbols even when each individually clears `max_portfolio_percentage`. Dollars removed by
    the sector cap are NOT redistributed to other candidates (same "no re-allocation" principle
    as every downstream gate)."""
    cfg = ctx.config

    lookback_days = max(30, cfg.meta.momentum_lookback_days + 25)
    end = ctx.current_date - timedelta(days=1)
    start = end - timedelta(days=lookback_days)

    for sym in in_play_symbols(ctx):
        closes = broker.get_daily_closes(sym, start, end)
        rsi = rsi_series(closes, period=14)
        ema = ema_series(closes, period=9)
        ema_now = ema[-1]
        idx_prior = -1 - cfg.meta.momentum_lookback_days
        if len(ema) < abs(idx_prior):
            continue  # not enough history yet for this symbol — skip its score this cycle
        ema_prior = ema[idx_prior]
        price = ctx.quotes[sym].last_trade_price
        ctx.momentum_scores[sym] = MomentumScore(
            symbol=sym,
            rsi14=rsi[-1],
            ema9_now=ema_now,
            ema9_prior=ema_prior,
            price_vs_ema_pct=(price - ema_now) / ema_now * 100,
            ema_slope_pct=(ema_now - ema_prior) / ema_prior * 100,
        )

    # v2.92.0 — portfolio-wide unrealized-loss buy halt. Checked after the Momentum_Score table
    # is built (so the journal still shows the ranking) and before any sizing: when the summed
    # loss on underwater positions is MORE than the threshold, nothing is bought this cycle by
    # any path (top-down fill and Position Cap Top-Up alike), whatever the per-asset guards say.
    threshold = cfg.meta.total_unrealized_losses_threshold
    if threshold is not None and ctx.total_unrealized_losses > threshold:
        ctx.unrealized_loss_buy_halt = (
            f"total unrealized losses ${ctx.total_unrealized_losses:,.2f} exceed "
            f"total_unrealized_losses_threshold ${threshold:,.2f} — no buys this cycle"
        )
        ctx.skipped.append(SkippedTrade("ALL", ctx.unrealized_loss_buy_halt, "any buy"))
        return {}

    # v2.95.0 — same placement and effect: without every account's closed-trade history the
    # wash-sale guard can't be trusted, so buy nothing.
    if ctx.wash_history_buy_halt:
        ctx.skipped.append(SkippedTrade("ALL", ctx.wash_history_buy_halt, "any buy"))
        return {}

    if not ctx.momentum_scores:
        return {}

    def _headroom(sym: str) -> float:
        """Dollar room left before `sym`'s market value (existing holdings + this cycle's
        planned buy) would exceed its per-asset concentration cap — the asset's own
        `max_allocation_percent` override if set in portfolio_targets.json, else the global
        `max_portfolio_percentage` default (`cfg.max_allocation_percentage`)."""
        cap_dollars = cfg.max_allocation_percentage(sym) / 100 * ctx.account_balance
        current_mv = ctx.drift_results[sym].market_value
        return max(0.0, cap_dollars - current_mv)

    base_deployable_cash = max(0.0, ctx.current_cash - cfg.meta.min_cash_absolute - ctx.tax_reserve)
    if base_deployable_cash <= 0:
        return {}

    # A candidate must clear min_momentum_score_to_fill_underweight to be considered at all —
    # a symbol below the floor (or with no computable Momentum_Score) is fully excluded from
    # the Underweight fill this cycle (CLAUDE.md Step 3).
    momentum_floor = cfg.meta.min_momentum_score_to_fill_underweight
    underweight: List[str] = []
    for sym in in_play_symbols(ctx):
        dr = ctx.drift_results[sym]
        if not (dr.breached and dr.is_underweight):
            continue
        if sym in ctx.buy_guarded_symbols:
            continue  # every Step 2 buy guard applies to every buy
        score = ctx.momentum_scores[sym].score if sym in ctx.momentum_scores else None
        if score is None or score < momentum_floor:
            reason = (
                f"Momentum_Score ({score:.2f}) below min_momentum_score_to_fill_underweight "
                f"({momentum_floor:.2f})" if score is not None
                else f"no Momentum_Score available (below min_momentum_score_to_fill_underweight "
                     f"floor of {momentum_floor:.2f})"
            )
            ctx.skipped.append(SkippedTrade(sym, reason, "Underweight buy"))
            continue
        underweight.append(sym)

    # Rank the qualifying candidates by Momentum_Score descending — the fill order.
    underweight.sort(key=lambda s: ctx.momentum_scores[s].score, reverse=True)

    def _gap(sym: str) -> float:
        dr = ctx.drift_results[sym]
        return max(0.0, dr.target_percentage / 100 * ctx.account_balance - dr.market_value)

    # --- Top-down full fills: walk the ranking, giving each candidate its FULL drift gap
    # (capped by its own per-asset headroom) out of whatever deployable cash remains. Not
    # pro-rated: a higher-momentum candidate is fully funded before the next one gets anything,
    # and once cash runs out every remaining candidate simply waits for a future cycle.
    allocations: Dict[str, float] = {}
    remaining_cash = base_deployable_cash
    for sym in underweight:
        ask = min(_gap(sym), _headroom(sym))
        if ask <= 0:
            continue  # gap already closed, or no headroom under the per-asset cap
        if remaining_cash <= 1e-9:
            ctx.skipped.append(SkippedTrade(
                sym,
                "deployable cash exhausted by higher-ranked (higher Momentum_Score) "
                "Underweight fills",
                "Underweight buy",
            ))
            continue
        dollars = min(ask, remaining_cash)
        allocations[sym] = dollars
        remaining_cash -= dollars

    # --- Position Cap Top-Up (v2.80.0) — a SECOND, independent use of whatever deployable cash
    # the top-down fill above left unspent. Any target symbol with a configured
    # `max_position_value` (a flat dollar cap on its own market value, set alongside `weight`/
    # `drift` in portfolio_targets.json) is topped up toward that cap — regardless of whether it
    # was Underweight or drift-breached, since the whole point is to deploy cash a symbol's normal
    # weight-based drift gap wouldn't otherwise reach. Still gated by every universal buy guard
    # (in-play, not blocked, not buy-guarded — the same Step 2 guards that apply to every buy) and
    # by the SAME per-asset (`max_allocation_percent`/`max_portfolio_percentage`) headroom the
    # top-down fill above respects, so this can never push a symbol's concentration past its
    # existing percent-of-account_balance cap even if `max_position_value` itself is set higher
    # than that cap implies.
    #
    # v2.81.0: two more guards, both closing gaps the dry-run of the $6,000 global default
    # surfaced — Top-Up was routing real dollars into the WORST-ranked and even loss-making
    # candidates simply because they had leftover room under the cap:
    #   - `min_momentum_score_to_fill_underweight` now applies to Top-Up too, same floor and same
    #     "no computable score fails closed" posture as the top-down fill above.
    #   - A symbol already held (any quantity > 0) whose raw gain percentage vs. `avg_cost_basis`
    #     sits below `held_at_loss_rebuy_threshold_percent` is excluded — don't add fresh dollars
    #     to a position sitting on too large a loss just to chase the dollar cap. (v2.85.0 made
    #     that bar configurable; the original v2.81.0 behaviour is the default 0.0, i.e. any loss
    #     at all excludes.) An unresolved cost basis fails closed too (can't prove it isn't a
    #     loss), same posture as every other cost-basis-dependent gate in this document.
    #
    # Multiple candidates share the leftover cash pro-rata by `weight` (water-filling: repeatedly
    # split whatever's left proportionally, remove any candidate that hits its own room this
    # round, and repeat with what's left over among the rest) so a candidate with little room
    # doesn't get skipped just because it comes second in an arbitrary iteration order, and a
    # candidate with lots of room doesn't starve the others by claiming everything in one pass.
    leftover_cash = max(0.0, remaining_cash)
    if leftover_cash > 1e-9:
        topup_candidates: Dict[str, tuple[float, float]] = {}  # symbol -> (room, weight)
        for sym, target in cfg.targets.items():
            cap = cfg.resolved_max_position_value(sym)  # own override, else global default_max_position_value
            if cap is None:
                continue
            if sym in ctx.excluded_symbols or sym in ctx.blocked_symbols or sym in ctx.buy_guarded_symbols:
                continue
            if sym not in ctx.drift_results:
                continue

            score = ctx.momentum_scores[sym].score if sym in ctx.momentum_scores else None
            if score is None or score < momentum_floor:
                reason = (
                    f"Position Cap Top-Up: Momentum_Score ({score:.2f}) below "
                    f"min_momentum_score_to_fill_underweight ({momentum_floor:.2f})" if score is not None
                    else "Position Cap Top-Up: no Momentum_Score available (below "
                         f"min_momentum_score_to_fill_underweight floor of {momentum_floor:.2f})"
                )
                ctx.skipped.append(SkippedTrade(sym, reason, "Position Cap Top-Up"))
                continue

            pos = ctx.positions.get(sym)
            if pos is not None and pos.quantity > 0:
                price = ctx.quotes[sym].last_trade_price
                loss_threshold = ctx.config.meta.held_at_loss_rebuy_threshold_percent
                if pos.avg_cost_basis is None:
                    ctx.skipped.append(SkippedTrade(
                        sym,
                        "Position Cap Top-Up: held position's cost basis is unresolved — "
                        "excluded from top-up (fails closed)",
                        "Position Cap Top-Up",
                    ))
                    continue
                raw_gain_pct = (price - pos.avg_cost_basis) / pos.avg_cost_basis * 100
                if raw_gain_pct < loss_threshold:
                    ctx.skipped.append(SkippedTrade(
                        sym,
                        f"Position Cap Top-Up: held position's raw gain ({raw_gain_pct:.2f}%) is "
                        f"below held_at_loss_rebuy_threshold_percent ({loss_threshold:.2f}%) — "
                        "excluded from top-up",
                        "Position Cap Top-Up",
                    ))
                    continue

            current_mv = ctx.drift_results[sym].market_value + allocations.get(sym, 0.0)
            room = min(
                cap - current_mv,
                _headroom(sym) - allocations.get(sym, 0.0),
            )
            if room > 1e-9:
                topup_candidates[sym] = (room, target.weight)
            else:
                ctx.skipped.append(SkippedTrade(
                    sym,
                    f"Position Cap Top-Up: no room left toward max_position_value "
                    f"(${cap:,.2f}) or per-asset concentration cap",
                    "Position Cap Top-Up",
                ))

        active = dict(topup_candidates)
        while leftover_cash > 1e-9 and active:
            total_weight = sum(w for _, w in active.values())
            if total_weight <= 0:
                break
            capped_this_round = []
            spent_this_round = 0.0
            for sym, (room, weight) in list(active.items()):
                give = min(leftover_cash * weight / total_weight, room)
                if give <= 0:
                    continue
                allocations[sym] = allocations.get(sym, 0.0) + give
                ctx.position_cap_topups[sym] = ctx.position_cap_topups.get(sym, 0.0) + give
                spent_this_round += give
                room -= give
                if room <= 1e-9:
                    capped_this_round.append(sym)
                else:
                    active[sym] = (room, weight)
            leftover_cash -= spent_this_round
            for sym in capped_this_round:
                del active[sym]
            if not capped_this_round:
                break  # every candidate's share was fully absorbed without hitting a cap — done

    # --- Sector/theme concentration cap (max_sector_percentage) — final pass over the complete
    # allocations dict (top-down fill AND Position Cap Top-Up alike). For each sector_groups
    # member group whose PROJECTED total (current market
    # value + everything planned above) would exceed the group's cap percentage of
    # account_balance, scale every member's planned dollars down proportionally so the group's
    # projected total lands exactly at the cap. Symbols in no group are entirely unaffected.
    # Capped-away dollars are NOT redistributed to other groups or candidates — the money simply
    # isn't spent this cycle, the same graceful-degradation behavior as any other downstream gate.
    for group, sector in cfg.sector_groups.items():
        cap_pct = cfg.sector_cap_percentage(group)  # group's own maxPercentage override, else global
        if cap_pct <= 0:
            continue
        members = sector.members
        planned = sum(allocations.get(s, 0.0) for s in members)
        if planned <= 0:
            continue
        sector_cap_dollars = cap_pct / 100 * ctx.account_balance
        current_mv = sum(
            ctx.drift_results[s].market_value for s in members if s in ctx.drift_results
        )
        projected = current_mv + planned
        if projected <= sector_cap_dollars:
            continue
        headroom = max(0.0, sector_cap_dollars - current_mv)
        scale = headroom / planned
        for s in members:
            if s in allocations:
                allocations[s] *= scale
            if s in ctx.position_cap_topups:
                # Keep the reporting-only breakdown in sync with what actually survived the
                # sector cap, same reasoning as the top-down fill's own allocations.
                ctx.position_cap_topups[s] *= scale

    return allocations


# ============================================================================================
# Step 4 — Evaluate Aggressive Profit-Taking (GET THE PROFITS — the only routine sell mechanism)
# ============================================================================================

def step4_profit_taking(ctx: RunContext, broker: BrokerClient) -> None:
    cfg = ctx.config
    hist_start, hist_end = _price_change_window(ctx.current_date)

    for sym, pos in ctx.positions.items():
        if sym not in cfg.targets or pos.quantity <= 0 or pos.avg_cost_basis is None:
            continue  # not a target, not held, or cost basis unresolved (fail closed)
        if sym in ctx.blocked_symbols:
            continue  # blocked -> exempt from GET THE PROFITS too;
                       # a forceSell+held exception is liquidated separately via blocked_liquidations

        st = ctx.price_state.get(sym, AssetPriceState())
        price = ctx.quotes[sym].last_trade_price
        raw_gain_pct = (price - pos.avg_cost_basis) / pos.avg_cost_basis * 100
        trailing = _trailing_sale_gate(ctx, sym)  # v2.96.0; None -> dynamic thresholds decide
        min_trade_value = cfg.meta.min_value_of_trade
        whole_shares_held = math.floor(pos.quantity + 1e-9)

        # Whole position is itself a sub-whole-share balance (e.g. 0.5 shares left after a
        # fractional buy) -> a specified-lot (tax_lots) sell can NEVER work here, no matter how
        # the lots are chosen: place_equity_order rejects any tax_lots order whose top-level
        # quantity is fractional, and every possible sell target from a <1-share position is
        # fractional by definition. round_sell_quantity would floor this to 0 every time (see its
        # docstring), permanently blocking GET THE PROFITS on this
        # position even though Robinhood happily sells fractional quantities on an ORDINARY
        # (non-specified-lot) order. Fall back to that instead: size the sale in raw fractional
        # shares (uncapped by whole-share rounding), and — down in the TradeIntent construction
        # below — omit `tax_lots` so it goes out as an ordinary order using Robinhood's own
        # default lot matching. `fifo_realized_profit` below still walks the held lots oldest-
        # first for gating purposes, but since those lots aren't shipped to the order, its figure
        # is only an estimate of what Robinhood will actually realize (see CLAUDE.md's own note
        # that default matching isn't guaranteed to be date-ordered FIFO).
        fractional_position = whole_shares_held == 0

        if fractional_position:
            sell_qty = min(pos.quantity, pos.quantity * cfg.meta.profit_sell_percentage / 100)
            if min_trade_value > 0 and sell_qty * price < min_trade_value:
                sell_qty = max(sell_qty, min(pos.quantity, min_trade_value / price))
        else:
            # Rounded to a whole share up front (not after the fact) so the FIFO dollar-gate
            # figure below is computed against the exact quantity that will actually be ordered
            # — see round_sell_quantity's docstring for why the broker requires this.
            sell_qty = round_sell_quantity(pos.quantity * cfg.meta.profit_sell_percentage / 100, pos.quantity)

            # min_value_of_trade: if the profit_sell_percentage slice alone is worth less than
            # the floor, sell additional shares from the same position — up to everything held —
            # to clear it, even past profit_sell_percentage. Checked before the zero-quantity
            # skip below so a slice that rounds to 0 shares still gets a chance to reach the
            # floor.
            #
            # The bump target is computed in two stages, same as profit_sell_percentage's own
            # target above: (1) the exact fractional share count needed, rounded UP to the 3rd
            # decimal (not nearest) so the rounded figure still clears the floor — e.g.
            # min_value_of_trade=$100 at $35/share needs 2.857142... shares; a plain
            # round-to-3-decimals gives 2.857 ($99.995, short), so this rounds up to 2.858
            # ($100.03) instead; then (2) that 3-decimal target is run through
            # round_sell_quantity — the same whole-share lot-rounding fix applied to the
            # profit_sell_percentage target above — since this sale still goes out as a
            # specified-lot (tax_lots) order, which requires a whole-share top-level quantity.
            if min_trade_value > 0 and sell_qty * price < min_trade_value:
                target_3dp = math.ceil(min_trade_value / price * 1000 - 1e-9) / 1000
                sell_qty = max(sell_qty, round_sell_quantity(target_3dp, pos.quantity))

        if sell_qty <= 0:
            ctx.skipped.append(SkippedTrade(
                sym,
                "position is a sub-whole-share balance too small to sell any amount"
                if fractional_position else
                f"profit_sell_percentage of {pos.quantity:.4f} shares rounds to 0 whole shares",
                "partial profit-take sale",
            ))
            continue

        # --- Loss-lot sell guard (v2.75.0) ---
        # A multi-lot sale walks lots in FIFO order, so a position built at rising cost can hand
        # an underwater lot to the order purely because it is next in line — realizing a loss on
        # that lot even though the sale as a whole clears the profit gates. Exclude any lot that
        # would not realize a strict gain at today's price and proceed on the profitable ones.
        #
        # Ordering matters here. The pending-basis check comes FIRST and is left alone: if the
        # target exceeds the priced+selectable quantity, some shares' basis is still syncing, and
        # CLAUDE.md's Fail-Closed rule requires the sale to be skipped outright — NOT silently
        # downsized to whatever happens to be priced. Only when basis is fully available does the
        # loss-lot cap apply, so the two rules stay independent.
        lots = broker.get_tax_lots(ctx.account_number, sym)

        # --- Zero-available-lots fallback (v2.79.0) ---
        # The Fail-Closed pending-basis rule (below, via `fifo.fully_covered`) exists for a
        # PARTIAL shortfall — some lots priced, some not, not enough to cover the sale target —
        # where downsizing to whatever's priced would produce a guessed figure. It should NOT
        # extend to the all-or-nothing case where LITERALLY ZERO of this symbol's lots are
        # priced+selectable yet — but ONLY when that's genuinely same-day lot-sync latency, not
        # a stale/unresolved position. Concretely, this requires BOTH:
        #   1. every one of the symbol's lots is dated TODAY (open_date == ctx.current_date) —
        #      distinguishes "bought this morning, still syncing" from an older position whose
        #      lots simply never finished syncing (a genuine data problem that should stay
        #      fail-closed, not be papered over with an estimate); and
        #   2. avg_cost_basis is resolved — already guaranteed by this function's own entry
        #      check (`pos.avg_cost_basis is None: continue`, above), so no separate test is
        #      needed here, but it's worth spelling out why this fallback can never fire for a
        #      same-day TRANSFERRED position with no basis yet: a transfer's cost basis can only
        #      come from `transferred_basis.json` (Step 1's override waterfall) or from the lots
        #      themselves — if neither has resolved same-day, avg_cost_basis stays None and the
        #      entry check above already excludes the symbol before this code ever runs, so
        #      there's no profit figure to estimate from in the first place.
        # There's no lot data to shortchange in case 1, so rather than block a same-day round-
        # trip purely on lot-sync latency (nothing in CLAUDE.md's rules gates GET THE PROFITS on
        # holding period — lock_in_period is inert for it), fall back to an ORDINARY order
        # exactly like the sub-whole-share fallback above: omit `tax_lots`, let Robinhood's own
        # default matching decide what's disposed (not guaranteed date-ordered FIFO — same
        # caveat as that fallback), and gate the dollar leg off `(price - avg_cost_basis) *
        # sell_qty` since there's no lot-level cost data to walk. avg_cost_basis is already
        # independently known via Step 1's primary source (average_buy_price, populated on fill)
        # even when every lot is still unselectable.
        # Scoped narrowly: the moment even ONE lot is priced+selectable, OR any of the symbol's
        # lots is dated before today (a same-day buy sitting alongside an older, still-pending
        # transfer, say), this fallback does not apply and the existing Fail-Closed skip governs
        # unchanged (see `fifo.fully_covered` below) — a genuine partial-sync or multi-day-stale
        # shortfall still fails closed rather than being downsized or guessed at.
        no_lots_available = (
            bool(lots)
            and priced_lot_quantity(lots) <= 1e-9
            and all(lot.open_date == ctx.current_date for lot in lots)
        )

        already_today = st.profitSellDate == ctx.current_date.isoformat()
        # v2.65.0: purely a flat calendar-day check — the earlier Z-score recovery leg
        # (pre-v2.70.0's z_score_sell_points) was removed; profit_resell_cooldown_days is now the
        # sole guard, paired only with each mechanism's own percentage/dollar gate below.
        # v2.69.0: strict "<" — only a gap strictly less than the cooldown window blocks; a gap
        # exactly equal to profit_resell_cooldown_days now clears.
        cooldown_blocks = (
            st.profitSellDate is not None
            and (ctx.current_date - _parse_date(st.profitSellDate)).days < cfg.meta.profit_resell_cooldown_days
        )

        # v2.70.0/2.72.0: selling_price_change — additional mandatory guard for GET THE PROFITS,
        # independent of cooldown_blocks above. Compares the most
        # recent stored close (price_history/daily_bars.json, cache trails one session) against
        # the live current price, as a percentage of the live current price — same basis as the
        # Step 2 buy-guard's leg1/leg2/leg3_price_change. The sale is only allowed to fire when
        # (close_yesterday - price) * 100 / price < selling_price_change — i.e. today's price
        # hasn't already dropped too far off yesterday's close. Missing/insufficient price
        # history fails closed (guard stays active, blocking the sale), same posture as every
        # other price-change guard in this file.
        # (v2.83.0: computed here, ahead of the net-profit full exit below, since both that path
        # and the profitable-lots-only path further down share these exact guards.)
        sell_closes = broker.get_daily_closes(sym, hist_start, hist_end)
        sell_close_yesterday = sell_closes[-1] if sell_closes else None
        sell_price_change = (
            (sell_close_yesterday - price) * 100 / price if sell_close_yesterday is not None else None
        )
        sell_price_guard_blocks = not (
            sell_price_change is not None and sell_price_change < cfg.meta.selling_price_change
        )

        # --- Net-profit full exit (v2.83.0) ---
        # The loss-lot sell guard below strips every underwater lot out of a sale and sells only
        # the winners — which leaves the loss lot parked in the account indefinitely (it can
        # never be sold at a gain, so GET THE PROFITS can never touch it again). For a MIXED
        # position — at least one lot underwater AND at least one lot in profit at today's price
        # — the operator's preference is instead: if the position's NET realized figure across
        # ALL of its lots still clears the GET THE PROFITS gate, sell the ENTIRE position in one
        # go (100% of the shares, fractional remainder included, bypassing profit_sell_percentage)
        # as an ORDINARY order, letting Robinhood's default FIFO lot matching dispose of every
        # lot. The underwater lot's loss is simply netted against the winners' gain in the same
        # transaction, exactly as the IRS computes it. Only when this net path declines (net ≤ 0,
        # gate not cleared, or the position is overall too marginal) does the loss-lot guard's
        # profitable-lots-only behaviour below take over, unchanged.
        #
        # Fails closed on lot data: every lot must be priced+selectable (priced quantity must
        # reconcile to the position quantity) — a pending-basis lot means the net figure can't be
        # trusted, so this path stands aside and the existing pending-basis Fail-Closed rule
        # governs. A position with no underwater lot at all, or no profitable lot at all, is not
        # "mixed" and is untouched by this block.
        #
        # Wash-sale bookkeeping (see cli._update_peak_prices): the wash-sale forward buy-guard is
        # armed off a sale's NET realized figure, never per lot — a net-profit full exit is a gain,
        # so it deliberately does NOT append to ctx.loss_sale_symbols even though one of the lots
        # it disposes of is individually underwater. Since v2.95.0 the exit's lastNettedLossDate
        # blocks a repurchase for wash_sale_lookback_days instead (Step 2).
        net_exit_note = ""
        priced_qty = priced_lot_quantity(lots)
        profitable_qty = profitable_lot_quantity(lots, price)
        all_lots_priced = bool(lots) and abs(priced_qty - pos.quantity) <= max(1e-6, pos.quantity * 1e-4)
        mixed_position = (
            not no_lots_available
            and all_lots_priced
            and profitable_qty > 1e-9
            and priced_qty - profitable_qty > 1e-9
        )
        if mixed_position and not already_today:
            full_qty = pos.quantity
            net = fifo_realized_profit(lots, full_qty, price, exclude_loss_lots=False)
            underwater_qty = priced_qty - profitable_qty
            underwater_dollars = sum(
                (price - lot.cost_per_share) * lot.quantity for lot in lots
                if lot.is_selectable and lot.cost_per_share is not None and lot.cost_per_share >= price
            )
            profitable_dollars = net.realized_profit_dollars - underwater_dollars
            net_days_held = _weighted_avg_lot_age_days(net.lots_consumed, lots, ctx.current_date)
            net_pct_threshold, net_dollar_threshold = _profit_thresholds(cfg.meta, net_days_held)
            if trailing is not None:
                net_gate_passes, net_gate_text = net.fully_covered and trailing[0], trailing[1]
            else:
                net_gate_passes = net.fully_covered and (
                    raw_gain_pct > net_pct_threshold or net.realized_profit_dollars > net_dollar_threshold
                )
                net_gate_text = (
                    f"dynamic thresholds {net_pct_threshold:.2f}% / ${net_dollar_threshold:.2f} "
                    f"at {net_days_held:.1f}d weighted lot age"
                )
            full_value = full_qty * price

            if not net.fully_covered:
                net_exit_note = (
                    f" (net-profit full exit declined: the {full_qty:.4f}-share position could not be "
                    f"fully lot-matched — fail-closed, profitable lots only)"
                )
            elif net.realized_profit_dollars <= 0:
                net_exit_note = (
                    f" (net-profit full exit declined: net FIFO ${net.realized_profit_dollars:.2f} "
                    f"across all {full_qty:.4f} share(s) is not a gain — profitable lots only)"
                )
            elif not net_gate_passes:
                net_exit_note = (
                    f" (net-profit full exit declined: net FIFO ${net.realized_profit_dollars:.2f} / "
                    f"{raw_gain_pct:+.2f}% doesn't clear the {net_gate_text} "
                    f"— profitable lots only)"
                )
            elif raw_gain_pct <= cfg.meta.min_raw_gain_percent_to_sell:
                net_exit_note = (
                    f" (net-profit full exit declined: blended gain {raw_gain_pct:+.2f}% doesn't clear "
                    f"min_raw_gain_percent_to_sell ({cfg.meta.min_raw_gain_percent_to_sell}%) — "
                    f"profitable lots only)"
                )
            elif min_trade_value > 0 and full_value < min_trade_value:
                net_exit_note = (
                    f" (net-profit full exit declined: whole position ${full_value:.2f} is under "
                    f"min_value_of_trade ${min_trade_value:.2f})"
                )
            elif cooldown_blocks:
                ctx.skipped.append(SkippedTrade(
                    sym, f"net-profit full exit clears ({raw_gain_pct:+.2f}% / net FIFO "
                         f"${net.realized_profit_dollars:.2f}) but profit_resell_cooldown_days active",
                    "net-profit full exit",
                ))
                continue  # the profitable-lots-only path shares this exact guard — no fallback
            elif sell_price_guard_blocks:
                ctx.skipped.append(SkippedTrade(
                    sym, f"net-profit full exit clears ({raw_gain_pct:+.2f}% / net FIFO "
                         f"${net.realized_profit_dollars:.2f}) but selling_price_change guard active "
                         f"(price hasn't turned back up)",
                    "net-profit full exit",
                ))
                continue
            elif _sell_price_target_blocked(ctx, sym, price, "net-profit full exit"):
                continue  # target_price_to_sell overrides this path too — "any means"
            else:
                reason = (
                    f"GET THE PROFITS — net-profit FULL EXIT (v2.83.0): {raw_gain_pct:+.2f}%, "
                    f"net FIFO ${net.realized_profit_dollars:.2f} across ALL {full_qty:.4f} share(s) "
                    f"({net_gate_text}) — includes {underwater_qty:.4f} "
                    f"underwater share(s) carrying ${underwater_dollars:.2f} of lot loss, netted "
                    f"against ${profitable_dollars:.2f} from the profitable lots; ordinary order, "
                    f"Robinhood default (FIFO) lot matching; wash-sale buy-guard NOT armed "
                    f"(the sale is a net gain)"
                )
                ctx.profit_taking_sells.append(TradeIntent(
                    symbol=sym, side="sell", quantity=full_qty, reason=reason,
                    tax_lots=None,
                    realized_profit_dollars=net.realized_profit_dollars,
                    raw_gain_pct=raw_gain_pct,
                    # v2.84.0: hand the netted lot loss to Step 7's Deferred Wash-Sale Loss
                    # Tracking (peak/prices.json lastNettedLoss*), observational only.
                    netted_loss_dollars=abs(underwater_dollars),
                    netted_loss_shares=underwater_qty,
                    # v2.91.0: a net exit stays a gain only while price clears the whole
                    # position's lot-weighted break-even.
                    min_sell_price=_lot_weighted_cost(net.lots_consumed),
                ))
                continue

        loss_excluded_qty = 0.0
        if not no_lots_available and sell_qty <= priced_lot_quantity(lots) + 1e-9:
            capped_qty = min(sell_qty, profitable_lot_quantity(lots, price))
            if not fractional_position:
                # A specified-lot order still needs a whole-share TOTAL (round_sell_quantity's
                # docstring), and the cap can only ever move the quantity down, so floor rather
                # than round — rounding up could re-admit an excluded loss lot.
                capped_qty = math.floor(capped_qty + 1e-9)
            if capped_qty < sell_qty - 1e-9:
                loss_excluded_qty = sell_qty - capped_qty
                sell_qty = capped_qty

        if sell_qty <= 0:
            ctx.skipped.append(SkippedTrade(
                sym,
                f"loss-lot sell guard: every sellable lot is at or above the current price "
                f"(${price:.2f}) — nothing can be sold at a gain",
                "partial profit-take sale",
            ))
            continue

        if min_trade_value > 0 and sell_qty * price < min_trade_value:
            if loss_excluded_qty > 0:
                held_desc = (
                    f"all {sell_qty:.4f} profitable share(s) "
                    f"({loss_excluded_qty:.4f} excluded by the loss-lot sell guard)"
                )
            else:
                held_desc = (
                    f"all {pos.quantity:.4f} fractional share(s) held" if fractional_position
                    else f"all {whole_shares_held} whole share(s) held"
                )
            ctx.skipped.append(SkippedTrade(
                sym, f"even selling {held_desc} (${sell_qty * price:.2f}) falls short of "
                     f"min_value_of_trade (${min_trade_value:.2f})",
                "partial profit-take sale",
            ))
            continue

        # --- GET THE PROFITS ---
        # v2.63.0: the percentage gate and dollar gate are OR'd, not AND'd — either one clearing
        # its own bar is enough to fire. The dollar gate needs the FIFO figure regardless of
        # which leg passed, so it's computed unconditionally here rather than only after the
        # percentage gate clears (as it was under the old AND semantics).
        if not already_today:
            if no_lots_available:
                # No lot-level cost data exists at all to walk — estimate off the blended
                # avg_cost_basis instead (see the Zero-available-lots fallback note above).
                fifo = FifoSaleResult(
                    realized_profit_dollars=(price - pos.avg_cost_basis) * sell_qty,
                    lots_consumed=[],
                    quantity_sold=sell_qty,
                    fully_covered=True,
                )
            else:
                fifo = fifo_realized_profit(lots, sell_qty, price, exclude_loss_lots=True)

            # v2.78.0: dynamic profit-threshold ramp — the percent/dollar OR-gate is no longer a
            # flat bar. Each leg ramps parabolically from its own base (materialize_profit_percentage
            # / materialize_profit_in_dollars, the day-0 floor) up to its own cap
            # (materialize_profit_percentage_max / materialize_profit_in_dollars_max) over
            # profit_threshold_ramp_days, independently — measured against the quantity-weighted
            # average age of the SPECIFIC profitable lots this sale actually consumes (post
            # loss-lot exclusion), not the position's full lot history. A freshly-profitable
            # position clears a low bar; one that's sat on its gains for a while must clear a
            # much higher one before GTP will harvest it. v2.89.0: past the peak the bar falls
            # back down a mirrored parabola to materialize_profit_*_final over
            # profit_threshold_decay_days, so a long-held gain gets easier to harvest again.
            weighted_days_held = _weighted_avg_lot_age_days(fifo.lots_consumed, lots, ctx.current_date)
            dynamic_percent_threshold, dynamic_dollar_threshold = _profit_thresholds(cfg.meta, weighted_days_held)
            percent_gate_passes = raw_gain_pct > dynamic_percent_threshold
            dollar_gate_passes = fifo.fully_covered and fifo.realized_profit_dollars > dynamic_dollar_threshold
            if trailing is not None:
                gate_passes, gate_text = trailing
            else:
                gate_passes = percent_gate_passes or dollar_gate_passes
                gate_text = (
                    f"dynamic thresholds {dynamic_percent_threshold:.2f}% / ${dynamic_dollar_threshold:.2f} "
                    f"at {weighted_days_held:.1f}d weighted profitable-lot age"
                )
            if gate_passes:
                # v2.66.0: percent_gate_passes is based on avg_cost_basis (a whole-position
                # blended average) and can pass even when the FIFO-matched lots actually being
                # sold realize a loss — this happens whenever the position was built at
                # decreasing cost over time (expensive shares bought first, cheaper ones bought
                # later), since FIFO always disposes of the oldest (here, priciest) lots first.
                # Require the true FIFO-matched dollar figure to be positive unconditionally,
                # regardless of which gate (percent or dollar) is what actually passed — this is
                # what CLAUDE.md's "structurally profit-gated" assumption for GTP/MRT (used to
                # exempt them from the wash-sale backward sell-guard) depends on holding in fact,
                # not just on paper via the blended-average estimate.
                if not fifo.fully_covered:
                    ctx.skipped.append(SkippedTrade(
                        sym,
                        "cost basis pending transfer on required lots (fail-closed)",
                        "partial profit-take sale",
                    ))
                elif fifo.realized_profit_dollars <= 0:
                    ctx.skipped.append(SkippedTrade(
                        sym,
                        f"GTP gate clears on blended-average ({raw_gain_pct:+.2f}%) but the FIFO-matched "
                        f"lots actually being sold would realize ${fifo.realized_profit_dollars:.2f} "
                        f"(not a real profit) — refusing to sell at a loss",
                        "partial profit-take sale",
                    ))
                # v2.90.0: no min_raw_gain_percent_to_sell check on this path anymore. Since
                # v2.77.0 a floor on the position's OVERALL blended-average gain refused to sell
                # profitable lots out of a position that was a loser overall (e.g. ORCL on
                # 2026-10-01: profitable lots cleared the decayed $40 bar, position at -14.5%).
                # Every lot this path sells is individually in profit (loss-lot sell guard) and
                # the sale cleared the profit thresholds, so it realizes a real gain regardless of
                # the position-level figure; specified-lot orders carry those exact lots, and the
                # account's lowest-cost-first disposal preference covers the ordinary-order
                # fallbacks. The floor still governs the net-profit full exit above, which does
                # dispose of underwater lots.
                elif cooldown_blocks:
                    ctx.skipped.append(SkippedTrade(
                        sym, f"GTP gate clears ({raw_gain_pct:+.2f}% / FIFO ${fifo.realized_profit_dollars:.2f}) "
                             f"but profit_resell_cooldown_days active",
                        "partial profit-take sale",
                    ))
                elif sell_price_guard_blocks:
                    ctx.skipped.append(SkippedTrade(
                        sym, f"GTP gate clears ({raw_gain_pct:+.2f}% / FIFO ${fifo.realized_profit_dollars:.2f}) "
                             f"but selling_price_change guard active (price hasn't turned back up)",
                        "partial profit-take sale",
                    ))
                elif _sell_price_target_blocked(ctx, sym, price, "partial profit-take sale"):
                    pass  # target_price_to_sell overrides GTP too — "any means" — already logged
                else:
                    reason = (
                        f"GET THE PROFITS: {raw_gain_pct:+.2f}%, FIFO ${fifo.realized_profit_dollars:.2f} "
                        f"({gate_text})"
                    )
                    if loss_excluded_qty > 0:
                        reason += (f" (loss-lot sell guard: {loss_excluded_qty:.4f} share(s) held back — "
                                   f"their lots are underwater at ${price:.2f})")
                    reason += net_exit_note  # v2.83.0: why the whole-position path stood aside, if it did
                    if fractional_position:
                        reason += (" (ordinary order — sub-whole-share position, Robinhood "
                                    "default lot matching; FIFO figure is an estimate)")
                    elif no_lots_available:
                        reason += (" (ordinary order — no priced/selectable lots yet, e.g. a "
                                    "same-day buy still syncing broker-side; Robinhood default "
                                    "lot matching, dollar figure is an avg_cost_basis estimate, "
                                    "not a FIFO walk)")
                    ctx.profit_taking_sells.append(TradeIntent(
                        symbol=sym, side="sell", quantity=sell_qty, reason=reason,
                        tax_lots=None if (fractional_position or no_lots_available) else
                            [{"open_lot_id": l["open_lot_id"], "quantity": l["quantity"]} for l in fifo.lots_consumed],
                        realized_profit_dollars=fifo.realized_profit_dollars,
                        raw_gain_pct=raw_gain_pct,
                        # v2.91.0: every lot sold must still be in profit at the pre-order
                        # re-quote — the costliest consumed lot is the bar (blended average when
                        # there's no lot data at all, the zero-available-lots fallback).
                        min_sell_price=max(
                            (l["cost_per_share"] for l in fifo.lots_consumed),
                            default=pos.avg_cost_basis,
                        ),
                    ))
                    if fifo.realized_profit_dollars <= 0:
                        # Defensive backstop — unreachable given the guard above, but keeps
                        # the wash-sale forward buy-guard armed correctly if this invariant is
                        # ever loosened by a future change.
                        ctx.loss_sale_symbols.append(sym)

    ctx.total_high_beta_gains_realized = sum(
        t.realized_profit_dollars or 0.0 for t in ctx.profit_taking_sells
    )


def _lot_weighted_cost(lots_consumed: List[dict]) -> Optional[float]:
    """Σ(qty × cost) / Σ(qty) over a FIFO walk's consumed lots — the break-even price of the
    whole sale. None when nothing was consumed."""
    qty = sum(l["quantity"] for l in lots_consumed)
    if qty <= 0:
        return None
    return sum(l["quantity"] * l["cost_per_share"] for l in lots_consumed) / qty


# ============================================================================================
# Step 4b — Sell Cleanup Pass (v2.80.0)
# ============================================================================================

def _lots_after_consumption(lots: List[TaxLot], consumed: Optional[List[dict]]) -> List[TaxLot]:
    """The lot structure that would remain after a sale consumes `consumed` (a GET THE PROFITS
    TradeIntent's own `tax_lots`, `{"open_lot_id", "quantity"}` per entry) out of `lots`. Lots
    left with ~0 quantity are dropped entirely. `consumed=None` (no sale this cycle, or a sale
    that went out as an ordinary/non-specified-lot order — see step4b_sell_cleanup) returns
    `lots` unchanged."""
    if not consumed:
        return list(lots)
    used = {c["open_lot_id"]: c["quantity"] for c in consumed}
    out = []
    for lot in lots:
        remaining_qty = lot.quantity - used.get(lot.open_lot_id, 0.0)
        if remaining_qty > 1e-9:
            out.append(TaxLot(
                open_lot_id=lot.open_lot_id, quantity=remaining_qty,
                cost_per_share=lot.cost_per_share, open_date=lot.open_date,
                is_selectable=lot.is_selectable,
            ))
    return out


def step4b_sell_cleanup(ctx: RunContext, broker: BrokerClient) -> None:
    """Cleans up the small/single-lot remainders GET THE PROFITS' whole-share rounding and
    loss-lot exclusion routinely leave behind, plus any other stray single-lot position that's
    too small to be worth tracking further — as long as the remaining lot is NOT a loss. Runs
    AFTER step4_profit_taking so it sees this cycle's own GET THE PROFITS fills. Two independent
    rules, unioned (a symbol matching either fires, evaluated once):

      (a) ANY currently-held target asset whose remaining position (after this cycle's own GET
          THE PROFITS sale, if one fired) is exactly ONE tax lot, that lot is not a loss (its
          cost_per_share is at or below the current price), AND the remaining market value is
          under `cleanup_dust_threshold_dollars` — sweep the whole remainder.
      (b) Specifically for a symbol whose GET THE PROFITS sale fired THIS cycle: if what's left
          over is exactly ONE tax lot and it's not a loss, sweep it regardless of dollar size —
          "finish the job" rather than leave an odd remainder hanging after a profit-take that
          already fired this cycle.

    Bypasses every GET THE PROFITS profit gate (percent/dollar OR-gate, min_raw_gain_percent_to_sell,
    profit_resell_cooldown_days, selling_price_change) — this is a dust/remainder cleanup, not a
    profit-taking decision, so none of those gates are meaningful here. Still respects the
    `blocked` list (checked via the caller loop skipping blocked_symbols) and target_price_to_sell
    (the one guard CLAUDE.md says overrides even the emergency stop-losses). Never fires on a
    loss — the single remaining lot must clear cost_per_share <= current_price — so this can never
    need to arm the wash-sale buy-guard.

    Always sized as an ORDINARY order (tax_lots=None): the whole point is disposing of the
    ENTIRE remaining position, which is very often a fractional-share remainder (that's the
    premise of rule (a)/(b) existing at all), and a specified-lot order requires a whole-share
    top-level quantity — see fifo.round_sell_quantity's docstring. With only one lot involved,
    Robinhood's own default lot matching disposes of that same lot regardless, so nothing is
    lost by not specifying it.

    A symbol whose GET THE PROFITS sale this cycle went out as an ordinary order itself (the
    sub-whole-share or zero-available-lots fallback in step4_profit_taking — `tax_lots is None`
    on that TradeIntent) is skipped here entirely: without knowing exactly which lot(s) Robinhood
    actually consumed, the remaining lot structure can't be determined, and guessing would risk
    double-counting or missing a lot."""
    cfg = ctx.config
    gtp_by_symbol = {t.symbol: t for t in ctx.profit_taking_sells}

    for sym, pos in ctx.positions.items():
        if sym not in cfg.targets or pos.quantity <= 0 or pos.avg_cost_basis is None:
            continue
        if sym in ctx.blocked_symbols:
            continue
        if sym in ctx.drawdown_liquidations or sym in ctx.blocked_liquidations:
            continue  # already being fully liquidated by another mechanism this cycle

        gtp_intent = gtp_by_symbol.get(sym)
        if gtp_intent is not None and gtp_intent.tax_lots is None:
            continue  # ordinary-order GTP fallback — remaining lot structure isn't knowable

        lots = broker.get_tax_lots(ctx.account_number, sym)
        remaining_lots = _lots_after_consumption(lots, gtp_intent.tax_lots if gtp_intent else None)
        remaining_qty = sum(l.quantity for l in remaining_lots)
        if remaining_qty <= 1e-9 or len(remaining_lots) != 1:
            continue

        lot = remaining_lots[0]
        if lot.cost_per_share is None:
            continue  # can't judge green/loss without a priced lot
        price = ctx.quotes[sym].last_trade_price
        is_green = lot.cost_per_share <= price
        if not is_green:
            continue

        remaining_mv = remaining_qty * price
        rule_a = remaining_mv < cfg.meta.cleanup_dust_threshold_dollars
        rule_b = gtp_intent is not None
        if not (rule_a or rule_b):
            continue

        if _sell_price_target_blocked(ctx, sym, price, "Sell Cleanup Pass"):
            continue  # target_price_to_sell overrides even this cleanup sweep — "any means"

        realized = (price - lot.cost_per_share) * remaining_qty
        fired_rules = " + ".join(
            r for r, active in (
                (f"dust (<${cfg.meta.cleanup_dust_threshold_dollars:,.2f}, single green lot)", rule_a),
                ("single green lot left after this cycle's own GET THE PROFITS sale", rule_b),
            ) if active
        )
        reason = (
            f"Sell Cleanup Pass: sweeping {remaining_qty:.4f} remaining share(s) "
            f"(${remaining_mv:,.2f}, lot cost ${lot.cost_per_share:,.2f} vs. price ${price:,.2f}) "
            f"— {fired_rules}"
        )
        ctx.cleanup_sells.append(TradeIntent(
            symbol=sym, side="sell", quantity=remaining_qty, reason=reason,
            tax_lots=None, realized_profit_dollars=realized,
            min_sell_price=lot.cost_per_share,  # v2.91.0: never sweep the lot at a loss
        ))

    ctx.total_cleanup_gains_realized = sum(
        t.realized_profit_dollars or 0.0 for t in ctx.cleanup_sells
    )


# ============================================================================================
# Step 5 — Price Limit & Volatility Halts
# ============================================================================================

def step5_price_limits(ctx: RunContext, broker: BrokerClient, buy_candidates: Dict[str, float]) -> Dict[str, float]:
    """buy_price_diff_limit and 52_week_high_guard both apply to every planned buy (the Step 3
    Underweight fills). sell_price_diff_limit is retained as a parameter but has no applicable
    sell path anymore: it only ever exempted ROUTINE Overweight drift-selling, a mechanism that
    no longer exists — GET THE PROFITS sales (ctx.profit_taking_sells) were always exempt from
    it and remain untouched here."""
    cfg = ctx.config
    n_days = cfg.meta.no_of_days_for_price_compare
    end = ctx.current_date - timedelta(days=1)
    start = end - timedelta(days=n_days * 3)  # pad for weekends/holidays

    filtered_buys: Dict[str, float] = {}
    for sym, dollars in buy_candidates.items():
        price = ctx.quotes[sym].last_trade_price

        bars = broker.get_daily_lows_highs(sym, start, end)[-n_days:]
        if bars:
            low_n = min(l for l, _ in bars)
            pump_pct = (price - low_n) / low_n * 100
            if pump_pct > cfg.meta.buy_price_diff_limit:
                ctx.skipped.append(SkippedTrade(
                    sym, f"buy_price_diff_limit: +{pump_pct:.2f}% vs. {n_days}-day low "
                         f"(limit {cfg.meta.buy_price_diff_limit}%)",
                    "Underweight buy",
                ))
                ctx.position_cap_topups.pop(sym, None)
                continue

        # 52_week_high_guard: blocks chasing a symbol already trading near its 52-week high, by
        # ANY means. Missing 52-week-high data fails OPEN (allows the buy) — same posture as the
        # buy_price_diff_limit check in this function when historical data is unavailable.
        high_52w = broker.get_fifty_two_week_high(sym)
        if high_52w:
            pct_of_high = price / high_52w * 100
            if pct_of_high > cfg.meta.fifty_two_week_high_guard:
                ctx.skipped.append(SkippedTrade(
                    sym, f"52_week_high_guard: price ${price:,.2f} is {pct_of_high:.2f}% of "
                         f"52-week high ${high_52w:,.2f} (limit {cfg.meta.fifty_two_week_high_guard}%)",
                    "Underweight buy",
                ))
                ctx.position_cap_topups.pop(sym, None)
                continue

        filtered_buys[sym] = dollars

    return filtered_buys


# ============================================================================================
# Step 6 — Execute Sequential Trades
#
# Two flavors are provided:
#   * step6a_prepare_sells / step6b_finalize_buys — PLANNING ONLY, never call
#     broker.place_market_order. This is the snapshot-driven mode (bot/cli.py `plan`/
#     `finalize`): an MCP-connected orchestrator supplies the data and executes the returned
#     order plan itself. Use this when the caller (not this package) owns the broker connection.
#   * step6_execute_live — the original all-in-one version that actually calls
#     broker.place_market_order, for fully-standalone use when bot/ has its own direct broker
#     credentials (see broker.RobinStocksBroker).
# ============================================================================================

def _selling_symbols(ctx: RunContext) -> set:
    """Every symbol with a sell/liquidation firing this cycle — used both to enforce the
    standing same-cycle buy/sell exclusivity rule (CLAUDE.md Step 6) and, in
    step6a_prepare_sells, to filter which planned buys are actually eligible before the
    per-trade seek_approval_value check."""
    return (
        {t.symbol for t in ctx.profit_taking_sells}
        | {t.symbol for t in ctx.cleanup_sells}
        | set(ctx.drawdown_liquidations)
        | set(ctx.blocked_liquidations)
    )


def step6a_prepare_sells(
    ctx: RunContext, planned_buys: Optional[Dict[str, float]] = None
) -> tuple[List[TradeIntent], bool, Optional[str]]:
    """Builds the final sell order list (drawdown liquidations + blocked+forceSell liquidations +
    GET THE PROFITS sales + Step 4b cleanup sweeps), applies
    sell_or_buy_value_limit (to everything EXCEPT the cleanup sweeps — v2.82.0, see below), and
    checks the seek_approval_value halt — evaluated PER INDIVIDUAL
    TRADE (each planned sell, and each planned buy in `planned_buys`), not the old aggregate
    "sum of all sells this cycle" total: a single oversized trade now halts the cycle even if
    the total is small, and a cycle full of many small trades no longer halts just because their
    sum is large.

    `planned_buys` is the provisional buy sizing from step3/step5 (pre-tax-reserve-finalization,
    pre-hard-cap-scaling) — the exact final buy amounts aren't known until step6b runs, which
    only happens after this cycle's sells are confirmed filled, so checking post-finalization
    amounts would mean the sells already executed before an oversized buy could ever halt
    anything. Using the provisional figure here keeps the original "nothing is placed until
    approved" guarantee intact. It's a safe upper bound in practice: step6b only ever scales
    planned buys DOWN (the hard-cap proportional scale) or nudges an under-floor buy UP to
    min_value_of_trade (a few dollars at most, never enough to newly cross seek_approval_value).
    Symbols excluded from buying this cycle (selling the same symbol, or on the `blocked` list)
    are filtered out here too, mirroring step6b's own exclusion, so a buy that will never
    actually be placed can't trigger a halt.

    Returns (sells_to_place, halted, halt_reason). Places nothing.
    """
    cfg = ctx.config
    planned_buys = planned_buys or {}

    liquidations = [
        TradeIntent(symbol=sym, side="sell", quantity=ctx.positions[sym].quantity,
                    reason="Drawdown Audit emergency liquidation (100%)")
        for sym in ctx.drawdown_liquidations if sym in ctx.positions
    ]
    blocked_liquidations = [
        TradeIntent(symbol=sym, side="sell", quantity=ctx.positions[sym].quantity,
                    reason="Blocked + forceSell: liquidating full position (100%)")
        for sym in ctx.blocked_liquidations if sym in ctx.positions
    ]
    all_sells = liquidations + blocked_liquidations + ctx.profit_taking_sells + ctx.cleanup_sells

    selling_syms = _selling_symbols(ctx)
    eligible_buys = {
        sym: dollars for sym, dollars in planned_buys.items()
        if sym not in selling_syms and sym not in ctx.blocked_symbols
    }
    oversized = [
        (t.symbol, "sell", (t.quantity or 0.0) * ctx.quotes[t.symbol].last_trade_price)
        for t in all_sells
        if (t.quantity or 0.0) * ctx.quotes[t.symbol].last_trade_price > cfg.meta.seek_approval_value
    ] + [
        (sym, "buy", dollars)
        for sym, dollars in eligible_buys.items()
        if dollars > cfg.meta.seek_approval_value
    ]

    if oversized:
        biggest = max(oversized, key=lambda o: o[2])
        reason = (
            f"{biggest[1]} {biggest[0]} at ${biggest[2]:,.2f} exceeds seek_approval_value "
            f"(${cfg.meta.seek_approval_value:,.2f}) — halting for user approval "
            f"({len(oversized)} individual trade(s) over threshold this cycle)"
        )
        ctx.skipped.append(SkippedTrade("ALL TRADES", reason, "sell+buy batch"))
        return [], True, reason

    # v2.82.0: Step 4b Sell Cleanup Pass sweeps are EXEMPT from sell_or_buy_value_limit. The
    # whole point of the cleanup pass is disposing of tiny single-lot remainders (routinely a few
    # dollars) — the very orders this floor exists to suppress — so applying it here simply
    # re-created the dust the pass was meant to clear (before this, a $46 HOOD or $5 TQQQ
    # remainder was swept by 4b and then dropped again right here every cycle, forever).
    cleanup_symbols = {t.symbol for t in ctx.cleanup_sells}

    sells_to_place = []
    placed_symbols = set()
    for intent in all_sells:
        qty = intent.quantity or 0.0
        value = qty * ctx.quotes[intent.symbol].last_trade_price
        if intent.symbol not in cleanup_symbols and value < cfg.meta.sell_or_buy_value_limit:
            ctx.skipped.append(SkippedTrade(intent.symbol, "below sell_or_buy_value_limit", "sell"))
            continue
        sells_to_place.append(intent)
        placed_symbols.add(intent.symbol)

    # Keep ctx's per-category sell lists in sync with what actually survived this filter. Before
    # this, ctx.profit_taking_sells/ctx.drawdown_liquidations still held
    # every ranked/logged candidate regardless of whether it cleared sell_or_buy_value_limit here
    # — which desynced Step 7's journal (its "N sell(s)" header count and per-section listings
    # counted candidates that were actually skipped) and, for drawdown_liquidations specifically,
    # would have made cli.py's _update_peak_prices mark a never-sold symbol as liquidated.
    ctx.drawdown_liquidations = [s for s in ctx.drawdown_liquidations if s in placed_symbols]
    ctx.blocked_liquidations = [s for s in ctx.blocked_liquidations if s in placed_symbols]
    ctx.profit_taking_sells = [t for t in ctx.profit_taking_sells if t.symbol in placed_symbols]
    ctx.cleanup_sells = [t for t in ctx.cleanup_sells if t.symbol in placed_symbols]
    # loss_sale_symbols is populated alongside drawdown_liquidations, blocked_liquidations, and
    # the profit_taking_sells defensive backstop above — every one of those three append sites
    # has its own list resynced to placed_symbols right above, so this one needs the identical
    # resync or cli.py's _update_peak_prices stamps lastLossSaleDate/Price (arming the wash-sale
    # buy-guard) for a symbol whose liquidation/sale candidate never actually cleared
    # sell_or_buy_value_limit here and was never placed.
    ctx.loss_sale_symbols = [s for s in ctx.loss_sale_symbols if s in placed_symbols]
    ctx.total_cleanup_gains_realized = sum(t.realized_profit_dollars or 0.0 for t in ctx.cleanup_sells)

    return sells_to_place, False, None


def recheck_sells_against_requotes(
    ctx: RunContext,
    sells: List[TradeIntent],
    fresh_prices: Dict[str, float],
    planned_buys: Optional[Dict[str, float]] = None,
) -> List[TradeIntent]:
    """v2.91.0 pre-sell re-quote check. `plan` sizes and gates every sell off the snapshot quote,
    but the market orders go out minutes later; a sharp move in between can turn a planned profit
    sale into a realized loss (COIN, 2026-10-02: quoted $198.75, filled $191.29 against a $193.49
    lot). The agent re-quotes the sell symbols immediately before placing any order and passes the
    fresh prices here.

    Every sell carrying a `min_sell_price` (GET THE PROFITS and the Step 4b cleanup sweeps) must
    see a fresh price of at least min_sell_price × (1 + requote_min_margin_percent / 100). A sell
    that misses — or whose symbol has no fresh price at all (fail closed) — is dropped, together
    with every other sell of the same symbol (a cleanup sweep's lot structure assumes its GTP sale
    went through). Emergency liquidations (min_sell_price None) always pass. A dropped symbol also
    stays out of this cycle's buys: the cycle had already decided to sell it, so buying it now
    would contradict that decision.

    Mutates ctx (per-category sell lists, realized-gain totals, skipped) and `planned_buys` in
    place; returns the sells still to place.
    """
    margin = ctx.config.meta.requote_min_margin_percent
    dropped: Dict[str, str] = {}
    for t in sells:
        if t.min_sell_price is None or t.symbol in dropped:
            continue
        fresh = fresh_prices.get(t.symbol)
        bar = t.min_sell_price * (1 + margin / 100)
        if fresh is None:
            dropped[t.symbol] = (
                f"pre-sell re-quote check: no fresh quote for {t.symbol} (fail-closed) — "
                f"snapshot ${ctx.quotes[t.symbol].last_trade_price:,.2f}, needs ≥ ${bar:,.2f}"
            )
        elif fresh < bar:
            dropped[t.symbol] = (
                f"pre-sell re-quote check: price moved from ${ctx.quotes[t.symbol].last_trade_price:,.2f} "
                f"(snapshot) to ${fresh:,.2f}, below the ${bar:,.2f} bar (lot cost "
                f"${t.min_sell_price:,.2f} + {margin}%) — selling now would not lock in a profit"
            )

    for sym, reason in dropped.items():
        gtp_syms = {t.symbol for t in ctx.profit_taking_sells}
        cleanup_syms = {t.symbol for t in ctx.cleanup_sells}
        actions = " + ".join(
            label for label, syms in (("GET THE PROFITS", gtp_syms), ("Sell Cleanup Pass", cleanup_syms))
            if sym in syms
        )
        ctx.skipped.append(SkippedTrade(sym, reason, f"{actions} sale (re-evaluated next cycle)"))
        if planned_buys is not None:
            planned_buys.pop(sym, None)

    ctx.profit_taking_sells = [t for t in ctx.profit_taking_sells if t.symbol not in dropped]
    ctx.cleanup_sells = [t for t in ctx.cleanup_sells if t.symbol not in dropped]
    ctx.total_high_beta_gains_realized = sum(t.realized_profit_dollars or 0.0 for t in ctx.profit_taking_sells)
    ctx.total_cleanup_gains_realized = sum(t.realized_profit_dollars or 0.0 for t in ctx.cleanup_sells)
    return [t for t in sells if t.symbol not in dropped]


def step6b_finalize_buys(
    ctx: RunContext,
    planned_buys: Dict[str, float],
    net_realized_gains_ytd_effective: float,
    buying_power_now: float,
) -> List[TradeIntent]:
    """Given the caller's post-sell realized P&L and fresh buying power (fetched via MCP/broker
    AFTER the Step 6a sells were confirmed filled), finalizes tax_reserve, applies the hard-cap
    scaling, and returns the final buy order list. Places nothing.

    `buying_power_now` is expected to already reflect this cycle's sale proceeds immediately
    (limited margin enabled on this account makes unsettled proceeds spendable right away), so no
    settlement-reserve bridging is needed here.
    """
    cfg = ctx.config

    if ctx.unrealized_loss_buy_halt or ctx.wash_history_buy_halt:
        planned_buys = {}  # v2.92.0/v2.95.0 backstop — Step 3 already planned nothing

    selling_syms = _selling_symbols(ctx)
    planned_buys = {s: d for s, d in planned_buys.items() if s not in selling_syms and s not in ctx.blocked_symbols}

    ctx.net_realized_gains_ytd_effective = net_realized_gains_ytd_effective
    prior_years_base = sum(v for y, v in ctx.tax_by_year.items() if int(y) < ctx.current_date.year)
    total_paid_taxes = sum(ctx.paid_taxes_by_year.values())
    ctx.tax_reserve = _compute_tax_reserve(
        prior_years_base, net_realized_gains_ytd_effective,
        cfg.meta.keep_aside_profits_for_tax_percent, total_paid_taxes,
    )

    total_planned = sum(planned_buys.values())
    hard_cap = max(0.0, buying_power_now - cfg.meta.min_cash_absolute - ctx.tax_reserve)

    if total_planned > hard_cap and total_planned > 0:
        scale = hard_cap / total_planned
        planned_buys = {s: d * scale for s, d in planned_buys.items()}

    planned_buys = _enforce_min_trade_value_buys(ctx, planned_buys, cfg.meta.min_value_of_trade)

    buys: List[TradeIntent] = []
    for sym, dollars in planned_buys.items():
        if dollars < cfg.meta.sell_or_buy_value_limit:
            continue
        intent = TradeIntent(symbol=sym, side="buy", dollar_amount=dollars)
        buys.append(intent)
        ctx.buys.append(intent)

    return buys


# ============================================================================================
# Step 7 — Deferred Wash-Sale Loss Tracking (v2.84.0, observational only)
# ============================================================================================

_WASH_VERIFY_MAX_DAYS = 10  # calendar days the verify check waits for the broker to price the new lot
_WASH_VERIFY_MIN_FRACTION = 0.5  # observed uplift must reach this share of the expected deferral


def note_wash_window_repurchases(ctx: RunContext) -> List[DeferredLossNote]:
    """v2.84.0 — after this cycle's buys are known: for every buy of a symbol whose last
    net-profit full exit (Step 4, v2.83.0) netted an underwater lot's loss within the last
    `wash_sale_lookback_days`, journal that the repurchase sits inside the IRS wash-sale window —
    so that lot's loss is DEFERRED into the new lot's cost basis (never forfeited) — and arm
    `washVerifyPending` on the symbol so `verify_deferred_losses` can confirm on a later cycle
    that Robinhood applied the adjustment itself.

    Observational only. The bot never adjusts a cost basis of its own: `avg_cost_basis` and every
    lot's `cost_per_share` are read straight from Robinhood, which already carries the wash-sale
    adjustment for same-account trades — adding it again here would double-count it."""
    notes: List[DeferredLossNote] = []
    today = ctx.current_date
    lookback = ctx.config.meta.wash_sale_lookback_days
    for t in ctx.buys:
        st = ctx.price_state.get(t.symbol)
        if st is None or not st.lastNettedLossDate or not st.lastNettedLossDollars:
            continue
        days = (today - _parse_date(st.lastNettedLossDate)).days
        if days > lookback:
            continue
        quote = ctx.quotes[t.symbol].last_trade_price
        st.washVerifyPending = {
            "purchaseDate": today.isoformat(),
            "buyQuotePrice": quote,
            "expectedLossDollars": st.lastNettedLossDollars,
            "exitDate": st.lastNettedLossDate,
            "exitShares": st.lastNettedLossShares,
        }
        notes.append(DeferredLossNote(
            symbol=t.symbol, kind="repurchase",
            text=(
                f"repurchased {days}d after the {st.lastNettedLossDate} net-profit full exit that netted a "
                f"${st.lastNettedLossDollars:,.2f} lot loss on {st.lastNettedLossShares or 0:.4f} share(s) — "
                f"inside the {lookback}-day wash-sale window, so the IRS DEFERS that "
                f"${st.lastNettedLossDollars:,.2f} into this new lot's cost basis (it is not forfeited). "
                f"Robinhood applies that adjustment itself; the bot does not touch any basis figure and "
                f"will check the new lot's cost_per_share against today's ${quote:,.2f} buy quote on the "
                f"next cycle(s)."
            ),
        ))
    return notes


def verify_deferred_losses(ctx: RunContext, broker: BrokerClient) -> List[DeferredLossNote]:
    """v2.84.0 — the follow-up half of `note_wash_window_repurchases`, run at the START of a cycle
    (it needs the broker's tax lots, so it lives in `plan`, before any state is written). For every
    symbol carrying `washVerifyPending`: find the priced lot(s) Robinhood opened on the recorded
    purchase date and compare their basis against `quantity × buy quote`. An uplift of at least
    `_WASH_VERIFY_MIN_FRACTION` of the expected deferral is reported as "verified"; anything less
    as "not_detected" (fill-vs-quote slippage can mask a small amount, so the numbers are logged
    rather than just the verdict). While the new lot is still unpriced the check stays "pending",
    and after `_WASH_VERIFY_MAX_DAYS` without a priced lot it is dropped as "expired". Verified,
    not-detected and expired all clear `washVerifyPending`; pending keeps it.

    Observational only — never changes any decision or basis figure."""
    notes: List[DeferredLossNote] = []
    for sym, st in ctx.price_state.items():
        pending = st.washVerifyPending
        if not pending:
            continue
        purchase_date = _parse_date(pending["purchaseDate"])
        age = (ctx.current_date - purchase_date).days
        expected = float(pending.get("expectedLossDollars") or 0.0)
        buy_quote = float(pending.get("buyQuotePrice") or 0.0)
        pos = ctx.positions.get(sym)
        lots = broker.get_tax_lots(ctx.account_number, sym) if pos and pos.quantity > 0 else []
        new_lots = [
            lot for lot in lots
            if lot.open_date == purchase_date and lot.is_selectable and lot.cost_per_share is not None
        ]
        if new_lots:
            qty = sum(lot.quantity for lot in new_lots)
            basis = sum(lot.quantity * lot.cost_per_share for lot in new_lots)
            at_quote = qty * buy_quote
            observed = basis - at_quote
            summary = (
                f"lot(s) opened {purchase_date} carry ${basis:,.2f} of basis on {qty:.4f} share(s) vs "
                f"${at_quote:,.2f} at the ${buy_quote:,.2f} buy quote → uplift ${observed:,.2f} "
                f"(expected ≈ ${expected:,.2f} from the {pending.get('exitDate')} exit)"
            )
            if expected > 0 and observed >= _WASH_VERIFY_MIN_FRACTION * expected:
                kind, text = "verified", (
                    f"deferred-loss adjustment PRESENT — {summary}. Robinhood carried the netted loss into "
                    f"this lot's basis; nothing for the bot to do."
                )
            else:
                kind, text = "not_detected", (
                    f"deferred-loss adjustment NOT detected — {summary}. Slippage between fill and quote "
                    f"can hide a small amount, Robinhood may post the adjustment later, or the loss may "
                    f"have been matched to a different replacement lot — check this position's cost "
                    f"basis in the app / 1099-B. Dropping the check."
                )
            st.washVerifyPending = None
        elif age > _WASH_VERIFY_MAX_DAYS:
            kind, text = "expired", (
                f"no priced lot dated {purchase_date} found within {_WASH_VERIFY_MAX_DAYS} days — could not "
                f"verify the ${expected:,.2f} deferral (the lot may have been sold again, or the buy never "
                f"filled). Dropping the check."
            )
            st.washVerifyPending = None
        else:
            kind, text = "pending", (
                f"awaiting a priced lot dated {purchase_date} to verify the ${expected:,.2f} deferral "
                f"({age}d since purchase; gives up after {_WASH_VERIFY_MAX_DAYS}d)."
            )
        notes.append(DeferredLossNote(symbol=sym, kind=kind, text=text))
    return notes


def compute_dormant_assets(ctx: RunContext) -> List[DormantAsset]:
    """CLAUDE.md Step 7's Dormant Assets report — purely observational, never influences any
    buy/sell decision. For every currently-held target asset whose last trading activity (the
    more recent of `lastPurchaseDate` and `profitSellDate` in peak/prices.json) is more than
    `dormant_asset_days` days old — or has no recorded activity at all — report its current
    unrealized dollar profit/loss and percentage. A held asset whose cost basis hasn't fully
    reconciled yet (Step 1's Fail-Closed rule) is omitted since its unrealized P&L can't be
    computed. Sorted most-dormant first (no-record assets sort ahead of everything else)."""
    threshold = ctx.config.meta.dormant_asset_days
    out: List[DormantAsset] = []
    for sym, pos in ctx.positions.items():
        if sym not in ctx.config.targets or pos.quantity <= 0 or pos.avg_cost_basis is None:
            continue
        st = ctx.price_state.get(sym, AssetPriceState())
        candidates = [d for d in (_parse_date(st.lastPurchaseDate), _parse_date(st.profitSellDate)) if d is not None]
        last_activity = max(candidates) if candidates else None
        days = (ctx.current_date - last_activity).days if last_activity is not None else None
        if days is not None and days <= threshold:
            continue  # recently active -> not dormant

        price = ctx.quotes[sym].last_trade_price
        out.append(DormantAsset(
            symbol=sym,
            days_since_activity=days,
            last_activity_date=last_activity.isoformat() if last_activity is not None else None,
            unrealized_dollars=(price - pos.avg_cost_basis) * pos.quantity,
            unrealized_pct=(price - pos.avg_cost_basis) / pos.avg_cost_basis * 100,
        ))

    out.sort(key=lambda d: d.days_since_activity if d.days_since_activity is not None else float("inf"), reverse=True)
    return out


def compute_loss_only_assets(ctx: RunContext, broker: BrokerClient) -> List[LossOnlyAsset]:
    """CLAUDE.md Step 7's Loss-Only Lot Assets report — purely observational, never influences any
    buy/sell decision.

    Lists every currently-held target asset for which EVERY sellable, priced lot is at or above
    today's price, i.e. the position holds no lot that could be sold at a gain. This is exactly
    the population the v2.75.0 loss-lot sell guard can never sell any part of: GET THE PROFITS is
    structurally unable to fire on them, so short of an emergency stop they can only leave the
    portfolio by a manual/off-platform action (the broker exposes no transfer API to this agent).

    Returns CANDIDATES: tax-lot data is only reachable while the broker is in hand (the `plan`
    command), but the buys aren't sized until `finalize`, which has no broker. So `plan` calls
    this and `finalize` filters the result down with `drop_bought_symbols` — a symbol bought this
    cycle gains a fresh lot at ~today's price and is no longer loss-only.

    Omits assets whose cost basis hasn't fully reconciled (Step 1's Fail-Closed rule) and assets
    with no priced+selectable lots at all — in both cases "every lot is underwater" cannot be
    established, and this report never guesses. Sorted worst unrealized percentage first."""
    out: List[LossOnlyAsset] = []
    for sym, pos in ctx.positions.items():
        if sym not in ctx.config.targets or pos.quantity <= 0 or pos.avg_cost_basis is None:
            continue

        price = ctx.quotes[sym].last_trade_price
        lots = [
            lot for lot in broker.get_tax_lots(ctx.account_number, sym)
            if lot.is_selectable and lot.cost_per_share is not None
        ]
        if not lots:
            continue  # nothing priced/selectable to judge -> can't establish the claim
        lot_qty = sum(lot.quantity for lot in lots)
        if lot_qty < pos.quantity - 1e-6:
            continue  # priced lots don't cover the whole position -> claim unprovable for the rest
        if profitable_lot_quantity(lots, price) > 0:
            continue  # at least one lot could still be sold at a gain

        costs = [lot.cost_per_share for lot in lots]
        # Unrealized on the LOT basis, so it can never contradict this list's membership test.
        # The broker's blended avg_cost_basis is kept for reference and flagged when it disagrees.
        lot_weighted_cost = sum(lot.quantity * lot.cost_per_share for lot in lots) / lot_qty
        out.append(LossOnlyAsset(
            symbol=sym,
            quantity=pos.quantity,
            avg_cost_basis=pos.avg_cost_basis,
            lot_weighted_cost=lot_weighted_cost,
            current_price=price,
            market_value=price * pos.quantity,
            unrealized_dollars=sum((price - lot.cost_per_share) * lot.quantity for lot in lots),
            unrealized_pct=(price - lot_weighted_cost) / lot_weighted_cost * 100,
            lot_count=len(lots),
            worst_lot_cost=max(costs),
            best_lot_cost=min(costs),
            basis_mismatch=abs(lot_weighted_cost - pos.avg_cost_basis) > 0.005 * pos.avg_cost_basis,
        ))

    out.sort(key=lambda a: a.unrealized_pct)
    return out


def drop_bought_symbols(assets: List[LossOnlyAsset], ctx: RunContext) -> List[LossOnlyAsset]:
    """Final leg of the Loss-Only Lot Assets report: drop any symbol this cycle bought. The buy
    adds a lot at ~today's price, so that position no longer holds only losing lots. Split out
    from compute_loss_only_assets because the buys are only known in `finalize`, which has no
    broker to re-read tax lots with."""
    bought = {t.symbol for t in ctx.buys}
    return [a for a in assets if a.symbol not in bought]


def _enforce_min_trade_value_buys(
    ctx: RunContext, planned_buys: Dict[str, float], min_value: float
) -> Dict[str, float]:
    """CLAUDE.md's `min_value_of_trade` control: every buy that survives should be worth at
    least `min_value_of_trade` dollars. Rather than simply dropping anything under the floor (as
    `sell_or_buy_value_limit` already does for genuinely tiny amounts), a buy that's short of the
    floor is bumped up to it by borrowing dollars from lower-priority buys — buys rank by their
    own planned dollar amount descending (a bigger amount reflects a bigger drift gap, i.e. more
    urgent). Lower-priority buys are drained from the bottom of that ranking first, cascading: a
    buy drained below its own floor gets its own turn to borrow from whatever is left further
    down. A buy that still can't reach the floor once every lower-ranked buy is exhausted is
    dropped (logged to ctx.skipped) rather than placed under-sized; its dollars simply stay
    wherever they were already redirected to.
    """
    if min_value <= 0 or not planned_buys:
        return planned_buys

    order = sorted(planned_buys, key=lambda s: -planned_buys[s])
    amounts = dict(planned_buys)
    n = len(order)
    for i, sym in enumerate(order):
        val = amounts.get(sym, 0.0)
        if val <= 0 or val >= min_value:
            continue
        shortfall = min_value - val
        for j in range(n - 1, i, -1):
            if shortfall <= 0:
                break
            donor = order[j]
            donor_val = amounts.get(donor, 0.0)
            if donor_val <= 0:
                continue
            take = min(donor_val, shortfall)
            amounts[donor] = donor_val - take
            val += take
            shortfall -= take
        amounts[sym] = val

    result: Dict[str, float] = {}
    for sym in order:
        val = amounts.get(sym, 0.0)
        original = planned_buys.get(sym, 0.0)
        if val >= min_value:
            result[sym] = val
        elif val > 1e-9:
            ctx.skipped.append(SkippedTrade(
                sym, f"below min_value_of_trade (${val:.2f} < ${min_value:.2f}) even after "
                     "borrowing from lower-ranked buys", "buy",
            ))
        elif original > 1e-9:
            ctx.skipped.append(SkippedTrade(
                sym, f"drained to fund a higher-ranked buy's min_value_of_trade floor "
                     f"(started at ${original:.2f})", "buy",
            ))
    return result


def step6_execute_live(ctx: RunContext, broker: BrokerClient, planned_buys: Dict[str, float], dry_run: bool = True) -> None:
    """All-in-one live version: builds sells, places them, re-queries realized P&L and buying
    power from `broker` itself, finalizes and places buys. Only use this when bot/ has its own
    direct broker credentials (broker.RobinStocksBroker or your own BrokerClient) — for the
    snapshot-driven / MCP-orchestrated mode use step6a_prepare_sells + step6b_finalize_buys via
    bot/cli.py instead, which never call broker.place_market_order."""
    sells, halted, _ = step6a_prepare_sells(ctx, planned_buys)
    if halted:
        return

    for intent in sells:
        order = _place(broker, ctx.account_number, intent.symbol, "sell",
                        quantity=intent.quantity, tax_lots=intent.tax_lots, dry_run=dry_run)
        ctx.executed_orders.append(order)

    year_start = date(ctx.current_date.year, 1, 1)
    net_realized_gains_ytd_effective = broker.get_realized_pnl_ytd(ctx.account_number, year_start, ctx.current_date)
    buying_power_now = broker.get_buying_power(ctx.account_number)

    buys = step6b_finalize_buys(ctx, planned_buys, net_realized_gains_ytd_effective, buying_power_now)
    for intent in buys:
        order = _place(broker, ctx.account_number, intent.symbol, "buy",
                        dollar_amount=intent.dollar_amount, dry_run=dry_run)
        ctx.executed_orders.append(order)


def _place(
    broker: BrokerClient, account: str, symbol: str, side: str,
    quantity: Optional[float] = None, dollar_amount: Optional[float] = None,
    tax_lots: Optional[List[dict]] = None, dry_run: bool = True, retries: int = 3,
) -> dict:
    """Places one order. Retries up to 3x with a 60s wait on 429/502 errors only — no other
    retry loop, per CLAUDE.md's Error Handling rule."""
    if dry_run:
        return {
            "symbol": symbol, "side": side, "quantity": quantity, "dollar_amount": dollar_amount,
            "tax_lots": tax_lots, "state": "DRY_RUN",
        }
    for attempt in range(retries + 1):
        try:
            return broker.place_market_order(
                account, symbol, side, dollar_amount=dollar_amount, quantity=quantity, tax_lots=tax_lots,
            )
        except Exception as exc:  # noqa: BLE001 — the specific exception type varies by broker client
            msg = str(exc)
            if attempt < retries and ("429" in msg or "502" in msg):
                time.sleep(60)
                continue
            raise
