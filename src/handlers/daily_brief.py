"""每日简报：IP 质量图片报告 + 流媒体文字简报，仅推送给管理员。"""
import asyncio
import shutil
import tempfile
from datetime import datetime, time as datetime_time
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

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


async def _collect_quality_images(cfg: Dict[str, Any], server_cfg, tmp_dir: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """跑 IP 质量检测并渲染图片，返回 ([(label, jpg_path, source_note)], [失败说明])。"""
    sid = cfg.get("id", "default")
    async with get_task_lock("quality", sid):
        cmd = str(cfg.get("ip_quality_cmd") or DEFAULT_QUALITY_CMD).strip()
        return_code, output = await asyncio.to_thread(run_quality_command, cmd, server_config=server_cfg)
    reports = extract_quality_reports(output)
    if not reports:
        return [], [f"📈 IP 质量检测完成，但未识别到报告（返回码 {return_code}）。"]
    images: list[tuple[str, str, str]] = []
    failures: list[str] = []
    for idx, report in enumerate(reports):
        jpg_path = str(Path(tmp_dir) / f"report_{idx}.jpg")
        try:
            await asyncio.to_thread(render_quality_report, report, jpg_path)
            images.append((report.label, jpg_path, report.source_note))
        except Exception as render_err:
            logger.warning(f"每日简报【{report.label}】IP质量图片渲染失败: {render_err}")
            failures.append(f"【{report.label}】IP 质量报告图片渲染失败，{report.link_or_text()}")
    return images, failures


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


async def _collect_stream_brief(cfg: Dict[str, Any], server_cfg) -> str:
    sid = cfg.get("id", "default")
    auto_input = await _resolve_stream_input(cfg, server_cfg)
    cmd = str(cfg.get("stream_check_cmd") or DEFAULT_STREAM_CMD).strip()
    try:
        configured_timeout = int(cfg.get("stream_check_timeout", 1200))
    except (ValueError, TypeError):
        configured_timeout = 1200
    # 简报不能被流媒体检测拖住：正常双栈约 15~35 秒，给足余量封顶 240 秒。
    # 超时后走已有的失败分支，IP 质量图照常发出，caption 里注明流媒体失败。
    # 手动 /stream 不受影响，仍用配置的 stream_check_timeout。
    timeout = max(30, min(configured_timeout, 240))
    async with get_task_lock("stream", sid):
        return_code, output, elapsed = await asyncio.to_thread(
            run_stream_command, cmd, auto_input, timeout, server_cfg
        )
    prefix = f"【{cfg.get('name', sid)}】" if is_multi_server_mode() else ""
    return prefix + build_stream_summary(return_code, output, elapsed)


def build_brief_caption(header: str, stream_text: str, failures: list[str], limit: int = 1024) -> str:
    """把标题 + 流媒体简报拼成图片说明（Telegram caption 上限 1024 字）。"""
    parts = [header, "", stream_text]
    if failures:
        parts.extend(["", *failures])
    caption = "\n".join(parts)
    if len(caption) <= limit:
        return caption
    # 超长时先去掉 🔹 信息类行，再截断
    lines = [line for line in caption.splitlines() if not line.startswith("🔹")]
    caption = "\n".join(lines)
    if len(caption) > limit:
        caption = caption[: limit - 1].rstrip() + "…"
    return caption



def merge_report_images(image_paths: list[str], out_path: str) -> str:
    """把多张 IP 质量报告图纵向拼成一张，保证简报只发一条消息。"""
    from PIL import Image

    imgs = [Image.open(path).convert("RGB") for path in image_paths]
    width = max(img.width for img in imgs)
    resized = []
    for img in imgs:
        if img.width != width:
            img = img.resize((width, round(img.height * width / img.width)), Image.Resampling.LANCZOS)
        resized.append(img)
    gap = 12
    total_height = sum(img.height for img in resized) + gap * (len(resized) - 1)
    merged = Image.new("RGB", (width, total_height), (0, 0, 0))
    y = 0
    for img in resized:
        merged.paste(img, (0, y))
        y += img.height + gap
    merged.save(out_path, "JPEG", quality=92)
    return out_path


async def generate_and_send_brief(bot, chat_ids: list[int], server_cfg=None) -> None:
    """生成一份简报并发送给指定管理员：IP质量图片 + 流媒体简报整合在一条消息内。"""
    if not chat_ids:
        logger.warning("每日简报无管理员接收者，跳过")
        return
    cfg = server_cfg if server_cfg is not None else config
    header = brief_header(str(cfg.get("name") or ""))
    tmp_dir = tempfile.mkdtemp(prefix="daily_brief_")
    try:
        failures: list[str] = []
        try:
            images, quality_failures = await _collect_quality_images(cfg, server_cfg, tmp_dir)
            failures.extend(quality_failures)
        except Exception as e:
            logger.exception(f"每日简报 IP 质量部分失败: {e}")
            images = []
            failures.append(f"📈 IP 质量检测失败：{redact_text(str(e))}")

        try:
            stream_text = await _collect_stream_brief(cfg, server_cfg)
        except Exception as e:
            logger.exception(f"每日简报流媒体部分失败: {e}")
            stream_text = f"🎬 流媒体检测失败：{redact_text(str(e))}"

        # 一条消息：IP 质量图（多张先纵向拼成一张）+ 简报文字作图片说明。
        caption = build_brief_caption(header, stream_text, failures, limit=1024)
        photo_path = None
        if images:
            if len(images) == 1:
                photo_path = images[0][1]
            else:
                try:
                    photo_path = await asyncio.to_thread(
                        merge_report_images,
                        [path for _label, path, _note in images],
                        str(Path(tmp_dir) / "merged.jpg"),
                    )
                except Exception as merge_err:
                    logger.warning(f"每日简报图片拼接失败，改发相册+文字: {merge_err}")
                    photo_path = None

        if photo_path:
            async def _send_photo(cid):
                with open(photo_path, "rb") as f:
                    await bot.send_photo(
                        chat_id=cid, photo=f, caption=caption,
                        reply_markup=brief_keyboard(),
                    )

            await _send_to_all(bot, chat_ids, _send_photo)
            return

        if images:
            prefix = f"【{cfg.get('name', cfg.get('id', 'default'))}】" if is_multi_server_mode() else ""

            async def _send_group(cid):
                files = []
                try:
                    media = []
                    for label, jpg_path, note in images:
                        f = open(jpg_path, "rb")
                        files.append(f)
                        media.append(InputMediaPhoto(
                            media=f,
                            caption=f"{prefix}【{label}】IP 质量检测报告\n{note}",
                        ))
                    await bot.send_media_group(chat_id=cid, media=media)
                finally:
                    for f in files:
                        try:
                            f.close()
                        except Exception:
                            pass

            await _send_to_all(bot, chat_ids, _send_group)

        await _send_to_all(
            bot, chat_ids,
            lambda cid: bot.send_message(chat_id=cid, text=caption, reply_markup=brief_keyboard()),
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
