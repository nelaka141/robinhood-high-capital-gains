"""Smoke test for bot/hedge.py (v2.93.0 put-spread hedge advisor) — not part of the package's
public surface. Run: python3 -m bot._smoke_test_hedge
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from bot import hedge

CFG = hedge.HedgeConfig()
EXPS = ["2027-01-15", "2027-02-19", "2027-03-19", "2027-06-17"]
# 2026-12-16 close: QQQ 638.85 below both SMAs, VIX ~22 -> Amber.
AMBER_DAYS = [
    {"date": "2026-12-14", "close": 645.0, "sma50": 682.0, "sma200": 686.0, "vix": 21.0},
    {"date": "2026-12-15", "close": 641.0, "sma50": 681.8, "sma200": 686.3, "vix": 21.5},
    {"date": "2026-12-16", "close": 638.85, "sma50": 681.33, "sma200": 686.51, "vix": 21.95},
]
QUOTES = [  # 2027-03-19 puts, 2026-12-16 close
    {"expiration": "2027-03-19", "strike": 600, "bid": 19.01, "ask": 19.21},
    {"expiration": "2027-03-19", "strike": 540, "bid": 8.00, "ask": 8.15},
]


def snap(**kw) -> dict:
    base = {"current_date": "2026-12-17", "account_value": 127880.31, "underlying_price": 638.85,
            "signal_history": AMBER_DAYS, "premium_spent_this_quarter": 0.0, "expirations": EXPS,
            "option_legs": [], "put_quotes": QUOTES}
    base.update(kw)
    return base


def main() -> None:
    # --- day states ---
    assert hedge.day_state({"close": 700, "sma50": 690, "sma200": 680, "vix": 15}, CFG) == hedge.GREEN
    assert hedge.day_state({"close": 600, "sma50": 690, "sma200": 680, "vix": 28}, CFG) == hedge.RED
    assert hedge.day_state({"close": 600, "sma50": 690, "sma200": 680, "vix": 22}, CFG) == hedge.AMBER
    assert hedge.day_state({"close": 700, "sma50": 690, "sma200": 680, "vix": 20}, CFG) == hedge.AMBER
    print("[states] green/amber/red classify as designed")

    # --- confirmation: one Red day after Amber stays Amber ---
    hist = AMBER_DAYS + [{"date": "2026-12-17", "close": 600, "sma50": 680, "sma200": 686, "vix": 27}]
    st, _ = hedge.confirmed_state(hist, CFG)
    assert st == hedge.AMBER, st
    hist2 = hist + [{"date": "2026-12-18", "close": 598, "sma50": 679, "sma200": 686, "vix": 28}]
    assert hedge.confirmed_state(hist2, CFG)[0] == hedge.RED
    print("[confirm] needs two closes to switch state")

    # --- expiration and strike choice ---
    from datetime import date
    assert hedge.pick_expiration(EXPS, date(2026, 12, 17), CFG) == "2027-03-19"
    assert hedge.target_strikes(638.85, CFG) == (600.0, 545.0)
    print("[pick] 2027-03-19 expiry, 600/545 targets")

    # --- needs quotes when the 540-ish band isn't quoted ---
    adv = hedge.advise(snap(put_quotes=QUOTES[:1]), CFG)
    assert adv.needs_quotes and adv.needs_quotes["expiration"] == "2027-03-19", adv.needs_quotes
    assert 545.0 in adv.needs_quotes["strikes"] and 600.0 in adv.needs_quotes["strikes"]
    print(f"[needs quotes] {adv.needs_quotes}")

    # --- Amber, nothing held: OPEN 1 x 600/540 ---
    adv = hedge.advise(snap(), CFG)
    assert adv.signal_confirmed == hedge.AMBER
    (a,) = adv.actions
    assert a["action"] == "OPEN" and a["contracts"] == 1, a
    assert [l["strike"] for l in a["legs"]] == [600.0, 540.0]
    # mid debit = 19.11 - 8.075 = 11.035 -> 11.04 (rounded); ask-side 11.21
    assert a["suggested_limit_debit"] == 11.04 and a["worst_case_debit"] == 11.21, a
    assert a["max_loss_dollars"] == 1104.0 and a["breakeven"] == 588.96
    print(f"[open] {a['contracts']} x 600/540, limit {a['suggested_limit_debit']}, max loss {a['max_loss_dollars']}")

    # --- budget: already spent most of the quarter's 1% -> SKIP ---
    adv = hedge.advise(snap(premium_spent_this_quarter=1000.0), CFG)
    assert adv.actions[0]["action"] == "SKIP", adv.actions
    print("[budget] over budget -> SKIP")

    legs = [
        {"expiration": "2027-03-19", "strike": 600, "type": "put", "side": "long", "quantity": 1,
         "average_price": 19.21, "mark": 19.11},
        {"expiration": "2027-03-19", "strike": 540, "type": "put", "side": "short", "quantity": 1,
         "average_price": 8.00, "mark": 8.075},
    ]
    # --- held, Amber, 92 days left: HOLD only ---
    adv = hedge.advise(snap(option_legs=legs), CFG)
    assert [x["action"] for x in adv.actions] == ["HOLD"], adv.actions
    print("[hold] held spread inside its rules -> HOLD")

    # --- take profit at 70% of width (42) ---
    tp = [dict(legs[0], mark=60.0), dict(legs[1], mark=15.0)]
    adv = hedge.advise(snap(option_legs=tp, underlying_price=560.0), CFG)
    assert adv.actions[0]["action"] == "TAKE PROFIT", adv.actions
    assert all(x["action"] != "OPEN" for x in adv.actions)  # Amber doesn't re-open same day
    print("[take profit] 45 of 60 width -> TAKE PROFIT, no same-day re-open in Amber")

    # --- Green: close if worth > $100, else let expire ---
    green = [{"date": f"2026-12-1{i}", "close": 700, "sma50": 690, "sma200": 680, "vix": 15} for i in (5, 6)]
    adv = hedge.advise(snap(option_legs=legs, signal_history=green), CFG)
    assert adv.actions[0]["action"] == "CLOSE", adv.actions
    cheap = [dict(legs[0], mark=0.5), dict(legs[1], mark=0.1)]
    adv = hedge.advise(snap(option_legs=cheap, signal_history=green), CFG)
    assert adv.actions[0]["action"] == "LET EXPIRE", adv.actions
    print("[green] CLOSE when worth > $100, LET EXPIRE otherwise")

    # --- roll at 30 DTE ---
    adv = hedge.advise(snap(current_date="2027-02-20", expirations=["2027-03-19", "2027-05-21"],
                            put_quotes=[{"expiration": "2027-05-21", "strike": 600, "bid": 20, "ask": 20.4},
                                        {"expiration": "2027-05-21", "strike": 545, "bid": 9, "ask": 9.2}]
                            , option_legs=legs), CFG)
    acts = [x["action"] for x in adv.actions]
    assert acts == ["ROLL (close this leg pair)", "ROLL (open replacement)"], acts
    print("[roll] 27 days left -> close + open 2027-05-21 replacement")

    # --- unpaired leg is flagged, not managed ---
    adv = hedge.advise(snap(option_legs=legs[:1]), CFG)
    assert any("Unpaired" in n for n in adv.notes)
    print("[unpaired] lone long put flagged for manual review")

    # --- CLI end to end, plus the refusal when the underlying is a bot target ---
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "hedge_snapshot.json"
        sp.write_text(json.dumps(snap()))
        out = Path(td) / "hedge_advice.json"
        r = subprocess.run([sys.executable, "-m", "bot.cli", "hedge-advice", "--snapshot", str(sp),
                            "--repo-dir", td, "--out", str(out)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        res = json.loads(out.read_text())
        assert res["signal_confirmed"] == "Amber" and "Hedge Advisor" in res["markdown"]
        (Path(td) / "portfolio_targets.json").write_text(json.dumps({"targets": {"QQQ": {"weight": 1}}}))
        r = subprocess.run([sys.executable, "-m", "bot.cli", "hedge-advice", "--snapshot", str(sp),
                            "--repo-dir", td, "--out", str(out)], capture_output=True, text=True)
        assert r.returncode != 0 and "wash-sale" in r.stderr
    print("[cli] hedge-advice end to end OK; refuses an underlying the bot trades")
    print("ALL HEDGE SMOKE TESTS PASSED")


if __name__ == "__main__":
    main()
