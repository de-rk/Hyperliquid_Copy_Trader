import asyncio
import html
import math
import os
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import re
from typing import Any, Optional
from zoneinfo import ZoneInfo
from loguru import logger
from config.settings import normalize_pnl_filter, settings
from utils.logger import setup_logger
from utils import copy_ledger
from utils.equity_flow import (
    LEDGER_ALERT_MIN_USD,
    EquitySnapshot,
    analyze_equity_flow,
    detect_ledger_flow,
    event_key,
    ledger_lines,
    summarize_ledger_updates,
)
from hyperliquid.client import LEADERBOARD_MIN_ROI_BASE_USD, HyperliquidClient
from hyperliquid.models import PositionSide, OrderSide
from copy_engine import WalletMonitor, TradeExecutor
from copy_engine.take_profit import select_take_profit, take_profit_threshold
from copy_engine.target_loss import load_loss_copy_state, save_loss_copy_state, target_loss_hits
from version import build_stamp

# Setup logging
setup_logger(settings.log_file, settings.log_level)

# Main-DEX perps reject any order whose value is below $10 ("MinTradeNtl").
# HIP-3 builder markets (``xyz:...`` and other prefixed symbols) accept
# sub-$10 orders and only bound an order by one size tick, so there the $10
# floor must not create a dead zone where small follower shares never trade.
HYPERLIQUID_MIN_ORDER_VALUE_USD = 10.0


async def min_order_notional(
    symbol: str, price: float, *, closing_whole_position: bool = False
) -> Optional[float]:
    """The smallest order value accepted for this market.

    Two limits can apply: the size must be a multiple of ``10^-szDecimals``,
    and on main-DEX perps the order value must reach $10 (``MinTradeNtl``).
    HIP-3 symbols (``perp_dex_for_symbol(symbol)`` non-empty) trade below $10,
    so they are only bound by one lot. A reduce-only order that closes the
    whole position is also only bound by one lot on every venue.

    ``None`` means the lot size could not be read; callers then send the order
    unchanged rather than inventing a limit.
    """
    getter = getattr(executor, "get_asset", None) if executor is not None else None
    if getter is None or price <= 0:
        return None
    try:
        asset = await getter(symbol)
    except Exception as exc:  # network blip / unknown symbol: never block on it
        logger.debug(f"Cannot read lot size for {symbol}: {exc}")
        return None
    if asset is None:
        return None
    lot_value = price * (10.0 ** -int(asset.sz_decimals))
    if closing_whole_position or perp_dex_for_symbol(symbol):
        return lot_value
    return max(lot_value, HYPERLIQUID_MIN_ORDER_VALUE_USD)


def cap_position_value(requested_value: float, *hard_limits: Optional[float]) -> float:
    """Cap a requested notional by the exchange limits and the position cap.

    ``None`` means "no cap" (``MAX_POSITION_SIZE=x``), so it is dropped instead
    of being treated as zero — the previous code compared against a float and
    made every position vanish as soon as the cap was unset.
    """
    limits = [requested_value]
    limits.extend(limit for limit in hard_limits if limit is not None)
    return min(limits)


def remaining_position_budget(existing_value: float = 0.0) -> Optional[float]:
    """Return the leftover per-position budget, or ``None`` when uncapped."""
    cap = settings.sizing.max_position_size
    if cap is None:
        return None
    return max(0.0, cap - existing_value)


def _format_limit(value: Optional[float]) -> str:
    return "unlimited" if value is None else f"${value:,.2f}"

# Initialize components
monitor: WalletMonitor = None
executor: TradeExecutor = None
client: HyperliquidClient = None
telegram_bot: Any = None
notifier: Any = None
target_switch_lock = asyncio.Lock()

# State tracking
is_paused = False
is_stopped = False
# Live mode started with a zero-equity follower wallet: copying is stopped and
# the account-touching commands are refused until /start sees real money.
wallet_unfunded = False
# When the pause started, so reports can say how long copying has been off.
paused_since: Optional[datetime] = None
# Set by /start to wake run_target_monitor out of its post-/stop wait, so a
# stopped bot can resume copying without restarting the container.
restart_requested = asyncio.Event()
trades_copied_count = 0
bot_start_time = None

# Copy-path liveness. "🟢 正在跟单" with zero copies for three days used to be
# indistinguishable from a dead fill feed, because copy-failure alerts are
# suppressed for the fill stage (logged only). These counters let the hourly
# report and /status say how many target fills actually arrived, what the last
# one was, and why the most recent one was not copied.
target_fills_seen = 0
last_target_fill_at: Optional[datetime] = None
last_target_fill_desc = ""
last_copy_skip: Optional[dict] = None
last_copy_success_at: Optional[datetime] = None

# Simulated account tracking
simulated_balance = 0.0
simulated_positions = {}  # symbol -> {'size': float, 'entry_price': float, 'side': str}
simulated_pnl = 0.0
processed_fill_ids: set[str] = set()
MAX_PROCESSED_FILL_IDS = 10_000
# A single target limit order can be reported as many exchange fills.  The
# runtime report counts copied target orders, so keep one counter entry per
# target oid instead of incrementing once for every partial fill.
counted_mirror_order_ids: set[str] = set()
# target oid -> follower order metadata. Keeping this mapping in memory is
# sufficient because the target websocket is the source of truth for this run;
# a restart takes a fresh baseline and never cancels unrelated follower orders.
mirrored_orders: dict[str, dict] = {}
# A burst of small target orders can exhaust the exchange action bucket. Queue
# matching intents briefly, then mirror their aggregate as one follower order.
pending_order_batches: dict[str, list[dict]] = {}
pending_order_tasks: dict[str, asyncio.Task] = {}
pending_target_order_ids: set[str] = set()
pending_target_fills: dict[str, list[dict]] = {}
# Serializes follower exchange actions with /stop. Without this, a mirror
# coroutine that passed its stop check could submit just after /stop cancels.
trade_execution_lock = asyncio.Lock()
# Serializes the /copyloss command; a double tap must not double the position.
copy_existing_lock = asyncio.Lock()
# Serializes the /close command so a double tap cannot send duplicate
# reduce-only orders while the first batch is still filling.
close_positions_lock = asyncio.Lock()
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

# Target fund-flow monitoring: the last account snapshot and alert throttling.
# Kept in memory on purpose - after a restart there is no trustworthy baseline
# for what happened while the process was down, so the first poll only seeds it.
last_target_equity_snapshot: Optional[EquitySnapshot] = None
target_flow_next_alert_at: float = 0.0
target_flow_last_check_at: Optional[datetime] = None
target_flow_last_equity: Optional[float] = None
# Ledger scanning state. ``cursor`` is the end of the last successful scan so a
# failed lookup is retried over the same window instead of losing it; ``seen``
# de-duplicates the deliberate window overlap; ``reported`` stops the equity
# residual from re-announcing a transfer the ledger already confirmed.
target_flow_ledger_cursor_ms: Optional[int] = None
target_flow_seen_events: deque = deque(maxlen=800)
target_flow_reported_flows: deque = deque(maxlen=50)
# Internal book transfers seen in the last few minutes. The ledger row and the
# equity jump it causes can land in different polls (the row arrives with the
# transfer, the perp value one tick later), so the explanation has to outlive
# the single scan that found it.
target_flow_recent_internal: deque = deque(maxlen=20)


def perp_dex_for_symbol(symbol: str) -> str:
    """Return the DEX that owns a perp symbol's collateral and positions."""
    if ":" in symbol:
        return symbol.split(":", 1)[0].lower()
    return ""


def position_unrealized_pnl(position) -> float:
    """Unrealized PnL of one target position, preferring the exchange value.

    Falls back to a price-based estimate when the venue omits ``unrealizedPnl``.
    ``current_price`` is derived from ``positionValue``, whose sign convention
    differs between long and short positions, so the magnitude is used.
    """
    pnl = float(getattr(position, "unrealized_pnl", 0.0) or 0.0)
    if pnl != 0.0:
        return pnl

    entry = float(getattr(position, "entry_price", 0.0) or 0.0)
    mark = abs(float(getattr(position, "current_price", 0.0) or 0.0))
    size = abs(float(getattr(position, "size", 0.0) or 0.0))
    if entry <= 0 or mark <= 0 or size <= 0:
        return 0.0

    signed_size = size if position.side == PositionSide.LONG else -size
    return (mark - entry) * signed_size


def select_existing_positions(positions, pnl_filter: str = "all") -> list:
    """Narrow the target's book by PnL scope. Never decides on its own.

    ``/copyloss`` calls this first and then drops every symbol the follower
    already holds — "does the follower have it" is the scope that matters.
    This helper only answers "which PnL slice did the user ask for":
    ``all`` keeps everything, ``loss`` keeps what the target is underwater on
    (entering now beats the target's own average), ``profit`` keeps the winners
    (you pay a worse price than the target did — momentum mirroring only).
    """
    selected = []
    skipped_in_profit = 0
    skipped_at_loss = 0

    for position in positions or []:
        pnl = position_unrealized_pnl(position)
        if pnl_filter == "loss" and pnl >= 0:
            skipped_in_profit += 1
            continue
        if pnl_filter == "profit" and pnl <= 0:
            skipped_at_loss += 1
            continue
        selected.append(position)

    if pnl_filter == "loss" and skipped_in_profit:
        logger.warning(
            f"PnL filter 'loss': skipping {skipped_in_profit} existing position(s) "
            "the target is not losing on"
        )
    if pnl_filter == "profit" and skipped_at_loss:
        logger.warning(
            f"PnL filter 'profit': skipping {skipped_at_loss} existing position(s) "
            "the target is not profiting on"
        )

    return selected


def copying_status() -> str:
    """Describe whether new target activity is being copied right now.

    Reports are sent on a timer, so a paused bot used to look identical to a
    running one. Keeping the label in one place means the hourly report and any
    other surface cannot drift apart.
    """
    if is_stopped:
        return "🔴 已停止（不再复制任何成交）"
    if is_paused:
        since = ""
        if paused_since is not None:
            since = (
                "，自 "
                + paused_since.astimezone(SHANGHAI_TZ).strftime("%m-%d %H:%M")
                + " 起"
            )
        return f"⏸️ 暂停跟单{since}（持仓保留，不复制新成交与挂单）"
    return "🟢 正在跟单"


def _record_target_fill(symbol: str, direction: str, size: float) -> None:
    global target_fills_seen, last_target_fill_at, last_target_fill_desc
    target_fills_seen += 1
    last_target_fill_at = datetime.now(timezone.utc)
    last_target_fill_desc = f"{direction} {size:.4g} {symbol}"


def _record_copy_success() -> None:
    global last_copy_success_at
    last_copy_success_at = datetime.now(timezone.utc)


def _record_copy_skip(symbol: str, direction: str, category: str, reason: str, stage: str) -> None:
    global last_copy_skip
    last_copy_skip = {
        "at": datetime.now(timezone.utc),
        "symbol": symbol or "?",
        "direction": str(direction or ""),
        "category": category,
        "reason": reason,
        "stage": stage,
    }


def _ago_text(when: Optional[datetime]) -> str:
    if when is None:
        return "—"
    seconds = max(0.0, (datetime.now(timezone.utc) - when).total_seconds())
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def copy_activity_text() -> str:
    """Say whether target fills arrive, and why the latest one was not copied.

    Two states used to look identical on Telegram: "the bot is simply not
    trading because the target hasn't traded" and "the fill feed is dead, so
    the bot will never trade again". The second case shows as 已复制成交 0 with
    正在跟单 forever, because fill-stage failures are logged, not pushed.
    """
    if target_fills_seen == 0:
        return (
            "📡 <b>目标成交：</b>自启动以来一笔都没收到"
            "（成交订阅没连上，或目标确实没交易）"
        )
    lines = [
        f"📡 <b>目标成交：</b>收到 {target_fills_seen} 笔｜"
        f"最近 {_ago_text(last_target_fill_at)}："
        f"{html.escape(last_target_fill_desc)}"
    ]
    if last_copy_success_at is not None:
        lines.append(f"✅ <b>最近复制成功：</b>{_ago_text(last_copy_success_at)}")
    skip = last_copy_skip
    # Only the latest outcome matters: a skip that a later success already
    # overtook is history, and printing it next to "已复制成交 N" would read
    # like the current fill failed.
    if skip and (last_copy_success_at is None or skip["at"] > last_copy_success_at):
        stage = str(skip.get("stage") or "")
        stage_suffix = f"（{html.escape(stage)}）" if stage and stage != "成交跟单" else ""
        lines.append(
            f"⏭️ <b>最近未复制：</b>{_ago_text(skip['at'])}{stage_suffix}｜"
            f"{html.escape(str(skip['category']))}｜"
            f"{html.escape(str(skip['symbol']))} {html.escape(str(skip['direction']))} — "
            f"{html.escape(str(skip['reason']))}"
        )
    return "\n".join(lines)


def existing_position_policy_text() -> str:
    """Describe how the target's already-open positions are handled.

    Nothing is mirrored at startup any more — that path placed real orders
    without asking. /copyloss therefore only offers the positions the follower
    is missing; anything already on the follower's book is skipped, because the
    copy would either duplicate it or fight it.
    """
    return "手动：/copyloss 只列你没持有的仓位（启动不自动追入）"


def unfunded_block_text() -> Optional[str]:
    """Why account-facing commands are refused, or ``None`` when funded.

    A live wallet with $0 cannot place or close anything, so /orders,
    /copyloss and /close are all refused while ``wallet_unfunded`` is set.
    Everything read-only (/status, /pnl, /wallet, /follow, ...) keeps working:
    the operator needs those to see what is going on.
    """
    if not wallet_unfunded:
        return None
    address = settings.hyperliquid.wallet_address or "(未配置)"
    return (
        "💸 <b>跟随钱包没有资金，跟单已停止</b>\n\n"
        f"钱包：<code>{address}</code>\n"
        "净值：<b>$0.00</b>\n\n"
        "该状态下 /orders、/copyloss、/close 均不可用（没有资金既开不了仓也平不了仓）。\n"
        "入金后发 /start 重新检查，资金到账即恢复跟单。\n\n"
        "提示：若上面的地址是你 API 钱包推导出的地址，说明配置反了——API 钱包只是签名工具，"
        "永远没有余额。把 HYPERLIQUID_WALLET_ADDRESS 改成主钱包地址即可，"
        "HYPERLIQUID_PRIVATE_KEY 保持 API 私钥不用动。"
    )


def calculate_scaled_close_size(
    target_fill_size: float,
    target_pre_close_size: float,
    follower_size: float,
) -> tuple[float, float]:
    """Scale follower reductions by the actual target position reduction."""
    if target_fill_size <= 0 or target_pre_close_size <= 0 or follower_size <= 0:
        return 0.0, 0.0
    close_ratio = min(1.0, target_fill_size / target_pre_close_size)
    return min(follower_size, follower_size * close_ratio), close_ratio


async def copy_existing_position_snapshot(
    pos,
    auto_ratio: float,
    index: int,
    total: int,
    force: bool = False,
    automatic_target: Optional[str] = None,
    before_order=None,
) -> dict[str, Any]:
    """Copy one currently-open target position at the live market price.

    Returns a receipt record instead of a bare bool: the Telegram receipt has
    to report the size, leverage and order id that actually went out, and
    "failed" alone leaves the user with nothing to check against the exchange.

    Two independent duplicate guards run here, immediately before the order and
    not once per batch: the follower's live book (read from the same call that
    prices the order) and the on-disk ledger of earlier manual copies.
    """
    reference_price = pos.current_price if automatic_target else pos.entry_price
    reference_price = abs(float(reference_price or 0))
    if automatic_target and (not math.isfinite(reference_price) or reference_price <= 0
                             or not math.isfinite(auto_ratio) or auto_ratio <= 0):
        return {"ok": False, "reason": "目标价格或跟单比例无效", "order_attempted": False}
    target_position_value = abs(pos.size) * reference_price
    requested_position_value = target_position_value * auto_ratio
    record: dict[str, Any] = {
        "symbol": pos.symbol,
        "side": pos.side.value.upper(),
        "ok": False,
        "blocked": False,
        "reason": "",
        "size": 0.0,
        "notional": requested_position_value,
        "requested_notional": requested_position_value,
        "leverage": 0,
        "order_id": None,
        "target_value": target_position_value,
        "target_pnl": position_unrealized_pnl(pos),
        "fill_price": None,
        "fill_size": None,
        "order_attempted": False,
    }

    follower_dex_state = None
    if not settings.simulated_trading:
        current_follower_state = await client.get_user_state(
            settings.hyperliquid.wallet_address,
            dex=perp_dex_for_symbol(pos.symbol),
        )
        if current_follower_state is None:
            logger.error(f"   ❌ Cannot read follower wallet before copying {pos.symbol}")
            record["reason"] = "无法读取跟随钱包状态，已取消（宁可不买也不重复买）"
            return record
        follower_dex_state = current_follower_state
        held = {
            position.symbol: position.side.value.upper()
            for position in current_follower_state.positions
            if abs(position.size) > 0
        }
    else:
        held = await _follower_positions_by_symbol() or {}

    blocked = copy_guard_block(pos, held, force)
    if blocked:
        logger.warning(f"   ⏭  Skipping {pos.symbol}: {blocked['text']}")
        record["blocked"] = True
        record["block_code"] = blocked["code"]
        record["reason"] = blocked["text"]
        return record

    if automatic_target:
        # Automatic copies must respect the same entry restrictions as live fills.
        if pos.symbol.upper() in settings.copy_rules.blocked_assets:
            record["reason"] = "币种在黑名单中"
            return record
        if settings.simulated_trading:
            count = len(simulated_positions)
            exposure = sum(
                abs(float(row.get("size", 0) or 0)) *
                float(row.get("entry_price", 0) or 0)
                for row in simulated_positions.values()
            )
        else:
            full_state = await _get_follower_state()
            if full_state is None:
                record["reason"] = "无法读取跟随钱包全部仓位"
                return record
            count = len(full_state.positions)
            exposure = sum(abs(p.notional_value) for p in full_state.positions)
        limit = settings.copy_rules.max_open_trades
        if limit is not None and count >= limit:
            record["reason"] = "已达到最大持仓数"
            return record

    your_leverage = calculate_adjusted_leverage(
        target_leverage=pos.leverage,
        adjustment_ratio=settings.leverage.adjustment_ratio,
        symbol=pos.symbol,
        max_leverage=await executor.get_max_leverage(pos.symbol),
    )
    record["leverage"] = your_leverage

    order_side = OrderSide.BUY if pos.side == PositionSide.LONG else OrderSide.SELL
    max_order_notional = await get_follower_order_notional_cap(
        pos.symbol,
        order_side,
        your_leverage,
        dex_state=follower_dex_state,
        prepare_leverage=not bool(automatic_target),
    )
    if max_order_notional is None:
        logger.error(f"   ❌ Cannot read available order capacity for {pos.symbol}")
        record["reason"] = "无法读取可交易额度"
        return record

    capped_position_value = cap_position_value(
        requested_position_value,
        max_order_notional,
        settings.sizing.max_position_size,
    )
    if automatic_target and settings.sizing.max_total_exposure is not None:
        capped_position_value = min(
            capped_position_value, max(0.0, settings.sizing.max_total_exposure - exposure)
        )
    record["notional"] = capped_position_value
    min_value = await min_order_notional(
        pos.symbol, pos.current_price or pos.entry_price
    )
    if min_value is not None and capped_position_value < min_value:
        logger.warning(
            f"⚠️  Skipping Position {index}/{total}: {pos.symbol}; "
            f"allowed value ${capped_position_value:.2f} is below the "
            f"exchange minimum (${min_value:.2f})"
        )
        record["reason"] = (
            f"可下单金额 ${capped_position_value:.2f} 低于最小下单金额 "
            f"${min_value:.2f}"
        )
        return record
    if capped_position_value < requested_position_value:
        logger.warning(
            f"⚠️  Capping {pos.symbol} copy from "
            f"${requested_position_value:,.2f} to ${capped_position_value:,.2f} "
            f"(available-margin or position-cap limit)"
        )

    your_position_value = capped_position_value
    your_size = your_position_value / reference_price if reference_price > 0 else 0
    margin_needed = your_position_value / your_leverage

    logger.info("")
    logger.info(f"📊 Copying Position {index}/{total}: {pos.symbol}")
    logger.info(f"   Target: {pos.size:.4f} @ ${pos.entry_price:,.2f} ({pos.leverage}x)")
    logger.info(f"   Target Value: ${target_position_value:,.2f}")
    logger.info(f"   Target Unrealized PnL: ${position_unrealized_pnl(pos):,.2f}")
    logger.success(f"   → Your Size: {your_size:.4f} @ ${reference_price:,.2f} ({your_leverage}x)")
    logger.success(f"   → Your Value: ${your_position_value:,.2f}")
    logger.success(f"   → Margin: ${margin_needed:,.2f}")

    async with trade_execution_lock:
        if is_stopped or (automatic_target and (
            is_paused or settings.target_wallet.lower() != automatic_target
        )):
            record["reason"] = "跟单已停止、暂停或目标已切换"
            return record
        if automatic_target:
            held_now = await _follower_positions_by_symbol()
            if held_now is None:
                record["reason"] = "无法读取跟随钱包持仓"
                return record
            blocked = copy_guard_block(pos, held_now)
            if blocked:
                record.update(blocked=True, block_code=blocked["code"], reason=blocked["text"])
                return record
            if is_stopped or is_paused or settings.target_wallet.lower() != automatic_target:
                record["reason"] = "跟单已停止、暂停或目标已切换"
                return record
            if not settings.simulated_trading:
                if not await executor.prepare_leverage(pos.symbol, your_leverage):
                    record["reason"] = "设置杠杆失败"
                    return record
                if is_stopped or is_paused or settings.target_wallet.lower() != automatic_target:
                    record["reason"] = "跟单已停止、暂停或目标已切换"
                    return record
        if before_order:
            # Persist the attempt before submitting: a timeout or restart must
            # not cause another order for the same loss episode.
            before_order()
        record["order_attempted"] = True
        result = await executor.execute_market_order(
            symbol=pos.symbol,
            side=order_side,
            size=your_size,
            leverage=your_leverage,
        )
        if result:
            copy_ledger.record(
                pos.symbol, pos.side.value.upper(), your_position_value, str(result),
                simulated=settings.simulated_trading,
            )
    if not result:
        detail = (getattr(executor, "last_error", "") or "").strip()
        logger.error(f"   ❌ Failed to copy position: {detail or 'no detail'}")
        record["reason"] = f"下单失败：{detail}" if detail else "下单失败（见容器日志）"
        return record

    record["ok"] = True
    record["size"] = float(your_size)
    record["notional"] = your_position_value
    record["order_id"] = str(result)
    if settings.simulated_trading:
        simulated_positions[pos.symbol] = {
            'size': your_size if pos.side == PositionSide.LONG else -your_size,
            'entry_price': reference_price,
            'side': pos.side.value.upper(),
            'leverage': your_leverage,
            'value': your_position_value,
            'margin_used': margin_needed
        }

    logger.success("   ✅ Position copied successfully!")
    return record


def _copy_receipt_text(
    records: list[dict[str, Any]],
    scope_name: str,
    simulated: bool,
) -> str:
    """Render the per-position receipt for a manual copy run.

    ``notional`` is recomputed from the fill when the exchange reported one:
    sizing converts at the *target's entry price*, so quoting that number as
    the fill notional makes the receipt disagree with what actually settled.
    """
    stamp = datetime.now(SHANGHAI_TZ).strftime("%m-%d %H:%M:%S")
    filled = [record for record in records if record["ok"]]
    total_notional = 0.0
    lines = [
        f"🧾 <b>一键复制回执</b>｜{scope_name}｜{'模拟' if simulated else '实盘'}｜{stamp}",
        "",
    ]
    for index, record in enumerate(records, 1):
        symbol = html.escape(str(record["symbol"]))
        side = record["side"]
        if not record["ok"]:
            reason = html.escape(str(record["reason"] or "未知原因"))
            lines.append(f"{index}. ❌ <b>{symbol} {side}</b>")
            lines.append(f"   未成交：{reason}")
            continue
        size = record["fill_size"] or record["size"]
        price = record["fill_price"]
        notional = abs(size * price) if price else record["notional"]
        total_notional += notional
        if price:
            price_text = f"@ ${price:,.4f}"
        elif simulated:
            price_text = "（模拟，按当时市价）"
        else:
            price_text = "（未取到成交价，以交易所为准）"
        lines.append(
            f"{index}. ✅ <b>{symbol} {side}</b>｜{record['leverage']}x"
        )
        lines.append(f"   成交 {size:.6g} {price_text}｜名义 ${notional:,.2f}")
        if record["order_id"]:
            lines.append(f"   订单 <code>{html.escape(str(record['order_id']))}</code>")
    lines.append("")
    lines.append(
        f"合计：成功 {len(filled)}/{len(records)}｜成交名义 ${total_notional:,.2f}"
    )
    blocked = [record for record in records if record.get("blocked")]
    if blocked:
        lines.append(
            f"下单检查拦下 {len(blocked)} 笔（已持有 / 刚复制过），这些没有下单。"
        )
    return "\n".join(lines)


async def _recent_fills_by_symbol(
    started_at_ms: int,
    symbols: Optional[set[str]] = None,
    attempts: int = 3,
) -> dict[str, dict]:
    """Follower fills created after ``started_at_ms``, keyed by symbol.

    ``userFills`` is indexed a moment *after* the order call returns, so a
    single immediate read often comes back empty — that is why receipts used
    to say "未取到成交价". A couple of short retries close most of the gap.
    """
    if settings.simulated_trading:
        return {}
    wallet = settings.hyperliquid.wallet_address
    if not wallet:
        return {}
    fills: dict[str, dict] = {}
    for attempt in range(max(1, attempts)):
        fills = {}
        for fill in await client.get_user_fills(wallet, limit=20):
            if fill["timestamp"] < started_at_ms:
                continue
            fills.setdefault(fill["symbol"], fill)
            fills.setdefault(fill["symbol"].lower(), fill)
        if not symbols or any(symbol in fills for symbol in symbols):
            break
        if attempt + 1 < attempts:
            await asyncio.sleep(0.6)
    return fills


async def estimate_copy_execution(
    candidates: list[Any],
    auto_ratio: float,
) -> dict[str, dict[str, Any]]:
    """Estimate the notional each ``/copyloss`` entry will actually place.

    The proportional figure (target notional × equity ratio) is only the
    *request*. Before the order leaves, it is capped by the free margin the
    exchange reports for the symbol's own market and by ``MAX_POSITION_SIZE``.
    Which margin that is depends on the account mode, read live from
    ``userAbstraction``:

    * standard — the Perp DEX's own sub-account. A HIP-3 symbol such as
      ``xyz:SKHX`` settles there, so Spot cash cannot back it: a $151 wallet
      shows $33.57 free on ``xyz`` and can only open ~$134 at 10x with 40%
      margin usage.
    * unified / portfolio margin — one collateral pool, so the cap comes from
      ``activeAssetData.availableToTrade``. Reading the sub-account here was
      the bug behind "$33.57 on a funded, fully unified account".

    Budgets are consumed in list order so a multi-position preview adds up the
    way the sequential order placement does.
    """
    usage = max(0.0, settings.copy_rules.max_margin_usage_ratio)
    position_cap = settings.sizing.max_position_size
    address = settings.hyperliquid.wallet_address
    unified = await resolve_account_mode() == "unified"

    plans: dict[str, dict[str, Any]] = {}
    budgets: dict[str, float] = {}
    states: dict[str, Any] = {}
    unified_budget: Optional[float] = None

    for pos in candidates:
        requested = abs(pos.size) * pos.entry_price * auto_ratio
        leverage = calculate_adjusted_leverage(
            target_leverage=pos.leverage,
            adjustment_ratio=settings.leverage.adjustment_ratio,
            symbol=pos.symbol,
        )
        dex = perp_dex_for_symbol(pos.symbol)
        available: Optional[float] = None
        basis = ""

        if settings.simulated_trading:
            available = max(0.0, simulated_balance)
            basis = f"模拟余额 ${available:,.2f} × {leverage}x × {usage:.0%}"
        elif client is None or not address:
            available = None
        elif unified:
            if unified_budget is None:
                side = (
                    OrderSide.BUY
                    if pos.side == PositionSide.LONG
                    else OrderSide.SELL
                )
                unified_budget = await client.get_available_to_trade_margin(
                    address,
                    pos.symbol,
                    side.value,
                    target_leverage=max(1, leverage),
                )
            available = unified_budget
            basis = (
                f"可交易额度 ${(available or 0.0):,.2f}"
                f" × {leverage}x × {usage:.0%}"
            )
        else:
            if dex not in states:
                states[dex] = await client.get_user_state(address, dex=dex)
                if states[dex] is not None:
                    budgets[dex] = max(0.0, states[dex].available_balance)
            available = budgets.get(dex)
            basis = (
                f"可用保证金 ${(available or 0.0):,.2f}"
                f" × {leverage}x × {usage:.0%}"
            )

        executable = requested
        if available is not None:
            executable = min(executable, max(0.0, available) * max(1.0, leverage) * usage)
        if position_cap is not None:
            executable = min(executable, max(0.0, position_cap))
        executable = max(0.0, executable)

        # Spend the budget so the next row in the same preview sees less. The
        # budget is collateral, the executable figure is notional, so convert
        # with this row's leverage — otherwise a 10x row would eat 10x its
        # real margin and starve every row after it.
        if available is not None and not settings.simulated_trading:
            spent_margin = executable / max(1.0, leverage)
            if unified:
                unified_budget = max(0.0, (unified_budget or 0.0) - spent_margin)
            else:
                budgets[dex] = max(0.0, available - spent_margin)

        plans[pos.symbol] = {
            "requested": requested,
            "executable": executable,
            "leverage": leverage,
            "available": available,
            "dex": dex,
            "basis": basis,
            "capped": executable < requested - 0.005,
            "unknown": available is None,
            # One order must clear Hyperliquid's $10 minimum value (and one
            # size tick if that is larger).
            "min_notional": await min_order_notional(
                pos.symbol, pos.current_price or pos.entry_price
            ),
        }
    return plans


def _nothing_to_copy_text(
    in_scope: list,
    skipped_held: list,
    skipped_opposite: list,
    force: bool,
) -> str:
    """Explain why a run that found target positions has nothing to buy.

    A bare "nothing to copy" reads like a failed fetch. Naming each symbol and
    the reason keeps the operator from wondering whether the bot saw the book.
    """
    lines = [f"ℹ️ 目标 {len(in_scope)} 个仓位里没有可以新开的，本次不会下任何单："]
    for pos in skipped_held:
        lines.append(
            f"• {html.escape(pos.symbol)} {pos.side.value.upper()}：你已持有，跳过"
        )
    for pos in skipped_opposite:
        held_side = "SHORT" if pos.side == PositionSide.LONG else "LONG"
        lines.append(
            f"• {html.escape(pos.symbol)} {pos.side.value.upper()}："
            f"你持有反向 {held_side}，需先平仓才能跟"
        )
    if skipped_held and not force:
        lines.append("")
        lines.append(
            "要在已持有的仓位上继续加仓，加 <code>force</code>；"
            "反向持仓必须先平掉才跟得了。"
        )
    return "\n".join(lines)


async def handle_copy_existing(
    mode: Optional[str] = None,
    confirm: bool = False,
    selection: Optional[list[int]] = None,
    force: bool = False,
) -> str:
    """Copy the target's currently open positions on demand, via Telegram.

    Manual by design: nothing is mirrored at startup any more. The list holds
    only the target positions the follower is *missing*, ``selection`` (1-based)
    takes a subset, and every run ends with a per-position receipt, because the
    previous auto-copy path placed real orders that the user only noticed on
    the exchange.

    Every listed candidate passes :func:`copy_guard_block` twice: once for the
    preview (so the list shows what will be skipped before anything is
    confirmed) and again inside the snapshot immediately before the order, on a
    freshly read follower book. ``force`` re-admits already-held same-side
    positions for a deliberate add; an opposite-side position still blocks.
    """
    if is_stopped:
        return "🔴 机器人已停止，无法执行。请重启容器后再使用。"
    blocked = unfunded_block_text()
    if blocked:
        return blocked
    if not client or not executor or not monitor:
        return "❌ 机器人尚未就绪，请稍后再试。"

    try:
        rule = normalize_pnl_filter(mode or "all")
    except ValueError:
        return (
            "❌ 无效的范围参数。\n\n"
            "用法：<code>/copyloss [序号...] [confirm] [force]</code>\n"
            "默认列出「目标有、你没有」的仓位；可选 <code>loss</code> / "
            "<code>profit</code> 再按盈亏收窄。"
        )

    # Fresh read: the list is filtered by each position's *current* PnL when
    # `loss` / `profit` is used, and by mark price when sizing. The monitor
    # snapshot would answer with whatever the target looked like the last time
    # it traded, which can be hours ago.
    target_positions = await read_target_positions()
    if target_positions is None:
        return "❌ 无法读取目标钱包当前状态，请稍后再试。"

    target_equity = await client.get_portfolio_account_value(settings.target_wallet)
    if not target_equity or target_equity <= 0:
        return "❌ 无法读取目标钱包净值，无法计算跟单比例。"

    if settings.simulated_trading:
        follower_equity = simulated_balance
    else:
        follower_equity = await get_follower_balance()
    if not follower_equity or follower_equity <= 0:
        return "❌ 无法读取跟随钱包净值，无法计算跟单比例。"

    auto_ratio = follower_equity / target_equity

    held = await _follower_positions_by_symbol()
    if held is None:
        # Fail closed: an unreadable book used to look like "holds nothing",
        # which is exactly how a duplicate buy can slip through.
        return (
            "❌ 无法读取跟随钱包当前持仓，为避免重复下单已取消。\n"
            "请稍后重试；若持续失败，检查 API 连接或钱包地址配置。"
        )

    # The list is about what the follower is *missing*, not about the target's
    # PnL: a symbol already on the follower's book is out of scope, because the
    # copy would either duplicate it or fight it. ``force`` re-admits the
    # same-side case only - an opposite-side order would close or flip.
    in_scope = select_existing_positions(target_positions, rule)
    candidates: list = []
    skipped_held: list = []
    skipped_opposite: list = []
    for pos in in_scope:
        current = held.get(pos.symbol)
        wanted = pos.side.value.upper()
        if current is None or (force and current == wanted):
            candidates.append(pos)
        elif current == wanted:
            skipped_held.append(pos)
        else:
            skipped_opposite.append(pos)

    scope_name = {"loss": "浮亏", "profit": "浮盈", "all": "全部"}[rule]
    scope_label = "未持有" if rule == "all" else f"未持有·{scope_name}"
    # Echoed back in the "run this next" hint; the default scope needs no token.
    rule_arg = "" if rule == "all" else f" {rule}"
    if not in_scope:
        narrowed = "" if rule == "all" else scope_name
        return (
            f"ℹ️ 目标当前没有{narrowed}仓位"
            f"（共 {len(target_positions)} 个持仓），无需操作。"
        )
    if not candidates:
        return _nothing_to_copy_text(in_scope, skipped_held, skipped_opposite, force)

    # Number the whole candidate list, including symbols the guard will skip:
    # numbering only the copyable subset shifted every index after the first
    # copy, so re-sending a number silently hit a different position.
    guard: dict[str, dict[str, str]] = {}
    for pos in candidates:
        block = copy_guard_block(pos, held, force)
        if block:
            guard[pos.symbol] = block
    copyable = [pos for pos in candidates if pos.symbol not in guard]
    if not copyable:
        head = (
            f"ℹ️ 目标{scope_label}仓位（{len(candidates)} 个）全部命中下单检查，"
            "本次不会下任何单："
        )
        rows = [
            f"• {html.escape(pos.symbol)}：{html.escape(guard[pos.symbol]['text'])}"
            for pos in candidates
        ]
        tail = "" if force else "\n\n确实要再买一次，请追加 <code>force</code>（反向持仓除外）。"
        return "\n".join([head, ""] + rows) + tail

    chosen = copyable
    if selection:
        wanted: list[int] = []
        for number in selection:
            if number not in wanted:
                wanted.append(number)
        invalid = [number for number in wanted if not 1 <= number <= len(candidates)]
        if invalid:
            listed = "、".join(str(number) for number in invalid)
            return (
                f"❌ 序号超出范围：{listed}\n"
                f"当前可选 1-{len(candidates)}。发送 <code>/copyloss{rule_arg}</code> 查看列表。"
            )
        chosen = [candidates[number - 1] for number in wanted]

    copy_plan = {} if confirm else await estimate_copy_execution(copyable, auto_ratio)
    ratio_text = f"1:{int(1 / auto_ratio)}" if auto_ratio > 0 else "0"
    # The header states what the list is: un-held only, unless force pulled the
    # already-held same-side positions back in. Without this the force list
    # looks identical to a normal one.
    conditions = []
    if force:
        conditions.append("含已持有")
    else:
        conditions.append("未持有")
    if rule != "all":
        conditions.append(f"只看{scope_name}")
    scope_suffix = f"（{'·'.join(conditions)}）" if conditions else ""
    lines = [
        f"🎯 <b>目标仓位{scope_suffix}{'（预览）' if not confirm else ''}</b>",
        "",
        f"目标净值 ${target_equity:,.2f}｜跟随净值 ${follower_equity:,.2f}"
        f"（比例 {ratio_text}）",
        "",
    ]
    total_your_value = 0.0
    total_executable = 0.0
    selected_numbers = {id(pos) for pos in chosen}
    for index, pos in enumerate(candidates, 1):
        target_value = abs(pos.size) * pos.entry_price
        plan = copy_plan.get(pos.symbol)
        your_value = plan["requested"] if plan else target_value * auto_ratio
        exec_value = plan["executable"] if plan else your_value
        total_your_value += your_value
        total_executable += exec_value
        pnl = position_unrealized_pnl(pos)
        picked = " ✅" if id(pos) in selected_numbers and selection else ""
        blocked = guard.get(pos.symbol)
        guard_note = blocked["short"] if blocked else ""
        exec_note = (
            f"｜实下 ≈ ${exec_value:,.0f}" if plan and plan["capped"] else ""
        )
        min_value = (plan or {}).get("min_notional")
        below_min = (
            f"｜⚠️ 低于最小下单金额（${min_value:,.2f}），将被跳过"
            if min_value and exec_value < min_value and not guard_note
            else ""
        )
        lines.append(
            f"{index}. {html.escape(pos.symbol)} {pos.side.value.upper()}｜"
            f"目标 ${target_value:,.0f}｜你 ≈ ${your_value:,.0f}{exec_note}｜"
            f"PnL ${pnl:+,.0f}｜{pos.leverage}x{picked}{below_min}{guard_note}"
        )
    lines.append("")
    if abs(total_executable - total_your_value) >= 0.5:
        lines.append(
            f"全部复制合计 ≈ ${total_your_value:,.2f}；"
            f"按可用保证金实下 ≈ ${total_executable:,.2f}。"
        )
    else:
        lines.append(f"全部复制合计 ≈ ${total_your_value:,.2f}。")

    # Say why a target position is missing from the list. Without this the
    # numbering looks arbitrary: the operator knows the target has four
    # positions but only two are offered.
    if skipped_held or skipped_opposite:
        lines.append("")
        if skipped_held:
            lines.append(
                "已在持仓中（跳过）："
                + "、".join(
                    f"{html.escape(pos.symbol)} {pos.side.value.upper()}"
                    for pos in skipped_held
                )
            )
        if skipped_opposite:
            lines.append(
                "方向相反（需先平仓）："
                + "、".join(
                    f"{html.escape(pos.symbol)} {pos.side.value.upper()}"
                    for pos in skipped_opposite
                )
            )
        if skipped_held and not force:
            lines.append("要在已持有的仓位上继续加仓，加 <code>force</code>。")

    # Name the constraint instead of letting the user compare two unexplained
    # numbers: the ratio uses the whole portfolio, the order can only use the
    # margin that the symbol's own DEX holds.
    capped_by_dex: dict[str, dict[str, Any]] = {}
    for pos in copyable:
        plan = copy_plan.get(pos.symbol)
        if not plan or not plan["capped"]:
            continue
        entry = capped_by_dex.setdefault(
            plan["dex"] or "主账户",
            {"basis": plan["basis"], "limit": 0.0},
        )
        entry["limit"] += plan["executable"]
    if capped_by_dex:
        lines.append("")
        lines.append("⚠️ <b>为什么实下比合计小</b>：比例按全账户净值算，下单只能用该 DEX 的可用保证金。")
        for dex_label, entry in capped_by_dex.items():
            lines.append(f"• {html.escape(dex_label)}：{entry['basis']} → 上限 ${entry['limit']:,.2f}")
        lines.append("想把仓位跟满，先把 USDC 从现货划到对应 DEX。")
        lines.append("")
    if any(plan["unknown"] for plan in copy_plan.values()):
        lines.append("")
        lines.append("⚠️ 读不到可用保证金：上面的金额只是比例估算，实际下单可能被缩量。")

    if not confirm:
        selected_total = sum(
            (copy_plan.get(pos.symbol) or {}).get(
                "executable", abs(pos.size) * pos.entry_price * auto_ratio
            )
            for pos in chosen
            if pos.symbol not in guard
        )
        if selection:
            numbers = " ".join(
                str(next(i for i, row in enumerate(candidates, 1) if row is pos))
                for pos in chosen
            )
            blocked_chosen = [
                pos.symbol for pos in chosen if pos.symbol in guard
            ]
            lines.append(
                f"已选 {len(chosen) - len(blocked_chosen)} 笔，"
                f"合计 ≈ ${selected_total:,.2f}。"
            )
            if blocked_chosen:
                lines.append(
                    "其中会被下单检查跳过："
                    + "、".join(html.escape(symbol) for symbol in blocked_chosen)
                )
            lines.append(
                f"发送 <code>/copyloss{rule_arg} {numbers} confirm</code> 执行。"
            )
        else:
            sample = " ".join(
                str(i) for i in range(1, min(len(candidates), 2) + 1)
            )
            lines.append(
                f"按序号复制：<code>/copyloss{rule_arg} {sample} confirm</code>"
                f"（只买这几笔）；全部执行：<code>/copyloss{rule_arg} confirm</code>。"
            )
        lines.append("下单前不会发送任何订单。")
        return "\n".join(lines)

    if copy_existing_lock.locked():
        return "⏳ 上一次一键复制仍在执行，请稍后再试。"

    started_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    async with copy_existing_lock:
        records: list[dict[str, Any]] = []
        for index, pos in enumerate(chosen, 1):
            # No batch-level shortcut: the guard runs inside the snapshot, on
            # the same live read that prices the order, so a stale list cannot
            # let a second buy through.
            try:
                records.append(
                    await copy_existing_position_snapshot(
                        pos, auto_ratio, index, len(chosen), force=force
                    )
                )
            except Exception as exc:
                logger.exception(f"/copyloss failed for {pos.symbol}: {exc}")
                records.append({
                    "symbol": pos.symbol,
                    "side": pos.side.value.upper(),
                    "ok": False,
                    "blocked": False,
                    "reason": f"异常：{exc}",
                    "size": 0.0,
                    "notional": 0.0,
                    "requested_notional": 0.0,
                    "leverage": 0,
                    "order_id": None,
                    "fill_price": None,
                    "fill_size": None,
                })

    fills = await _recent_fills_by_symbol(
        started_at_ms, {record["symbol"] for record in records if record["ok"]}
    )
    for record in records:
        if not record["ok"]:
            continue
        fill = fills.get(record["symbol"]) or fills.get(record["symbol"].lower())
        if fill:
            record["fill_price"] = fill["price"]
            record["fill_size"] = fill["size"]

    receipt = _copy_receipt_text(records, scope_label, settings.simulated_trading)
    notes: list[str] = []
    if is_paused:
        notes.append("⚠️ 机器人处于暂停状态：本次是手动下单，自动跟单仍未恢复。")
    rejected = [
        record
        for record in records
        if not record["ok"] and not record.get("blocked")
    ]
    if rejected:
        notes.append("失败项的原因见上；下单被拒时交易所原文在容器日志里。")
    if force and any(record["ok"] for record in records):
        notes.append("⚠️ 本次使用了 force：已绕过“重复复制”检查，仓位可能被叠加。")
    return receipt + ("\n\n" + "\n".join(notes) if notes else "")


async def _follower_positions_by_symbol() -> Optional[dict[str, str]]:
    """Follower positions as ``symbol -> side``, or ``None`` if unreadable.

    ``None`` is deliberately distinct from ``{}``: a failed read used to look
    like "holds nothing", which is how a duplicate buy could slip through. The
    caller must refuse to order when the book cannot be read.
    """
    if settings.simulated_trading:
        held: dict[str, str] = {}
        for symbol, data in simulated_positions.items():
            size = float(data.get("size", 0.0) or 0.0)
            if size == 0:
                continue
            # Older writers stored only the signed size; derive the side from
            # it rather than trusting a key that may be missing.
            side = str(data.get("side") or ("LONG" if size > 0 else "SHORT"))
            held[symbol] = side.upper()
        return held
    follower_state = await _get_follower_state()
    if not follower_state:
        return None
    return {
        position.symbol: position.side.value.upper()
        for position in follower_state.positions
        if abs(position.size) > 0
    }


def copy_guard_block(
    pos,
    held: dict[str, str],
    force: bool = False,
) -> Optional[dict[str, str]]:
    """Why this position must not be bought again right now, or ``None``.

    Three independent checks, because each catches a different duplicate:

    * the follower already holds the same side -> a repeat would silently add;
    * the follower holds the opposite side -> the order would close or flip it;
    * a copy of the same symbol/side just went through -> the exchange has not
      reported the new position yet, so the position check still says "no".

    Returns ``{"code", "text", "short"}``: ``text`` goes into the receipt, and
    ``short`` into the numbered preview where a full sentence would not fit.

    ``force`` is the escape hatch for deliberately adding to an existing
    position; it does not override the opposite-side case, which needs the old
    position closed first.
    """
    symbol = pos.symbol
    wanted = pos.side.value.upper()
    current = held.get(symbol)

    if current and current != wanted:
        return {
            "code": "opposite",
            "text": f"跟随钱包持有反向 {symbol} {current}，下单会先平掉/反手，已跳过",
            "short": "｜持有反向仓，跳过",
        }
    if current == wanted and not force:
        return {
            "code": "held",
            "text": f"跟随钱包已持有 {symbol} {current}，跳过以免重复加仓",
            "short": "｜已持有，跳过",
        }

    if not force:
        window = settings.copy_rules.copy_duplicate_guard_minutes
        hit = copy_ledger.recent(
            symbol, wanted, window, simulated=settings.simulated_trading
        )
        if hit:
            order = hit.get("order_id")
            suffix = f"，订单 {order}" if order else ""
            minutes = hit["age_minutes"]
            when = "刚刚" if minutes < 1 else f"{minutes:.0f} 分钟前"
            return {
                "code": "recent",
                "text": (
                    f"{when}复制过 {symbol} {wanted}{suffix}"
                    f"（{window} 分钟内不重复买）"
                ),
                "short": f"｜{when}复制过，跳过",
            }
    return None


def configure_monitor_callbacks(wallet_monitor: WalletMonitor) -> None:
    """Attach the process-level handlers to a target wallet monitor."""
    # Fills are the real-time source of truth. Position callbacks describe the
    # same target action and would otherwise submit duplicate mirror orders.
    wallet_monitor.on_new_position = None
    wallet_monitor.on_position_close = None
    wallet_monitor.on_position_update = None
    wallet_monitor.on_new_order = on_new_order
    wallet_monitor.on_order_update = on_order_update
    wallet_monitor.on_order_cancel = on_order_cancel
    wallet_monitor.on_order_fill = on_order_fill


def persist_target_wallet(address: str) -> None:
    """Persist the active target address in the project-level .env file."""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    original_exists = env_path.exists()
    original_mode = env_path.stat().st_mode & 0o777 if original_exists else 0o600
    content = env_path.read_text(encoding="utf-8") if original_exists else ""
    lines = content.splitlines(keepends=True)
    assignment = re.compile(r"^(\s*TARGET_WALLET_ADDRESS\s*=).*?(\r?\n)?$")
    replaced = False

    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        match = assignment.match(line)
        if not match:
            continue
        newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        lines[index] = f"{match.group(1)}{address}{newline}"
        replaced = True
        break

    if not replaced:
        if lines and not content.endswith(("\n", "\r")):
            lines.append("\n")
        lines.append(f"TARGET_WALLET_ADDRESS={address}\n")

    updated = "".join(lines)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=".env.", suffix=".tmp", dir=env_path.parent
    )
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8", newline="") as temp_file:
            temp_file.write(updated)
        os.chmod(temp_name, original_mode)
        os.replace(temp_name, env_path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


async def get_follower_balance() -> float | None:
    """Return the balance used for live sizing, or the simulated balance."""
    if settings.simulated_trading:
        return simulated_balance
    if not settings.hyperliquid.wallet_address:
        logger.error("Live sizing requires HYPERLIQUID_WALLET_ADDRESS")
        return None
    return await client.get_portfolio_account_value(settings.hyperliquid.wallet_address)


ACCOUNT_MODE_TTL_SECONDS = 300.0
_account_mode_cache: dict[str, Any] = {"mode": None, "checked_at": 0.0}


def account_mode_from_abstraction(abstraction: Optional[str]) -> Optional[str]:
    """Map ``userAbstraction`` onto the two sizing paths, or ``None``.

    ``unifiedAccount`` and ``portfolioMargin`` both pool Spot USDC with every
    Perp DEX, so a builder-DEX balance is meaningless there and the order has
    to be priced off ``activeAssetData.availableToTrade``. ``default`` is the
    classic split-account mode. Anything unrecognised returns ``None`` so the
    caller falls back to configuration instead of guessing.
    """
    if not abstraction:
        return None
    value = str(abstraction).strip().lower()
    if value in {"unifiedaccount", "unified", "portfoliomargin", "portfolio_margin"}:
        return "unified"
    if value in {"default", "standard", "disabled"}:
        return "standard"
    return None


async def resolve_account_mode(force: bool = False) -> str:
    """Return the follower's real account mode, asking the exchange first.

    ``HYPERLIQUID_ACCOUNT_MODE`` is only a fallback: the exchange knows when
    the operator switched to a unified account, and a stale flag used to size
    every HIP-3 order against that DEX's own sub-account — a $151 wallet was
    told it had $33.57 of room. The answer is cached for a few minutes and
    re-read after a restart or a mode switch.
    """
    fallback = settings.hyperliquid.account_mode
    address = settings.hyperliquid.wallet_address
    if settings.simulated_trading or not address or client is None:
        return fallback

    cached_mode = _account_mode_cache.get("mode")
    checked_at = float(_account_mode_cache.get("checked_at") or 0.0)
    if not force and cached_mode and time.monotonic() - checked_at < ACCOUNT_MODE_TTL_SECONDS:
        return str(cached_mode)

    detected = account_mode_from_abstraction(
        await client.get_account_abstraction(address)
    )
    if detected is None:
        # Keep the last good answer; a transient Info failure must not flip
        # sizing to the wrong path mid-session.
        return str(cached_mode or fallback)

    if detected != fallback:
        logger.warning(
            f"⚙️  Account mode from the exchange ({detected}) overrides "
            f"HYPERLIQUID_ACCOUNT_MODE={fallback}; sizing follows {detected}."
        )
    _account_mode_cache["mode"] = detected
    _account_mode_cache["checked_at"] = time.monotonic()
    return detected


async def verify_signer_authorization() -> None:
    """Fail fast when an API (agent) key is not approved for the account.

    A Hyperliquid API wallet signs for the approving account, so the private
    key's address legitimately differs from the trading address. Orders from
    an unapproved or expired agent are rejected by the exchange at fill time,
    which used to surface as an opaque "User or API Wallet..." error per
    order. Verifying the grant at startup turns that into one clear message.
    """
    if settings.simulated_trading or client is None or executor is None:
        return
    wallet = (settings.hyperliquid.wallet_address or "").lower()
    agent = getattr(executor, "agent_address", None)
    if not wallet or not agent or agent == wallet:
        return  # signing with the account's own key — nothing to approve
    agents = await client.get_extra_agents(wallet)
    now_ms = int(time.time() * 1000)
    for entry in agents:
        if str(entry.get("address") or "").lower() != agent:
            continue
        name = entry.get("name") or "(未命名)"
        valid_until = int(entry.get("validUntil") or 0)
        if valid_until and valid_until <= now_ms:
            raise RuntimeError(
                f"API wallet {agent} (agent '{name}') expired at "
                f"{datetime.fromtimestamp(valid_until / 1000, tz=timezone.utc):%Y-%m-%d %H:%M} UTC — "
                "approve a fresh API wallet on Hyperliquid and update "
                "HYPERLIQUID_PRIVATE_KEY."
            )
        if valid_until:
            days_left = (valid_until - now_ms) / 86_400_000
            logger.info(
                f"🔑 API wallet {agent[:10]}… approved as '{name}', "
                f"valid for {days_left:.0f} more days"
            )
            if days_left < 7:
                logger.warning(
                    f"⚠️ API wallet grant '{name}' expires in {days_left:.1f} days; "
                    "rotate it before orders start failing"
                )
        else:
            logger.info(f"🔑 API wallet {agent[:10]}… approved as '{name}'")
        return
    raise RuntimeError(
        f"API wallet {agent} is not approved by {wallet}. On Hyperliquid, log "
        "in with the main account → More → API → approve this agent address, "
        "or use the account's own private key in HYPERLIQUID_PRIVATE_KEY."
    )


async def get_follower_order_notional_cap(
    symbol: str,
    side: OrderSide,
    leverage: float,
    dex_state=None,
    prepare_leverage: bool = False,
) -> float | None:
    """Return the configured per-order notional cap for the follower wallet.

    The mode is read from the exchange (see :func:`resolve_account_mode`), not
    from the env flag. Standard accounts can only spend the selected Perp
    DEX's own free margin; unified / portfolio-margin accounts pool Spot USDC
    with every DEX, so there the market- and direction-specific
    ``availableToTrade`` is the only authoritative number.
    """
    usage_ratio = settings.copy_rules.max_margin_usage_ratio
    if settings.simulated_trading:
        return max(0.0, simulated_balance) * max(1.0, leverage) * usage_ratio

    address = settings.hyperliquid.wallet_address
    if not address:
        return None

    if await resolve_account_mode() == "unified":
        if prepare_leverage and not await executor.prepare_leverage(
            symbol, int(max(1, leverage))
        ):
            return None
        available_margin = await client.get_available_to_trade_margin(
            address,
            symbol,
            side.value,
            target_leverage=max(1, leverage),
        )
        if available_margin is None:
            return None
        # ``availableToTrade`` is collateral, not notional — verified against
        # ``maxTradeSzs × markPx`` on BTC/ETH/xyz:SKHX (the product is exactly
        # ``availableToTrade × leverage``). Multiplying here keeps the live cap
        # identical to the /copyloss preview, which would otherwise overstate
        # capacity by the leverage factor.
        return (
            max(0.0, available_margin)
            * max(1.0, leverage)
            * usage_ratio
        )

    if dex_state is None:
        dex_state = await client.get_user_state(
            address, dex=perp_dex_for_symbol(symbol)
        )
    if dex_state is None:
        return None
    return max(0.0, dex_state.available_balance) * max(1.0, leverage) * usage_ratio


def calculate_adjusted_leverage(
    target_leverage: float,
    adjustment_ratio: float,
    symbol: str,
    max_leverage: float | None = None,
) -> int:
    """
    Calculate adjusted leverage with proper rounding and max leverage limits.
    
    Hyperliquid only supports integer leverage (1x, 2x, 3x, etc.)
    Each asset has different max leverage limits.

    Args:
        target_leverage: Target wallet's leverage
        adjustment_ratio: Multiplier (e.g., 0.5 = use 50% of target's leverage)
        symbol: Trading symbol (for max leverage lookup)
        max_leverage: Exchange-declared ceiling for this asset. HIP-3 builder
            DEX assets often cap well below 10x, so the static table below is
            only a fallback when the exchange metadata is unavailable.

    Returns:
        Integer leverage between 1 and the asset's max leverage
    """
    # Asset-specific max leverage limits on Hyperliquid
    MAX_LEVERAGE_LIMITS = {
        'BTC': 50,
        'ETH': 50,
        'SOL': 20,
        'MATIC': 20,
        'ARB': 20,
        'OP': 20,
        'AVAX': 20,
        'DOGE': 20,
        'ATOM': 10,
        'LTC': 10,
        'BCH': 10,
        'LINK': 10,
        'UNI': 10,
        'APE': 10,
        'APT': 10,
        'SUI': 10,
        'TIA': 10,
        'SEI': 10,
        'WLD': 10,
        'NEAR': 10,
        'FET': 10,
        'INJ': 10,
        'STX': 10,
        'PEPE': 10,
        'BONK': 10,
        'WIF': 10,
        'HYPE': 10,
        'ZEC': 10,
        'TRUMP': 10,
        'MELANIA': 10,
        'PUMP': 10,
    }
    
    # Exchange metadata wins: a HIP-3 asset can declare 3x while the static
    # table would otherwise let the copier request 10x and get rejected.
    if max_leverage is not None and max_leverage > 0:
        asset_max_leverage = int(max_leverage)
    else:
        asset_max_leverage = MAX_LEVERAGE_LIMITS.get(symbol.upper(), 10)
    
    # Calculate desired leverage
    desired_leverage = target_leverage * adjustment_ratio
    
    # Round to nearest integer
    rounded_leverage = round(desired_leverage)
    
    # Ensure minimum of 1x
    rounded_leverage = max(1, rounded_leverage)
    
    # Cap at asset's max leverage
    final_leverage = min(rounded_leverage, asset_max_leverage)
    
    return final_leverage


async def on_position_close(position_data: dict):
    """Called when target wallet closes a position"""
    global simulated_balance, simulated_positions, simulated_pnl
    
    symbol = position_data.get("coin", "")
    logger.info(f"🔴 Target closed position: {symbol}")
    
    # Close simulated position and calculate PnL
    if settings.simulated_trading and symbol in simulated_positions:
        pos = simulated_positions[symbol]
        # Get current price from monitor
        current_price = 0
        if monitor.current_state:
            for p in monitor.current_state.positions:
                if p.symbol == symbol:
                    current_price = p.current_price
                    break
        
        if current_price > 0:
            # Calculate PnL
            if pos['side'] == 'LONG':
                pnl = pos['size'] * (current_price - pos['entry_price'])
            else:
                pnl = abs(pos['size']) * (pos['entry_price'] - current_price)
            
            # Return margin to balance
            margin_used = pos['value'] / pos['leverage']
            simulated_balance += margin_used + pnl
            simulated_pnl += pnl
            
            logger.success("")
            logger.success(f"💰 SIMULATED POSITION CLOSED!")
            logger.success(f"   Entry: ${pos['entry_price']:,.2f}")
            logger.success(f"   Exit: ${current_price:,.2f}")
            logger.success(f"   PnL: ${pnl:,.2f} ({(pnl/pos['value']*100):+.2f}%)")
            logger.success(f"   New Balance: ${simulated_balance:,.2f}")
            logger.success(f"   Total PnL: ${simulated_pnl:,.2f}")
            
            del simulated_positions[symbol]
    
    # Close the corresponding follower position. A reduce-only order must use
    # the follower's actual size and the opposite side; a placeholder size can
    # leave the position open or create a new position.
    logger.info("   -> Closing your position...")
    if settings.simulated_trading:
        await executor.close_position(symbol)
    else:
        follower_state = await client.get_user_state(settings.hyperliquid.wallet_address)
        follower_position = next(
            (position for position in (follower_state.positions if follower_state else [])
             if position.symbol == symbol),
            None,
        )
        if follower_position is None:
            logger.info(f"No follower position found for {symbol}; nothing to close")
            return
        close_side = OrderSide.SELL if follower_position.side == PositionSide.LONG else OrderSide.BUY
        await executor.close_position(
            symbol,
            size=Decimal(str(follower_position.size)),
            side=close_side,
        )


async def on_position_update(position_data: dict):
    """Called when target wallet updates a position"""
    symbol = position_data.get("coin", "")
    size = float(position_data.get("szi", 0))
    logger.info(f"📊 Target updated position: {symbol} (new size: {size})")
    
    # TODO: Update your position to match


def _pending_order_intent(order_data: dict) -> tuple[str, str, str]:
    """Return a stable merge key that never combines opposite trade intents."""
    symbol = str(order_data.get("coin", "") or "")
    side = order_data.get("side", "")
    side_code = side.value if isinstance(side, OrderSide) else str(side).lower()
    is_buy = side_code in ("b", "buy")
    direction = str(order_data.get("dir", order_data.get("direction", "")) or "").lower()
    reduce_only = bool(
        order_data.get("reduceOnly", order_data.get("reduce_only", False))
        or "close" in direction
        or "reduce" in direction
    )
    if "short" in direction:
        position_side = "short"
    elif "long" in direction:
        position_side = "long"
    elif reduce_only:
        position_side = "short" if is_buy else "long"
    else:
        position_side = "long" if is_buy else "short"
    return symbol, "close" if reduce_only else "open", position_side


async def on_new_order(order_data: dict):
    """Queue a target resting order so dense bursts use one exchange action."""
    if not settings.copy_rules.mirror_pending_orders or is_paused or is_stopped:
        return

    target_oid = str(order_data.get("_target_oid", order_data.get("oid", "")) or "")
    if not target_oid:
        await _mirror_new_order(order_data)
        return
    if target_oid in mirrored_orders or target_oid in pending_target_order_ids:
        return

    key = "|".join(_pending_order_intent(order_data))
    pending_target_order_ids.add(target_oid)
    pending_order_batches.setdefault(key, []).append(order_data)
    previous = pending_order_tasks.get(key)
    if previous and not previous.done():
        previous.cancel()
    pending_order_tasks[key] = asyncio.create_task(_flush_pending_order_batch(key))


async def _flush_pending_order_batch(key: str) -> None:
    """Mirror one aggregate order after the burst has gone quiet."""
    try:
        await asyncio.sleep(settings.copy_rules.pending_order_merge_window_seconds)
    except asyncio.CancelledError:
        return

    orders = pending_order_batches.pop(key, [])
    pending_order_tasks.pop(key, None)
    target_order_ids = [
        str(order.get("_target_oid", order.get("oid", "")) or "")
        for order in orders
    ]
    try:
        if not orders:
            return
        filled_order_ids = {
            target_oid for target_oid in target_order_ids
            if pending_target_fills.get(target_oid)
        }
        resting_orders = [
            order for order in orders
            if str(order.get("_target_oid", order.get("oid", "")) or "")
            not in filled_order_ids
        ]
        if resting_orders:
            await _mirror_pending_order_batch(key, resting_orders)

        fill_events = [
            fill
            for target_oid in filled_order_ids
            for fill in pending_target_fills.pop(target_oid, [])
        ]
        if fill_events:
            pending_target_order_ids.difference_update(filled_order_ids)
            await _copy_pending_order_fills(fill_events)
    finally:
        pending_target_order_ids.difference_update(target_order_ids)
        for target_oid in target_order_ids:
            pending_target_fills.pop(target_oid, None)


async def _mirror_pending_order_batch(key: str, orders: list[dict]) -> None:
    """Create one follower limit order for the still-resting target orders."""
    if len(orders) == 1:
        await _mirror_new_order(orders[0])
        return

    total_size = sum(
        abs(float(order.get("sz", order.get("origSz", 0)) or 0))
        for order in orders
    )
    weighted_notional = sum(
        abs(float(order.get("sz", order.get("origSz", 0)) or 0))
        * float(order.get("limitPx", order.get("px", 0)) or 0)
        for order in orders
    )
    if total_size <= 0 or weighted_notional <= 0:
        await _mirror_new_order(orders[-1])
        return

    target_order_ids = [
        str(order.get("_target_oid", order.get("oid", "")) or "")
        for order in orders
    ]
    batch_id = "merged:" + ",".join(target_order_ids)
    merged_order = {
        **orders[-1],
        "sz": total_size,
        "origSz": total_size,
        "limitPx": weighted_notional / total_size,
        "_target_oid": batch_id,
        "_merged_target_order_ids": target_order_ids,
    }
    logger.info(
        f"Coalescing {len(orders)} target orders into one mirror: "
        f"{key} size={total_size:.8f} price=${merged_order['limitPx']:,.4f}"
    )
    await _mirror_new_order(merged_order)
    mirror = mirrored_orders.get(batch_id)
    if mirror:
        mirror["merged_target_order_ids"] = target_order_ids
        for target_oid in target_order_ids:
            if target_oid:
                mirrored_orders[target_oid] = mirror


async def _copy_pending_order_fills(fills: list[dict]) -> None:
    """Copy fills that arrived before their pending-order batch was flushed."""
    fills.sort(key=lambda fill: int(fill.get("time", 0) or 0))
    if len(fills) == 1:
        await on_order_fill(fills[0])
        return

    total_size = sum(abs(float(fill.get("sz", 0) or 0)) for fill in fills)
    if total_size <= 0:
        return
    weighted_price = sum(
        abs(float(fill.get("sz", 0) or 0)) * float(fill.get("px", 0) or 0)
        for fill in fills
    ) / total_size
    merged_fill = dict(fills[-1])
    merged_fill["oid"] = "merged-fill:" + ",".join(
        str(fill.get("oid", "")) for fill in fills
    )
    merged_fill["tid"] = "merged-fill:" + ",".join(_fill_id(fill) for fill in fills)
    merged_fill["sz"] = total_size
    merged_fill["px"] = weighted_price
    if any("close" in str(fill.get("dir", "")).lower() for fill in fills):
        merged_fill["_target_pre_close_size"] = max(
            float(fill.get("_target_pre_close_size", 0) or 0) for fill in fills
        )
    logger.info(
        f"Coalescing {len(fills)} target fills into one follower execution: "
        f"size={total_size:.8f} price=${weighted_price:,.4f}"
    )
    await on_order_fill(merged_fill)


async def _mirror_new_order(order_data: dict):
    """Mirror a target resting order immediately and remember its oid mapping."""
    global mirrored_orders
    try:
        if not settings.copy_rules.mirror_pending_orders:
            return
        if is_paused or is_stopped:
            logger.warning("Bot is paused or stopped - skipping pending order mirror")
            return

        symbol = order_data.get('coin', '')
        side = order_data.get('side', '')
        target_size = abs(float(order_data.get('sz', order_data.get('origSz', 0))))
        price = float(order_data.get('limitPx', order_data.get('px', 0)) or 0)
        target_oid = str(order_data.get('_target_oid', order_data.get('oid', '')) or '')
        side_code = side.value if isinstance(side, OrderSide) else str(side).lower()
        is_buy = side_code in ('b', 'buy')
        raw_direction = str(
            order_data.get("dir", order_data.get("direction", "")) or ""
        )
        direction_lower = raw_direction.lower()
        is_closing_order = "close" in direction_lower or "reduce" in direction_lower
        if "short" in direction_lower:
            position_side = PositionSide.SHORT
        elif "long" in direction_lower:
            position_side = PositionSide.LONG
        else:
            position_side = PositionSide.LONG if is_buy else PositionSide.SHORT
        reduce_only = bool(
            order_data.get("reduceOnly", order_data.get("reduce_only", False))
            or is_closing_order
        )
        # Use position intent in every mirror notification, not raw order side.
        if reduce_only:
            close_side = (
                position_side
                if "long" in direction_lower or "short" in direction_lower
                else PositionSide.SHORT if is_buy else PositionSide.LONG
            )
            notification_side = f"CLOSE {close_side.value.upper()}"
        else:
            notification_side = f"OPEN {position_side.value.upper()}"

        if target_oid and target_oid in mirrored_orders:
            return
        if not symbol or not target_oid or target_size <= 0 or price <= 0:
            await _notify_copy_failure(
                symbol=symbol or "unknown", direction=notification_side,
                target_size=target_size, follower_size=0, price=price,
                category="挂单数据无效", reason=f"Missing oid/symbol/size/price: {order_data}",
                fill_id=target_oid,
                stage="镜像交易",
            )
            return
        if not settings.copy_rules.mirror_order_price:
            try:
                price = await executor._get_mid_price(symbol)
            except Exception as exc:
                await _notify_copy_failure(
                    symbol=symbol, direction=notification_side, target_size=target_size,
                    follower_size=0, price=price, category="镜像价格查询失败",
                    reason=str(exc), fill_id=target_oid,
                    stage="镜像交易",
                )
                return
        if settings.copy_rules.max_open_orders is not None:
            active_mirrors = len({
                id(item) for item in mirrored_orders.values() if item.get("active", True)
            })
            if active_mirrors >= settings.copy_rules.max_open_orders:
                await _notify_copy_failure(
                    symbol=symbol, direction=notification_side, target_size=target_size,
                    follower_size=0, price=price, category="达到最大挂单数",
                    reason=f"Mirrored open orders {active_mirrors} >= limit {settings.copy_rules.max_open_orders}",
                    fill_id=target_oid,
                    stage="镜像交易",
                )
                return

        target_position = _target_position(symbol)
        target_leverage = target_position.leverage if target_position else 1.0
        # Match fill/error notifications: describe the position action, not
        # the raw execution side (BUY/SELL).
        if reduce_only and target_position:
            notification_side = f"CLOSE {target_position.side.value.upper()}"

        follower_dex_state = None
        follower_close_size = 0.0
        if reduce_only:
            if settings.simulated_trading:
                simulated_position = simulated_positions.get(symbol)
                follower_close_size = (
                    abs(simulated_position.get("size", 0))
                    if simulated_position
                    and simulated_position.get("side") == position_side.value
                    else 0.0
                )
            else:
                follower_dex_state = await client.get_user_state(
                    settings.hyperliquid.wallet_address,
                    dex=perp_dex_for_symbol(symbol),
                )
                if follower_dex_state is None:
                    await _notify_copy_failure(
                        symbol=symbol, direction=notification_side, target_size=target_size,
                        follower_size=0, price=price, category="DEX账户查询失败",
                        reason=f"Unable to read {perp_dex_for_symbol(symbol) or 'default'} DEX state",
                        fill_id=target_oid, stage="镜像交易",
                    )
                    return
                follower_position = next(
                    (position for position in follower_dex_state.positions if position.symbol == symbol),
                    None,
                )
                follower_close_size = (
                    follower_position.size
                    if follower_position and follower_position.side == position_side
                    else 0.0
                )
            if follower_close_size <= 0:
                # A reduce-only target order cannot reduce anything on the
                # follower (no matching position). Mirror it as an ordinary
                # opening order in the order's own direction: a reduce-only
                # BUY (Close Short) opens a LONG instead of being skipped.
                opened_side = (
                    PositionSide.SHORT
                    if position_side == PositionSide.LONG
                    else PositionSide.LONG
                )
                logger.info(
                    f"Follower holds no {position_side.value} {symbol}; mirroring "
                    f"reduce-only target order {target_oid} as a new {opened_side.value} position"
                )
                position_side = opened_side
                reduce_only = False
                notification_side = f"OPEN {position_side.value.upper()}"

        if settings.copy_rules.auto_adjust_size and not reduce_only:
            follower_balance = await get_follower_balance()
            target_balance = await client.get_portfolio_account_value(settings.target_wallet)
            if follower_balance is None or target_balance is None or target_balance <= 0:
                await _notify_copy_failure(
                    symbol=symbol, direction=notification_side, target_size=target_size,
                    follower_size=0, price=price, category="钱包总资金查询失败",
                    reason="Unable to read portfolio account value for proportional sizing",
                    fill_id=target_oid, stage="镜像交易",
                )
                return
            ratio = follower_balance / target_balance
            our_size = target_size * ratio
        else:
            our_size = target_size

        leverage = calculate_adjusted_leverage(
            target_leverage,
            settings.leverage.adjustment_ratio,
            symbol,
            await executor.get_max_leverage(symbol),
        )
        # Apply the same hard exposure and margin ceilings used by fill copies
        # before sending a live resting order.
        position_cap = settings.sizing.max_position_size
        max_size = position_cap / price if position_cap is not None else float("inf")
        if reduce_only:
            target_pre_close_size = (
                target_position.size
                if target_position and target_position.side == position_side
                else 0.0
            )
            close_ratio = (
                min(1.0, target_size / target_pre_close_size)
                if target_pre_close_size > 0 else 0.0
            )
            our_size = follower_close_size * close_ratio
        else:
            if not settings.simulated_trading and follower_dex_state is None:
                follower_dex_state = await client.get_user_state(
                    settings.hyperliquid.wallet_address,
                    dex=perp_dex_for_symbol(symbol),
                )
                if follower_dex_state is None:
                    await _notify_copy_failure(
                        symbol=symbol, direction=notification_side, target_size=target_size,
                        follower_size=our_size, price=price, category="DEX账户查询失败",
                        reason=f"Unable to read {perp_dex_for_symbol(symbol) or 'default'} DEX state",
                        fill_id=target_oid,
                        stage="镜像交易",
                    )
                    return
            max_order_notional = await get_follower_order_notional_cap(
                symbol,
                OrderSide.BUY if is_buy else OrderSide.SELL,
                leverage,
                dex_state=follower_dex_state,
                prepare_leverage=True,
            )
            if max_order_notional is None:
                await _notify_copy_failure(
                    symbol=symbol, direction=notification_side, target_size=target_size,
                    follower_size=our_size, price=price, category="可交易额度查询失败",
                    reason="Unable to read the follower's available order capacity",
                    fill_id=target_oid, stage="镜像交易",
                )
                return
            max_size = min(max_size, max_order_notional / price)
        our_size = min(our_size, max_size)
        closes_whole_position = (
            reduce_only
            and follower_close_size > 0
            and our_size >= follower_close_size - 1e-12
        )
        min_value = await min_order_notional(
            symbol, price, closing_whole_position=closes_whole_position
        )
        if min_value is not None and our_size * price < min_value:
            await _notify_copy_failure(
                symbol=symbol, direction=notification_side, target_size=target_size,
                follower_size=our_size, price=price, category="低于最小下单金额",
                reason=(
                    f"Mirrored order ${our_size * price:.2f} is below the "
                    f"${min_value:.2f} exchange minimum"
                ),
                fill_id=target_oid,
                stage="镜像交易",
            )
            return

        async with trade_execution_lock:
            if is_stopped:
                logger.info("Bot stopped while preparing mirror order; no exchange request sent")
                return
            result = await executor.execute_limit_order(
                symbol=symbol,
                side=OrderSide.BUY if is_buy else OrderSide.SELL,
                size=Decimal(str(our_size)),
                price=Decimal(str(price)),
                leverage=leverage,
                reduce_only=reduce_only,
            )
        if not result:
            await _notify_copy_failure(
                symbol=symbol, direction=notification_side, target_size=target_size,
                follower_size=our_size, price=price, category="镜像挂单失败",
                reason=getattr(executor, "last_error", None) or "Executor returned no order id",
                fill_id=target_oid,
                stage="镜像交易",
            )
            return

        mirrored_orders[target_oid] = {
            "follower_oid": str(result), "symbol": symbol, "size": our_size,
            "price": price, "target_price": price, "target_size": target_size,
            "side": position_side.value, "leverage": leverage,
            "reduce_only": reduce_only,
            "active": True, "target_filled_size": 0.0,
        }
        logger.success(
            f"Mirrored target order: {symbol} {position_side.value} "
            f"target_oid={target_oid} follower_oid={result} size={our_size:.8f} price=${price:,.4f}"
        )
        if notifier and not order_data.get('_startup_snapshot'):
            await notifier.send_order_detected_notification(
                symbol=symbol, side=notification_side, size=our_size,
                entry_price=price, leverage=leverage, target_size=target_size,
                status="已镜像", target_leverage=target_leverage,
                target_oid=target_oid, follower_oid=str(result),
            )
    except Exception as e:
        logger.error(f"Error notifying new target order: {e}")
        try:
            await _notify_copy_failure(
                symbol=str(order_data.get("coin", "unknown")),
                direction=notification_side,
                target_size=abs(float(order_data.get("sz", order_data.get("origSz", 0)) or 0)),
                follower_size=0,
                price=float(order_data.get("limitPx", order_data.get("px", 0)) or 0),
                category="镜像挂单异常",
                reason=str(e),
                fill_id=str(order_data.get("_target_oid", order_data.get("oid", "")) or ""),
                stage="镜像交易",
            )
        except Exception as notify_exc:
            logger.error(f"Unable to send mirror failure notification: {notify_exc}")


async def on_order_cancel(order_data: dict):
    """Cancel the still-resting follower order for a target terminal cancel."""
    target_oid = str(order_data.get("_target_oid", order_data.get("oid", "")) or "")
    mirror = mirrored_orders.get(target_oid)
    if not mirror or not mirror.get("active"):
        return
    if mirror.get("merged_target_order_ids"):
        logger.info(
            f"Ignoring target cancellation for merged mirror {target_oid}; "
            "the shared follower order remains active"
        )
        return
    if not settings.copy_rules.cancel_mirrored_orders:
        return
    try:
        cancelled = await executor.cancel_order(mirror["symbol"], mirror["follower_oid"])
        if cancelled:
            mirror["active"] = False
            logger.info(
                f"Cancelled mirrored order after target cancellation: "
                f"target_oid={target_oid} follower_oid={mirror['follower_oid']}"
            )
        elif any(token in str(getattr(executor, "last_error", "")).lower() for token in ("not found", "already filled", "does not exist", "order was filled")):
            # The follower order may have filled before the target cancellation
            # arrived. There is no resting order left to cancel, and the filled
            # position must remain untouched.
            mirror["active"] = False
            logger.info(f"Follower mirror already filled/absent for target oid={target_oid}; no position reversal")
        else:
            await _notify_copy_failure(
                symbol=mirror["symbol"], direction="cancel", target_size=0,
                follower_size=mirror.get("size", 0), price=mirror.get("price", 0),
                category="联动撤单失败",
                reason=getattr(executor, "last_error", None) or "Follower cancel rejected",
                fill_id=target_oid,
                stage="镜像交易",
            )
    except Exception as exc:
        await _notify_copy_failure(
            symbol=mirror["symbol"], direction="cancel", target_size=0,
            follower_size=mirror.get("size", 0), price=mirror.get("price", 0),
            category="联动撤单异常", reason=str(exc), fill_id=target_oid,
            stage="镜像交易",
        )


async def on_order_update(order_data: dict):
    """Track target updates and replace a mirrored order when its price changes."""
    if is_stopped:
        return
    target_oid = str(order_data.get("_target_oid", order_data.get("oid", "")) or "")
    mirror = mirrored_orders.get(target_oid)
    if mirror:
        if mirror.get("merged_target_order_ids"):
            logger.info(
                f"Ignoring individual price update for merged mirror {target_oid}; "
                "the shared follower order keeps its aggregate price"
            )
            return
        status = str(order_data.get("_order_status", "") or "").lower()
        if status:
            mirror["target_status"] = status
        target_price = float(order_data.get("limitPx", order_data.get("px", 0)) or 0)
        if (
            settings.copy_rules.mirror_order_price
            and
            status in {"open", "resting"}
            and target_price > 0
            and abs(target_price - float(mirror.get("target_price", mirror.get("price", 0)))) > 1e-12
            and not mirror.get("replacing")
        ):
            mirror["replacing"] = True
            try:
                if not settings.copy_rules.cancel_mirrored_orders:
                    logger.warning(
                        f"Target order {target_oid} changed price, but mirrored cancellation is disabled; "
                        "keeping the original follower order"
                    )
                    return
                cancelled = await executor.cancel_order(mirror["symbol"], mirror["follower_oid"])
                if not cancelled:
                    await _notify_copy_failure(
                        symbol=mirror["symbol"], direction="replace", target_size=mirror.get("target_size", 0),
                        follower_size=mirror.get("size", 0), price=target_price,
                        category="改单撤旧失败",
                        reason=getattr(executor, "last_error", None) or "Follower cancel rejected",
                        fill_id=target_oid,
                        stage="镜像交易",
                    )
                    return
                mirrored_orders.pop(target_oid, None)
                await on_new_order(order_data)
            finally:
                replacement = mirrored_orders.get(target_oid)
                if replacement:
                    replacement["target_price"] = target_price
                else:
                    mirror["replacing"] = False
            return


def _fill_id(fill_data: dict) -> str:
    """Return the exchange trade id, with a stable fallback for malformed events."""
    trade_id = fill_data.get("tid")
    if trade_id is not None:
        return str(trade_id)
    return ":".join(str(fill_data.get(key, "")) for key in ("coin", "time", "oid", "sz", "px"))


def _remember_fill(fill_id: str) -> None:
    processed_fill_ids.add(fill_id)
    if len(processed_fill_ids) > MAX_PROCESSED_FILL_IDS:
        processed_fill_ids.clear()


def _target_position(symbol: str):
    if not monitor or not monitor.current_state:
        return None
    return next((position for position in monitor.current_state.positions if position.symbol == symbol), None)


async def _notify_copy_failure(
    *,
    symbol: str,
    direction: str,
    target_size: float,
    follower_size: float = 0.0,
    price: float = 0.0,
    category: str,
    reason: str,
    fill_id: str = "",
    stage: str = "成交跟单",
) -> None:
    """Send a best-effort Telegram diagnosis without masking the original failure."""
    _record_copy_skip(symbol, direction, category, reason, stage)
    logger.warning(
        f"Copy failure [{category}] {symbol} {direction}: {reason} "
        f"target={target_size:.8f} follower={follower_size:.8f}"
    )
    if notifier and stage != "成交跟单":
        try:
            await notifier.send_copy_failure_notification(
                symbol=symbol,
                side=direction or "unknown",
                target_size=target_size,
                follower_size=follower_size,
                price=price,
                category=category,
                reason=reason,
                fill_id=fill_id,
                stage=stage,
            )
        except Exception as exc:
            logger.error(f"Unable to send copy failure notification: {exc}")


async def on_order_fill(fill_data: dict):
    """Copy one target fill using its actual filled quantity.

    Target orders can be split into many fills. Copying the target's current
    position on each event compounds exposure, so all sizing starts from
    ``fill_data['sz']`` and each exchange trade id is handled at most once.
    """
    global trades_copied_count

    if is_stopped:
        logger.info("Bot is stopped - skipping fill copy")
        return

    target_oid = str(fill_data.get("oid", "") or "")
    if target_oid in pending_target_order_ids:
        pending_target_fills.setdefault(target_oid, []).append(fill_data)
        logger.info(
            f"Target fill {target_oid} arrived during pending-order merge; "
            "queueing it to prevent a duplicate follower order"
        )
        return
    mirror = mirrored_orders.get(target_oid)
    if mirror:
        # The follower already has a resting limit order for this target oid.
        # Its own fill event changes the follower position; submitting a new
        # market/limit order here would double the exposure.
        target_fill_size = abs(float(fill_data.get("sz", 0) or 0))
        mirror["target_filled_size"] = mirror.get("target_filled_size", 0.0) + target_fill_size
        if settings.simulated_trading and target_fill_size > 0:
            # A dry-run has no follower exchange stream, so project the
            # proportional filled quantity into the local simulated account.
            target_order_size = max(float(mirror.get("target_size", 0)), target_fill_size)
            follower_fill_size = target_fill_size * float(mirror.get("size", 0)) / target_order_size
            symbol = mirror["symbol"]
            side = mirror.get("side", "long")
            direction = str(fill_data.get("dir", ""))
            position = simulated_positions.get(symbol)
            is_close = bool(mirror.get("reduce_only"))
            if is_close:
                if position:
                    remaining = max(0.0, abs(position["size"]) - follower_fill_size)
                    if remaining <= 1e-12:
                        simulated_positions.pop(symbol, None)
                    else:
                        position["size"] = remaining if position["size"] > 0 else -remaining
            else:
                price = float(fill_data.get("px", mirror.get("price", 0)) or mirror.get("price", 0))
                if position is None:
                    simulated_positions[symbol] = {
                        "size": follower_fill_size if side == "long" else -follower_fill_size,
                        "entry_price": price,
                        "side": side,
                        "leverage": mirror.get("leverage", 1),
                        "value": follower_fill_size * price,
                        "margin_used": follower_fill_size * price / max(float(mirror.get("leverage", 1)), 1),
                    }
                else:
                    prior_size = abs(position["size"])
                    total_size = prior_size + follower_fill_size
                    position["entry_price"] = (
                        prior_size * position["entry_price"] + follower_fill_size * price
                    ) / total_size
                    position["size"] = total_size if position["size"] > 0 else -total_size
        if target_oid not in counted_mirror_order_ids:
            counted_mirror_order_ids.add(target_oid)
            trades_copied_count += 1
            _record_copy_success()
            _record_target_fill(
                str(fill_data.get("coin", "")),
                str(fill_data.get("dir", "")),
                target_fill_size,
            )
        logger.info(
            f"Target fill acknowledged for mirrored order {target_oid}; "
            "no duplicate follower order will be submitted"
        )
        _remember_fill(_fill_id(fill_data))
        return

    if is_paused:
        logger.warning("Bot is paused - skipping fill copy")
        return

    try:
        symbol = fill_data.get("coin", "")
        direction = str(fill_data.get("dir", "") or "")
        direction_lower = direction.lower()
        target_size = abs(float(fill_data.get("sz", 0)))
        price = float(fill_data.get("px", 0))
        fill_id = _fill_id(fill_data)

        if fill_id in processed_fill_ids:
            logger.info(f"Skipping already copied fill {fill_id}")
            return
        if not symbol or target_size <= 0 or price <= 0:
            logger.warning(f"Skipping malformed fill: {fill_data}")
            return
        # Spot events are not copyable: spot pairs are named "@<index>"
        # (e.g. "@142" = UBTC/USDC) and the exchange also emits
        # "Spot Dust Conversion" when it sweeps sub-dust balances. Both used to
        # fall through to the "unknown fill direction" warning on every sweep.
        if str(symbol).startswith("@") or "spot" in direction_lower or "dust" in direction_lower:
            logger.info(
                f"Ignoring spot event {symbol} ({direction}): only perps are mirrored"
            )
            # Dust conversions carry tid=0; remembering that would poison the
            # dedupe set for every other zero-id fill.
            if fill_id and fill_id != "0":
                _remember_fill(fill_id)
            return
        if ">" in direction:
            logger.warning(f"Skipping position flip until it can be reconciled safely: {direction}")
            return

        _record_target_fill(symbol, direction, target_size)

        is_closing = "close" in direction_lower or "reduce" in direction_lower
        is_opening = "open" in direction_lower or "add" in direction_lower
        if not (is_opening or is_closing):
            logger.warning(f"Skipping unknown fill direction: {direction}")
            return

        if "long" in direction_lower:
            position_side = PositionSide.LONG
        elif "short" in direction_lower:
            position_side = PositionSide.SHORT
        else:
            position_side = PositionSide.LONG if fill_data.get("side") == "B" else PositionSide.SHORT

        follower_state = None
        follower_dex_state = None
        follower_balance = simulated_balance
        if not settings.simulated_trading:
            follower_state = await client.get_user_state(settings.hyperliquid.wallet_address)
            if follower_state is None:
                logger.error("Unable to read follower wallet state; skipping fill")
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           price=price, category="账户查询失败", reason="Unable to read follower wallet state",
                                           fill_id=fill_id)
                return
            follower_balance = await client.get_portfolio_account_value(
                settings.hyperliquid.wallet_address
            )
            if follower_balance is None:
                logger.error("Unable to read follower wallet equity; skipping fill")
                return
            follower_dex_state = await client.get_user_state(
                settings.hyperliquid.wallet_address,
                dex=perp_dex_for_symbol(symbol),
            )
            if follower_dex_state is None:
                logger.error(f"Unable to read {perp_dex_for_symbol(symbol) or 'default'} DEX state; skipping fill")
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           price=price, category="DEX账户查询失败",
                                           reason=f"Unable to read {perp_dex_for_symbol(symbol) or 'default'} DEX state",
                                           fill_id=fill_id)
                return

        target_position = _target_position(symbol)
        if target_position is None and is_opening and monitor:
            # The fill is the source of truth, while the REST position
            # snapshot can lag the WebSocket event by a few hundred ms.
            # Refresh once before deciding that an opening fill is invalid.
            logger.info(
                f"Target position snapshot missing for opening fill {symbol}; "
                "refreshing before copy"
            )
            await monitor.get_current_state()
            target_position = _target_position(symbol)
        if is_closing:
            if settings.simulated_trading:
                simulated_position = simulated_positions.get(symbol)
                follower_size = abs(simulated_position["size"]) if simulated_position else 0
                follower_side = simulated_position.get("side") if simulated_position else None
            else:
                follower_position = next(
                    (position for position in follower_dex_state.positions if position.symbol == symbol), None
                )
                follower_size = follower_position.size if follower_position else 0
                follower_side = follower_position.side.value if follower_position else None

            if follower_size <= 0:
                # The target reduced a position the follower does not hold
                # (e.g. it was already closed by the take-profit rule, or was
                # never copied). A reduce-only order would be rejected, so
                # mirror the fill as an ordinary opening order in the fill's
                # own direction: Close Short is a BUY and opens a LONG.
                opened_side = (
                    PositionSide.SHORT
                    if position_side == PositionSide.LONG
                    else PositionSide.LONG
                )
                logger.info(
                    f"No follower {position_side.value} position for {symbol}; "
                    f"mirroring {direction} as a new {opened_side.value} position"
                )
                is_closing = False
                is_opening = True
                position_side = opened_side
            elif follower_side != position_side.value:
                logger.info(f"No matching follower {position_side.value} position for {symbol}; skipping reduce-only fill")
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           price=price, category="没有匹配的跟随仓位",
                                           reason=f"Follower holds {follower_side} position, not {position_side.value}; reduce-only close skipped",
                                           fill_id=fill_id)
                return

        if is_closing:
            target_pre_close_size = float(fill_data.get("_target_pre_close_size", 0.0))
            if (
                target_pre_close_size <= 0
                and target_position is not None
                and target_position.side == position_side
            ):
                target_pre_close_size = target_position.size + target_size

            our_size, close_ratio = calculate_scaled_close_size(
                target_fill_size=target_size,
                target_pre_close_size=target_pre_close_size,
                follower_size=follower_size,
            )
            target_fully_closed = (
                target_pre_close_size > 0
                and target_size >= target_pre_close_size - 1e-12
            )
            if our_size <= 0:
                logger.warning(f"Cannot calculate proportional close size for {symbol}; skipping safely")
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           follower_size=follower_size, price=price, category="比例计算失败",
                                           reason="Calculated proportional close size is zero", fill_id=fill_id)
                return
            logger.info(
                f"Proportional close for {symbol}: target closed {close_ratio:.2%}; "
                f"follower closes {our_size:.8f} of {follower_size:.8f}"
            )
            # A partial close below the exchange minimum ($10, or one lot if
            # larger) must wait for more fills from the same target order.
            # Hyperliquid exempts a single reduce-only order that closes the
            # whole position, so a full close goes out even below the floor.
            min_value = await min_order_notional(symbol, price)
            if (
                min_value is not None
                and our_size * price < min_value
                and not target_fully_closed
            ):
                logger.info(
                    f"Reduce-only partial close for {symbol} is below the "
                    f"exchange minimum (${min_value:.2f}); leaving it open"
                )
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           follower_size=our_size, price=price, category="低于最小下单金额",
                                           reason=(
                                               f"Partial reduce-only ${our_size * price:.2f} is below the "
                                               f"${min_value:.2f} exchange minimum; waiting for a larger "
                                               "reduction or a full close"
                                           ),
                                           fill_id=fill_id)
                return

            order_side = OrderSide.SELL if position_side == PositionSide.LONG else OrderSide.BUY
            leverage = 1
            async with trade_execution_lock:
                if is_stopped:
                    logger.info("Bot stopped while preparing close fill; no exchange request sent")
                    return
                result = await executor.execute_market_order(
                    symbol=symbol,
                    side=order_side,
                    size=Decimal(str(our_size)),
                    reduce_only=True,
                )
        else:
            target_balance = await client.get_portfolio_account_value(settings.target_wallet)
            if settings.copy_rules.auto_adjust_size:
                if target_balance is None or target_balance <= 0:
                    logger.error("Target balance is unavailable; skipping fill")
                    await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                               price=price, category="目标账户余额无效", reason="Target balance is zero or unavailable",
                                               fill_id=fill_id)
                    return
                our_size = target_size * (follower_balance / target_balance)
            else:
                our_size = target_size

            if our_size <= 0:
                logger.warning("Skipping fill because calculated size is zero")
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           price=price, category="跟单数量为零", reason="Calculated follower size is zero",
                                           fill_id=fill_id)
                return

            target_leverage = target_position.leverage if target_position else 1.0
            if target_position is None:
                logger.warning(
                    f"Target position still unavailable for opening fill {symbol}; "
                    "copying with conservative 1x leverage"
                )
            leverage = calculate_adjusted_leverage(
                target_leverage=target_leverage,
                adjustment_ratio=settings.leverage.adjustment_ratio,
                symbol=symbol,
                max_leverage=await executor.get_max_leverage(symbol),
            )
            if settings.simulated_trading:
                follower_position = simulated_positions.get(symbol)
                open_positions = len(simulated_positions)
            else:
                follower_position = next(
                    (position for position in follower_dex_state.positions if position.symbol == symbol), None
                )
                open_positions = len(follower_state.positions)

            max_order_notional = await get_follower_order_notional_cap(
                symbol,
                OrderSide.BUY if position_side == PositionSide.LONG else OrderSide.SELL,
                leverage,
                dex_state=follower_dex_state,
                prepare_leverage=True,
            )
            if max_order_notional is None:
                logger.error(f"Unable to read available order capacity for {symbol}")
                await _notify_copy_failure(
                    symbol=symbol, direction=direction, target_size=target_size,
                    follower_size=our_size, price=price, category="可交易额度查询失败",
                    reason="Unable to read the follower's available order capacity",
                    fill_id=fill_id,
                )
                return
            if max_order_notional <= 0:
                await _notify_copy_failure(
                    symbol=symbol, direction=direction, target_size=target_size,
                    follower_size=our_size, price=price, category="保证金不足",
                    reason=f"Available order capacity for {symbol} is ${max_order_notional:.2f}",
                    fill_id=fill_id,
                )
                return

            if (
                settings.copy_rules.max_open_trades is not None
                and follower_position is None
                and open_positions >= settings.copy_rules.max_open_trades
            ):
                logger.warning(f"Max open trades limit reached ({open_positions}/{settings.copy_rules.max_open_trades}); skipping {symbol}")
                await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                           follower_size=our_size, price=price, category="达到最大持仓数",
                                           reason=f"Open positions {open_positions} >= limit {settings.copy_rules.max_open_trades}", fill_id=fill_id)
                return

            max_size_from_margin = max_order_notional / price
            if settings.simulated_trading:
                # simulated_positions holds plain dicts, not Position objects.
                existing_position_value = (
                    abs(float(follower_position.get("size", 0.0) or 0.0)) * price
                    if follower_position else 0.0
                )
            else:
                existing_position_value = follower_position.notional_value if follower_position else 0.0
            remaining_position_value = remaining_position_budget(existing_position_value)
            max_size_from_position_limit = (
                remaining_position_value / price
                if remaining_position_value is not None else float("inf")
            )
            our_size = min(our_size, max_size_from_margin, max_size_from_position_limit)
            min_value = await min_order_notional(symbol, price)
            if min_value is not None and our_size * price < min_value:
                # Only main-DEX perps (and partial closes on any venue) can be
                # held back here: HIP-3 symbols carry the one-tick floor only,
                # so a small xyz: fill is sent immediately instead of waiting
                # for enough volume to accumulate.
                logger.warning(
                    f"Skipping {symbol}: copied fill value ${our_size * price:.2f} is below "
                    f"the exchange minimum (${min_value:.2f}) after margin/position-cap limits"
                )
                await _notify_copy_failure(
                    symbol=symbol, direction=direction, target_size=target_size,
                    follower_size=our_size, price=price, category="低于最小下单金额",
                    reason=(
                        f"Follower ${our_size * price:.2f} is below the "
                        f"${min_value:.2f} exchange minimum after margin/position-cap limits"
                    ),
                    fill_id=fill_id,
                )
                return

            order_side = OrderSide.BUY if position_side == PositionSide.LONG else OrderSide.SELL
            async with trade_execution_lock:
                if is_stopped:
                    logger.info("Bot stopped while preparing opening fill; no exchange request sent")
                    return
                if settings.copy_rules.use_limit_orders:
                    result = await executor.execute_limit_order(
                        symbol=symbol,
                        side=order_side,
                        size=Decimal(str(our_size)),
                        price=Decimal(str(price)),
                        leverage=leverage,
                    )
                else:
                    result = await executor.execute_market_order(
                        symbol=symbol,
                        side=order_side,
                        size=Decimal(str(our_size)),
                        leverage=leverage,
                    )

        if not result:
            executor_reason = getattr(executor, "last_error", None) or "Executor returned no order id"
            logger.error(
                f"Failed to copy fill {fill_id}: executor returned no order id; "
                f"symbol={symbol} direction={direction} size={our_size:.8f} "
                f"notional=${our_size * price:.2f} simulated={settings.simulated_trading}"
            )
            await _notify_copy_failure(symbol=symbol, direction=direction, target_size=target_size,
                                       follower_size=our_size, price=price, category="交易所拒绝或执行器失败",
                                       reason=executor_reason, fill_id=fill_id)
            return

        _remember_fill(fill_id)
        trades_copied_count += 1
        _record_copy_success()
        logger.success(
            f"Fill copied: {symbol} {order_side.value} size={our_size:.8f} "
            f"target_size={target_size:.8f} reduce_only={is_closing}"
        )

        if settings.simulated_trading:
            position = simulated_positions.get(symbol)
            if is_opening:
                if position is None:
                    position = {"size": 0.0, "entry_price": 0.0, "side": position_side.value}
                    simulated_positions[symbol] = position
                previous_size = abs(position["size"])
                total_size = previous_size + our_size
                position["entry_price"] = (
                    ((previous_size * position["entry_price"]) + (our_size * price)) / total_size
                )
                position["size"] = total_size if position_side == PositionSide.LONG else -total_size
                position["side"] = position_side.value
            elif position is not None:
                remaining = max(0.0, abs(position["size"]) - our_size)
                if remaining == 0:
                    del simulated_positions[symbol]
                else:
                    position["size"] = remaining if position_side == PositionSide.LONG else -remaining

        if notifier:
            notification_sent = await notifier.send_trade_notification(
                symbol=symbol,
                side=order_side.value,
                size=our_size,
                entry_price=price,
                leverage=leverage,
                target_size=target_size,
                is_simulated=settings.simulated_trading,
            )
            if not notification_sent:
                logger.error(
                    f"Copy succeeded but Telegram notification failed for {fill_id}"
                )
    except Exception as exc:
        logger.exception(f"Error copying fill: {exc}")
        await _notify_copy_failure(
            symbol=str(fill_data.get("coin", "unknown")),
            direction=str(fill_data.get("dir", "unknown")),
            target_size=abs(float(fill_data.get("sz", 0) or 0)),
            price=float(fill_data.get("px", 0) or 0),
            category="程序异常", reason=str(exc), fill_id=_fill_id(fill_data)
        )


# Telegram bot callback functions
async def get_status() -> str:
    """Get current bot status for Telegram"""
    uptime = (datetime.now(SHANGHAI_TZ) - bot_start_time).total_seconds() / 3600 if bot_start_time else 0
    
    follower_state = None if settings.simulated_trading else await _get_follower_state()
    
    if settings.simulated_trading:
        balance = simulated_balance
        pnl = simulated_pnl
    else:
        balance = await get_follower_balance() or 0
        pnl = follower_state.unrealized_pnl if follower_state else 0
    
    status_emoji = "🔴" if is_stopped else ("🟢" if not is_paused else "⏸️")
    status_text = "已停止（发 /start 恢复）" if is_stopped else ("运行中" if not is_paused else "已暂停（发 /start 恢复）")
    if wallet_unfunded:
        status_emoji = "💸"
        status_text = "跟单已停止（钱包无资金，入金后发 /start）"
    mode = "模拟" if settings.simulated_trading else "实盘"
    if settings.simulated_trading:
        position_lines = []
        for symbol, position in simulated_positions.items():
            size = abs(float(position.get("size", 0) or 0))
            entry = float(position.get("entry_price", 0) or 0)
            position_lines.append(
                f"• {html.escape(symbol)} {str(position.get('side', 'unknown')).upper()}："
                f"数量 {size:.6f}｜开仓价 ${entry:,.2f}｜"
                f"持仓成本 ${size * entry:,.2f}｜"
                f"未实现盈亏 ${float(position.get('unrealized_pnl', 0)):+,.2f}"
            )
    else:
        position_lines = [
            f"• {html.escape(position.symbol)} {position.side.value.upper()}："
            f"数量 {abs(position.size):,.6f}｜开仓价 ${position.entry_price:,.2f}｜"
            f"持仓成本 ${abs(position.size) * position.entry_price:,.2f}｜"
            f"未实现盈亏 ${position.unrealized_pnl:+,.2f}"
            for position in (follower_state.positions if follower_state else [])
        ]
    position_details = "\n".join(position_lines) if position_lines else "暂无持仓"

    funding_note = (
        "钱包净值 $0，/orders /copyloss /close 已禁用；入金后发 /start"
        if wallet_unfunded
        else "正常"
    )

    return f"""
📊 <b>跟单运行状态</b>

{status_emoji} <b>状态：</b>{status_text}
🎮 <b>模式：</b>{mode}
👤 <b>目标：</b><code>{settings.target_wallet[:10]}...{settings.target_wallet[-6:]}</code>
💼 <b>账户余额：</b>${balance:,.2f}
📈 <b>未实现盈亏：</b>${pnl:,.2f}
📊 <b>已复制成交：</b>{trades_copied_count}
{copy_activity_text()}
{take_profit_status_text(balance)}
{target_loss_copy_status_text()}
📍 <b>持仓数：</b>{len(simulated_positions) if settings.simulated_trading else (len(follower_state.positions) if follower_state else 0)}

<b>自己的持仓</b>
{position_details}
⏰ <b>运行时长：</b>{uptime:.1f} 小时

<b>仓位模式：</b>{settings.sizing.mode.title()}
<b>杠杆：</b>目标杠杆的 {settings.leverage.adjustment_ratio} 倍
<b>追入旧仓位：</b>{existing_position_policy_text()}
<b>资金限制：</b>{funding_note}
<b>版本：</b>{build_stamp()}
    """.strip()


async def get_orders() -> list:
    """Get open orders from the follower account for Telegram."""
    state = await _get_follower_state() if not settings.simulated_trading else None
    if not state:
        return []
    
    orders = []
    for order in state.orders:
        orders.append({
            'symbol': order.symbol,
            'side': order.side,
            'size': order.size,
            'price': order.price,
            'order_type': order.order_type,
            'trigger_price': getattr(order, 'trigger_price', None)
        })
    
    return orders


async def _get_follower_state():
    """Read the account that receives copied orders, never the target account."""
    if settings.simulated_trading or not client or not settings.hyperliquid.wallet_address:
        return None
    return await client.get_user_state(settings.hyperliquid.wallet_address)


async def read_target_positions() -> Optional[list]:
    """Target's open positions as of *now*, not as of its last event.

    ``monitor.current_state`` is event-driven: it refreshes when the target
    trades or changes an order, so a quiet hour leaves the marks — and the
    unrealized PnL derived from them — frozen at whenever the target last
    acted. Equity is read fresh every time, so a report that mixed the two
    showed a moving denominator against a static numerator: the ratio changed,
    the profit did not.

    Anything read-only that reports target numbers (the hourly audit,
    ``/copyloss``) asks the exchange here and only falls back to the cached
    snapshot when that read fails. The copy path keeps using the monitor
    snapshot, because a fill must be judged against the book as it was when the
    fill landed, not one fetched a moment later.
    """
    if client is not None and settings.target_wallet:
        try:
            fresh = await client.get_user_state(settings.target_wallet)
        except Exception as exc:
            logger.error(f"Failed to read fresh target state: {exc}")
            fresh = None
        if fresh is not None:
            return fresh.positions
        logger.warning("Fresh target state unavailable; using the cached snapshot")
    if monitor is not None and monitor.current_state is not None:
        return monitor.current_state.positions
    return None


def _format_performance(performance: dict) -> str:
    lines = []
    for label in ("24H", "7D", "30D"):
        item = performance.get(label) if performance else None
        if not item:
            lines.append(f"• {label}：暂无数据")
            continue
        change = item["change"]
        emoji = "📈" if change >= 0 else "📉"
        lines.append(f"• {label}：{emoji} ${change:+,.2f} ({item['change_pct']:+.2f}%)")
    return "\n".join(lines)


def _wallet_label(address: str) -> str:
    if not address:
        return "未配置"
    return f"{address[:10]}...{address[-6:]}"


def _wallet_full(address: Optional[str]) -> str:
    """Return the complete address for surfaces used to verify what is running.

    ``/pnl`` is where a user checks which wallets are actually involved, so a
    truncated label is useless there — copy the full 42-character address.
    """
    return html.escape(address) if address else "未配置"


async def get_pnl() -> str:
    """Get PnL for Telegram"""
    # Refresh independently of the monitor cache.  The monitor's snapshot is
    # used for event reconciliation and must not be overwritten by a command.
    target_state = (
        await client.get_user_state(settings.target_wallet)
        if client else None
    )
    follower_state = None
    
    if settings.simulated_trading:
        balance = simulated_balance
        equity = simulated_balance
        pnl = simulated_pnl
        mode = "模拟"
    else:
        follower_state = await _get_follower_state()
        equity = await get_follower_balance() or 0
        balance = equity
        pnl = follower_state.unrealized_pnl if follower_state else 0
        mode = "实盘"

    target_performance = await client.get_portfolio_performance(settings.target_wallet) if client else {}
    follower_performance = (
        await client.get_portfolio_performance(settings.hyperliquid.wallet_address)
        if client and not settings.simulated_trading and settings.hyperliquid.wallet_address else {}
    )
    target_line = _wallet_full(settings.target_wallet)
    follower_line = (
        _wallet_full(settings.hyperliquid.wallet_address)
        if not settings.simulated_trading
        else "模拟账户"
    )
    target_equity = (
        await client.get_portfolio_account_value(settings.target_wallet)
        if client and target_state else None
    )
    target_positions = "\n".join(
        f"• {html.escape(position.symbol)} {position.side.value.upper()}："
        f"{position.size:,.6f}｜杠杆 {position.leverage:g}x｜"
        f"入场 ${position.entry_price:,.4f}｜当前 ${position.current_price:,.4f}｜"
        f"未实现盈亏 ${position.unrealized_pnl:+,.2f}"
        for position in target_state.positions
    ) if target_state and target_state.positions else "暂无合约持仓"
    target_summary = (
        f"账户总金额：${target_equity:,.2f}｜Perps 持仓数：{len(target_state.positions)}｜"
        f"未实现盈亏：${target_state.unrealized_pnl:,.2f}"
        if target_equity is not None and target_state
        else "账户净值 / 盈亏数据暂不可用"
    )
    history_note = "模拟模式不提供跟随账户链上历史" if settings.simulated_trading else "按账户净值计算，充值/提现会影响结果"
    return f"""
💰 <b>账户盈亏摘要</b>

🎮 <b>模式：</b>{mode}

<b>跟随钱包：</b><code>{follower_line}</code>
• 余额：${balance:,.2f}
• 权益：${equity:,.2f}
• 未实现盈亏：${pnl:,.2f}

<b>跟随钱包周期净值变化</b>
{_format_performance(follower_performance) if not settings.simulated_trading else '• 24H/7D/30D：模拟模式暂无链上历史'}

<b>目标钱包：</b><code>{target_line}</code>
• {target_summary}
<b>目标钱包持仓</b>
{target_positions}
<b>目标钱包周期净值变化</b>
{_format_performance(target_performance)}

<b>本次运行：</b>
• 已复制成交：{trades_copied_count}
• 跟随持仓数：{len(simulated_positions) if settings.simulated_trading else (len(follower_state.positions) if follower_state else 0)}

<i>{history_note}</i>
    """.strip()


EXPLORER_ADDRESS_URL = "https://app.hyperliquid.xyz/explorer/address/{address}"
# The exchange floors a wipeout at -100%; anything past +1000% means the
# denominator (average equity in the window) was dust, not trading skill.
LEADERBOARD_ROI_CAP_PCT = 1000.0


def _is_wallet_address(value: str) -> bool:
    """True for a well-formed 0x address; the leaderboard dapp skips bad ones."""
    return bool(re.fullmatch(r"0x[a-f0-9]{40}", value or ""))


def _button_roi_pct(roi: Optional[float]) -> str:
    """ROI squeezed for a Telegram button: +614% / +61.4% / -12.34%.

    The exchange's ROI is ``window pnl / average equity in the window``. A
    +80,000% row is a wallet that started the window with a few dollars of
    equity: the ratio is arithmetic on a near-zero denominator, not a return
    anyone could copy. Past the cap it is shown as a floor (">+1000%").
    """
    if roi is None:
        return "—"
    if roi >= LEADERBOARD_ROI_CAP_PCT:
        return ">+1000%"
    if roi <= -100.0:
        return "-100%"
    if abs(roi) >= 100:
        return f"{roi:+,.0f}%"
    if abs(roi) >= 10:
        return f"{roi:+.1f}%"
    return f"{roi:+.2f}%"


def _compact_usd(value: Optional[float]) -> str:
    """Short dollar figure: $61.3M instead of $61,248,565."""
    if value is None:
        return "暂无"
    for cutoff, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= cutoff:
            return f"${value / cutoff:,.1f}{suffix}"
    return f"${value:,.0f}"


def _button_usd(value: Optional[float]) -> str:
    """+$61.3M / -$4.6K, sized for a button label."""
    if value is None:
        return "—"
    return ("+" if value >= 0 else "-") + _compact_usd(abs(value))


async def get_leaderboard(window: str, sort_by: str, page: int = 0) -> tuple[str, int, list[tuple[int, str, str, str]]]:
    """Build one page of the public leaderboard as a header plus row buttons.

    The arguments are returned rather than rendered inline because the readable
    form *is* the keyboard: one button per rank carrying ``收益率 · 收益额``, so
    the numbers and the thing you tap are the same object. The third element is
    ``(rank, label, address, summary)`` for every row that has a usable address.

    ROI comes from the exchange as ``window pnl / average equity in the window``
    (``client.get_leaderboard`` converts the fraction to a percentage). Because
    the denominator is capital, a deposit can only enlarge it — deposits dilute
    the ratio and can never manufacture a positive return, which is the
    "实际收益" this board is meant to show.
    """
    labels = {"day": "24H", "week": "7D", "month": "30D"}
    sort_labels = {"pnl": "收益额", "roi": "收益率"}
    page_size = 10
    rows = await client.get_leaderboard(window, sort_by, limit=200) if client else []
    title = f"🏆 <b>Hyperliquid 收益排行榜</b>\n周期：{labels[window]}｜排序：{sort_labels[sort_by]}"
    if not rows:
        return title + "\n\n暂无数据。公开排行榜接口暂不可用或未返回该周期数据。", 0, []

    total_pages = (len(rows) + page_size - 1) // page_size
    page = min(max(page, 0), total_pages - 1)
    start = page * page_size
    page_rows = rows[start:start + page_size]

    entries: list[tuple[int, str, str, str]] = []
    unusable: list[str] = []
    for index, row in enumerate(page_rows, start + 1):
        address = str(row.get("address", "")).lower()
        name = str(row.get("name") or "").strip()
        if not _is_wallet_address(address):
            unusable.append(f"{index}. {html.escape(name) or '未命名'}")
            continue
        roi = _button_roi_pct(row.get("roi"))
        pnl = _button_usd(row.get("pnl"))
        # Sort key first: the number the board is ranked by is the one people scan.
        summary = f"{roi}·{pnl}" if sort_by == "roi" else f"{pnl}·{roi}"
        entries.append((index, name, address, summary))

    lines = [f"{title}\n第 {page + 1}/{total_pages} 页｜前 {len(rows)} 名", ""]
    if unusable:
        lines.append("以下排名没给出可用地址，无法查询：" + "、".join(unusable))
        lines.append("")
    lines.append(
        f"点下方编号查看该地址的账户与最近成交；按钮依次是"
        f"{'收益率 · 收益额' if sort_by == 'roi' else '收益额 · 收益率'}。"
    )
    if sort_by == "roi":
        lines.append(
            f"<i>收益率榜只统计周期平均权益 ≥ ${LEADERBOARD_MIN_ROI_BASE_USD:,.0f} 的账户，"
            "剔除分母趋零（起始资金几美元）刷出来的五位数收益率。</i>"
        )
    lines.append(
        "<i>收益率 = 周期收益额 ÷ 该周期平均权益，入金只摊薄不虚增，即实际交易收益；"
        f">+{LEADERBOARD_ROI_CAP_PCT:,.0f}% 标为下限。</i>"
    )
    return "\n".join(lines), total_pages, entries


async def get_wallet_report(address: str, fill_limit: int = 30) -> str:
    """Format public account performance and recent fills for Telegram."""
    if not client:
        return "❌ Hyperliquid 客户端尚未初始化。"

    state = await client.get_user_state(address)
    total_equity = await client.get_portfolio_account_value(address)
    performance = await client.get_portfolio_performance(address)
    fills = await client.get_user_fills(address, fill_limit)
    # Spot fills are labeled "@<pair index>" by the exchange; resolve them to a
    # readable pair name so a dust conversion is not reported as mystery text.
    spot_labels = (
        await client.get_spot_pair_labels()
        if any(str(fill["symbol"]).startswith("@") for fill in fills)
        else {}
    )
    if state and total_equity is not None:
        account_summary = (
            f"• 账户总金额：${total_equity:,.2f}\n"
            f"• 未实现盈亏：${state.unrealized_pnl:,.2f}\n"
            f"• 当前持仓：{len(state.positions)}｜挂单：{len(state.orders)}"
        )
    elif state:
        account_summary = (
            "• 账户总金额暂不可用（portfolio 数据缺失）\n"
            f"• 未实现盈亏：${state.unrealized_pnl:,.2f}\n"
            f"• 当前持仓：{len(state.positions)}｜挂单：{len(state.orders)}"
        )
    else:
        account_summary = "• 当前账户状态暂不可用"

    lines = [
        "🔎 <b>Hyperliquid 公开账户查询</b>",
        f'<a href="{EXPLORER_ADDRESS_URL.format(address=address)}">{html.escape(address)}</a>'
        "（点地址看链上完整记录）",
        "",
        "<b>账户状态</b>",
        account_summary,
        "",
        "<b>周期净值变化</b>",
        _format_performance(performance),
        "",
        f"<b>最近成交（{len(fills)} 笔）</b>",
    ]
    if not fills:
        lines.append("暂无可用成交记录。")
    else:
        for index, fill in enumerate(fills, 1):
            timestamp = (
                datetime.fromtimestamp(fill["timestamp"] / 1000, timezone.utc)
                .astimezone(SHANGHAI_TZ)
                .strftime("%m-%d %H:%M UTC+8")
                if fill["timestamp"] else "时间未知"
            )
            direction = fill["direction"] or fill["side"] or "未知方向"
            symbol_label = spot_labels.get(str(fill["symbol"]))
            display_symbol = f"{symbol_label} 现货" if symbol_label else fill["symbol"]
            lines.append(
                f"<b>{index}. {html.escape(display_symbol)}</b> {html.escape(direction)}\n"
                f"   数量：{fill['size']:,.6f}｜价格：${fill['price']:,.4f}\n"
                f"   时间：{timestamp}"
            )
            details = []
            if fill["closed_pnl"] is not None:
                details.append(f"已实现盈亏：${fill['closed_pnl']:+,.2f}")
            if fill["fee"] is not None:
                details.append(f"手续费：${fill['fee']:,.4f}")
            if details:
                lines.append("   " + "｜".join(details))

    lines.append("\n<i>净值变化包含充值/提现影响；最近成交按交易所 fills 返回，非按开平仓配对后的完整交易。</i>")
    return "\n".join(lines)


async def blocked_command_text() -> Optional[str]:
    """Async wrapper for the Telegram bot's command gate."""
    return unfunded_block_text()


async def refresh_funding_state() -> tuple[bool, str]:
    """Re-read the live wallet's equity and clear the unfunded flag if funded.

    Returns ``(funded, text)`` where ``text`` is the message to show the
    operator: the reason it is still blocked, or a confirmation of the balance
    that was just picked up.
    """
    global wallet_unfunded, simulated_balance

    if settings.simulated_trading or not wallet_unfunded:
        return True, ""

    address = settings.hyperliquid.wallet_address
    if not client or not address:
        return False, "❌ 机器人尚未就绪或未配置跟随钱包，稍后再试。"

    equity = await client.get_portfolio_account_value(address)
    if equity is None:
        return False, "❌ 读取跟随钱包净值失败（网络或接口问题），跟单仍处于停止状态。"
    if equity <= 0:
        return False, (
            "💸 <b>跟随钱包净值仍为 $0.00</b>\n\n"
            f"钱包：<code>{address}</code>\n"
            "跟单保持停止；入金后重新发 /start 即可恢复。"
        )

    simulated_balance = equity
    target_equity = await client.get_portfolio_account_value(settings.target_wallet)
    if target_equity and target_equity > 0:
        # Ratio was 0 while unfunded; recompute from the money that actually
        # arrived so the first copied order is not sized against a stale $0.
        settings.sizing.portfolio_ratio = equity / target_equity
    wallet_unfunded = False
    logger.success(
        f"💰 Follower wallet funded: ${equity:,.2f} — copying enabled again"
    )
    return True, f"💰 检测到跟随钱包资金 <b>${equity:,.2f}</b>\n"


async def handle_start() -> str:
    """/start: start or resume copying.

    Merged from the old /start (help text only) and /resume: a paused bot is
    unpaused, a stopped bot gets a fresh monitor and the monitor loop is woken
    up, so a stop no longer requires a container restart to undo.
    """
    global is_paused, is_stopped, paused_since, monitor

    if not client or not executor:
        return "❌ 机器人尚未就绪，请稍后再试。"

    # A wallet that started at $0 keeps copying stopped until money shows up;
    # /start is the only place that re-checks, so no polling loop is needed.
    funded_note = ""
    if wallet_unfunded:
        funded, funded_note = await refresh_funding_state()
        if not funded:
            return funded_note
        if not is_stopped:
            is_paused = False
            paused_since = None
            logger.warning("▶️ Copying re-enabled after the wallet was funded")
            return funded_note + "已恢复跟单（此前因钱包无资金而停止）。"

    if is_stopped:
        # A fresh monitor gives a clean event baseline, exactly like a target
        # switch: no historical fills are replayed after the gap.
        new_monitor = WalletMonitor(
            settings.target_wallet,
            settings.hyperliquid.api_url,
            settings.hyperliquid.ws_url,
            fill_polling_enabled=settings.copy_rules.fill_polling_enabled,
            fill_poll_interval_seconds=settings.copy_rules.fill_poll_interval_seconds,
        )
        configure_monitor_callbacks(new_monitor)
        monitor = new_monitor
        is_stopped = False
        is_paused = False
        paused_since = None
        restart_requested.set()
        logger.warning("▶️ Bot resumed by /start after being stopped")
        return funded_note + "▶️ 已恢复跟单：已重新连接目标监控，继续复制新成交（仓位保持不变）。"

    if is_paused:
        is_paused = False
        paused_since = None
        logger.info("▶️ Bot resumed by /start")
        return "▶️ 已恢复复制新成交（此前为暂停状态）。"

    return "ℹ️ 机器人本来就在运行中，无需启动。"


async def handle_close(
    selection: Optional[list[str]] = None,
    confirm: bool = False,
) -> str:
    """/close: close the follower's own positions, chosen by number or symbol.

    Manual by design and deliberately independent of the copy state: /stop
    keeps positions on purpose, so closing must work while the bot is paused
    or stopped. Without ``confirm`` it only lists what would be closed, because
    in live mode every item is a real reduce-only market order.
    """
    if not client or not executor:
        return "❌ 机器人尚未就绪，请稍后再试。"
    blocked = unfunded_block_text()
    if blocked:
        return blocked

    # Read the follower's own book, never the target's cached positions.
    if settings.simulated_trading:
        book: list[dict] = []
        for symbol, data in simulated_positions.items():
            size = float(data.get("size", 0.0) or 0.0)
            if size == 0:
                continue
            side = str(data.get("side") or ("LONG" if size > 0 else "SHORT")).upper()
            entry = float(data.get("entry_price", 0.0) or 0.0)
            book.append({
                "symbol": symbol,
                "side": side,
                "size": abs(size),
                "entry_price": entry,
                "unrealized_pnl": 0.0,
            })
    else:
        follower_state = await _get_follower_state()
        if follower_state is None:
            return (
                "❌ 无法读取跟随钱包当前持仓，已取消。\n"
                "请稍后重试；若持续失败，检查 API 连接或钱包地址配置。"
            )
        book = [
            {
                "symbol": position.symbol,
                "side": position.side.value.upper(),
                "size": abs(float(position.size)),
                "entry_price": float(position.entry_price),
                "unrealized_pnl": float(position.unrealized_pnl or 0.0),
            }
            for position in follower_state.positions
            if abs(float(position.size)) > 0
        ]

    if not book:
        return "ℹ️ 跟随账户当前没有任何持仓，无需平仓。"

    # Selection: 1-based numbers into this list, or symbol substrings
    # (case-insensitive, so "btc" matches "BTC" and "skhx" matches "xyz:SKHX").
    chosen: list[dict] = []
    unknown: list[str] = []
    if selection:
        wanted: list[dict] = []
        for token in selection:
            token = token.strip()
            if not token:
                continue
            if token.lower() in ("all", "全部"):
                wanted = list(book)
                break
            if token.isdigit():
                number = int(token)
                if 1 <= number <= len(book):
                    if book[number - 1] not in wanted:
                        wanted.append(book[number - 1])
                else:
                    unknown.append(token)
                continue
            matches = [
                row for row in book
                if token.lower() in row["symbol"].lower()
            ]
            if matches:
                for row in matches:
                    if row not in wanted:
                        wanted.append(row)
            else:
                unknown.append(token)
        if unknown:
            listed = "、".join(html.escape(str(item)) for item in unknown)
            return (
                f"❌ 无法识别的序号或币种：{listed}\n"
                f"当前可选 1-{len(book)}。发送 <code>/close</code> 查看列表。"
            )
        chosen = wanted
    else:
        chosen = list(book)

    lines = [
        f"🔻 <b>平仓{'（预览）' if not confirm else ''}</b>｜"
        f"{'模拟' if settings.simulated_trading else '实盘'}",
        "",
    ]
    selected_ids = {id(row) for row in chosen}
    total_value = 0.0
    for index, row in enumerate(book, 1):
        current_price = await _close_reference_price(row["symbol"], row["entry_price"])
        value = row["size"] * current_price
        picked = " ✅" if id(row) in selected_ids else ""
        total_value += value
        lines.append(
            f"{index}. {html.escape(row['symbol'])} {row['side']}｜"
            f"数量 {row['size']:.6g}｜≈ ${value:,.0f}｜"
            f"PnL ${row['unrealized_pnl']:+,.0f}{picked}"
        )
    if selection and chosen:
        names = " ".join(
            str(next(i for i, row in enumerate(book, 1) if row is item))
            for item in chosen
        )
        lines.append("")
        lines.append(f"已选 {len(chosen)} 笔，合计 ≈ ${total_value:,.2f}。")
        if not confirm:
            lines.append(f"发送 <code>/close {names} confirm</code> 执行平仓。")
    elif not confirm:
        lines.append("")
        lines.append(
            f"全部 {len(book)} 笔合计 ≈ ${total_value:,.2f}。"
            f"全部平仓：<code>/close all confirm</code>；"
            f"只平部分：按序号 <code>/close 1 3 confirm</code> 或按币种 "
            f"<code>/close BTC confirm</code>。"
        )
    if not confirm:
        lines.append("未加 confirm 之前不会发送任何订单。")
        return "\n".join(lines)

    if close_positions_lock.locked():
        return "⏳ 上一次平仓仍在执行，请稍后再试。"

    started_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    records: list[dict[str, Any]] = []
    async with close_positions_lock:
        for index, row in enumerate(chosen, 1):
            symbol = row["symbol"]
            close_side = OrderSide.SELL if row["side"] == "LONG" else OrderSide.BUY
            try:
                # The reduce-only size and side come from the same read that
                # built the list, but the order itself only goes out under the
                # trade lock, after /stop's cancel path has drained.
                async with trade_execution_lock:
                    order_id = await executor.close_position(
                        symbol,
                        size=Decimal(str(row["size"])),
                        side=close_side,
                    )
            except Exception as exc:
                logger.exception(f"/close failed for {symbol}: {exc}")
                order_id = None
                reason = f"异常：{exc}"
            else:
                reason = (
                    (getattr(executor, "last_error", "") or "").strip()
                    or "交易所未返回订单号"
                ) if not order_id else ""

            record = {
                "symbol": symbol,
                "side": close_side.value.upper(),
                "ok": bool(order_id),
                "size": row["size"],
                "notional": 0.0,
                "order_id": str(order_id) if order_id else None,
                "fill_price": None,
                "fill_size": None,
                "closed_pnl": None,
                "reason": reason,
            }
            current_price = await _close_reference_price(symbol, row["entry_price"])
            record["notional"] = row["size"] * current_price
            records.append(record)
            if not record["ok"]:
                logger.error(f"/close failed for {symbol}: {record['reason']}")

    fills = await _recent_fills_by_symbol(started_at_ms)
    for record in records:
        if not record["ok"]:
            continue
        fill = fills.get(record["symbol"]) or fills.get(record["symbol"].lower())
        if fill:
            record["fill_price"] = fill.get("price")
            record["fill_size"] = fill.get("size")
            record["closed_pnl"] = fill.get("closed_pnl")

    if settings.simulated_trading:
        for record in records:
            if not record["ok"]:
                continue
            row = next((item for item in chosen if item["symbol"] == record["symbol"]), None)
            if row is None:
                continue
            _apply_simulated_close(row, record["fill_price"] or record["notional"] / max(row["size"], 1e-12))

    return _close_receipt_text(records)


def _apply_simulated_close(row: dict, exit_price: float) -> None:
    """Mirror on_position_close's simulator accounting for a manual close."""
    global simulated_balance, simulated_pnl
    symbol = row["symbol"]
    position = simulated_positions.get(symbol)
    if position is None:
        return
    quantity = abs(float(position.get("size", 0.0) or 0.0))
    entry = float(position.get("entry_price", 0.0) or 0.0)
    side = str(position.get("side") or ("LONG" if float(position.get("size", 0.0)) > 0 else "SHORT")).upper()
    if side == "LONG":
        pnl = quantity * (exit_price - entry)
    else:
        pnl = quantity * (entry - exit_price)
    value = float(position.get("value", quantity * entry) or 0.0)
    leverage = float(position.get("leverage", 1) or 1)
    margin_used = value / leverage if leverage > 0 else 0.0
    simulated_balance += margin_used + pnl
    simulated_pnl += pnl
    # /close always closes the whole position, so the book entry goes away.
    del simulated_positions[symbol]
    logger.success(
        f"💰 SIMULATED MANUAL CLOSE: {symbol} exit=${exit_price:,.2f} "
        f"pnl=${pnl:,.2f} balance=${simulated_balance:,.2f}"
    )


async def _close_reference_price(symbol: str, fallback: float) -> float:
    """Best-effort market price for a close preview/receipt."""
    try:
        price = await client.get_market_price(symbol)
        if price and price > 0:
            return float(price)
    except Exception:
        pass
    return float(fallback or 0.0)


def _close_receipt_text(records: list[dict[str, Any]]) -> str:
    """Render the per-position receipt for a manual close run."""
    stamp = datetime.now(SHANGHAI_TZ).strftime("%m-%d %H:%M:%S")
    filled = [record for record in records if record["ok"]]
    total_notional = sum(record["notional"] for record in filled)
    lines = [
        f"🧾 <b>平仓回执</b>｜{'模拟' if settings.simulated_trading else '实盘'}｜{stamp}",
        "",
    ]
    for index, record in enumerate(records, 1):
        symbol = html.escape(str(record["symbol"]))
        side = record["side"]
        if not record["ok"]:
            reason = html.escape(str(record["reason"] or "未知原因"))
            lines.append(f"{index}. ❌ <b>{symbol} {side}</b>")
            lines.append(f"   未平仓：{reason}")
            continue
        size = record["fill_size"] or record["size"]
        price = record["fill_price"]
        if price:
            price_text = f"@ ${price:,.4f}"
        elif settings.simulated_trading:
            price_text = "（模拟，按当时市价）"
        else:
            price_text = "（未取到成交价，以交易所为准）"
        lines.append(f"{index}. ✅ <b>{symbol} {side}</b>｜reduce-only")
        lines.append(
            f"   平掉 {float(size):.6g} {price_text}｜名义 ${record['notional']:,.2f}"
        )
        if record.get("closed_pnl") is not None:
            lines.append(f"   已实现盈亏 ${record['closed_pnl']:+,.2f}")
        if record["order_id"]:
            lines.append(f"   订单 <code>{html.escape(str(record['order_id']))}</code>")
    lines.append("")
    lines.append(
        f"合计：成功 {len(filled)}/{len(records)}｜平仓名义 ${total_notional:,.2f}"
    )
    remaining = len(simulated_positions) if settings.simulated_trading else None
    if remaining is not None:
        lines.append(f"模拟账户剩余持仓：{remaining} 个。")
    return "\n".join(lines)


async def handle_follow(address: str) -> str:
    """Switch the monitored target wallet without restarting the process."""
    global monitor

    normalized = str(address or "").strip().lower()
    if not re.fullmatch(r"0x[a-f0-9]{40}", normalized):
        return "❌ 地址格式无效：请输入 0x 开头的 40 位十六进制钱包地址。"
    if is_stopped:
        return "🔴 机器人已停止，请先手动重启容器后再更换跟单地址。"
    if normalized == str(settings.target_wallet).lower():
        return f"ℹ️ 当前已经在跟随：<code>{html.escape(_wallet_label(normalized))}</code>"
    if not client:
        return "❌ Hyperliquid 客户端尚未就绪。"

    async with target_switch_lock:
        if not await client.validate_wallet_address(normalized):
            return "❌ 地址不存在、不可查询或暂时无法连接 Hyperliquid。"
        try:
            persist_target_wallet(normalized)
        except Exception as exc:
            logger.error(f"Unable to persist target wallet in .env: {exc}")
            return "❌ 地址验证通过，但写入 .env 失败，跟单地址未切换。"

        logger.warning(
            f"🔄 Switching follow target: {settings.target_wallet} -> {normalized}"
        )
        old_monitor = monitor
        new_monitor = WalletMonitor(
            normalized,
            settings.hyperliquid.api_url,
            settings.hyperliquid.ws_url,
            fill_polling_enabled=settings.copy_rules.fill_polling_enabled,
            fill_poll_interval_seconds=settings.copy_rules.fill_poll_interval_seconds,
        )
        configure_monitor_callbacks(new_monitor)
        # Publish the replacement before closing the old websocket. The main
        # monitor loop can then never mistake the old instance for the active
        # target when its listener returns after the close.
        settings.target_wallet = normalized
        monitor = new_monitor

        # Stop the old websocket and its fill polling before replacing the
        # monitor's active event stream.
        if old_monitor:
            await old_monitor.stop_monitoring()

        # Remove only mirror orders owned by this process. Do not cancel the
        # follower's unrelated manual orders.
        seen_mirrors: set[int] = set()
        for mirror in list(mirrored_orders.values()):
            if id(mirror) in seen_mirrors or not mirror.get("active"):
                continue
            seen_mirrors.add(id(mirror))
            try:
                await executor.cancel_order(mirror["symbol"], mirror["follower_oid"])
            except Exception as exc:
                logger.warning(f"Unable to cancel old mirror order: {exc}")
        mirrored_orders.clear()
        pending_order_batches.clear()
        for task in pending_order_tasks.values():
            if not task.done():
                task.cancel()
        pending_order_tasks.clear()
        pending_target_order_ids.clear()
        pending_target_fills.clear()
        processed_fill_ids.clear()
        counted_mirror_order_ids.clear()

    return (
        "✅ <b>跟单地址已切换</b>\n\n"
        f"目标钱包：<code>{html.escape(_wallet_label(normalized))}</code>\n"
        "已建立新地址基线，不会补跟此前历史成交。"
    )


async def handle_stop():
    """Handle stop request from Telegram: stop copying, keep positions.

    The old /stop asked whether to close everything; that choice now lives in
    /close, which can also pick single symbols. Positions are deliberately
    kept here — stopping should never liquidate the account as a side effect.
    """
    global is_paused, is_stopped, paused_since
    logger.warning("🛑 Stop requested from Telegram (positions are kept)")
    is_paused = True
    is_stopped = True
    if paused_since is None:
        paused_since = datetime.now(timezone.utc)

    # Do not let an order batch scheduled before /stop place a follower order
    # after monitoring has been shut down.
    for task in pending_order_tasks.values():
        if not task.done():
            task.cancel()
    pending_order_tasks.clear()
    pending_order_batches.clear()
    pending_target_order_ids.clear()
    pending_target_fills.clear()

    # Wait for an already-started copy action before cancelling orders. Once
    # this lock is held, no earlier mirror coroutine can submit after /stop.
    async with trade_execution_lock:
        if executor:
            await executor.cancel_all_orders()

    # Stop monitoring
    if monitor:
        await monitor.stop_monitoring()

    # Keep Telegram alive to report the stopped status and to accept /start.
    logger.warning("🛑 Bot stopped. Send /start to resume copying.")


def _target_equity_snapshot(
    wallet: str, state, captured_at_ms: int, equity: Optional[float] = None
) -> EquitySnapshot:
    """Turn one target read into a comparable snapshot.

    Equity is the all-account total (perp + spot), matching the 账户总金额 the
    account summary shows, because the target holds most of its cash in spot
    and a perp-only basis reads $0 there. Unrealized PnL and position sizes
    still come from the perp state: they only exist on perp books, so a spot
    token's price swing lands in the residual as-is and is the caller's job to
    threshold away. ``state`` may be None for a wallet the perp endpoint does
    not know; the snapshot then carries no positions and zero unrealized PnL.
    """
    positions = state.positions if state else ()
    signed_positions = tuple(
        (
            position.symbol,
            float(position.size)
            if str(position.side.value).lower() == "long"
            else -float(position.size),
        )
        for position in positions
    )
    if equity is None:
        equity = float(state.balance) if state else 0.0
    return EquitySnapshot(
        wallet=wallet,
        equity=float(equity),
        unrealized_pnl=float(state.unrealized_pnl) if state else 0.0,
        positions=signed_positions,
        captured_at_ms=captured_at_ms,
    )


def _flow_already_reported(net_flow: float, now_ts: float) -> bool:
    """True when an alert already covered this movement, from either source.

    The two paths describe the same event from different angles: the residual
    sees the equity jump first when the ledger index lags, and the ledger sees
    it first when the perp account does not move. Whichever runs second must
    stay quiet, so the match is symmetric rather than one-way.
    """
    slack = max(10.0, abs(net_flow) * 0.02)
    for ts, amount in target_flow_reported_flows:
        if now_ts - ts > 300:
            continue
        if abs(net_flow - amount) <= slack:
            return True
    return False


def _note_internal_transfers(ledger) -> None:
    """Remember book transfers so a later equity jump can be excused by them."""
    if ledger.internal_count and not ledger.matched:
        target_flow_recent_internal.append((time.time(), ledger.internal_net))


def _recent_internal_explains(net_flow: float) -> bool:
    """Consume a remembered book transfer that matches this equity change."""
    slack = max(5.0, abs(net_flow) * 0.1)
    now_ts = time.time()
    for entry in list(target_flow_recent_internal):
        ts, amount = entry
        if now_ts - ts > 600:
            continue
        if abs(net_flow - amount) <= slack:
            target_flow_recent_internal.remove(entry)
            return True
    return False


async def check_target_fund_flow_once() -> None:
    """One poll: read the exchange ledger first, then the equity residual.

    The ledger is authoritative and covers the spot book too. The perp account
    value behind the residual only sees perp books, and is 0 for a wallet that
    keeps its cash in spot, so the residual is a fallback for movements the
    ledger has not indexed yet rather than the primary trigger.
    """
    global last_target_equity_snapshot, target_flow_next_alert_at
    global target_flow_last_check_at, target_flow_last_equity
    global target_flow_ledger_cursor_ms

    cfg = settings.target_equity_flow
    if not client:
        return
    wallet = settings.target_wallet
    now_ms = int(time.time() * 1000)
    target_flow_last_check_at = datetime.now(SHANGHAI_TZ)

    # ---- 1) exchange ledger (spot + perp, authoritative) ----
    # Windows overlap by 90s to absorb index lag, and already-reported rows are
    # dropped by key so the overlap cannot announce the same transfer twice.
    # A failed lookup keeps the cursor in place, so the next tick re-covers it.
    window_start = (
        target_flow_ledger_cursor_ms - 90_000
        if target_flow_ledger_cursor_ms is not None
        else now_ms - max(120_000, cfg.poll_seconds * 2_000)
    )
    window_start = max(window_start, now_ms - 86_400_000)
    window_end = now_ms + 60_000
    ledger = summarize_ledger_updates([], wallet, start_ms=window_start, end_ms=window_end)
    try:
        updates = await client.get_non_funding_ledger_updates(
            wallet, window_start, window_end
        )
    except Exception as exc:
        logger.warning(f"Target ledger lookup failed: {exc}")
        ledger = summarize_ledger_updates(
            [],
            wallet,
            start_ms=window_start,
            end_ms=window_end,
            ok=False,
            error=str(exc)[:200],
        )
    else:
        fresh = [row for row in updates if event_key(row) not in target_flow_seen_events]
        ledger = summarize_ledger_updates(
            fresh, wallet, start_ms=window_start, end_ms=window_end
        )
        for row in fresh:
            key = event_key(row)
            if key:
                target_flow_seen_events.append(key)
        target_flow_ledger_cursor_ms = now_ms
    _note_internal_transfers(ledger)

    # ---- 2) equity snapshot (residual fallback) ----
    # The residual runs on the all-account total (perp + spot) — the same 账户
    # 总金额 the account summary reports — because the target keeps most of its
    # cash in spot and a perp-only basis reads $0 there. The portfolio's latest
    # point is sampled live, so consecutive 60s polls stay comparable. Positions
    # and unrealized PnL still come from the perp read; they have no spot form.
    state = await client.get_user_state(wallet)
    equity_now = await client.get_portfolio_account_value(wallet)
    snapshot = None
    if equity_now is not None and equity_now > 0:
        snapshot = _target_equity_snapshot(wallet, state, now_ms, equity=equity_now)
        target_flow_last_equity = snapshot.equity
    elif state is not None and state.balance > 0:
        # Portfolio read failed: fall back to the perp-only value so the
        # residual keeps working instead of going blind.
        snapshot = _target_equity_snapshot(wallet, state, now_ms)
        target_flow_last_equity = snapshot.equity
    else:
        logger.warning("💰 Target fund-flow poll: account state unavailable")

    previous = last_target_equity_snapshot
    if snapshot is not None:
        # Advance even when nothing is reported: the same transfer must never
        # be announced twice, and a bad read never reaches this point.
        last_target_equity_snapshot = snapshot
    # A dust-level total is not a usable denominator for a percentage.
    pct_base = equity_now if equity_now is not None and equity_now >= 1.0 else None

    # ---- 3) decide ----
    alert = None  # (source, flow, ledger_summary)
    # A confirmed cash movement is announced regardless of the noise
    # thresholds: those exist to keep the *inferred* residual quiet, and a real
    # deposit or withdrawal is never noise. Only dust is dropped.
    ledger_flow = detect_ledger_flow(
        ledger,
        min_usd=LEDGER_ALERT_MIN_USD,
        from_ms=window_start,
        to_ms=window_end,
        equity=pct_base,
    )
    if ledger_flow is not None:
        if _flow_already_reported(ledger_flow.net_flow, time.time()):
            logger.info(
                f"💰 Ledger flow ${ledger_flow.amount:,.2f} already reported by "
                f"the equity residual — no duplicate alert"
            )
        else:
            alert = ("ledger", ledger_flow, ledger)

    if (
        alert is None
        and snapshot is not None
        and previous is not None
        and previous.wallet.lower() == wallet.lower()
    ):
        flow = analyze_equity_flow(
            previous,
            snapshot,
            min_usd=cfg.min_usd,
            min_pct=cfg.min_pct,
            max_position_change_pct=cfg.max_position_change_pct,
        )
        if flow is not None:
            # A target that moves money between its own spot and perp books
            # shows up as an equity jump while no cash entered or left.
            if ledger.explains_internal(flow.net_flow) or _recent_internal_explains(
                flow.net_flow
            ):
                logger.info(
                    f"💰 Target equity move is an internal book transfer "
                    f"(equity {flow.net_flow:+,.2f} vs internal "
                    f"{ledger.internal_net:+,.2f}, {ledger.internal_count} legs)"
                )
            elif _flow_already_reported(flow.net_flow, time.time()):
                logger.info(
                    f"💰 Residual ${flow.amount:,.2f} already reported from the "
                    f"ledger — no duplicate alert"
                )
            else:
                alert = ("inferred", flow, ledger)

    if alert is None:
        return
    if time.time() < target_flow_next_alert_at:
        logger.info(
            f"💰 Target fund-flow alert suppressed (cooldown): "
            f"{alert[1].direction} ${alert[1].amount:,.2f}"
        )
        return

    source, flow, used_ledger = alert
    if source == "ledger":
        logger.warning(
            f"💰 Target ledger flow: {wallet} {flow.direction} "
            f"${flow.amount:,.2f}, ledger={ledger_lines(used_ledger)}"
        )
        if notifier:
            await notifier.send_target_fund_flow_notification(
                wallet=wallet,
                direction=flow.direction,
                net_flow=flow.net_flow,
                ledger_text=ledger_lines(used_ledger),
                flow_pct=flow.flow_pct,
                chain_net=(
                    used_ledger.chain_net if used_ledger.matched else None
                ),
                chain_matched=used_ledger.matched,
                portfolio_equity=equity_now,
                source="ledger",
            )
    else:
        logger.warning(
            f"💰 Target fund flow detected: {wallet} {flow.direction} "
            f"${flow.amount:,.2f} equity ${flow.equity_before:,.2f} -> "
            f"${flow.equity_after:,.2f}, positions changed "
            f"{flow.position_change_pct:.2f}%, ledger={ledger_lines(used_ledger)}"
        )
        if notifier:
            await notifier.send_target_fund_flow_notification(
                wallet=wallet,
                direction=flow.direction,
                net_flow=flow.net_flow,
                equity_before=flow.equity_before,
                equity_after=flow.equity_after,
                equity_delta=flow.equity_delta,
                unrealized_pnl_delta=flow.unrealized_pnl_delta,
                flow_pct=flow.flow_pct,
                position_change_pct=flow.position_change_pct,
                ledger_text=ledger_lines(used_ledger),
                chain_net=(
                    used_ledger.chain_net if used_ledger.matched else None
                ),
                chain_matched=used_ledger.matched,
                portfolio_equity=equity_now,
            )
    target_flow_next_alert_at = time.time() + cfg.cooldown_seconds
    target_flow_reported_flows.append((time.time(), flow.net_flow))


def target_loss_copy_status_text() -> str:
    cfg = settings.risk_management
    if not cfg.target_loss_copy_enabled or cfg.target_loss_copy_equity_pct <= 0:
        return "📉 <b>目标单仓亏损追单：</b>已关闭（发 /lossrisk on 开启）"
    return (
        f"📉 <b>目标单仓亏损追单：</b>已开启｜浮亏 ≥ 目标净值 "
        f"{cfg.target_loss_copy_equity_pct:g}%｜每 {cfg.position_take_profit_poll_seconds} 秒检查"
    )


async def handle_loss_risk(args: str = "") -> str:
    """Show or change target loss-copy settings for this process."""
    cfg = settings.risk_management
    enabled = cfg.target_loss_copy_enabled
    pct = cfg.target_loss_copy_equity_pct
    for token in (args or "").lower().split():
        if token in ("on", "开", "开启", "true"):
            enabled = True
            if pct <= 0:
                pct = 10.0
        elif token in ("off", "关", "关闭", "false"):
            enabled = False
        else:
            try:
                value = float(token.rstrip("%"))
            except ValueError:
                return ("用法：<code>/lossrisk</code> 查看｜<code>/lossrisk on</code>｜"
                        "<code>/lossrisk off</code>｜<code>/lossrisk 10</code> 改阈值")
            if not math.isfinite(value) or not 0 <= value <= 100:
                return "❌ 阈值必须在 0 到 100 之间（0 等于关闭）。"
            pct = value
            if pct == 0:
                enabled = False
    cfg.target_loss_copy_enabled = enabled
    cfg.target_loss_copy_equity_pct = pct
    lines = ["📉 <b>目标单仓亏损追单</b>",
             f"状态：<b>{'已开启' if enabled and pct > 0 else '已关闭'}</b>",
             f"阈值：目标账户净值的 {pct:g}%",
             f"检查间隔：每 {cfg.position_take_profit_poll_seconds} 秒"]
    if client:
        equity = await client.get_portfolio_account_value(settings.target_wallet)
        if equity is not None and math.isfinite(equity) and equity > 0:
            lines.append(f"目标净值 ${equity:,.2f}｜触发浮亏 ≥ ${equity * pct / 100:,.2f}")
    lines.append("运行时设置重启后恢复为 .env 配置。")
    return "\n".join(lines)


async def check_target_loss_copy_once() -> None:
    """Copy missing target positions once per continuous loss episode."""
    cfg = settings.risk_management
    if (not cfg.target_loss_copy_enabled or cfg.target_loss_copy_equity_pct <= 0
            or not client or not executor or is_stopped or is_paused or wallet_unfunded):
        return
    if copy_existing_lock.locked():
        return
    target = settings.target_wallet.lower()
    # Never use the event-driven monitor snapshot for a price-sensitive trigger.
    state = await client.get_user_state(target)
    equity = await client.get_portfolio_account_value(target)
    follower_equity = await get_follower_balance()
    if (state is None or equity is None or not math.isfinite(equity) or equity <= 0
            or follower_equity is None or not math.isfinite(follower_equity)
            or follower_equity <= 0 or settings.target_wallet.lower() != target):
        return
    hits = target_loss_hits(state.positions, equity, cfg.target_loss_copy_equity_pct)
    key_for = lambda pos: f"{pos.symbol}|{pos.side.value}"
    active = {key_for(pos) for pos in hits}

    async with copy_existing_lock:
        if is_stopped or is_paused or settings.target_wallet.lower() != target:
            return
        # If state cannot be read or saved, do not submit an order.
        saved = load_loss_copy_state()
        previous = set(saved.get(target, []))

        def persist(keys: set[str]) -> None:
            saved[target] = sorted(keys)
            save_loss_copy_state(saved)

        consumed = previous & active
        if consumed != previous:
            persist(consumed)
        for pos in hits:
            key = key_for(pos)
            if key in consumed or not math.isfinite(pos.current_price) or pos.current_price == 0:
                continue

            def mark_attempt() -> None:
                updated = consumed | {key}
                persist(updated)
                consumed.add(key)

            record = await copy_existing_position_snapshot(
                pos, follower_equity / equity, 1, 1,
                automatic_target=target, before_order=mark_attempt,
            )
            # A held position or recent copy already satisfies this episode.
            if record.get("block_code") in {"held", "recent"} and key not in consumed:
                mark_attempt()
            if record["ok"] or record.get("order_attempted"):
                message = (
                    f"📉 <b>目标单仓亏损追单</b>\n"
                    f"{html.escape(pos.symbol)} {pos.side.value.upper()}｜"
                    f"目标浮亏 ${pos.unrealized_pnl:,.2f}，目标净值 ${equity:,.2f}"
                    f"（阈值 {cfg.target_loss_copy_equity_pct:g}%）\n"
                    f"{'✅ 已提交复制' if record['ok'] else '⚠️ 下单结果需核对'}｜"
                    f"{html.escape(str(record.get('reason') or record.get('order_id') or ''))}"
                )
                logger.info(message.replace("<b>", "").replace("</b>", ""))
                if notifier:
                    try:
                        await notifier.send_message(message)
                    except Exception as exc:
                        logger.error(f"Target loss copy notification failed: {exc}")
            elif not record.get("blocked"):
                logger.warning(f"Target loss copy skipped for {pos.symbol}: {record['reason']}")


# --------------------------------------------------------------- 单仓止盈
# A per-symbol timestamp: after an attempt (success or failure) the same symbol
# is left alone for the retry window, so a venue that keeps rejecting cannot be
# hammered once per poll.
_take_profit_retry_at: dict[str, float] = {}


async def _follower_book_with_pnl() -> list[dict[str, Any]]:
    """The follower's own positions, each with a usable unrealized PnL.

    Live reads the exchange. Simulated positions keep no mark price, so the
    same ``_close_reference_price`` used by /close supplies it and the PnL is
    computed from the entry — otherwise the rule would be dead in the mode
    people test it in.
    """
    if settings.simulated_trading:
        book: list[dict[str, Any]] = []
        for symbol, data in list(simulated_positions.items()):
            size = float(data.get("size", 0.0) or 0.0)
            if abs(size) <= 1e-9:
                continue
            entry = float(data.get("entry_price", 0.0) or 0.0)
            price = await _close_reference_price(symbol, entry)
            book.append({
                "symbol": symbol,
                "side": "LONG" if size > 0 else "SHORT",
                "size": abs(size),
                "unrealized_pnl": (price - entry) * size,
            })
        return book

    state = await _get_follower_state()
    if state is None:
        return []
    return [
        {
            "symbol": position.symbol,
            "side": position.side.value.upper(),
            "size": abs(float(position.size)),
            "unrealized_pnl": float(position.unrealized_pnl or 0.0),
        }
        for position in state.positions
        if abs(float(position.size)) > 0
    ]


async def check_position_take_profit_once() -> Optional[str]:
    """Close every position whose profit reached the configured share of equity.

    Returns the Telegram text when something was closed, else ``None``. Reads
    the *follower's* book only: the target's profit is not the follower's money.
    """
    cfg = settings.risk_management
    if not cfg.position_take_profit_enabled or cfg.position_take_profit_equity_pct <= 0:
        return None
    if not client or not executor:
        return None
    if is_stopped:
        # /stop deliberately keeps positions; a rule that closes them anyway
        # would fight the operator.
        return None
    if unfunded_block_text():
        return None

    equity = await get_follower_balance()
    book = await _follower_book_with_pnl()
    hits = select_take_profit(book, equity, cfg.position_take_profit_equity_pct)
    if not hits:
        return None

    now = time.time()
    due = [hit for hit in hits if now >= _take_profit_retry_at.get(hit.symbol, 0.0)]
    if not due:
        return None

    threshold = take_profit_threshold(equity, cfg.position_take_profit_equity_pct)
    headers: list[str] = []
    for hit in due:
        logger.info(
            f"🎯 Take profit: {hit.symbol} {hit.side} upnl ${hit.unrealized_pnl:,.2f} "
            f">= ${hit.threshold_usd:,.2f} "
            f"({cfg.position_take_profit_equity_pct:g}% of ${equity:,.2f}), closing"
        )
        try:
            receipt = await handle_close([hit.symbol], confirm=True)
        except Exception as exc:
            logger.exception(f"Take-profit close failed for {hit.symbol}: {exc}")
            receipt = f"❌ {html.escape(hit.symbol)} 平仓异常：{html.escape(str(exc))}"
        # One attempt per window, regardless of outcome.
        _take_profit_retry_at[hit.symbol] = time.time() + cfg.position_take_profit_retry_seconds
        headers.append(
            f"🎯 <b>单仓止盈触发</b>\n"
            f"{html.escape(hit.symbol)} {hit.side} 浮盈 "
            f"${hit.unrealized_pnl:+,.2f} ≥ 钱包净值 "
            f"{cfg.position_take_profit_equity_pct:g}%（${hit.threshold_usd:,.2f}）\n\n{receipt}"
        )

    # Drop retry entries for symbols that are gone, so the dict cannot grow.
    live_symbols = {row["symbol"] for row in await _follower_book_with_pnl()}
    for symbol in list(_take_profit_retry_at):
        if symbol not in live_symbols:
            _take_profit_retry_at.pop(symbol, None)

    text = "\n\n".join(headers)
    if notifier:
        try:
            await notifier.send_message(text)
        except Exception as exc:
            logger.error(f"Take-profit notification failed: {exc}")
    return text


def take_profit_status_text(equity: Optional[float] = None) -> str:
    """One line for /status and the hourly report: on/off plus the live threshold.

    A 3% rule that silently does nothing because the switch is off is
    indistinguishable from a rule that is on but has not fired, so both views
    state the switch and the dollar threshold computed from the same equity the
    rule itself uses.
    """
    cfg = settings.risk_management
    pct = cfg.position_take_profit_equity_pct
    if not cfg.position_take_profit_enabled or pct <= 0:
        return "🎯 <b>单仓止盈：</b>已关闭（发 /risk on 开启）"
    threshold = take_profit_threshold(equity, pct)
    if threshold is None:
        return (
            f"🎯 <b>单仓止盈：</b>已开启｜浮盈 ≥ 净值 {pct:g}%"
            "（净值不可用时不触发）"
        )
    return (
        f"🎯 <b>单仓止盈：</b>已开启｜浮盈 ≥ 净值 {pct:g}%"
        f"（当前约 ${threshold:,.2f}）自动平仓"
    )


async def handle_risk(args: str = "") -> str:
    """/risk: show or change the per-position take-profit switch at runtime."""
    cfg = settings.risk_management
    changed: list[str] = []
    for token in (args or "").split():
        low = token.strip().lower()
        if low in ("on", "开", "开启", "true"):
            cfg.position_take_profit_enabled = True
            changed.append("开启")
        elif low in ("off", "关", "关闭", "false"):
            cfg.position_take_profit_enabled = False
            changed.append("关闭")
        else:
            try:
                pct = float(low.rstrip("%"))
            except ValueError:
                return (
                    "用法：<code>/risk</code> 查看｜<code>/risk on</code>｜"
                    "<code>/risk off</code>｜<code>/risk 3.5</code> 改阈值"
                )
            if not 0 <= pct <= 100:
                return "❌ 阈值必须在 0 到 100 之间（0 等于关闭）。"
            cfg.position_take_profit_equity_pct = pct
            if pct == 0:
                cfg.position_take_profit_enabled = False
            changed.append(f"阈值 {pct:g}%")

    lines = ["🎯 <b>单仓止盈</b>"]
    if changed:
        lines.append("已更新：" + "、".join(changed))
        lines.append("")

    equity = await get_follower_balance() if client else None
    threshold = take_profit_threshold(equity, cfg.position_take_profit_equity_pct)
    lines.append(
        "状态：<b>已开启</b>" if cfg.position_take_profit_enabled else "状态：<b>已关闭</b>"
    )
    lines.append(f"阈值：钱包总净值的 {cfg.position_take_profit_equity_pct:g}%")
    if threshold is not None:
        lines.append(
            f"当前净值 ${equity:,.2f} → 单个持仓浮盈 ≥ "
            f"<b>${threshold:,.2f}</b> 自动平仓"
        )
    else:
        lines.append("当前净值不可用，规则不会触发（避免按猜测的净值误平）")
    lines.append(f"检查间隔：每 {cfg.position_take_profit_poll_seconds} 秒")
    lines.append(
        f"平仓失败后同币种 {cfg.position_take_profit_retry_seconds} 秒内不重试"
    )

    book = await _follower_book_with_pnl()
    if book and threshold is not None:
        lines.append("")
        lines.append("<b>当前持仓</b>")
        for row in book[:10]:
            mark = " ✅ 已达阈值" if row["unrealized_pnl"] >= threshold else ""
            lines.append(
                f"• {html.escape(row['symbol'])} {row['side']}："
                f"${row['unrealized_pnl']:+,.2f}{mark}"
            )
    if not cfg.position_take_profit_enabled:
        lines.append("")
        lines.append("发送 <code>/risk on</code> 开启。")
    return "\n".join(lines)


async def poll_target_fund_flow():
    """Watch the target wallet for deposits/withdrawals and alert on Telegram.

    Runs independently of the copy loop: it is read-only, so it keeps reporting
    even after /stop, and a /follow switch simply resets the comparison basis
    on the next poll instead of requiring explicit coordination.
    """
    cfg = settings.target_equity_flow
    if not cfg.enabled:
        logger.info("💰 Target fund-flow monitoring is disabled")
        return
    logger.info(
        f"💰 Target fund-flow monitor started: ledger every {cfg.poll_seconds}s "
        f"(any net deposit/withdrawal above ${LEDGER_ALERT_MIN_USD:g}), "
        f"residual fallback above ${cfg.min_usd:,.0f} / {cfg.min_pct:g}%"
        f" with positions changing under {cfg.max_position_change_pct:g}%"
    )
    while True:
        await asyncio.sleep(cfg.poll_seconds)
        try:
            await check_target_fund_flow_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Target fund-flow poll failed: {exc}")


async def poll_position_take_profit():
    """Check follower take-profit and target loss-copy on one timer.

    Always runs, even when the rule starts disabled: /risk turns it on at
    runtime, and a loop that was never started could not react to that without
    a restart. A disabled rule costs one flag check per tick.
    """
    cfg = settings.risk_management
    if cfg.position_take_profit_enabled and cfg.position_take_profit_equity_pct > 0:
        logger.info(
            f"🎯 Position take-profit: ON — close a position once its unrealized "
            f"profit reaches {cfg.position_take_profit_equity_pct:g}% of wallet "
            f"equity (checked every {cfg.position_take_profit_poll_seconds}s)"
        )
    else:
        logger.info("🎯 Position take-profit: OFF (send /risk on to enable)")
    while True:
        await asyncio.sleep(cfg.position_take_profit_poll_seconds)
        try:
            await check_position_take_profit_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Position take-profit check failed: {exc}")
        try:
            await check_target_loss_copy_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"Target loss copy check failed: {exc}")


# A follower holding twice (or half) its equity share of a target position is
# no longer "copying", it is running a different book. Two is wide enough to
# absorb partial fills and price drift between reports.
POSITION_DRIFT_TOLERANCE = 2.0

# How many symbols to name per category before collapsing to a count.
_POSITION_AUDIT_MAX_ROWS = 3


def _pnl_text(value: Optional[float]) -> str:
    """+$1,234 / -$48,213 / -$2.4M — sign outside the currency mark.

    Exact to the dollar until seven figures; past that it compacts, because the
    target's unrealized PnL on a multi-million book would otherwise dominate
    the audit row it is attached to.
    """
    if value is None:
        return "—"
    if value == 0:
        return "$0.00"
    sign = "+" if value > 0 else "-"
    if abs(value) >= 1_000_000:
        return sign + _compact_usd(abs(value))
    return f"{sign}${abs(value):,.0f}"


def _book_snapshot(positions) -> dict[str, dict[str, Any]]:
    """Normalize live ``Position`` objects and simulated dicts to one shape.

    Both books are compared by notional, so the simulated path (which keeps no
    mark price) uses the entry price — it is the same quantity it was sized
    from, and a share comparison does not need mark-to-market precision.

    ``pnl`` is the position's unrealized PnL as the exchange reports it. It is
    only rendered for the target book: the follower's own total already sits at
    the top of the hourly report, and per-symbol follower PnL would make each
    audit row too long to read on a phone.
    """
    book: dict[str, dict[str, Any]] = {}
    if isinstance(positions, dict):
        items = positions.items()
        for symbol, data in items:
            size = float(data.get("size", 0.0) or 0.0)
            if size == 0:
                continue
            side = str(data.get("side") or ("LONG" if size > 0 else "SHORT")).upper()
            price = float(data.get("entry_price", 0.0) or 0.0)
            pnl = data.get("unrealized_pnl")
            book[str(symbol)] = {
                "side": side,
                "notional": abs(size) * price,
                "pnl": float(pnl) if pnl is not None else None,
            }
        return book
    for pos in positions or []:
        if abs(pos.size) == 0:
            continue
        book[pos.symbol] = {
            "side": pos.side.value.upper(),
            "notional": abs(pos.notional_value),
            "pnl": float(pos.unrealized_pnl) if pos.unrealized_pnl is not None else None,
        }
    return book


def compare_holdings(
    target_positions,
    follower_positions,
    target_equity: Optional[float],
    follower_equity: Optional[float],
) -> dict[str, Any]:
    """Diff the follower's book against the target's, per symbol.

    The follower's *expected* share of any target position is its equity ratio:
    a wallet holding 1% of the target's account should hold ~1% of each
    position. Anything else means the copy engine did not keep up — the order
    was skipped, capped by margin, or closed by hand — and the operator needs
    to see it before the drift compounds.

    Categories, in the order the report prints them (worst first):

    * ``reverse`` — same symbol, opposite side. This is not a copy state at
      all; it is a bet against the target.
    * ``orphan`` — the follower still holds a symbol the target has closed.
    * ``drift`` — same side, but the share is ``POSITION_DRIFT_TOLERANCE``
      times off the equity ratio.
    * ``missing`` — target holds it, the follower does not.

    ``expected`` is the equity share (``None`` when either equity is unknown),
    in which case drift cannot be judged and is reported empty.

    Each target row also carries ``target_pnl`` — the target's own unrealized
    PnL on that symbol — and the audit carries ``target_pnl_total`` plus
    ``target_equity``. That is the number the copy is trying to reproduce; a
    missing position reads very differently when the target is up $48k on it
    than when it is down $48k.
    """
    target = _book_snapshot(target_positions)
    follower = _book_snapshot(follower_positions)
    expected = None
    if target_equity and follower_equity and target_equity > 0:
        expected = follower_equity / target_equity

    pnls = [row["pnl"] for row in target.values() if row["pnl"] is not None]
    audit: dict[str, Any] = {
        "expected": expected,
        "target_count": len(target),
        "follower_count": len(follower),
        "target_equity": target_equity,
        "target_pnl_total": sum(pnls) if pnls else None,
        "target_winners": sum(1 for pnl in pnls if pnl > 0),
        "target_losers": sum(1 for pnl in pnls if pnl < 0),
        "reverse": [],
        "orphan": [],
        "drift": [],
        "missing": [],
    }

    for symbol, held in follower.items():
        if symbol not in target:
            audit["orphan"].append(
                {"symbol": symbol, "side": held["side"], "notional": held["notional"]}
            )

    for symbol, want in target.items():
        held = follower.get(symbol)
        if held is None:
            audit["missing"].append(
                {
                    "symbol": symbol,
                    "side": want["side"],
                    "notional": want["notional"],
                    "target_pnl": want["pnl"],
                }
            )
            continue
        if held["side"] != want["side"]:
            audit["reverse"].append(
                {
                    "symbol": symbol,
                    "target_side": want["side"],
                    "side": held["side"],
                    "target_notional": want["notional"],
                    "notional": held["notional"],
                    "target_pnl": want["pnl"],
                }
            )
            continue
        if expected and want["notional"] > 0:
            share = held["notional"] / want["notional"]
            multiple = share / expected
            if (
                multiple >= POSITION_DRIFT_TOLERANCE
                or multiple <= 1.0 / POSITION_DRIFT_TOLERANCE
            ):
                audit["drift"].append(
                    {
                        "symbol": symbol,
                        "side": want["side"],
                        "target_notional": want["notional"],
                        "notional": held["notional"],
                        "share": share,
                        "multiple": multiple,
                        "target_pnl": want["pnl"],
                    }
                )

    for key in ("reverse", "orphan", "drift", "missing"):
        audit[key].sort(key=lambda row: row["notional"], reverse=True)
    return audit


def position_audit_text(audit: dict[str, Any]) -> str:
    """Render :func:`compare_holdings` for the hourly Telegram report.

    The target's own unrealized PnL leads: the follower's total is already at
    the top of the report, so putting the target's beside it turns two isolated
    numbers into the one comparison that matters — "I am down $0 and it is up
    $48k" is a different problem from "we are both down the same amount".
    """
    expected = audit["expected"]
    header = (
        f"🔍 <b>持仓对照</b>｜目标 {audit['target_count']} 个"
        f"｜本机 {audit['follower_count']} 个"
    )
    if expected:
        header += f"｜净值比 1:{int(round(1 / expected))}"
    lines = [header]

    total = audit.get("target_pnl_total")
    if audit["target_count"] > 0 and total is not None:
        summary = f"🎯 目标持仓浮盈：<b>{_pnl_text(total)}</b>"
        equity = audit.get("target_equity")
        if equity:
            summary += f"（占目标净值 {total / equity * 100:+.2f}%）"
        winners = audit.get("target_winners") or 0
        losers = audit.get("target_losers") or 0
        if winners or losers:
            summary += f"｜{winners} 盈 {losers} 亏"
        lines.append(summary)

    # Where the problem rows start. The summary above is context, not a finding,
    # so its presence must not suppress the all-clear line below.
    first_problem = len(lines)

    for row in audit["reverse"]:
        lines.append(
            f"🚨 反向：<b>{html.escape(row['symbol'])}</b> "
            f"目标 {row['target_side']} ${row['target_notional']:,.0f}"
            f" 浮盈 {_pnl_text(row.get('target_pnl'))}"
            f"｜你 {row['side']} ${row['notional']:,.0f}"
            "（与目标对赌，跟反了）"
        )
    for row in audit["orphan"]:
        lines.append(
            f"🧹 目标已平：<b>{html.escape(row['symbol'])}</b> "
            f"你仍持有 {row['side']} ${row['notional']:,.0f}"
        )
    for row in audit["drift"][:_POSITION_AUDIT_MAX_ROWS]:
        share_pct = row["share"] * 100
        expected_pct = expected * 100
        lines.append(
            f"⚠️ 偏离：<b>{html.escape(row['symbol'])}</b> {row['side']} "
            f"目标 ${row['target_notional']:,.0f}"
            f" 浮盈 {_pnl_text(row.get('target_pnl'))}"
            f"｜你 ${row['notional']:,.0f}"
            f"（应占 {expected_pct:.4g}%，实占 {share_pct:.4g}%，"
            f"×{row['multiple']:.2f}）"
        )
    drift_extra = len(audit["drift"]) - _POSITION_AUDIT_MAX_ROWS
    if drift_extra > 0:
        lines.append(f"   …另有 {drift_extra} 个仓位偏离")
    for row in audit["missing"][:_POSITION_AUDIT_MAX_ROWS]:
        lines.append(
            f"ℹ️ 缺仓：<b>{html.escape(row['symbol'])}</b> "
            f"{row['side']} ${row['notional']:,.0f}"
            f" 浮盈 {_pnl_text(row.get('target_pnl'))}（目标有、你没有）"
        )
    missing_extra = len(audit["missing"]) - _POSITION_AUDIT_MAX_ROWS
    if missing_extra > 0:
        lines.append(f"   …另有 {missing_extra} 个目标仓位未持有")

    if len(lines) == first_problem:
        lines.append("✅ 持仓方向与比例都和目标一致")
    return "\n".join(lines)


async def send_hourly_report_once() -> bool:
    """Assemble and send one report. ``False`` means this tick was skipped.

    Split out of the loop so the numbers that reach Telegram can be asserted
    without waiting an hour: the target's PnL here came from a cached snapshot
    for eight days straight before anyone noticed two identical reports.
    """
    if is_stopped or not notifier or not monitor or not monitor.current_state:
        return False

    state = await _get_follower_state() if not settings.simulated_trading else None
    if settings.simulated_trading:
        account_pnl = simulated_pnl
        account_balance = simulated_balance
        open_positions = len(simulated_positions)
        open_orders = 0
    elif not state:
        return False
    else:
        account_pnl = state.unrealized_pnl
        account_balance = await get_follower_balance()
        if account_balance is None:
            return False
        open_positions = len(state.positions)
        open_orders = len(state.orders)

    # Target-vs-follower book diff. A failed equity read only disables the
    # share comparison; direction and missing-symbol warnings still go out,
    # and the report itself never dies.
    position_audit = ""
    try:
        target_equity = (
            await client.get_portfolio_account_value(settings.target_wallet)
            if client is not None and settings.target_wallet
            else None
        )
        # Fresh read on purpose: the monitor snapshot only moves when the
        # target trades, so reusing it would repeat last hour's marks next to
        # a freshly fetched equity.
        target_positions = await read_target_positions()
        follower_book = (
            simulated_positions if settings.simulated_trading else state.positions
        )
        if target_positions is None:
            logger.warning("No target positions available; skipping the position audit")
        else:
            position_audit = position_audit_text(
                compare_holdings(
                    target_positions,
                    follower_book,
                    target_equity,
                    account_balance,
                )
            )
    except Exception as exc:
        logger.error(f"Position audit failed: {exc}")

    await notifier.send_hourly_report(
        trades_copied=trades_copied_count,
        account_pnl_usd=account_pnl,
        account_pnl_pct=(account_pnl / account_balance * 100) if account_balance > 0 else 0,
        open_positions=open_positions,
        open_orders=open_orders,
        target_wallet=settings.target_wallet,
        copy_status=copying_status(),
        position_audit=position_audit,
        copy_activity=copy_activity_text(),
        take_profit_status=(take_profit_status_text(account_balance) + "\n" +
                            target_loss_copy_status_text()),
    )
    return True


async def send_hourly_reports():
    """Send hourly reports via Telegram"""
    while True:
        try:
            await asyncio.sleep(3600)  # Wait 1 hour
            await send_hourly_report_once()
        except Exception as e:
            logger.error(f"Error sending hourly report: {e}")


async def run_target_monitor():
    """Keep monitoring the current target and support hot target switches."""
    global monitor
    while True:
        current_monitor = monitor
        await current_monitor.start_monitoring()
        if is_stopped:
            # /stop deliberately keeps Telegram alive, but this task must not
            # reconnect or consume new target events afterward. /start sets
            # restart_requested to resume with a fresh monitor, so no container
            # restart is needed to undo a stop.
            await restart_requested.wait()
            restart_requested.clear()
        if monitor is current_monitor:
            logger.warning("Target monitor stopped unexpectedly; reconnecting")
            await asyncio.sleep(1)

async def main():
    """
    Main entry point for the copy trading bot
    """
    global monitor, executor, client, telegram_bot, notifier, bot_start_time
    global simulated_balance, trades_copied_count, counted_mirror_order_ids, is_stopped
    global is_paused, paused_since, wallet_unfunded
    
    bot_start_time = datetime.now(SHANGHAI_TZ)
    trades_copied_count = 0
    is_stopped = False
    wallet_unfunded = False
    is_paused = False
    paused_since = None
    counted_mirror_order_ids.clear()
    pending_order_batches.clear()
    pending_order_tasks.clear()
    pending_target_order_ids.clear()
    pending_target_fills.clear()
    
    # Keep this variable as the account balance used by sizing and status
    # reporting. In live mode it is populated from the follower wallet below.
    simulated_balance = settings.simulated_account_balance
    
    logger.info("=" * 60)
    logger.info("🚀 Hyperliquid Copy Trading Bot Starting...")
    logger.info("=" * 60)
    
    if settings.simulated_trading:
        logger.warning("🎮 SIMULATED TRADING MODE")
        logger.warning(f"💰 Simulated Account Balance: ${simulated_balance:,.2f}")
    else:
        logger.warning("⚠️ LIVE TRADING MODE - REAL MONEY AT RISK!")
    
    target_address = settings.target_wallet
    logger.info(f"📍 Target Address: {target_address}")
    logger.info(f"🧩 Build: {build_stamp()}")
    
    # Initialize components
    client = HyperliquidClient(
        settings.hyperliquid.api_url,
        settings.hyperliquid.leaderboard_url,
    )
    
    monitor = WalletMonitor(
        target_address,
        settings.hyperliquid.api_url,
        settings.hyperliquid.ws_url,
        fill_polling_enabled=settings.copy_rules.fill_polling_enabled,
        fill_poll_interval_seconds=settings.copy_rules.fill_poll_interval_seconds,
    )
    
    executor = TradeExecutor(
        wallet_address=settings.hyperliquid.wallet_address,
        private_key=settings.hyperliquid.private_key,
        info_url=settings.hyperliquid.api_url + "/info",
        exchange_url=settings.hyperliquid.api_url + "/exchange",
        dry_run=settings.simulated_trading,
        max_slippage_pct=settings.copy_rules.max_slippage_pct,
    )

    # An API (agent) wallet must be approved by the trading account — check
    # now, before any order can fail at the exchange.
    await verify_signer_authorization()
    
    # Fetch target wallet state to auto-calculate ratio
    logger.info("")
    logger.info(f"📊 Fetching initial state...")
    state = await monitor.get_current_state()
    startup_positions: list = []
    
    if state:
        target_balance = await client.get_portfolio_account_value(target_address)
        if target_balance is None:
            raise RuntimeError("Unable to read total target wallet equity")
        logger.info("")
        logger.info(f"💼 Target Account:")
        logger.info(f"   Account Equity: ${target_balance:,.2f}")
        logger.info(f"   Unrealized PnL: ${state.unrealized_pnl:,.2f}")
        logger.info(f"   Open Positions: {len(state.positions)}")

        # Startup never places orders. /copyloss offers only the target
        # positions the follower is missing, so this list is just a count for
        # the simulation summary below.
        startup_positions = list(state.positions)
        
        # In live mode, size against the follower wallet's actual balance.
        if not settings.simulated_trading:
            if not settings.hyperliquid.wallet_address or not settings.hyperliquid.private_key:
                raise RuntimeError("Live trading requires HYPERLIQUID_WALLET_ADDRESS and HYPERLIQUID_PRIVATE_KEY")
            follower_total_equity = await client.get_portfolio_account_value(settings.hyperliquid.wallet_address)
            if follower_total_equity is None:
                raise RuntimeError("Unable to read follower wallet total equity")
            simulated_balance = follower_total_equity

            if simulated_balance <= 0:
                # Zero equity in live mode: stop copying instead of exiting.
                # Exiting is worse in every way under `restart: unless-stopped`
                # (a restart every few seconds, and Telegram has not started
                # yet, so the reason never reaches the phone). The bot stays
                # up, reports why, and refuses the three commands that would
                # need money; /start re-checks the balance.
                wallet_unfunded = True
                is_paused = True
                paused_since = datetime.now(timezone.utc)
                logger.error(
                    f"💸 Follower wallet {settings.hyperliquid.wallet_address} has "
                    f"${simulated_balance:,.2f} total equity — copying is STOPPED."
                )
                logger.error(
                    "   /orders /copyloss /close are disabled until funded; "
                    "send /start after depositing. Other commands keep working."
                )

        if target_balance <= 0:
            raise RuntimeError("Target account balance is zero; cannot calculate copy ratio")

        # Auto-calculate ratio based on balances
        auto_ratio = simulated_balance / target_balance
        settings.sizing.portfolio_ratio = auto_ratio
        
        logger.success("")
        logger.success(f"✨ AUTO-CALCULATED SIZING:")
        logger.success(f"   Target Balance: ${target_balance:,.2f}")
        logger.success(f"   Your Balance: ${simulated_balance:,.2f}")
        ratio_text = f"1:{int(1 / auto_ratio)}" if auto_ratio > 0 else "0 (no funds)"
        logger.success(f"   📊 Ratio: {ratio_text} ({auto_ratio*100:.4f}%)")
        if auto_ratio > 0:
            logger.success(f"   This means: For every ${int(1/auto_ratio)} target trades, you copy ${1}")
        
        # No "$10 minimum balance" check any more: the floor is one size tick
        # per symbol, which is reported per position below with the rest of
        # the startup estimate.

        if startup_positions:
            logger.info("")
            logger.info(f"📊 Current Positions:")
            logger.info(f"=" * 60)
            
            total_simulated_margin = 0
            for i, pos in enumerate(startup_positions, 1):
                target_position_value = abs(pos.size) * pos.entry_price
                your_position_value = target_position_value * auto_ratio
                your_size = your_position_value / pos.entry_price if pos.entry_price > 0 else 0
                your_leverage = calculate_adjusted_leverage(
                    target_leverage=pos.leverage,
                    adjustment_ratio=settings.leverage.adjustment_ratio,
                    symbol=pos.symbol,
                    max_leverage=await executor.get_max_leverage(pos.symbol),
                )
                # Estimate startup capacity using the same account-mode-aware
                # per-market limit used by live order paths.
                follower_dex_state = None
                if not settings.simulated_trading:
                    current_follower_state = await client.get_user_state(
                        settings.hyperliquid.wallet_address,
                        dex=perp_dex_for_symbol(pos.symbol),
                    )
                    if current_follower_state is None:
                        logger.error(f"   ❌ Cannot read follower wallet before copying {pos.symbol}")
                        continue
                    follower_dex_state = current_follower_state

                order_side = (
                    OrderSide.BUY if pos.side == PositionSide.LONG else OrderSide.SELL
                )
                margin_limited_value = await get_follower_order_notional_cap(
                    pos.symbol,
                    order_side,
                    your_leverage,
                    dex_state=follower_dex_state,
                )
                if margin_limited_value is None:
                    logger.error(f"   ❌ Cannot read available order capacity for {pos.symbol}")
                    continue
                capped_position_value = cap_position_value(
                    target_position_value * auto_ratio,
                    margin_limited_value,
                    settings.sizing.max_position_size,
                )
                min_value = await min_order_notional(
                    pos.symbol, pos.current_price or pos.entry_price
                )
                if min_value is not None and capped_position_value < min_value:
                    logger.warning(
                        f"⚠️  Skipping Position {i}/{len(startup_positions)}: {pos.symbol}; "
                        f"allowed value ${capped_position_value:.2f} is below the "
                        f"exchange minimum (${min_value:.2f})"
                    )
                    continue
                if capped_position_value < target_position_value * auto_ratio:
                    logger.warning(
                        f"⚠️  Capping {pos.symbol} startup copy from "
                        f"${target_position_value * auto_ratio:,.2f} to ${capped_position_value:,.2f} "
                        f"(available-margin or position-cap limit)"
                    )
                your_position_value = capped_position_value
                your_size = your_position_value / pos.entry_price if pos.entry_price > 0 else 0
                margin_needed = your_position_value / your_leverage
                total_simulated_margin += margin_needed
                
                logger.info("")
                logger.info(f"   Position {i}: {pos.symbol} {pos.side.value.upper()}")
                logger.info(f"   Target: {pos.size:.4f} @ ${pos.entry_price:,.2f} ({pos.leverage}x)")
                logger.info(f"   Target Value: ${target_position_value:,.2f}")
                logger.info(f"   Target Unrealized PnL: ${position_unrealized_pnl(pos):,.2f}")
                logger.success(f"   → Your Copy: {your_size:.4f} @ ${pos.entry_price:,.2f} ({your_leverage}x)")
                logger.success(f"   → Your Value: ${your_position_value:,.2f}")
                logger.success(f"   → Margin Needed: ${margin_needed:,.2f}")
            
            logger.info("")
            logger.info("=" * 60)
            logger.warning(f"📊 If you copied all {len(startup_positions)} positions:")
            logger.warning(f"   Total Margin Needed: ${total_simulated_margin:,.2f}")
            logger.warning(f"   Your Balance: ${simulated_balance:,.2f}")
            logger.warning(f"   Remaining: ${simulated_balance - total_simulated_margin:,.2f}")
            logger.info(f"=" * 60)
    
    logger.info(f"")
    logger.info(f"🔧 Copy Trading Settings:")
    logger.info(f"   Sizing Mode: {settings.sizing.mode}")
    logger.info(f"   Leverage Adjustment: {settings.leverage.adjustment_ratio}x")
    logger.info(f"   Max Position Size: {_format_limit(settings.sizing.max_position_size)}")
    logger.info(f"   Max Total Exposure: {_format_limit(settings.sizing.max_total_exposure)}")
    logger.info(f"   Follower Account Mode: {await resolve_account_mode()}"
                f" (env: {settings.hyperliquid.account_mode})")
    logger.info(
        f"   Max Margin Usage: {settings.copy_rules.max_margin_usage_ratio:.0%}"
    )
    logger.info(
        f"   Fill Polling Fallback: "
        f"{'enabled (' + str(settings.copy_rules.fill_poll_interval_seconds) + 's)' if settings.copy_rules.fill_polling_enabled else 'disabled'}"
    )
    logger.info(f"   Pending Order Mirror: {settings.copy_rules.mirror_pending_orders}")
    logger.info(
        f"   Pending Order Merge Window: "
        f"{settings.copy_rules.pending_order_merge_window_seconds:g}s"
    )
    logger.info(f"   Cancel Mirrored Orders: {settings.copy_rules.cancel_mirrored_orders}")
    logger.info("   Copy Existing Positions: manual — /copyloss lists only un-held (startup never orders)")
    
    configure_monitor_callbacks(monitor)
    
    # The target's existing book is never mirrored automatically. This block
    # used to place real market orders before the user could see them (and
    # without a notification), which is exactly what /copyloss now does on
    # demand: numbered list, explicit selection, per-position receipt.
    if settings.copy_rules.copy_open_positions:
        logger.warning(
            "⚠️  COPY_OPEN_POSITIONS is deprecated and no longer places orders "
            "at startup. Use /copyloss in Telegram to pick positions."
        )
    if startup_positions:
        logger.info("")
        logger.info(
            f"🖐  {len(startup_positions)} existing position(s) will NOT be copied "
            f"automatically — send /copyloss in Telegram to choose."
        )
    
    # Initialize Telegram bot if configured
    if settings.telegram.bot_token and settings.telegram.chat_id:
        try:
            from telegram_bot import TelegramBot, NotificationService
        except ImportError as exc:
            raise RuntimeError(
                "Telegram is configured but optional dependencies are missing. "
                "Install requirements-telegram.txt or clear TELEGRAM_BOT_TOKEN "
                "and TELEGRAM_CHAT_ID."
            ) from exc

        logger.info("🤖 Initializing Telegram bot...")
        
        notifier = NotificationService(
            settings.telegram.bot_token,
            settings.telegram.chat_id
        )
        
        telegram_bot = TelegramBot(
            settings.telegram.bot_token,
            settings.telegram.chat_id
        )
        
        # Set up Telegram callbacks
        telegram_bot.get_status_callback = get_status
        telegram_bot.get_orders_callback = get_orders
        telegram_bot.get_pnl_callback = get_pnl
        telegram_bot.get_leaderboard_callback = get_leaderboard
        telegram_bot.get_wallet_callback = get_wallet_report
        telegram_bot.on_start_requested = handle_start
        telegram_bot.on_stop_requested = handle_stop
        telegram_bot.on_close_positions_requested = handle_close
        telegram_bot.on_follow_requested = handle_follow
        telegram_bot.on_copy_existing_requested = handle_copy_existing
        telegram_bot.blocked_commands_callback = blocked_command_text
        telegram_bot.risk_callback = handle_risk
        telegram_bot.loss_risk_callback = handle_loss_risk
        
        # Start Telegram bot
        await telegram_bot.start()
        
        # Start hourly reports task
        asyncio.create_task(send_hourly_reports())
        
        logger.info("✅ Telegram bot ready!")
    else:
        logger.warning("⚠️ Telegram bot not configured (add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to .env)")

    # Read-only monitoring, deliberately started even without Telegram and even
    # after /stop: a target withdrawal matters regardless of the copy state.
    asyncio.create_task(poll_target_fund_flow())

    # The take-profit rule is the follower's own exit, so it is started too and
    # gates itself on the runtime switch (/risk) instead of on startup config.
    asyncio.create_task(poll_position_take_profit())

    try:
        # Get initial state
        logger.info("")
        logger.info(f"📊 Fetching initial state...")
        state = await monitor.get_current_state()
        
        if state:
            target_total_equity = await client.get_portfolio_account_value(target_address)
            logger.info("")
            logger.info(f"💼 Target Account:")
            logger.info(
                f"   Account Equity: ${target_total_equity:,.2f}"
                if target_total_equity is not None
                else "   Account Equity: unavailable"
            )
            logger.info(f"   Unrealized PnL: ${state.unrealized_pnl:,.2f}")
            logger.info(f"   Open Positions: {len(state.positions)}")
            
            if state.positions:
                logger.info("")
                logger.info(f" Current Positions:")
                for i, pos in enumerate(state.positions, 1):
                    logger.info(
                        f"   {i}. {pos.symbol} {pos.side.value.upper()}: {pos.size} "
                        f"@ ${pos.entry_price:,.2f} ({pos.leverage}x) "
                        f"PnL ${position_unrealized_pnl(pos):,.2f}"
                    )
        
        # Copy existing open orders if configured
        if settings.copy_rules.copy_existing_orders and state and state.orders:
            logger.info("")
            logger.info(f"📋 Copying {len(state.orders)} existing orders...")
            for order in state.orders:
                try:
                    order_dict = {
                        'coin': order.symbol,
                        'oid': order.order_id,
                        '_target_oid': order.order_id,
                        'side': order.side,
                        'orderType': order.order_type,
                        'sz': str(order.size),
                        'limitPx': str(order.price),
                        '_startup_snapshot': True,
                    }
                    await on_new_order(order_dict)
                except Exception as e:
                    logger.error(f"Failed to copy existing order: {e}")
        
        logger.info("")
        logger.info(f"🔌 Starting monitoring...")
        logger.info("✅ Bot is now LIVE and monitoring for trades!")
        logger.info("   Copy Existing Positions: manual — /copyloss lists only un-held (startup never orders)")
        logger.info(f"   Copy Existing Orders: {settings.copy_rules.copy_existing_orders}")
        logger.info(f"   Mirror Pending Orders: {settings.copy_rules.mirror_pending_orders}")
        logger.info(
            f"   Pending Order Merge Window: "
            f"{settings.copy_rules.pending_order_merge_window_seconds:g}s"
        )
        logger.info(f"   Cancel Mirrored Orders: {settings.copy_rules.cancel_mirrored_orders}")
        logger.info(f"   Auto Adjust Size: {settings.copy_rules.auto_adjust_size}")
        logger.info(f"   Max Open Trades: {'Unlimited' if settings.copy_rules.max_open_trades is None else settings.copy_rules.max_open_trades}")
        logger.info(f"   Max Open Orders: {'Unlimited' if settings.copy_rules.max_open_orders is None else settings.copy_rules.max_open_orders}")
        logger.info(f"   Max Account Equity: {'Unlimited' if settings.copy_rules.max_account_equity is None else f'${settings.copy_rules.max_account_equity:,.2f}'}")
        logger.info("Press Ctrl+C to stop\n")
        
        # Send startup notification
        if notifier:
            await notifier.send_startup_notification(
                target_wallet=settings.target_wallet,
                sizing_mode=settings.sizing.mode,
                # A zero ratio is legitimate now (unfunded wallet), and
                # 1/0 here used to crash the whole startup.
                ratio=(
                    f"1:{int(1 / settings.sizing.portfolio_ratio)}"
                    if settings.sizing.portfolio_ratio > 0
                    else "0（钱包无资金）"
                ),
                leverage_adjustment=settings.leverage.adjustment_ratio,
                existing_position_policy=existing_position_policy_text(),
                funding_warning=(
                    f"跟随钱包 <code>{settings.hyperliquid.wallet_address}</code> "
                    "净值 $0.00，不会复制任何成交。"
                    if wallet_unfunded
                    else ""
                ),
            )
        
        # Start monitoring
        await run_target_monitor()
        
    except KeyboardInterrupt:
        logger.info("")
        logger.info("⚠️ Shutdown signal received...")
    except Exception as e:
        logger.error
        logger.error(f"❌ Error: {e}")
        raise
    finally:
        logger.info("")
        logger.info("🛑 Stopping monitoring...")
        
        # Send shutdown notification
        if notifier:
            await notifier.send_shutdown_notification()
        
        # Stop components
        if monitor:
            await monitor.stop_monitoring()
        
        if telegram_bot:
            await telegram_bot.stop()

        # Without this every fatal path leaves an aiohttp session open and the
        # logs end with "Unclosed client session" right after the real error.
        if client:
            await client.close()
        
        logger.info("👋 Bot stopped gracefully")

if __name__ == "__main__":
    asyncio.run(main())
