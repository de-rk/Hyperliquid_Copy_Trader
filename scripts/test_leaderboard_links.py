"""Checks that leaderboard addresses are actually openable.

The leaderboard used to print the address as plain <code> text, so the only way
to see what a ranked wallet traded was to copy 42 hex chars into /wallet. Two
things are pinned here: the address is an explorer link, and every row carries a
button that renders that address's account + fills without destroying the
leaderboard message (the page state has to survive).

Run:  .venv/bin/python scripts/test_leaderboard_links.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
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


async def main_():
    await test_returns_page_entries()
    await test_address_is_explorer_link()
    await test_address_is_lowercased()
    await test_bad_address_is_not_linkable()
    await test_page_offset_keeps_rank()
    await test_empty_board()
    await test_name_is_escaped()
    test_keyboard_has_one_button_per_row()
    test_callback_data_fits_telegram_limit()
    test_keyboard_without_entries()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
