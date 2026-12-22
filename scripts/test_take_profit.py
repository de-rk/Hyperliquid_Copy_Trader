"""Checks the single-position take-profit rule.

The rule: when one position's unrealized profit reaches N% of the wallet's
total equity, close that position. 3% of $1,000 is $30; 3% of $10,000 is $300 —
one number that scales with the account instead of with the position.

What must not happen is equally important: a losing position is never closed by
this rule (it is not a stop loss), a guessed equity never triggers a close, and
a failed attempt does not retry once per poll against a rejecting venue.

Run:  .venv/bin/python scripts/test_take_profit.py
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
from copy_engine.take_profit import (  # noqa: E402
    select_take_profit,
    take_profit_threshold,
)
from hyperliquid.models import Position, PositionSide  # noqa: E402

PASS = "✅"
FAIL = "❌"
results = []


def check(name: str, cond: bool, detail: str = ""):
    results.append((name, cond, detail))
    print(
        f"{PASS if cond else FAIL} {name}"
        + (f"  -- {detail}" if detail and not cond else "")
    )


def row(symbol, pnl, size=1.0, side=None):
    return {
        "symbol": symbol,
        "side": side or ("LONG" if size > 0 else "SHORT"),
        "size": abs(size),
        "unrealized_pnl": pnl,
    }


# --- threshold ---------------------------------------------------------------

def test_threshold_scales_with_equity():
    check("3% of $1,000 = $30", take_profit_threshold(1000.0, 3.0) == 30.0, str(take_profit_threshold(1000.0, 3.0)))
    check("3% of $10,000 = $300", take_profit_threshold(10_000.0, 3.0) == 300.0, str(take_profit_threshold(10_000.0, 3.0)))
    check("自定义 1.5%", abs(take_profit_threshold(2000.0, 1.5) - 30.0) < 1e-9, str(take_profit_threshold(2000.0, 1.5)))


def test_switch_off_means_no_threshold():
    check("pct=0 关闭", take_profit_threshold(1000.0, 0.0) is None, "")
    check("pct 负数关闭", take_profit_threshold(1000.0, -3.0) is None, "")
    check("pct 缺失关闭", take_profit_threshold(1000.0, None) is None, "")


def test_unknown_equity_never_fires():
    check("净值为 None 不触发", take_profit_threshold(None, 3.0) is None, "")
    check("净值为 0 不触发", take_profit_threshold(0.0, 3.0) is None, "")
    check("净值负数不触发", take_profit_threshold(-50.0, 3.0) is None, "")


# --- selection ---------------------------------------------------------------

def test_hit_at_and_above_threshold():
    hits = select_take_profit([row("BTC", 30.0)], 1000.0, 3.0)
    check("正好达到阈值就触发", len(hits) == 1 and hits[0].symbol == "BTC", str(hits))
    check("阈值写进结果", hits and hits[0].threshold_usd == 30.0, str(hits))


def test_below_threshold_is_quiet():
    hits = select_take_profit([row("BTC", 29.99)], 1000.0, 3.0)
    check("差一分不触发", hits == [], str(hits))


def test_loss_is_not_a_take_profit():
    hits = select_take_profit([row("BTC", -500.0)], 1000.0, 3.0)
    check("亏损仓不被止盈规则平掉", hits == [], str(hits))


def test_short_profit_counts():
    hits = select_take_profit([row("ETH", 120.0, size=-2.0, side="SHORT")], 2000.0, 3.0)
    check("空头浮盈同样触发", len(hits) == 1 and hits[0].side == "SHORT", str(hits))


def test_ordered_by_profit():
    hits = select_take_profit(
        [row("BTC", 40.0), row("ETH", 300.0), row("SOL", 90.0)], 1000.0, 3.0
    )
    check("按浮盈从大到小", [h.symbol for h in hits] == ["ETH", "SOL", "BTC"], str([h.symbol for h in hits]))


def test_only_qualifying_positions():
    hits = select_take_profit(
        [row("BTC", 31.0), row("ETH", 5.0), row("SOL", -20.0)], 1000.0, 3.0
    )
    check("只挑达到阈值的", [h.symbol for h in hits] == ["BTC"], str([h.symbol for h in hits]))


def test_accepts_exchange_positions():
    position = Position(
        symbol="xyz:SKHX",
        side=PositionSide.LONG,
        size=10.0,
        entry_price=1.0,
        current_price=1.2,
        leverage=10,
        unrealized_pnl=200.0,
    )
    hits = select_take_profit([position], 1000.0, 3.0)
    check("直接吃交易所 Position 对象", len(hits) == 1 and hits[0].symbol == "xyz:SKHX", str(hits))


def test_flat_position_is_skipped():
    hits = select_take_profit([row("BTC", 500.0, size=0.0)], 1000.0, 3.0)
    check("零仓位不算持仓", hits == [], str(hits))


def test_multiple_property():
    hits = select_take_profit([row("BTC", 90.0)], 1000.0, 3.0)
    check("multiple 表示达到阈值的倍数", abs(hits[0].multiple - 3.0) < 1e-9, str(hits[0].multiple))


# --- runtime wiring ----------------------------------------------------------

class StubNotifier:
    def __init__(self):
        self.sent = []

    async def send_message(self, message, parse_mode="HTML"):
        self.sent.append(message)
        return True


def configure(enabled=True, pct=3.0, equity=1000.0, book=None, stopped=False, unfunded=False):
    """Point the module globals at fakes and return (closed, notifier)."""
    cfg = main.settings.risk_management
    cfg.position_take_profit_enabled = enabled
    cfg.position_take_profit_equity_pct = pct
    cfg.position_take_profit_retry_seconds = 300
    main._take_profit_retry_at.clear()

    closed: list[str] = []
    notifier = StubNotifier()

    async def fake_balance():
        return equity

    async def fake_book():
        return list(book or [])

    async def fake_close(selection=None, confirm=False):
        closed.append(selection[0])
        return f"🔻 平仓｜{selection[0]}"

    main.client = object()
    main.executor = object()
    main.notifier = notifier
    main.is_stopped = stopped
    main.wallet_unfunded = unfunded
    main.get_follower_balance = fake_balance
    main._follower_book_with_pnl = fake_book
    main.handle_close = fake_close
    return closed, notifier


async def test_fires_and_notifies():
    closed, notifier = configure(book=[row("BTC", 45.0)])
    text = await main.check_position_take_profit_once()
    check("达到阈值会平仓", closed == ["BTC"], str(closed))
    check("发出一条通知", len(notifier.sent) == 1, str(notifier.sent))
    check("通知说明触发原因", text and "单仓止盈触发" in text and "≥ 钱包净值 3%" in text, str(text))


async def test_switch_off_does_nothing():
    closed, notifier = configure(enabled=False, book=[row("BTC", 999.0)])
    result = await main.check_position_take_profit_once()
    check("关闭时不平仓", closed == [] and result is None, str(closed))


async def test_stopped_keeps_positions():
    closed, _ = configure(stopped=True, book=[row("BTC", 999.0)])
    result = await main.check_position_take_profit_once()
    check("/stop 后不自动平仓", closed == [] and result is None, str(closed))


async def test_unfunded_wallet_is_skipped():
    closed, _ = configure(unfunded=True, book=[row("BTC", 999.0)])
    result = await main.check_position_take_profit_once()
    check("钱包无资金时不动手", closed == [] and result is None, str(closed))


async def test_unknown_equity_does_not_close():
    closed, _ = configure(equity=None, book=[row("BTC", 999.0)])
    result = await main.check_position_take_profit_once()
    check("净值读不到就不平", closed == [] and result is None, str(closed))


async def test_retry_window_blocks_repeat_attempts():
    closed, _ = configure(book=[row("BTC", 45.0)])
    await main.check_position_take_profit_once()
    await main.check_position_take_profit_once()
    check("重试窗口内不重复平仓", closed == ["BTC"], str(closed))


async def test_retry_window_expires():
    closed, _ = configure(book=[row("BTC", 45.0)])
    await main.check_position_take_profit_once()
    main._take_profit_retry_at["BTC"] = 0.0
    await main.check_position_take_profit_once()
    check("窗口过期后可以再试", closed == ["BTC", "BTC"], str(closed))


async def test_multiple_hits_close_in_profit_order():
    closed, notifier = configure(book=[row("ETH", 50.0), row("BTC", 400.0)])
    await main.check_position_take_profit_once()
    check("先平浮盈最大的", closed == ["BTC", "ETH"], str(closed))
    check("两条通知各自成条", len(notifier.sent) == 1 and notifier.sent[0].count("单仓止盈触发") == 2, str(notifier.sent))


async def test_handle_risk_toggles_without_restart():
    configure(enabled=False, book=[row("BTC", 45.0)])
    text = await main.handle_risk("on")
    check("/risk on 立即开启", main.settings.risk_management.position_take_profit_enabled and "已开启" in text, text)
    text = await main.handle_risk("off")
    check("/risk off 立即关闭", not main.settings.risk_management.position_take_profit_enabled and "已关闭" in text, text)
    text = await main.handle_risk("2.5")
    check("/risk 2.5 改阈值", main.settings.risk_management.position_take_profit_equity_pct == 2.5 and "2.5%" in text, text)
    text = await main.handle_risk("0")
    check("/risk 0 等于关闭", not main.settings.risk_management.position_take_profit_enabled, text)
    text = await main.handle_risk("abc")
    check("非法参数给用法", "用法" in text, text)
    text = await main.handle_risk("200")
    check("超范围被拒", "0 到 100" in text, text)



# --- visibility ---------------------------------------------------------------

def test_status_text_states_switch_and_threshold():
    cfg = main.settings.risk_management
    old = (cfg.position_take_profit_enabled, cfg.position_take_profit_equity_pct)
    try:
        cfg.position_take_profit_enabled = False
        cfg.position_take_profit_equity_pct = 3.0
        off = main.take_profit_status_text(50.0)
        check("关闭时写明已关闭并提示 /risk on", "已关闭" in off and "/risk on" in off, off)

        cfg.position_take_profit_enabled = True
        on = main.take_profit_status_text(50.0)
        check("开启时显示阈值金额", "已开启" in on and "$1.50" in on, on)

        unknown = main.take_profit_status_text(None)
        check("净值未知时说明不触发", "已开启" in unknown and "净值不可用" in unknown, unknown)
    finally:
        cfg.position_take_profit_enabled, cfg.position_take_profit_equity_pct = old


async def test_hourly_report_carries_take_profit_state():
    from telegram_bot.notifications import NotificationService

    class Capture(NotificationService):
        def __init__(self):
            self.chat_id = "test"
            self.enabled = True
            self.sent = []

        async def send_message(self, message, parse_mode="HTML"):
            self.sent.append(message)
            return True

    service = Capture()
    await service.send_hourly_report(
        trades_copied=0,
        account_pnl_usd=1.41,
        account_pnl_pct=3.01,
        open_positions=1,
        open_orders=0,
        target_wallet="0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac",
        copy_status="🟢 正在跟单",
        take_profit_status=main.take_profit_status_text(50.0),
    )
    message = service.sent[0]
    check("报告里有单仓止盈状态", "单仓止盈" in message, message)
    check("止盈行在挂单数之后", message.index("挂单数") < message.index("单仓止盈"), message)

    service.sent.clear()
    await service.send_hourly_report(
        trades_copied=0, account_pnl_usd=0.0, account_pnl_pct=0.0,
        open_positions=0, open_orders=0,
        target_wallet="0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac",
    )
    check("未传止盈状态时不留空行", "单仓止盈" not in service.sent[0] and "\n\n\n" not in service.sent[0], service.sent[0])


async def test_report_once_passes_take_profit_status():
    cfg = main.settings.risk_management
    old_cfg = (cfg.position_take_profit_enabled, cfg.position_take_profit_equity_pct)
    snapshot = (
        main.settings.simulated_trading, main.settings.target_wallet,
        main.is_stopped, main.simulated_balance, main.simulated_pnl,
        main.simulated_positions, main.monitor, main.client, main.notifier,
    )

    class Recorder:
        def __init__(self):
            self.kwargs = None

        async def send_hourly_report(self, **kwargs):
            self.kwargs = kwargs
            return True

    try:
        main.settings.simulated_trading = True
        main.settings.target_wallet = "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"
        main.is_stopped = False
        main.simulated_balance = 50.0
        main.simulated_pnl = 1.5
        main.simulated_positions = {}
        main.monitor = SimpleNamespace(current_state=SimpleNamespace(positions=[]))
        main.client = None
        recorder = Recorder()
        main.notifier = recorder
        cfg.position_take_profit_enabled = True
        cfg.position_take_profit_equity_pct = 3.0
        sent = await main.send_hourly_report_once()
        status = (recorder.kwargs or {}).get("take_profit_status", "")
        check("报告带上止盈开关与阈值", sent and "已开启" in status and "$1.50" in status, str(status))
    finally:
        cfg.position_take_profit_enabled, cfg.position_take_profit_equity_pct = old_cfg
        (
            main.settings.simulated_trading, main.settings.target_wallet,
            main.is_stopped, main.simulated_balance, main.simulated_pnl,
            main.simulated_positions, main.monitor, main.client, main.notifier,
        ) = snapshot


async def main_():
    test_threshold_scales_with_equity()
    test_switch_off_means_no_threshold()
    test_unknown_equity_never_fires()
    test_hit_at_and_above_threshold()
    test_below_threshold_is_quiet()
    test_loss_is_not_a_take_profit()
    test_short_profit_counts()
    test_ordered_by_profit()
    test_only_qualifying_positions()
    test_accepts_exchange_positions()
    test_flat_position_is_skipped()
    test_multiple_property()
    await test_fires_and_notifies()
    await test_switch_off_does_nothing()
    await test_stopped_keeps_positions()
    await test_unfunded_wallet_is_skipped()
    await test_unknown_equity_does_not_close()
    await test_retry_window_blocks_repeat_attempts()
    await test_retry_window_expires()
    await test_multiple_hits_close_in_profit_order()
    await test_handle_risk_toggles_without_restart()
    test_status_text_states_switch_and_threshold()
    await test_hourly_report_carries_take_profit_state()
    await test_report_once_passes_take_profit_status()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
