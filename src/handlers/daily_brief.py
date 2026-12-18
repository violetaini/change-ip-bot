"""每日简报：IP 质量图片报告 + 流媒体文字简报，仅推送给管理员。"""
import asyncio
import shutil
import tempfile
from datetime import datetime, time as datetime_time
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import config, is_multi_server_mode, DEFAULT_QUALITY_CMD, DEFAULT_STREAM_CMD
from handlers.ip_quality import extract_quality_reports, render_quality_report, run_quality_command
from handlers.stream_check import (
    COUNTRY_TO_REGION_INPUT,
    build_stream_summary,
    detect_ip_country_code,
    get_cached_country_code,
    run_stream_command,
    set_cached_country_code,
)
from utils.logger import logger
from utils.redact import redact_text
from utils.task_locks import get_task_lock

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def parse_brief_time(raw_val: Optional[str] = None) -> datetime_time:
    raw_time = str(raw_val if raw_val is not None else config.get("daily_brief_time", "08:00")).strip()
    try:
        hour_text, minute_text = raw_time.split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
        return datetime_time(hour=hour, minute=minute, tzinfo=BEIJING_TZ)
    except ValueError as exc:
        raise ValueError(f"daily_brief_time 配置无效，应使用 HH:MM 格式，当前值: {raw_time}") from exc


def brief_enabled() -> bool:
    val = config.get("daily_brief_enabled", True)
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(val)


def admin_chat_ids() -> list[int]:
    """超级管理员 + 普通管理员的私聊 ID（去重保序）。"""
    ids: list[int] = []
    seen: set[int] = set()
    for key in ("telegram_super_admin_user_ids", "telegram_admin_user_ids"):
        for part in str(config.get(key) or "").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                cid = int(part)
            except ValueError:
                continue
            if cid not in seen:
                seen.add(cid)
                ids.append(cid)
    return ids


def brief_header(server_name: str = "", now: Optional[datetime] = None) -> str:
    now = now or datetime.now(BEIJING_TZ)
    date_text = f"{now.month}月{now.day}日 {WEEKDAYS[now.weekday()]}"
    time_text = now.strftime("%H:%M")
    suffix = f" · {server_name}" if server_name and is_multi_server_mode() else ""
    return f"📰 每日简报 · {date_text} {time_text}{suffix}"


def brief_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📰 简报设置", callback_data="main_menu:brief_settings"),
            InlineKeyboardButton("🔙 返回主菜单", callback_data="main_menu:refresh"),
        ]
    ])


async def _send_to_all(bot, chat_ids: list[int], send) -> None:
    for chat_id in chat_ids:
        try:
            await send(chat_id)
        except Exception as e:
            logger.warning(f"每日简报发送到 {chat_id} 失败: {e}")


async def _send_quality_images(bot, chat_ids: list[int], cfg: Dict[str, Any], server_cfg) -> None:
    sid = cfg.get("id", "default")
    async with get_task_lock("quality", sid):
        cmd = str(cfg.get("ip_quality_cmd") or DEFAULT_QUALITY_CMD).strip()
        return_code, output = await asyncio.to_thread(run_quality_command, cmd, server_config=server_cfg)
    reports = extract_quality_reports(output)
    if not reports:
        text = f"📈 IP 质量检测完成，但未识别到报告（返回码 {return_code}）。"
        await _send_to_all(bot, chat_ids, lambda cid: bot.send_message(chat_id=cid, text=text))
        return

    tmp_dir = tempfile.mkdtemp(prefix="daily_brief_quality_")
    try:
        prefix = f"【{cfg.get('name', sid)}】" if is_multi_server_mode() else ""
        for idx, report in enumerate(reports):
            jpg_path = str(Path(tmp_dir) / f"report_{idx}.jpg")
            try:
                await asyncio.to_thread(render_quality_report, report, jpg_path)
            except Exception as render_err:
                logger.warning(f"每日简报【{report.label}】IP质量图片渲染失败: {render_err}")
                text = f"{prefix}【{report.label}】IP 质量报告图片渲染失败，{report.link_or_text()}"
                await _send_to_all(bot, chat_ids, lambda cid, t=text: bot.send_message(chat_id=cid, text=t))
                continue

            async def _send_photo(cid, path=jpg_path, label=report.label, note=report.source_note):
                with open(path, "rb") as f:
                    await bot.send_photo(
                        chat_id=cid,
                        photo=f,
                        caption=f"{prefix}【{label}】IP 质量检测报告\n{note}",
                    )

            await _send_to_all(bot, chat_ids, _send_photo)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _resolve_stream_input(cfg: Dict[str, Any], server_cfg) -> str:
    sid = cfg.get("id", "default")
    if not bool(cfg.get("stream_check_auto_detect", True)):
        return str(cfg.get("stream_check_input", "2")).strip()
    detected = await asyncio.to_thread(detect_ip_country_code, server_cfg)
    if detected and detected in COUNTRY_TO_REGION_INPUT:
        set_cached_country_code(sid, detected)
        return COUNTRY_TO_REGION_INPUT[detected]
    cached = get_cached_country_code(sid)
    if cached and cached in COUNTRY_TO_REGION_INPUT:
        return COUNTRY_TO_REGION_INPUT[cached]
    return str(cfg.get("stream_check_input", "2")).strip()


async def _send_stream_brief(bot, chat_ids: list[int], cfg: Dict[str, Any], server_cfg) -> None:
    sid = cfg.get("id", "default")
    auto_input = await _resolve_stream_input(cfg, server_cfg)
    cmd = str(cfg.get("stream_check_cmd") or DEFAULT_STREAM_CMD).strip()
    try:
        timeout = max(30, min(int(cfg.get("stream_check_timeout", 1200)), 3600))
    except (ValueError, TypeError):
        timeout = 1200
    async with get_task_lock("stream", sid):
        return_code, output, elapsed = await asyncio.to_thread(
            run_stream_command, cmd, auto_input, timeout, server_cfg
        )
    prefix = f"【{cfg.get('name', sid)}】" if is_multi_server_mode() else ""
    text = prefix + build_stream_summary(return_code, output, elapsed)
    await _send_to_all(
        bot, chat_ids,
        lambda cid: bot.send_message(chat_id=cid, text=text, reply_markup=brief_keyboard()),
    )


async def generate_and_send_brief(bot, chat_ids: list[int], server_cfg=None) -> None:
    """生成一份简报并发送给指定管理员私聊：标题 + IP质量图片 + 流媒体简报。"""
    if not chat_ids:
        logger.warning("每日简报无管理员接收者，跳过")
        return
    cfg = server_cfg if server_cfg is not None else config
    header = brief_header(str(cfg.get("name") or ""))
    await _send_to_all(bot, chat_ids, lambda cid: bot.send_message(chat_id=cid, text=header))

    try:
        await _send_quality_images(bot, chat_ids, cfg, server_cfg)
    except Exception as e:
        logger.exception(f"每日简报 IP 质量部分失败: {e}")
        text = f"📈 IP 质量检测失败：{redact_text(str(e))}"
        await _send_to_all(bot, chat_ids, lambda cid: bot.send_message(chat_id=cid, text=text))

    try:
        await _send_stream_brief(bot, chat_ids, cfg, server_cfg)
    except Exception as e:
        logger.exception(f"每日简报流媒体部分失败: {e}")
        text = f"🎬 流媒体检测失败：{redact_text(str(e))}"
        await _send_to_all(
            bot, chat_ids,
            lambda cid: bot.send_message(chat_id=cid, text=text, reply_markup=brief_keyboard()),
        )
