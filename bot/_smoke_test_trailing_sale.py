"""Coverage for the v2.96.0 trailing sale: once a position's high while held is
trailing_sale_trigger_percent above its average cost, GET THE PROFITS sells when the price is
trailing_sale_drop_percent below that high and still above cost.

Run: PYTHONPATH=. python3 bot/_smoke_test_trailing_sale.py
"""
from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path

from bot._smoke_test_dynamic_profit_threshold import CURRENT_DATE, _position
from bot.config import load_portfolio_config
from bot.journal import render_entry, render_no_trades_entry
from bot.models import TaxLot, TradeIntent
from bot.state import AssetPriceState, load_price_state, save_price_state
from bot.steps import step4_profit_taking, update_hold_highs

ON = dict(trailing_sale_trigger_percent=6.0, trailing_sale_drop_percent=3.0, selling_price_change=2.0)


def _lots(*pairs):
    return [TaxLot(open_lot_id=str(i), quantity=q, cost_per_share=c, open_date=CURRENT_DATE, is_selectable=True)
            for i, (q, c) in enumerate(pairs)]


def _run(price, high, lots=None, closes=None, **meta):
    """10 shares at $100 unless `lots` says otherwise; returns the context after Step 4."""
    lots = lots or _lots((10.0, 100.0))
    qty = sum(l.quantity for l in lots)
    avg = sum(l.quantity * l.cost_per_share for l in lots) / qty
    ctx, broker = _position("T", price, qty, avg, lots, meta_overrides={**ON, **meta})
    ctx.price_state = {"T": AssetPriceState(holdHighPrice=high)}
    if closes:
        broker.get_daily_closes = lambda *a, **k: closes
    step4_profit_taking(ctx, broker)
    return ctx


def test_gate() -> None:
    cases = [
        # price, stored high, sells?
        (102.0, 105.9, False),   # never reached +6%, although 3.7% off its high
        (106.0, 108.0, False),   # +6% now, but only 1.9% off its high
        (112.0, 110.0, False),   # a new high this run
        (106.7, 110.0, True),    # exactly 3% off
        (103.0, 107.0, True),    # sells below +6%, still above cost
        (100.0, 110.0, False),   # at cost
        (95.0, 110.0, False),    # below cost
        (120.0, None, False),    # no stored high: starts from the current price
    ]
    for price, high, sells in cases:
        ctx = _run(price, high)
        assert bool(ctx.profit_taking_sells) == sells, (price, high, ctx.skipped)
    assert "trailing sale" in _run(103.0, 107.0).profit_taking_sells[0].reason


def test_off_uses_thresholds() -> None:
    ctx = _run(103.0, None, trailing_sale_drop_percent=None)  # threshold is +2% in this fixture
    assert ctx.profit_taking_sells and "dynamic thresholds" in ctx.profit_taking_sells[0].reason


def test_two_percent_guard_still_applies() -> None:
    assert not _run(103.0, 110.0, closes=[108.0, 107.0, 106.0]).profit_taking_sells
    assert _run(103.0, 110.0, closes=[108.0, 107.0, 104.0]).profit_taking_sells


def test_mixed_position() -> None:
    """One lot underwater: the whole position goes when the gate passes, nothing when it doesn't."""
    lots = _lots((5.0, 90.0), (5.0, 108.0))  # average 99
    sold = _run(105.0, 110.0, lots=lots).profit_taking_sells
    assert len(sold) == 1 and sold[0].quantity == 10.0 and "FULL EXIT" in sold[0].reason, sold
    assert not _run(105.0, 106.0, lots=lots).profit_taking_sells


def _state_after(price, high, held=True, buy=False, sell=False):
    ctx, _ = _position("T", price, 10.0, 100.0, _lots((10.0, 100.0)), meta_overrides=ON)
    if not held:
        ctx.positions = {}
    ctx.price_state = {"T": AssetPriceState(holdHighPrice=high, holdHighDate="2026-08-01" if high else None)}
    if buy:
        ctx.buys = [TradeIntent(symbol="T", side="buy", dollar_amount=100.0, quantity=None, reason="")]
    if sell:
        ctx.profit_taking_sells = [TradeIntent(symbol="T", side="sell", dollar_amount=None, quantity=5.0, reason="")]
    update_hold_highs(ctx)
    st = ctx.price_state["T"]
    return st.holdHighPrice, st.holdHighDate


def test_high_tracking() -> None:
    today = CURRENT_DATE.isoformat()
    assert _state_after(105.0, None) == (105.0, today)
    assert _state_after(112.0, 110.0) == (112.0, today)
    assert _state_after(105.0, 110.0) == (110.0, "2026-08-01")
    assert _state_after(105.0, 110.0, buy=True) == (110.0, "2026-08-01")      # adding doesn't reset
    assert _state_after(105.0, 110.0, sell=True) == (None, None)              # partial or full
    assert _state_after(105.0, 110.0, held=False) == (None, None)             # sold by hand
    assert _state_after(105.0, 110.0, held=False, buy=True) == (105.0, today)  # a new holding


def test_state_file_round_trip() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "prices.json"
        save_price_state({"T": AssetPriceState(holdHighPrice=110.0, holdHighDate="2026-08-01")}, str(path))
        assert load_price_state(str(path))["T"].holdHighPrice == 110.0


def test_config_and_journal() -> None:
    root = Path(__file__).resolve().parent.parent
    meta = load_portfolio_config(str(root / "portfolio_targets.json")).meta
    assert (meta.trailing_sale_trigger_percent, meta.trailing_sale_drop_percent) == (6.0, 3.0)
    raw = json.loads((root / "portfolio_targets.json").read_text())
    assert f"Volume {raw['portfolio_metadata']['version']})" in (root / "CLAUDE.md").read_text().splitlines()[0]
    ctx = _run(108.0, 110.0)
    for text in (render_entry(ctx), render_no_trades_entry(ctx)):
        assert "ready, sells at or below $106.70" in text, text
    ctx = _run(104.0, None)
    assert "waiting for $106.00" in render_entry(ctx)
    ctx.config = replace(ctx.config, meta=replace(ctx.config.meta, trailing_sale_drop_percent=None))
    assert "## Trailing Sale" not in render_entry(ctx)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
