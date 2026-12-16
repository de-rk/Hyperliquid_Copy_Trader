"""Checks that a copied-fill miss can be told apart from a dead fill feed.

The hourly report used to show "已复制成交：0" next to "正在跟单" with nothing
else, so three days of skipped target fills looked identical to the target not
trading (or to the WebSocket never delivering another fill). These tests pin the
liveness block shown in /status and in the hourly report: how many target fills
arrived, when the last one was, when a copy last succeeded, and why the newest
one was not copied.

Run:  .venv/bin/python scripts/test_copy_activity.py
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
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


def reset_activity():
    main.target_fills_seen = 0
    main.last_target_fill_at = None
    main.last_target_fill_desc = ""
    main.last_copy_skip = None
    main.last_copy_success_at = None


class CaptureService(NotificationService):
    def __init__(self):
        self.chat_id = "test"
        self.enabled = True
        self.sent = []

    async def send_message(self, message: str, parse_mode: str = "HTML") -> bool:
        self.sent.append(message)
        return True


class ReportClient:
    def __init__(self, positions=()):
        self.positions = list(positions)

    async def get_portfolio_account_value(self, address):
        return 785_000.0

    async def get_user_state(self, address, dex=None):
        return SimpleNamespace(positions=list(self.positions))


def test_no_fills_says_so():
    reset_activity()
    text = main.copy_activity_text()
    check("没有成交时明说一笔都没收到", "自启动以来一笔都没收到" in text, text)
    check("没有成交时不编造未复制", "未复制" not in text and "复制成功" not in text, text)


def test_fill_without_skip():
    reset_activity()
    main._record_target_fill("xyz:SKHX", "Close Short", 30.031)
    text = main.copy_activity_text()
    check("报出收到的成交笔数", "收到 1 笔" in text, text)
    check("报出最近一笔的方向/数量/币种", "Close Short 30.03 xyz:SKHX" in text, text)
    check("只有成交没有跳过时不打印未复制", "未复制" not in text, text)


def test_skip_shown_when_newer_than_success():
    reset_activity()
    main._record_target_fill("xyz:SKHX", "Close Short", 30.0)
    main.last_copy_success_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    main._record_copy_skip(
        "xyz:SKHX",
        "Close Short",
        "没有匹配的跟随仓位",
        "Follower position is absent or side is None; reduce-only close skipped",
        "成交跟单",
    )
    text = main.copy_activity_text()
    check("最近成功时间可见", "最近复制成功：</b>5 分钟前" in text, text)
    check("未复制分类可见", "最近未复制" in text and "没有匹配的跟随仓位" in text, text)
    check("未复制目标仓位可见", "xyz:SKHX Close Short" in text, text)
    check("未复制原因可见", "reduce-only close skipped" in text, text)
    check("成交跟单阶段不重复标阶段", "（成交跟单）" not in text, text)


def test_success_after_skip_hides_skip():
    reset_activity()
    main._record_target_fill("BTC", "Open Long", 0.01)
    main._record_copy_skip("BTC", "Open Long", "保证金不足", "no margin", "成交跟单")
    main._record_copy_success()
    text = main.copy_activity_text()
    check("成功之后的旧跳过不再展示", "未复制" not in text, text)
    check("成功时间标记刚刚", "最近复制成功：</b>刚刚" in text, text)
    check("成交笔数仍然保留", "收到 1 笔" in text, text)


def test_other_stage_is_labeled():
    reset_activity()
    main._record_target_fill("ETH", "Open Long", 1.0)
    main._record_copy_skip("ETH", "Open Long", "挂单镜像失败", "order rejected", "挂单跟单")
    text = main.copy_activity_text()
    check("非成交阶段标出阶段名", "（挂单跟单）" in text, text)


def test_description_is_html_escaped():
    reset_activity()
    main._record_target_fill("<b>X&Y", "Open <Long>", 2.0)
    text = main.copy_activity_text()
    check("币种与方向经过转义", "&lt;b&gt;X&amp;Y" in text and "<b>X&Y" not in text, text)


async def test_notify_copy_failure_records_skip():
    reset_activity()
    main.notifier = None
    await main._notify_copy_failure(
        symbol="xyz:SKHX",
        direction="Close Short",
        target_size=30.0,
        follower_size=0.0,
        price=839.0,
        category="没有匹配的跟随仓位",
        reason="Follower position is absent or side is None; reduce-only close skipped",
        fill_id="9001",
    )
    skip = main.last_copy_skip
    check("跳过被记录到活动状态", bool(skip) and skip["category"] == "没有匹配的跟随仓位", str(skip))
    check("记录带币种方向与阶段",
          skip and skip["symbol"] == "xyz:SKHX" and skip["direction"] == "Close Short"
          and skip["stage"] == "成交跟单", str(skip))


async def test_hourly_report_carries_activity():
    reset_activity()
    main._record_target_fill("xyz:SKHX", "Close Short", 30.0)
    main._record_copy_skip(
        "xyz:SKHX", "Close Short", "没有匹配的跟随仓位", "reduce-only close skipped", "成交跟单"
    )
    service = CaptureService()
    await service.send_hourly_report(
        trades_copied=0,
        account_pnl_usd=0.0,
        account_pnl_pct=0.0,
        open_positions=0,
        open_orders=0,
        target_wallet="0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac",
        copy_status="🟢 正在跟单",
        position_audit="🔍 <b>持仓对照</b>\nℹ️ 缺仓：xyz:SKHX",
        copy_activity=main.copy_activity_text(),
    )
    message = service.sent[0]
    check("报告包含目标成交动态", "目标成交" in message and "收到 1 笔" in message, message)
    check("报告包含未复制原因", "最近未复制" in message and "没有匹配的跟随仓位" in message, message)
    check("动态在持仓对照之前", message.index("目标成交") < message.index("持仓对照"), message)
    check("对照仍在报告时间之前", message.index("持仓对照") < message.index("报告时间"), message)


async def test_hourly_report_once_uses_activity():
    reset_activity()
    main._record_target_fill("xyz:SKHX", "Close Short", 30.0)
    main.settings.simulated_trading = True
    main.settings.target_wallet = "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"
    main.is_stopped = False
    main.simulated_balance = 47.36
    main.simulated_pnl = 0.0
    main.simulated_positions = {}
    main.monitor = SimpleNamespace(current_state=SimpleNamespace(positions=[]))
    main.client = ReportClient()
    main.notifier = CaptureService()
    try:
        sent = await main.send_hourly_report_once()
        message = main.notifier.sent[0] if main.notifier.sent else ""
        check("发报成功且包含活动块", sent and "收到 1 笔" in message, message)
        check("活动块在统计与对照之间",
              message.index("已复制成交") < message.index("目标成交") < message.index("持仓对照"), message)
    finally:
        main.settings.simulated_trading = False


async def test_status_shows_activity():
    reset_activity()
    main._record_target_fill("xyz:SKHX", "Close Short", 30.0)
    main._record_copy_skip(
        "xyz:SKHX", "Close Short", "没有匹配的跟随仓位", "reduce-only close skipped", "成交跟单"
    )
    main.settings.simulated_trading = True
    main.settings.target_wallet = "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"
    main.simulated_balance = 47.36
    main.simulated_pnl = 0.0
    main.simulated_positions = {}
    main.is_stopped = False
    main.is_paused = False
    main.wallet_unfunded = False
    main.bot_start_time = datetime.now(main.SHANGHAI_TZ)
    try:
        text = await main.get_status()
        check("/status 包含成交动态", "目标成交" in text and "收到 1 笔" in text, text)
        check("/status 包含未复制原因", "没有匹配的跟随仓位" in text, text)
    finally:
        main.settings.simulated_trading = False


async def main_():
    test_no_fills_says_so()
    test_fill_without_skip()
    test_skip_shown_when_newer_than_success()
    test_success_after_skip_hides_skip()
    test_other_stage_is_labeled()
    test_description_is_html_escaped()
    await test_notify_copy_failure_records_skip()
    await test_hourly_report_carries_activity()
    await test_hourly_report_once_uses_activity()
    await test_status_shows_activity()
    reset_activity()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
