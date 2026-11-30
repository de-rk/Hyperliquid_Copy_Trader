"""Checks the leaderboard as one object: a ranked button carrying its numbers.

The board used to be two lists — 20 lines of address text, then a keyboard of
bare addresses underneath — so reading a row and acting on it meant matching two
representations by rank. Now the button *is* the row: ``1. 0xabda…2311
+614%·+$61.8K``. This suite pins that shape, the ROI units, the dust filter and
the dump cache.

ROI is pinned because it was silently divided by 100: the stats endpoint sends a
fraction (0.0446) and it was formatted as if it were already a percentage, so a
+4.46% week printed as +0.04%. The deposit question is settled by the exchange's
own definition — pnl / average equity in the window — which a deposit can only
dilute, never inflate.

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
    return [
        {"address": address, "name": name, "pnl": pnl, "roi": roi, "equity": equity}
        for address, name, pnl, roi, equity in items
    ]


async def board(rows_in, page=0, sort_by="pnl"):
    original = main.client
    main.client = StubClient(rows_in)
    try:
        return await main.get_leaderboard("week", sort_by, page)
    finally:
        main.client = original


def labels(keyboard):
    return [button.text for row in keyboard.inline_keyboard for button in row]


async def test_one_entry_per_row():
    text, pages, entries = await board(rows((A1, "whale", 1000.0, 12.5, 8000.0), (A2, "", 500.0, 8.0, 6000.0)))
    check("返回三元素契约", pages == 1 and len(entries) == 2, f"{pages} {entries}")
    check("条目带排名与地址", entries[0][0] == 1 and entries[0][1] == "whale" and entries[0][2] == A1, str(entries))
    check("无名字的条目标签为空", entries[1][1] == "", str(entries))


async def test_body_is_just_a_header():
    """No second copy of the list: the rows live in the buttons only."""
    text, _, _ = await board(rows((A1, "", 1234.5, 2.5, 50000.0)))
    check("正文不重复地址", A1 not in text, text)
    check("正文不重复收益数字", "1,234.50" not in text, text)
    check("正文保留周期与页码", "周期：7D" in text and "第 1/1 页" in text, text)
    check("正文说明按钮含义", "点下方编号" in text, text)


async def test_button_carries_rank_identity_and_numbers():
    rows_in = rows((A1, "", 61_840.60, 614.34, 76_850.0), (A2, "hungry cat", 89_019.72, 259.39, 123_340.0))
    _, pages, entries = await board(rows_in, sort_by="roi")
    keyboard = TelegramBot._leaderboard_keyboard("week", "roi", 0, pages, entries)
    view = [b for row in keyboard.inline_keyboard for b in row if b.callback_data.startswith("leaderboard:view:")]
    texts = [t for t in labels(keyboard) if "…" in t or "hungry" in t]
    check("无名行用短地址", texts[0] == "1. 0x62f8…e7ac +614%·+$61.8K", texts[0])
    check("有名字行显示名字", texts[1] == "2. hungry cat +259%·+$89.0K", texts[1])
    check("按钮仍回传完整地址", view[0].callback_data == f"leaderboard:view:{A1}", view[0].callback_data)
    check("按钮文字不超过单列宽度", max(len(t) for t in texts) <= 34, str(max(len(t) for t in texts)))


async def test_sort_key_comes_first():
    rows_in = rows((A1, "", 61_840.60, 614.34, 76_850.0))
    _, pages, entries = await board(rows_in, sort_by="pnl")
    keyboard = TelegramBot._leaderboard_keyboard("week", "pnl", 0, pages, entries)
    text = [t for t in labels(keyboard) if t.startswith("1.")][0]
    check("按收益额排序时收益额在前", text == "1. 0x62f8…e7ac +$61.8K·+614%", text)


async def test_address_is_lowercased():
    text, _, entries = await board(rows((A1.upper().replace("0X", "0x"), "whale", 1.0, 1.0, 1.0)))
    check("地址统一小写", entries[0][2] == A1, str(entries))


async def test_bad_address_is_reported_not_dropped():
    text, _, entries = await board(rows((BAD, "ghost", 1000.0, 1.0, 1.0)))
    check("无地址行被点名", "以下排名没给出可用地址" in text and "1. ghost" in text, text)
    check("无地址行不进按钮列表", entries == [], str(entries))


async def test_page_offset_keeps_rank():
    many = rows(*[(f"0x{index:040x}", f"w{index}", 1000.0 - index, 1.0, 1.0) for index in range(1, 26)])
    text, pages, entries = await board(many, page=1)
    check("第二页共三页", pages == 3, str(pages))
    check("排名接续上一页", entries[0][0] == 11 and len(entries) == 10, str(entries[:2]))
    check("标题标注页码", "第 2/3 页" in text, text)


async def test_empty_board():
    text, pages, entries = await board([])
    check("空数据返回零页", pages == 0 and entries == [], f"{pages} {entries}")
    check("空数据有提示", "暂无数据" in text, text)


async def test_button_text_is_plain_not_html():
    """Button labels never parse HTML, so a name with angle brackets is safe."""
    _, pages, entries = await board(rows((A1, "<b>hack", 1.0, 1.0, 1.0)))
    keyboard = TelegramBot._leaderboard_keyboard("week", "pnl", 0, pages, entries)
    text = [t for t in labels(keyboard) if t.startswith("1.")][0]
    check("名字原样进按钮", text.startswith("1. <b>hack "), text)


def test_keyboard_layout():
    entries = [(1, "whale", A1, "+10%·+$1.0K"), (2, "", A2, "+5%·+$0.5K")]
    keyboard = TelegramBot._leaderboard_keyboard("week", "pnl", 0, 3, entries)
    rows_data = keyboard.inline_keyboard
    check("三个周期选择行", len(rows_data) >= 3 and rows_data[0][0].callback_data == "leaderboard:day:pnl:0", str(rows_data[0]))
    check("每名一行按钮", len([b for row in rows_data for b in row if b.callback_data.startswith("leaderboard:view:")]) == 2, "")
    check("分页行在最后", rows_data[-1][0].text == "第 1/3 页", str(rows_data[-1]))


def test_callback_data_fits_telegram_limit():
    keyboard = TelegramBot._leaderboard_keyboard("week", "pnl", 0, 3, [(1, "whale", A1, "+1%·+$1K")])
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


async def test_roi_button_formats():
    check("三位数收益率不带小数", main._button_roi_pct(614.34) == "+614%", main._button_roi_pct(614.34))
    check("两位数保留一位", main._button_roi_pct(12.537) == "+12.5%", main._button_roi_pct(12.537))
    check("个位数保留两位", main._button_roi_pct(4.4602) == "+4.46%", main._button_roi_pct(4.4602))
    check("超过上限标下限", main._button_roi_pct(5327.3) == ">+1000%", main._button_roi_pct(5327.3))
    check("爆仓封顶 -100%", main._button_roi_pct(-100.0) == "-100%", main._button_roi_pct(-100.0))
    check("缺数据不编造", main._button_roi_pct(None) == "—", main._button_roi_pct(None))


async def test_deposit_cannot_manufacture_return():
    """A deposit enlarges the denominator, so the same pnl yields a smaller ROI."""
    before = await normalize([dump(10_000.0, 0.50, 20_000.0)])       # +50% on a 20k base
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


async def main_():
    await test_one_entry_per_row()
    await test_body_is_just_a_header()
    await test_button_carries_rank_identity_and_numbers()
    await test_sort_key_comes_first()
    await test_address_is_lowercased()
    await test_bad_address_is_reported_not_dropped()
    await test_page_offset_keeps_rank()
    await test_empty_board()
    await test_button_text_is_plain_not_html()
    test_keyboard_layout()
    test_callback_data_fits_telegram_limit()
    test_keyboard_without_entries()
    await test_roi_is_percentage_not_fraction()
    await test_roi_button_formats()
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
