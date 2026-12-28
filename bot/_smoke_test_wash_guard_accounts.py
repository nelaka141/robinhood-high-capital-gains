"""Focused coverage for the v2.95.0 wash-sale buy-guard inputs (CLAUDE.md `wash_sale_lookback_days`):

1. arm_wash_guard_from_broker: a loss trade that actually filled, in ANY of the owner's accounts,
   arms lastLossSaleDate/Price — no planned liquidation needed. Never moves the date back.
2. Fail closed: an account whose history is missing stops every buy, but not the emergency stop.
3. A net-gain exit that included losing lots (lastNettedLossDate) blocks rebuys for the window.
4. wash_sale_min_loss_dollars: only losses adding up to more than it block; unknown sizes always do.

Run: PYTHONPATH=. python3 bot/_smoke_test_wash_guard_accounts.py
"""
from __future__ import annotations

from datetime import date

from bot import steps
from bot._smoke_test_unrealized_loss_guard import _TiedBroker, _buy_ctx
from bot._smoke_test_wash_sale import _Broker, _meta
from bot.config import AssetTarget, PortfolioConfig
from bot.models import Position, Quote, RunContext
from bot.serialize import ctx_from_jsonable, ctx_to_jsonable
from bot.snapshot_broker import SnapshotBroker
from bot.state import AssetPriceState

TODAY = date(2026, 12, 28)


def _ctx(state: AssetPriceState | None = None, min_loss: float = 0.0) -> RunContext:
    cfg = PortfolioConfig(
        meta=_meta(max_trailing_drawdown_percentage=20, wash_sale_min_loss_dollars=min_loss),
        targets={"SYM": AssetTarget("SYM", weight=1.0)}, force_sell={}, blocked=[],
    )
    ctx = RunContext(current_date=TODAY, config=cfg, account_number="BOT1111")
    ctx.price_state = {"SYM": state or AssetPriceState()}
    ctx.quotes = {"SYM": Quote("SYM", last_trade_price=95.0)}
    return ctx


def _snap(trades: dict, accounts=("BOT1111", "IND2222")) -> SnapshotBroker:
    return SnapshotBroker({"account_numbers": list(accounts), "recent_closed_trades": trades})


def _trade(gain, timestamp="2026-12-10T15:00:00Z", symbol="SYM") -> dict:
    return {"symbol": symbol, "timestamp": timestamp, "price": "90.123456", "realized_gain": gain}


def _guarded(ctx: RunContext) -> list:
    steps.step2_guardrails(ctx, _Broker())
    return [r for r in ctx.buy_guarded_symbols.get("SYM", []) if "Wash-sale" in r]


def test_loss_in_either_account_blocks_buys() -> None:
    for trades in ({"BOT1111": [_trade("-1.84")], "IND2222": []},
                   {"BOT1111": [], "IND2222": [_trade("-500")]}):
        ctx = _ctx()
        steps.arm_wash_guard_from_broker(ctx, _snap(trades))
        assert ctx.wash_history_buy_halt is None
        assert ctx.price_state["SYM"].lastLossSaleDate == "2026-12-10"
        assert ctx.price_state["SYM"].lastLossSalePrice == 90.1235
        assert _guarded(ctx)
    print("[wash-accounts] a filled loss in the bot's or another account blocks buys — OK")


def test_gains_old_losses_and_other_symbols_do_not_block() -> None:
    ctx = _ctx()
    steps.arm_wash_guard_from_broker(ctx, _snap({
        "BOT1111": [_trade("12.5"), _trade("0"), _trade("-9", symbol="ELSE")],
        "IND2222": [_trade("-9", timestamp="2026-11-27T15:00:00Z")],  # 31 days back
    }))
    assert "ELSE" not in ctx.price_state
    assert not _guarded(ctx), ctx.buy_guarded_symbols
    print("[wash-accounts-clear] gains, losses past the window, untracked symbols — not blocked — OK")


def test_unreported_gain_counts_as_loss_and_date_never_moves_back() -> None:
    ctx = _ctx()
    steps.arm_wash_guard_from_broker(ctx, _snap({"BOT1111": [_trade(None)], "IND2222": []}))
    assert ctx.price_state["SYM"].lastLossSaleDate == "2026-12-10"

    ctx = _ctx(AssetPriceState(lastLossSaleDate="2026-12-20", lastLossSalePrice=80.0))
    steps.arm_wash_guard_from_broker(ctx, _snap({"BOT1111": [_trade("-5")], "IND2222": []}))
    st = ctx.price_state["SYM"]
    assert (st.lastLossSaleDate, st.lastLossSalePrice) == ("2026-12-20", 80.0)
    print("[wash-accounts-dates] unreported gain treated as a loss; newer stamp kept — OK")


def test_trade_date_is_eastern() -> None:
    ctx = _ctx()
    late = _trade("-5", timestamp="2026-12-11T00:30:00Z")  # 7:30 PM ET on Dec 10
    steps.arm_wash_guard_from_broker(ctx, _snap({"BOT1111": [late], "IND2222": []}))
    assert ctx.price_state["SYM"].lastLossSaleDate == "2026-12-10"
    print("[wash-accounts-et] UTC timestamp stored as its US/Eastern date — OK")


def test_missing_history_halts_buys_not_the_stop() -> None:
    for broker in (SnapshotBroker({}), _snap({"BOT1111": []}), _snap({"IND2222": []}, ["IND2222"])):
        ctx = _ctx()
        steps.arm_wash_guard_from_broker(ctx, broker)
        assert ctx.wash_history_buy_halt, broker._snap
    assert "BOT1111" not in ctx.wash_history_buy_halt, "full account number must not reach the journal"

    buy = _buy_ctx(total_losses=0.0, threshold=None)
    assert steps.step3_underweight_buys(buy, _TiedBroker()).get("Y", 0) > 0
    buy = _buy_ctx(total_losses=0.0, threshold=None)
    buy.wash_history_buy_halt = "missing"
    assert steps.step3_underweight_buys(buy, _TiedBroker()) == {}
    restored = ctx_from_jsonable(ctx_to_jsonable(buy), buy.config)
    assert steps.step6b_finalize_buys(restored, {"Y": 1500.0}, 0.0, 100000.0) == []

    class _NoHistory(_Broker):
        def get_recent_closed_trades(self):
            return {"BOT1111": None}

    ctx = _ctx(AssetPriceState(peakPrice=125.0))
    broker = _NoHistory({"SYM": Position("SYM", 10.0, 120.0)}, ctx.quotes)
    steps.step1_fetch_state(ctx, broker, repo_dir="/nonexistent")
    steps.arm_wash_guard_from_broker(ctx, broker)
    sells, halted, _ = steps.step6a_prepare_sells(ctx, {})
    assert ctx.wash_history_buy_halt and not halted and [s.symbol for s in sells] == ["SYM"], sells
    print("[wash-accounts-fail-closed] missing history: no buys, 20% stop still sells — OK")


def test_net_gain_exit_with_losing_lots_blocks_rebuys() -> None:
    for exit_date, blocked in (("2026-11-28", True), ("2026-11-27", False)):  # 30 and 31 days
        ctx = _ctx(AssetPriceState(lastNettedLossDate=exit_date, lastNettedLossDollars=29.44))
        assert bool(_guarded(ctx)) is blocked, (exit_date, ctx.buy_guarded_symbols)
    print("[wash-netted-exit] rebuy blocked through day 30, allowed from day 31 — OK")


def _guarded_at_200(bot=(), other=(), state=None) -> list:
    ctx = _ctx(state, min_loss=200.0)
    steps.arm_wash_guard_from_broker(ctx, _snap({"BOT1111": list(bot), "IND2222": list(other)}))
    return _guarded(ctx)


def test_minimum_loss() -> None:
    assert not _guarded_at_200([_trade("-28.19")])
    assert not _guarded_at_200([_trade("-200")])
    assert _guarded_at_200([_trade("-200.01")])
    assert _guarded_at_200([_trade("-120")], [_trade("-90")]), "small losses add up across accounts"
    # A gain on the same symbol does not offset the loss: the IRS tests each loss sale by itself.
    assert _guarded_at_200([_trade("-250"), _trade("900")])
    # A big loss leaves the total when its own window ends, even with a newer small one.
    old_big = _trade("-900", timestamp="2026-11-27T15:00:00Z")
    assert not _guarded_at_200([old_big, _trade("-5")])
    print("[wash-min-loss] $200 or less in total: buys allowed; over $200: blocked — OK")


def test_minimum_loss_with_netted_exit_and_unknown_sizes() -> None:
    def netted(dollars):
        return AssetPriceState(lastNettedLossDate="2026-12-15", lastNettedLossDollars=dollars)

    assert not _guarded_at_200(state=netted(150.0))
    assert _guarded_at_200(state=netted(250.0))
    assert _guarded_at_200([_trade("-60")], state=netted(150.0))
    assert _guarded_at_200(state=netted(None))
    assert _guarded_at_200([_trade(None)])
    stamped = AssetPriceState(lastLossSaleDate="2026-12-15", lastLossSalePrice=80.0)
    assert _guarded_at_200(state=stamped), "stamp the broker history doesn't show -> size unknown"
    print("[wash-min-loss-edge] netted exits count toward the total; unknown sizes block — OK")


def main() -> None:
    test_loss_in_either_account_blocks_buys()
    test_gains_old_losses_and_other_symbols_do_not_block()
    test_unreported_gain_counts_as_loss_and_date_never_moves_back()
    test_trade_date_is_eastern()
    test_missing_history_halts_buys_not_the_stop()
    test_net_gain_exit_with_losing_lots_blocks_rebuys()
    test_minimum_loss()
    test_minimum_loss_with_netted_exit_and_unknown_sizes()
    print("\nSMOKE TEST (wash-sale guard across accounts) PASSED")


if __name__ == "__main__":
    main()
