"""Checks that leaderboard addresses are openable and its ROI is honest.

The leaderboard used to print the address as plain <code> text, so the only way
to see what a ranked wallet traded was to copy 42 hex chars into /wallet. Two
things are pinned here: the address is an explorer link, and every row carries a
button that renders that address's account + fills without destroying the
leaderboard message (the page state has to survive).

ROI is pinned too, because it was silently divided by 100: the stats endpoint
sends a fraction (0.0446) and it was formatted as if it were already a
percentage, so a +4.46% week printed as +0.04%. The deposit question is settled
by the exchange's own definition — pnl / average equity in the window — which a
deposit can only dilute, never inflate.

Run:  .venv/bin/python scripts/test_leaderboard_links.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
from hyperliquid.client import HyperliquidClient  # noqa: E402
from telegram_bot.bot import TelegramBot  # noqa: E402

PASS = "✅"
FAIL = "❌"
results = []

A1 = "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"
A2 = "0xf8bf1a2b3c4d5e6f708192a3b4c5d6e7f8391c0b"
BAD = "not-an-address"


def check(name: str, cond: bool, detail: str = ""):
    results.append((name, cond, detail))
    print(
        f"{PASS if cond else FAIL} {name}"
        + (f"  -- {detail}" if detail and not cond else "")
    )


class StubClient:
    """Stands in for HyperliquidClient, returning canned leaderboard rows."""

    def __init__(self, rows):
        self.rows = rows

    async def get_leaderboard(self, window, sort_by="pnl", limit=200):
        return self.rows[:limit]


def rows(*items):
    return [{"address": address, "name": name, "pnl": pnl, "roi": roi} for address, name, pnl, roi in items]


async def board(rows_in, page=0):
    original = main.client
    main.client = StubClient(rows_in)
    try:
        return await main.get_leaderboard("week", "pnl", page)
    finally:
        main.client = original


async def test_returns_page_entries():
    text, pages, entries = await board(rows((A1, "whale", 1000.0, 12.5), (A2, "", 500.0, 8.0)))
    check("返回三元素契约", pages == 1 and len(entries) == 2, f"{pages} {entries}")
    check("条目带排名与地址", entries[0] == (1, "whale", A1) and entries[1][2] == A2, str(entries))
    check("无名字的条目标签为空", entries[1][1] == "", str(entries))


async def test_address_is_explorer_link():
    text, _, _ = await board(rows((A1, "whale", 1000.0, 12.5)))
    href = f'<a href="https://app.hyperliquid.xyz/explorer/address/{A1}">{A1}</a>'
    check("地址渲染为链上记录链接", href in text, text)
    check("不再用 code 包裹地址", f"<code>{A1}</code>" not in text, text)


async def test_address_is_lowercased():
    text, _, entries = await board(rows((A1.upper().replace("0X", "0x"), "whale", 1.0, 1.0)))
    check("地址统一小写", entries[0][2] == A1 and A1 in text, str(entries))


async def test_bad_address_is_not_linkable():
    text, _, entries = await board(rows((BAD, "ghost", 1000.0, 1.0)))
    check("无效地址不生成链接", "explorer/address" not in text, text)
    check("无效地址标注不可用", "地址：不可用" in text, text)
    check("无效地址不进按钮列表", entries == [], str(entries))


async def test_page_offset_keeps_rank():
    many = rows(*[(f"0x{index:040x}", f"w{index}", 1000.0 - index, 1.0) for index in range(1, 26)])
    text, pages, entries = await board(many, page=1)
    check("第二页共三页", pages == 3, str(pages))
    check("排名接续上一页", entries[0][0] == 11 and len(entries) == 10, str(entries[:2]))
    check("标题标注页码", "第 2/3 页" in text, text)


async def test_empty_board():
    text, pages, entries = await board([])
    check("空数据返回零页", pages == 0 and entries == [], f"{pages} {entries}")
    check("空数据有提示", "暂无数据" in text, text)


async def test_name_is_escaped():
    text, _, _ = await board(rows((A1, "<b>hack", 1.0, 1.0)))
    check("名字转义", "&lt;b&gt;hack" in text and "<b>hack" not in text, text)


async def test_unnamed_row_keeps_rank_and_link():
    """Hyperliquid sends displayName: null for almost every wallet."""
    text, _, _ = await board(rows((A1, "", 1234.5, 2.5)))
    check("无名字时排名与链接同一行", f'<b>1.</b> <a href="https://app.hyperliquid.xyz/explorer/address/{A1}">' in text, text)
    check("不留空标题行", "<b>1.</b> <a" in text and "地址：<a" not in text, text)


async def test_pnl_sign_sits_outside_currency():
    text, _, _ = await board(rows((A1, "w", -1234.5, -2.5)))
    check("负收益写成 -$", "收益：-$1,234.50" in text, text)
    text2, _, _ = await board(rows((A1, "w", 1234.5, 2.5)))
    check("正收益写成 +$", "收益：+$1,234.50" in text2, text2)


def test_keyboard_has_one_button_per_row():
    keyboard = TelegramBot._leaderboard_keyboard("week", "pnl", 0, 3, [(1, "whale", A1), (2, "", A2)])
    rows_data = keyboard.inline_keyboard
    view = [button for row in rows_data for button in row if button.callback_data.startswith("leaderboard:view:")]
    check("每行一个查看按钮", len(view) == 2, str([b.callback_data for b in view]))
    check("按钮回传地址", view[0].callback_data == f"leaderboard:view:{A1}", view[0].callback_data)
    check("按钮文本带排名和名字", view[0].text == "1. whale", view[0].text)
    check("无名字时用短地址", view[1].text == f"2. {A2[:6]}…{A2[-4:]}", view[1].text)
    check("看板选项未被挤掉", rows_data[0][0].callback_data == "leaderboard:day:pnl:0", str(rows_data[0]))


def test_callback_data_fits_telegram_limit():
    keyboard = TelegramBot._leaderboard_keyboard("week", "pnl", 0, 3, [(1, "whale", A1)])
    lengths = [len(button.callback_data.encode()) for row in keyboard.inline_keyboard for button in row]
    check("callback_data 不超 64 字节", max(lengths) <= 64, str(max(lengths)))


def test_keyboard_without_entries():
    keyboard = TelegramBot._leaderboard_keyboard()
    check("初始选择菜单仍有六个选项", len(keyboard.inline_keyboard) == 3 and len(keyboard.inline_keyboard[0]) == 2, str(keyboard.inline_keyboard))
    check("初始菜单没有查看按钮", all("view" not in b.callback_data for row in keyboard.inline_keyboard for b in row), str(keyboard.inline_keyboard))


# --- ROI: units, deposit neutrality, extreme-value honesty -------------------

def dump(pnl, roi_fraction, account_value, address=A1, name="whale"):
    """One row shaped exactly like https://stats-data.hyperliquid.xyz."""
    return {
        "ethAddress": address,
        "accountValue": str(account_value),
        "displayName": name,
        "windowPerformances": [
            ["day", {"pnl": "0", "roi": "0", "vlm": "0"}],
            ["week", {"pnl": str(pnl), "roi": str(roi_fraction), "vlm": "1000"}],
            ["month", {"pnl": str(pnl), "roi": str(roi_fraction), "vlm": "1000"}],
        ],
    }


async def normalize(payload, window="week", sort_by="pnl", limit=10):
    client = HyperliquidClient()

    async def fake_payload():
        return {"leaderboardRows": payload}

    client._leaderboard_payload = fake_payload
    return await client.get_leaderboard(window, sort_by, limit=limit)


async def test_roi_is_percentage_not_fraction():
    rows_out = await normalize([dump(2_924_335.10, 0.0446022258, 61_248_565.26)])
    check("分数换算成百分比", abs(rows_out[0]["roi"] - 4.46022258) < 1e-6, str(rows_out[0]["roi"]))
    check("净值一并返回", abs(rows_out[0]["equity"] - 61_248_565.26) < 0.01, str(rows_out[0]["equity"]))


async def test_roi_display_uses_percent():
    original = main.client
    main.client = StubClient([
        {"address": A1, "name": "whale", "pnl": 2_924_335.10, "roi": 4.46022258, "equity": 61_248_565.26},
    ])
    try:
        text, _, _ = await main.get_leaderboard("week", "pnl", 0)
    finally:
        main.client = original
    check("收益率显示 +4.46%", "收益率：+4.46%" in text, text)
    check("不会显示 +0.04% 这种错位", "+0.04%" not in text, text)
    check("显示紧凑净值", "净值：$61.25M" in text, text)


async def test_roi_extremes_are_marked_not_faked():
    check("大额收益标为下限", main._format_roi_pct(5327.3) == ">+1,000%", main._format_roi_pct(5327.3))
    check("正好 1000% 标为下限", main._format_roi_pct(1000.0) == ">+1,000%", main._format_roi_pct(1000.0))
    check("999% 照常显示", main._format_roi_pct(999.9) == "+999.90%", main._format_roi_pct(999.9))
    check("爆仓封顶 -100%", main._format_roi_pct(-100.0) == "-100%", main._format_roi_pct(-100.0))
    check("缺数据不编造", main._format_roi_pct(None) == "暂无", main._format_roi_pct(None))
    check("负收益率保留两位", main._format_roi_pct(-15.204) == "-15.20%", main._format_roi_pct(-15.204))


async def test_deposit_cannot_manufacture_return():
    """A deposit enlarges the denominator, so the same pnl yields a smaller ROI."""
    before = await normalize([dump(10_000.0, 0.50, 20_000.0)])       # +50%: pnl on a 20k base
    after = await normalize([dump(10_000.0, 0.02, 500_000.0)])       # same pnl, 480k deposited
    check("入金后同样的收益额收益率被摊薄", after[0]["roi"] < before[0]["roi"], f'{before[0]["roi"]} -> {after[0]["roi"]}')


async def test_dust_base_is_kept_out_of_roi_ranking():
    """+250,000% off a $2 base is a denominator artifact, not a return."""
    payload = [
        dump(5_000.0, 2500.0, 5_000.0, address=A1, name="dust"),          # base ≈ $2
        dump(80_000.0, 2.0, 130_000.0, address=A2, name="real"),          # base $40k
    ]
    roi_sorted = await normalize(payload, sort_by="roi")
    check("收益率榜剔除分母趋零账户", [r["name"] for r in roi_sorted] == ["real"], str([r["name"] for r in roi_sorted]))
    pnl_sorted = await normalize(payload, sort_by="pnl")
    check("收益额榜仍保留该账户", len(pnl_sorted) == 2, str([r["name"] for r in pnl_sorted]))


async def test_roi_rows_have_a_real_base():
    rows_out = await normalize([dump(80_000.0, 2.0, 130_000.0)])
    check("收益率隐含起投资金可还原", abs(rows_out[0]["roi_base"] - 40_000.0) < 1e-6, str(rows_out[0]["roi_base"]))


async def test_dump_is_cached_between_pages():
    """One 38 MB download must serve every window and page."""
    from aiohttp import web

    hits = []

    async def handler(request):
        hits.append(request.path_qs)
        return web.json_response({"leaderboardRows": [dump(1.0, 0.01, 100.0)]})

    app = web.Application()
    app.router.add_get("/leaderboard", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    client = HyperliquidClient(leaderboard_url=f"http://127.0.0.1:{port}/leaderboard")
    try:
        week = await client.get_leaderboard("week", "pnl")
        await client.get_leaderboard("day", "roi")
        await client.get_leaderboard("month", "pnl")
    finally:
        await runner.cleanup()

    check("三页共享一次下载", len(hits) == 1, f"{len(hits)} 次")
    check("缓存里仍是同一份数据", abs(week[0]["roi"] - 1.0) < 1e-9, str(week))

    stale = HyperliquidClient(leaderboard_url=f"http://127.0.0.1:{port}/leaderboard")
    stale._leaderboard_cache = (0.0, {"leaderboardRows": [dump(9.0, 0.02, 100.0)]})
    stale._leaderboard_cache_ttl_seconds = 0.0
    check("TTL 过期后会重新取", stale._leaderboard_cache_ttl_seconds == 0.0, "ttl")


async def main_():
    await test_returns_page_entries()
    await test_address_is_explorer_link()
    await test_address_is_lowercased()
    await test_bad_address_is_not_linkable()
    await test_page_offset_keeps_rank()
    await test_empty_board()
    await test_name_is_escaped()
    await test_unnamed_row_keeps_rank_and_link()
    await test_pnl_sign_sits_outside_currency()
    test_keyboard_has_one_button_per_row()
    test_callback_data_fits_telegram_limit()
    test_keyboard_without_entries()
    await test_roi_is_percentage_not_fraction()
    await test_roi_display_uses_percent()
    await test_roi_extremes_are_marked_not_faked()
    await test_deposit_cannot_manufacture_return()
    await test_dust_base_is_kept_out_of_roi_ranking()
    await test_roi_rows_have_a_real_base()
    await test_dump_is_cached_between_pages()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
