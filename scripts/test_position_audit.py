"""Checks for the hourly target-vs-follower position audit.

The hourly report only counted the follower's own positions, so a wallet that
had silently drifted away from the target — wrong side, half the expected
size, or still holding something the target closed — looked perfectly healthy.
This suite pins the diff: direction first, then share drift against the equity
ratio, then whatever the follower is missing.

Run:  .venv/bin/python scripts/test_position_audit.py
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
from hyperliquid.models import Position, PositionSide  # noqa: E402
from telegram_bot.notifications import NotificationService  # noqa: E402

PASS = "✅"
FAIL = "❌"
results = []


def check(name: str, cond: bool, detail: str = ""):
    results.append((name, cond, detail))
    print(
        f"{PASS if cond else FAIL} {name}"
        + (f"  -- {detail}" if detail and not cond else "")
    )


def pos(symbol, side, size, price, pnl=0.0, mark=None):
    return Position(
        symbol=symbol,
        side=PositionSide.LONG if side == "LONG" else PositionSide.SHORT,
        size=size if side == "LONG" else -size,
        entry_price=price,
        current_price=price if mark is None else mark,
        leverage=10,
        unrealized_pnl=pnl,
    )


# Equity ratio 1:100 — the follower holds 1% of the target's account, so it
# should hold 1% of every target position.
TARGET_EQ = 100_000.0
FOLLOWER_EQ = 1_000.0


def audit(target, follower, target_eq=TARGET_EQ, follower_eq=FOLLOWER_EQ):
    return main.compare_holdings(target, follower, target_eq, follower_eq)


def test_matching_book_is_quiet():
    target = [pos("BTC", "LONG", 1.0, 50_000.0)]          # $50,000
    follower = [pos("BTC", "LONG", 0.01, 50_000.0)]       # $500 = 1%
    result = audit(target, follower)
    check("比例吻合时不报偏离", result["drift"] == [], str(result["drift"]))
    text = main.position_audit_text(result)
    check("一致时给一句结论", "✅ 持仓方向与比例都和目标一致" in text, text)
    check("标题带净值比", "净值比 1:100" in text, text)


def test_reverse_side_is_top_severity():
    target = [pos("ETH", "SHORT", 2.0, 3_000.0, pnl=240.0)]   # $6,000 short, +$240
    follower = [pos("ETH", "LONG", 0.05, 3_000.0)]            # $150 long
    result = audit(target, follower)
    check("反向进 reverse", len(result["reverse"]) == 1, str(result))
    check("反向不算缺仓", result["missing"] == [], str(result["missing"]))
    row = result["reverse"][0]
    check("反向记录双方方向", row["target_side"] == "SHORT" and row["side"] == "LONG", str(row))
    text = main.position_audit_text(result)
    check("文案点明对赌", "🚨 反向" in text and "与目标对赌" in text, text)
    check(
        "反向文案带目标方向与浮盈",
        "目标 SHORT $6,000 浮盈 +$240｜你 LONG $150" in text,
        text,
    )
    check("反向时不提缺仓", "缺仓" not in text, text)


def test_drift_uses_equity_ratio():
    target = [pos("xyz:SKHX", "SHORT", 1_000.0, 800.0)]   # $800,000
    # Expected follower notional at 1:100 is $8,000.
    over = audit(target, [pos("xyz:SKHX", "SHORT", 20.0, 800.0)])   # $16,000 = 2x
    check("超配 2 倍被标记", len(over["drift"]) == 1, str(over["drift"]))
    check("超配倍数正确", abs(over["drift"][0]["multiple"] - 2.0) < 1e-9,
          str(over["drift"][0]["multiple"]))

    under = audit(target, [pos("xyz:SKHX", "SHORT", 5.0, 800.0)])   # $4,000 = 0.5x
    check("低配 0.5 倍被标记", len(under["drift"]) == 1, str(under["drift"]))
    check("低配倍数正确", abs(under["drift"][0]["multiple"] - 0.5) < 1e-9,
          str(under["drift"][0]["multiple"]))

    inside = audit(target, [pos("xyz:SKHX", "SHORT", 12.0, 800.0)])  # 1.2x
    check("容差内不报", inside["drift"] == [], str(inside["drift"]))

    text = main.position_audit_text(under)
    check("偏离文案带应占与实占", "应占 1%" in text and "实占 0.5%" in text, text)
    check("偏离文案带倍数", "×0.50" in text, text)


def test_orphan_position_is_flagged():
    """Target closed; the follower still holds the symbol."""
    target = [pos("BTC", "LONG", 1.0, 50_000.0)]
    follower = [pos("BTC", "LONG", 0.01, 50_000.0), pos("SOL", "LONG", 5.0, 100.0)]
    result = audit(target, follower)
    check("多出来的仓位进 orphan", len(result["orphan"]) == 1, str(result))
    check("orphan 记录符号", result["orphan"][0]["symbol"] == "SOL", str(result["orphan"]))
    text = main.position_audit_text(result)
    check("文案提示目标已平", "🧹 目标已平" in text and "SOL" in text, text)
    check("orphan 不影响匹配判定", "一致" not in text, text)


def test_missing_rows_are_capped():
    target = [pos(f"S{i}", "LONG", 1.0, (10 - i) * 1_000.0) for i in range(5)]
    result = audit(target, [])
    check("全部缺仓", len(result["missing"]) == 5, str(len(result["missing"])))
    check("按名义额降序", result["missing"][0]["symbol"] == "S0",
          str([row["symbol"] for row in result["missing"]]))
    text = main.position_audit_text(result)
    check("只点名前三个", text.count("ℹ️ 缺仓") == 3, text)
    check("剩余折成计数", "…另有 2 个目标仓位未持有" in text, text)


def test_drift_rows_are_capped():
    target = [pos(f"D{i}", "LONG", 1.0, (10 - i) * 1_000.0) for i in range(5)]
    follower = [pos(f"D{i}", "LONG", 1.0, (10 - i) * 1_000.0) for i in range(5)]
    result = audit(target, follower)
    check("全部超配", len(result["drift"]) == 5, str(len(result["drift"])))
    text = main.position_audit_text(result)
    check("偏离也只列三个", text.count("⚠️ 偏离") == 3, text)
    check("偏离剩余折成计数", "…另有 2 个仓位偏离" in text, text)


def test_unknown_equity_skips_share_comparison():
    target = [pos("BTC", "LONG", 1.0, 50_000.0)]
    follower = [pos("BTC", "LONG", 0.01, 50_000.0)]
    for label, result in (
        ("目标净值缺失", audit(target, follower, target_eq=None)),
        ("本机净值缺失", audit(target, follower, follower_eq=None)),
        ("目标净值为零", audit(target, follower, target_eq=0.0)),
    ):
        check(f"{label}时不判偏离", result["drift"] == [] and result["expected"] is None, str(result))
        check(f"{label}时仍能报方向", len(result["missing"]) == 0, str(result))

    text = main.position_audit_text(audit(target, follower, target_eq=None))
    check("没有净值比时不显示比例", "净值比" not in text, text)


def test_simulated_book_uses_entry_price():
    target = [pos("BTC", "LONG", 1.0, 50_000.0)]
    simulated = {
        "BTC": {"side": "long", "size": 0.01, "entry_price": 50_000.0},
    }
    result = audit(target, simulated)
    check("模拟持仓也能对照", result["drift"] == [] and result["missing"] == [], str(result))
    check("模拟持仓计入本机数量", result["follower_count"] == 1, str(result["follower_count"]))

    simulated_short = {"BTC": {"size": -0.01, "entry_price": 50_000.0}}
    result = audit(target, simulated_short)
    check("模拟仓位能从符号推出方向", len(result["reverse"]) == 1, str(result))


def test_target_pnl_is_reported():
    """The audit has to say how the target's own book is doing.

    "Missing xyz:SKHX" is a different problem depending on whether that position
    is up $48k or down $48k for the target — the first is unearned profit the
    copy skipped, the second is a loss the copy dodged.
    """
    target = [
        pos("BTC", "LONG", 1.0, 50_000.0, pnl=1_200.0),
        pos("xyz:SKHX", "SHORT", 1_000.0, 800.0, pnl=-48_213.0),
    ]
    result = audit(target, [])
    check(
        "汇总目标浮盈",
        abs(result["target_pnl_total"] - (1_200.0 - 48_213.0)) < 1e-6,
        str(result["target_pnl_total"]),
    )
    check(
        "统计盈亏仓数",
        result["target_winners"] == 1 and result["target_losers"] == 1,
        str((result["target_winners"], result["target_losers"])),
    )

    text = main.position_audit_text(result)
    check("汇总行给出合计", "🎯 目标持仓浮盈：<b>-$47,013</b>" in text, text)
    check("汇总行给出占净值比", "占目标净值 -47.01%" in text, text)
    check("汇总行给出盈亏仓数", "1 盈 1 亏" in text, text)
    check(
        "缺仓行带该仓浮盈",
        "SHORT $800,000 浮盈 -$48,213（目标有、你没有）" in text,
        text,
    )
    check("盈利仓显示正号", "LONG $50,000 浮盈 +$1,200" in text, text)
    check("浮盈在结论行之前", text.index("目标持仓浮盈") < text.index("缺仓"), text)

    no_equity = main.position_audit_text(audit(target, [], target_eq=None))
    check("净值未知时不编造占比", "占目标净值" not in no_equity, no_equity)
    check("净值未知时仍给合计", "🎯 目标持仓浮盈：<b>-$47,013</b>" in no_equity, no_equity)

    empty = main.position_audit_text(audit([], []))
    check("目标空仓时不打印浮盈行", "目标持仓浮盈" not in empty, empty)
    check("目标空仓时仍给结论", "✅" in empty, empty)

    # Simulated follower books carry no pnl key; the target still does.
    sim_text = main.position_audit_text(
        audit([pos("BTC", "LONG", 1.0, 50_000.0, pnl=900.0)], {"BTC": {"side": "LONG", "size": 0.01, "entry_price": 50_000.0}})
    )
    check("模拟账户也能看到目标浮盈", "+$900" in sim_text, sim_text)
    check("比例吻合时仍给结论", "✅ 持仓方向与比例都和目标一致" in sim_text, sim_text)


class FreshClient:
    """Answers the target book the way the exchange would, right now."""

    def __init__(self, positions, fail=False):
        self.positions = positions
        self.fail = fail
        self.calls = 0

    async def get_user_state(self, address, dex=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("info api down")
        return SimpleNamespace(positions=list(self.positions))


async def test_audit_reads_the_target_fresh():
    """Two consecutive hourly reports were identical because nothing moved.

    ``monitor.current_state`` only refreshes when the target trades, so the
    PnL in the audit was frozen at the target's last action while equity
    (read fresh) kept changing: 1:13884 became 1:13825 and +$41,684 stayed
    +$41,684. The audit must read the exchange, not the event cache.
    """
    stale = [pos("xyz:SKHX", "SHORT", 1_000.0, 800.0, pnl=41_684.0)]
    fresh = [pos("xyz:SKHX", "SHORT", 1_000.0, 925.0, pnl=71_300.0)]
    main.settings.target_wallet = "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"
    main.client = FreshClient(fresh)
    main.monitor = SimpleNamespace(current_state=SimpleNamespace(positions=stale))

    positions = await main.read_target_positions()
    check("取的是交易所实时状态", positions[0].unrealized_pnl == 71_300.0, str(positions[0].unrealized_pnl))
    check("实时状态覆盖缓存价格", positions[0].current_price == 925.0, str(positions[0].current_price))
    check("只查一次", main.client.calls == 1, str(main.client.calls))

    main.client = FreshClient(fresh, fail=True)
    positions = await main.read_target_positions()
    check("实时读取失败时回退缓存", positions[0].unrealized_pnl == 41_684.0, str(positions[0].unrealized_pnl))

    main.client = FreshClient([])
    main.client.get_user_state = lambda address, dex=None: _none()
    main.monitor = SimpleNamespace(current_state=None)
    check("读不到也没有缓存时返回 None", await main.read_target_positions() is None, "")

    main.client = FreshClient(fresh)
    main.monitor = None
    positions = await main.read_target_positions()
    check("没有监控器也能出对照", positions[0].unrealized_pnl == 71_300.0, str(positions))


async def _none():
    return None


class ReportClient(FreshClient):
    """Target book plus target equity, the two reads the hourly report makes."""

    def __init__(self, positions, equity):
        super().__init__(positions)
        self.equity = equity

    async def get_portfolio_account_value(self, address):
        return self.equity


async def test_hourly_report_uses_the_fresh_target_pnl():
    """Two identical hourly reports are the symptom this guards against.

    The cached snapshot repeats yesterday's marks; the report must print the
    exchange's number and must not print the stale one anywhere.
    """
    stale = [pos("xyz:SKHX", "SHORT", 1_000.0, 800.0, pnl=41_684.0)]
    fresh = [pos("xyz:SKHX", "SHORT", 1_000.0, 925.0, pnl=71_300.0)]
    main.settings.simulated_trading = True
    main.settings.target_wallet = "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"
    main.is_stopped = False
    main.simulated_balance = 85.6
    main.simulated_pnl = 0.0
    main.simulated_positions = {}
    main.trades_copied_count = 0
    main.monitor = SimpleNamespace(current_state=SimpleNamespace(positions=stale))
    main.client = ReportClient(fresh, equity=1_187_000.0)
    main.notifier = CaptureService()

    try:
        sent = await main.send_hourly_report_once()
        check("报告发出去了", sent and len(main.notifier.sent) == 1, str(main.notifier.sent))
        message = main.notifier.sent[0]
        check("报告用的是实时浮盈", "浮盈 +$71,300" in message, message)
        check("历史浮盈没有残留", "$41,684" not in message, message)
        check("名义额按实时价重算", "$925,000" in message, message)

        main.notifier.sent.clear()
        main.monitor = SimpleNamespace(current_state=None)
        sent = await main.send_hourly_report_once()
        check("监控未就绪时不发报", sent is False and main.notifier.sent == [], str(main.notifier.sent))
    finally:
        main.settings.simulated_trading = False


def test_symbols_are_html_escaped():
    target = [pos("A<B", "LONG", 1.0, 1_000.0)]
    text = main.position_audit_text(audit(target, []))
    check("符号经过转义", "A&lt;B" in text and "A<B" not in text, text)


class CaptureService(NotificationService):
    """NotificationService with the network call swapped for a list."""

    def __init__(self):
        self.chat_id = "test"
        self.enabled = True
        self.sent = []

    async def send_message(self, message: str, parse_mode: str = "HTML") -> bool:
        self.sent.append(message)
        return True


async def test_hourly_report_embeds_the_audit():
    service = CaptureService()
    audit_text = main.position_audit_text(
        audit(
            [pos("BTC", "LONG", 1.0, 50_000.0)],
            [pos("BTC", "SHORT", 0.01, 50_000.0)],
        )
    )
    await service.send_hourly_report(
        trades_copied=3,
        account_pnl_usd=-12.5,
        account_pnl_pct=-0.4,
        open_positions=1,
        open_orders=0,
        target_wallet="0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac",
        copy_status="🟢 正在跟单",
        position_audit=audit_text,
    )
    message = service.sent[0]
    check("报告包含持仓对照", "持仓对照" in message, message)
    check("报告包含反向警告", "🚨 反向" in message, message)
    check("对照在报告时间之前", message.index("持仓对照") < message.index("报告时间"), message)
    check("对照与时间之间有空行", "）\n\n🕐" in message, message.replace("\n", "\\n"))

    service.sent.clear()
    await service.send_hourly_report(
        trades_copied=0,
        account_pnl_usd=0.0,
        account_pnl_pct=0.0,
        open_positions=0,
        open_orders=0,
        target_wallet="0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac",
    )
    message = service.sent[0]
    check("没有对照时不留下空段", "持仓对照" not in message and "\n\n\n" not in message, message)
    check("旧字段仍然渲染", "已复制成交：</b>0" in message, message)


async def main_():
    test_matching_book_is_quiet()
    test_reverse_side_is_top_severity()
    test_drift_uses_equity_ratio()
    test_orphan_position_is_flagged()
    test_missing_rows_are_capped()
    test_drift_rows_are_capped()
    test_unknown_equity_skips_share_comparison()
    test_simulated_book_uses_entry_price()
    test_target_pnl_is_reported()
    await test_audit_reads_the_target_fresh()
    await test_hourly_report_uses_the_fresh_target_pnl()
    test_symbols_are_html_escaped()
    await test_hourly_report_embeds_the_audit()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
