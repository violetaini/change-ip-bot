import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from typing import Any, Dict, Optional

from PIL import Image, ImageDraw, ImageFont
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config import config, is_multi_server_mode, DEFAULT_QUALITY_CMD
from handlers.server_selection import resolve_target_server
from handlers.user_check import check_user_permission
from utils.logger import logger
from utils.redact import redact_text
from utils.task_locks import get_task_lock

SVG_URL_RE = re.compile(r'https?://[^\s"\'<>]+\.svg(?:\?[^\s"\'<>]*)?', re.IGNORECASE)
ANSI_CONTROL_RE = re.compile(r"(\x1b\[[0-?]*[ -/]*[@-~])")
REPORT_HEADER_RE = re.compile(
    r"^[ \t]*(?:IP QUALITY CHECK REPORT|IP质量体检报告)"
    r"[ \t]*(?:\(LITE\))?[ \t]*[:：][ \t]*(?P<address>[0-9a-f.*:]+)[ \t]*$",
    re.IGNORECASE,
)
REPORT_BORDER_RE = re.compile(r"#{24,}")
REPORT_FOOTER_RE = re.compile(r"={24,}")
ANSI_PALETTE = ("#000000", "#bb0000", "#00bb00", "#aa9900", "#0000bb", "#bb00bb", "#00bbbb", "#bbbbbb")


@dataclass(frozen=True)
class QualityReport:
    label: str
    url: str = ""
    body: str = ""

    @property
    def source_note(self) -> str:
        return f"🔗 原始报告: {self.url}" if self.url else "🖥 本地生成的报告图片"

    def link_or_text(self) -> str:
        if self.url:
            return f"已自动降级为报告链接：\n🔗 {self.url}"
        return f"报告正文：\n{redact_text(ANSI_CONTROL_RE.sub('', self.body))[:3000]}"


def run_quality_command(cmd: str, server_config: Optional[Dict[str, Any]] = None) -> tuple[int, str]:
    from utils.remote_ssh import is_remote_ssh_enabled, run_remote_ssh_command
    if is_remote_ssh_enabled(server_config):
        logger.info("通过远程家宽 SSH 执行 IP 质量检测脚本")
        remote_cmd = f"cd /tmp && {cmd}"
        return run_remote_ssh_command(remote_cmd, timeout=900, server_config=server_config)

    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
        "HOME": "/tmp",
        "TERM": "xterm-256color",
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
    }

    run_kwargs = {
        "shell": True,
        "capture_output": True,
        "text": True,
        "timeout": 900,
        "env": clean_env,
    }
    if os.name != "nt" and os.path.exists("/tmp"):
        run_kwargs["cwd"] = "/tmp"

    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            import pwd
            pwd.getpwnam("nobody")
            run_kwargs["user"] = "nobody"
            run_kwargs["group"] = "nogroup"
        except (KeyError, ImportError, Exception) as e:
            logger.debug(f"未找到 nobody/nogroup 用户或不支持降权: {e}")

    bash_path = shutil.which("bash")
    if bash_path:
        run_kwargs["executable"] = bash_path
    elif "<(" in cmd:
        raise RuntimeError("当前 IP 质量检测命令需要 bash，但系统中未找到 bash")

    process = subprocess.run(
        cmd,
        **run_kwargs,
    )
    output = (process.stdout or "") + "\n" + (process.stderr or "")
    return process.returncode, output.strip()


def extract_svg_urls(text: str) -> list[str]:
    matches = SVG_URL_RE.findall(text or "")
    seen = set()
    result = []
    for u in matches:
        if u not in seen:
            seen.add(u)
            result.append(u)
    return result


def extract_svg_url(text: str) -> str:
    urls = extract_svg_urls(text)
    return urls[0] if urls else ""


def extract_quality_reports(output: str, explicit_flag: str = "") -> list[QualityReport]:
    lines = []
    for raw in re.sub(r"\r\n|\n\r|\r", "\n", output or "").splitlines():
        visible = ANSI_CONTROL_RE.sub("", raw).rstrip()
        if visible.strip():
            lines.append((visible, raw))
    headers = [
        (idx, match) for idx, (visible, _) in enumerate(lines)
        if (match := REPORT_HEADER_RE.fullmatch(visible))
    ]
    if not headers:
        explicit_label = {"-4": "IPv4", "-6": "IPv6"}.get(explicit_flag)
        labels = ("IPv4", "IPv6")
        return [
            QualityReport(explicit_label or (labels[idx] if idx < len(labels) else f"节点 {idx + 1}"), url)
            for idx, url in enumerate(extract_svg_urls("\n".join(visible for visible, _ in lines)))
        ]

    reports = []
    starts = [idx - 1 if idx > 0 and REPORT_BORDER_RE.fullmatch(lines[idx - 1][0]) else idx for idx, _ in headers]
    for (_, header), start, end in zip(headers, starts, starts[1:] + [len(lines)]):
        section = lines[start:end]
        footer = next((idx for idx, (visible, _) in enumerate(section) if REPORT_FOOTER_RE.fullmatch(visible)), None)
        body_lines = section[:footer + 2] if footer is not None else section
        body = "\n".join(raw for visible, raw in body_lines if not SVG_URL_RE.search(visible))
        label = "IPv6" if ":" in header["address"] else "IPv4"
        url = extract_svg_url("\n".join(visible for visible, _ in section))
        reports.append(QualityReport(label, url=url, body=body))
    return reports


def _quality_text_font(size: int):
    if shutil.which("fc-match"):
        try:
            match = subprocess.run(
                ["fc-match", "-f", "%{file}\n%{index}", "WenQuanYi Zen Hei Mono:lang=zh"],
                capture_output=True,
                text=True,
                check=True,
                timeout=3,
            )
            path, index = match.stdout.splitlines()
            return ImageFont.truetype(path, size, index=int(index))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    for name in ("msyh.ttc", "NotoSansMonoCJK-Regular.ttc", "DejaVuSansMono.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _terminal_cell_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("F", "W") else 1


@dataclass
class _TerminalStyle:
    foreground: str = ANSI_PALETTE[7]
    background: str = ANSI_PALETTE[0]
    bold: bool = False
    italic: bool = False
    underline: bool = False

    def apply(self, sequence: str) -> None:
        if not sequence.endswith("m"):
            return
        for part in sequence[2:-1].split(";"):
            if part and not (part.isascii() and part.isdigit()):
                continue
            code = int(part or 0)
            if code == 0:
                self.foreground, self.background = ANSI_PALETTE[7], ANSI_PALETTE[0]
                self.bold = self.italic = self.underline = False
            elif code in (1, 22):
                self.bold = code == 1
            elif code in (3, 23):
                self.italic = code == 3
            elif code in (4, 24):
                self.underline = code == 4
            elif 30 <= code <= 37 or code == 39:
                self.foreground = ANSI_PALETTE[7 if code == 39 else code - 30]
            elif 40 <= code <= 47 or code == 49:
                self.background = ANSI_PALETTE[0 if code == 49 else code - 40]


def render_quality_text_to_jpg(body: str, jpg_path: str) -> None:
    lines = redact_text(body).replace("\t", "    ").splitlines()
    if len(lines) > 180:
        lines = lines[:179] + ["\x1b[0m…"]
    font = _quality_text_font(36)
    cell_width = round(font.getlength("0")) or 1
    padding, line_height = 14, 36
    visible_widths = [sum(map(_terminal_cell_width, ANSI_CONTROL_RE.sub("", line))) for line in lines]
    columns = max(74, min(max(visible_widths, default=0), 160))
    image = Image.new("RGB", (columns * cell_width + 2 * padding, len(lines) * line_height + 2 * padding), ANSI_PALETTE[0])
    draw = ImageDraw.Draw(image)
    style = _TerminalStyle()
    for row, line in enumerate(lines):
        y = padding + row * line_height
        column = 0
        for index, fragment in enumerate(ANSI_CONTROL_RE.split(line)):
            if index % 2:
                style.apply(fragment)
                continue
            for char in fragment:
                width = _terminal_cell_width(char)
                if column + width <= columns:
                    x = padding + column * cell_width
                    next_x = x + width * cell_width
                    if width and style.background != ANSI_PALETTE[0]:
                        draw.rectangle((x, y, next_x - 1, y + line_height - 1), fill=style.background)
                    if char != " ":
                        if style.italic and width:
                            mask = Image.new("L", (width * cell_width, line_height))
                            ImageDraw.Draw(mask).text((0, line_height // 2), char, fill=255, font=font,
                                                      anchor="lm", stroke_width=int(style.bold))
                            mask = mask.transform(mask.size, Image.Transform.AFFINE, (1, 0.18, -3, 0, 1, 0),
                                                  resample=Image.Resampling.BICUBIC)
                            image.paste(style.foreground, (x, y), mask)
                        else:
                            draw.text((x, y + line_height // 2), char, fill=style.foreground, font=font,
                                      anchor="lm", stroke_width=int(style.bold))
                    if width and style.underline:
                        draw.line((x, y + line_height - 3, next_x - 1, y + line_height - 3), fill=style.foreground)
                column += width
    image.save(jpg_path, format="JPEG", quality=95, subsampling=0)


def render_quality_report(report: QualityReport, jpg_path: str) -> None:
    if report.url:
        try:
            png_path = str(Path(jpg_path).with_suffix(".png"))
            render_svg_url_to_png(report.url, png_path)
            crop_report_area(png_path, jpg_path)
            return
        except Exception:
            if not report.body:
                raise
            logger.warning(f"【{report.label}】SVG 预览生成失败，使用报告正文生成图片")
    render_quality_text_to_jpg(report.body, jpg_path)


def find_browser_binary() -> str:
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return ""


def patch_svg_cjk_font(svg_bytes: bytes) -> bytes:
    """Ensure Chinese fonts take precedence over Latin-only fonts (like DejaVu Sans Mono)

    so CairoSVG renders Chinese characters correctly without tofu (□) boxes.
    """
    try:
        text = svg_bytes.decode("utf-8", errors="replace")
        if "font-family" in text:
            def replacer(match):
                original = match.group(1).strip()
                if any(k in original for k in ("WenQuanYi", "wqy", "Noto Sans Mono CJK", "Noto Sans CJK")):
                    return match.group(0)
                return f'font-family: "WenQuanYi Zen Hei Mono", "WenQuanYi Micro Hei Mono", "Noto Sans Mono CJK SC", {original}'

            text = re.sub(r'font-family:\s*([^;>]+)', replacer, text)
        return text.encode("utf-8")
    except Exception as e:
        logger.warning(f"修补SVG中文字体失败，使用原SVG: {e}")
        return svg_bytes


def render_svg_url_to_png(url: str, png_path: str) -> None:
    browser = find_browser_binary()
    if not browser:
        import cairosvg
        import requests

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "image/svg+xml,*/*",
        }
        try:
            resp = requests.get(url, headers=headers, timeout=30)
            resp.raise_for_status()
            patched_content = patch_svg_cjk_font(resp.content)
            cairosvg.svg2png(bytestring=patched_content, write_to=png_path, output_width=1600)
        except Exception as e:
            logger.warning(f"通过网络请求并修补SVG渲染失败，尝试直接传递URL: {e}")
            cairosvg.svg2png(url=url, write_to=png_path, output_width=1600)

        if not os.path.exists(png_path):
            raise RuntimeError("CairoSVG 渲染失败，未生成 PNG 文件")
        return

    cmd = [
        browser,
        "--headless",
        "--disable-gpu",
        "--no-sandbox",
        "--hide-scrollbars",
        "--run-all-compositor-stages-before-draw",
        "--virtual-time-budget=5000",
        f"--screenshot={png_path}",
        "--window-size=1600,2400",
        url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0 or not os.path.exists(png_path):
        raise RuntimeError(
            f"浏览器截图失败: returncode={result.returncode}, stderr={(result.stderr or '').strip()}"
        )


def crop_report_area(png_path: str, jpg_path: str) -> None:
    with Image.open(png_path) as img:
        rgb = img.convert("RGB")
        width, height = rgb.size

        def color_bucket(pixel: tuple[int, int, int]) -> tuple[int, int, int]:
            return tuple(channel // 16 for channel in pixel)

        border_counts: dict[tuple[int, int, int], int] = {}
        border_samples: dict[tuple[int, int, int], list[tuple[int, int, int]]] = {}
        border_step = max(1, min(width, height) // 200)

        for x in range(0, width, border_step):
            for pixel in (rgb.getpixel((x, 0)), rgb.getpixel((x, height - 1))):
                bucket = color_bucket(pixel)
                border_counts[bucket] = border_counts.get(bucket, 0) + 1
                border_samples.setdefault(bucket, []).append(pixel)
        for y in range(0, height, border_step):
            for pixel in (rgb.getpixel((0, y)), rgb.getpixel((width - 1, y))):
                bucket = color_bucket(pixel)
                border_counts[bucket] = border_counts.get(bucket, 0) + 1
                border_samples.setdefault(bucket, []).append(pixel)

        bg_bucket = max(border_counts, key=border_counts.get)
        bg_pixels = border_samples[bg_bucket]
        bg = tuple(sum(px[i] for px in bg_pixels) // len(bg_pixels) for i in range(3))

        def is_foreground(pixel: tuple[int, int, int]) -> bool:
            return sum(abs(pixel[i] - bg[i]) for i in range(3)) > 40

        xs = []
        ys = []
        step = 2
        for y in range(0, height, step):
            for x in range(0, width, step):
                if is_foreground(rgb.getpixel((x, y))):
                    xs.append(x)
                    ys.append(y)

        if not xs or not ys:
            rgb.save(jpg_path, format="JPEG", quality=95)
            return

        left = max(0, min(xs) - 12)
        top = max(0, min(ys) - 12)
        right = min(width, max(xs) + 13)
        bottom = min(height, max(ys) + 13)

        cropped = rgb.crop((left, top, right, bottom))
        cropped.save(jpg_path, format="JPEG", quality=95)


async def ip_quality_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_user_permission(update):
        return

    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not config.get("ip_quality_enabled", True):
        disabled_text = "IP 质量检测未启用。"
        query = getattr(update, "callback_query", None)
        menu_k = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 返回主菜单", callback_data="main_menu:refresh")]])
        if query and query.message:
            try:
                await query.edit_message_text(disabled_text, reply_markup=menu_k)
                return
            except Exception:
                pass
        if msg:
            await msg.reply_text(disabled_text, reply_markup=menu_k)
        return

    user_id = update.effective_user.id if update.effective_user else 0
    logger.info(f"收到 quality 命令，用户ID: {user_id}")

    server_cfg, is_all, prompt_shown = await resolve_target_server(update, context, "quality", allow_all=False)
    if prompt_shown:
        return

    if not msg:
        return

    cfg = server_cfg if server_cfg is not None else config
    sid = cfg.get("id", "default")
    sname = cfg.get("name", sid)

    quality_back_markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 重新检测质量", callback_data="main_menu:quality"),
            InlineKeyboardButton("🔙 返回主菜单", callback_data="main_menu:refresh"),
        ]
    ])

    lock = get_task_lock("quality", sid)
    if lock.locked():
        prefix = f"【{sname}】" if is_multi_server_mode() else ""
        notice = f"⚠️ {prefix}当前已有正在运行的【IP 质量检测】任务（预计耗时 1~3 分钟），请勿重复发起，请等待完成后再试。"
        query = getattr(update, "callback_query", None)
        if query and query.message:
            try:
                await query.edit_message_text(notice, reply_markup=quality_back_markup)
            except Exception:
                await msg.reply_text(notice, reply_markup=quality_back_markup)
        else:
            await msg.reply_text(notice, reply_markup=quality_back_markup)
        return

    async with lock:
        explicit_flag = ""
        if context.args:
            for arg in context.args:
                clean_arg = str(arg).strip().lower()
                if clean_arg in ("-4", "4", "ipv4", "v4"):
                    explicit_flag = "-4"
                    break
                elif clean_arg in ("-6", "6", "ipv6", "v6"):
                    explicit_flag = "-6"
                    break

        base_cmd = str(cfg.get("ip_quality_cmd") or DEFAULT_QUALITY_CMD).strip()
        quality_cmd = base_cmd
        if explicit_flag and explicit_flag not in quality_cmd:
            quality_cmd = f"{quality_cmd} {explicit_flag}"

        target_desc = "双栈 (IPv4 & IPv6)" if not explicit_flag else ("IPv6" if explicit_flag == "-6" else "IPv4")

        from utils.remote_ssh import get_ssh_config, is_remote_ssh_enabled
        prefix = f"【{sname}】" if is_multi_server_mode() else ""
        if is_remote_ssh_enabled(server_cfg):
            ssh_cfg = get_ssh_config(server_config=server_cfg)
            status_text = f"正在通过{prefix}远程家宽 SSH ({ssh_cfg['host']}) 检测 IP 质量 [{target_desc}]，双栈耗时可能需 1~3 分钟，完成后将发送报告预览..."
        else:
            status_text = f"正在检测{prefix}IP 质量 [{target_desc}]，完成后将发送图片预览..."

        query = getattr(update, "callback_query", None)
        if query and query.message:
            try:
                await query.edit_message_text(status_text)
            except Exception:
                await msg.reply_text(status_text)
        else:
            await msg.reply_text(status_text)

        loop = asyncio.get_running_loop()
        tmp_dir = None
        try:
            def _exec():
                return run_quality_command(quality_cmd, server_config=server_cfg)
            return_code, output = await loop.run_in_executor(None, _exec)
            logger.info(f"【{sname}】IP 质量检测命令返回码: {return_code}")

            reports = extract_quality_reports(output, explicit_flag)
            if not reports:
                preview = output[-3000:] if output else "无输出"
                err_text = (
                    "IP 质量检测完成，但没有识别到报告正文或 SVG 链接。\n"
                    f"命令返回码：{return_code}\n\n"
                    f"最近输出：\n{redact_text(preview)}"
                )
                if query and query.message:
                    try:
                        await query.edit_message_text(err_text, reply_markup=quality_back_markup)
                        return
                    except Exception:
                        pass
                await msg.reply_text(text=err_text, reply_markup=quality_back_markup)
                return

            tmp_dir = tempfile.mkdtemp(prefix="ip_quality_")
            successful_items = []
            failed_items = []

            for idx, report in enumerate(reports):
                jpg_path = str(Path(tmp_dir) / f"report_{idx}.jpg")
                try:
                    await asyncio.to_thread(render_quality_report, report, jpg_path)
                    successful_items.append((report, jpg_path))
                except Exception as render_err:
                    logger.warning(f"【{report.label}】IP质量图片渲染失败: {render_err}")
                    failed_items.append((report, str(render_err)))

            if not successful_items and any(report.url for report, _ in failed_items):
                try:
                    from utils.system_deps import ensure_system_dependencies
                    loop.run_in_executor(None, ensure_system_dependencies)
                except Exception:
                    pass

            prefix = f"【{sname}】" if is_multi_server_mode() else ""
            if len(successful_items) == 1:
                report, jpg_path = successful_items[0]
                if query and query.message:
                    try:
                        await query.message.delete()
                    except Exception:
                        pass
                with open(jpg_path, "rb") as f:
                    await msg.reply_photo(
                        photo=f,
                        caption=f"{prefix}【{report.label}】IP 质量检测完成，图片预览已附上。\n{report.source_note}",
                        reply_markup=quality_back_markup,
                    )
            elif len(successful_items) > 1:
                from telegram import InputMediaPhoto
                media = []
                files_to_close = []
                try:
                    for report, jpg_path in successful_items:
                        f = open(jpg_path, "rb")
                        files_to_close.append(f)
                        media.append(InputMediaPhoto(
                            media=f,
                            caption=f"{prefix}【{report.label}】IP 质量检测报告\n{report.source_note}",
                        ))
                    await msg.reply_media_group(media=media)
                    fin_text = f"✅ {prefix}【双栈】IP 质量检测报告已发送，请查阅上方图片。"
                    if query and query.message:
                        try:
                            await query.edit_message_text(fin_text, reply_markup=quality_back_markup)
                        except Exception:
                            await msg.reply_text(fin_text, reply_markup=quality_back_markup)
                    else:
                        await msg.reply_text(fin_text, reply_markup=quality_back_markup)
                except Exception as mg_err:
                    logger.warning(f"发送媒体组失败，降级为逐张发送: {mg_err}")
                    if query and query.message:
                        try:
                            await query.message.delete()
                        except Exception:
                            pass
                    for idx, (report, jpg_path) in enumerate(successful_items):
                        markup = quality_back_markup if idx == len(successful_items) - 1 else None
                        with open(jpg_path, "rb") as f:
                            await msg.reply_photo(
                                photo=f,
                                caption=f"{prefix}【{report.label}】IP 质量检测报告\n{report.source_note}",
                                reply_markup=markup,
                            )
                finally:
                    for f in files_to_close:
                        try:
                            f.close()
                        except Exception:
                            pass

            for idx, (report, error) in enumerate(failed_items):
                fail_text = f"{prefix}【{report.label}】图片渲染失败（{redact_text(error)[:300]}），{report.link_or_text()}"
                markup = quality_back_markup if not successful_items and idx == len(failed_items) - 1 else None
                if query and query.message and not successful_items and idx == 0:
                    try:
                        await query.edit_message_text(fail_text, reply_markup=markup)
                        continue
                    except Exception:
                        pass
                await msg.reply_text(fail_text, reply_markup=markup)
        except subprocess.TimeoutExpired:
            tout_text = f"{prefix}IP 质量检测超时，请稍后再试。"
            if query and query.message:
                try:
                    await query.edit_message_text(tout_text, reply_markup=quality_back_markup)
                except Exception:
                    await msg.reply_text(tout_text, reply_markup=quality_back_markup)
            else:
                await msg.reply_text(tout_text, reply_markup=quality_back_markup)
        except Exception as e:
            logger.exception(f"【{sname}】IP 质量检测失败: {e}")
            err_text = f"{prefix}IP 质量检测失败：{redact_text(str(e))}"
            if query and query.message:
                try:
                    await query.edit_message_text(err_text, reply_markup=quality_back_markup)
                except Exception:
                    await msg.reply_text(err_text, reply_markup=quality_back_markup)
            else:
                await msg.reply_text(err_text, reply_markup=quality_back_markup)
        finally:
            if tmp_dir and os.path.isdir(tmp_dir):
                try:
                    for p in Path(tmp_dir).glob("*"):
                        try:
                            p.unlink(missing_ok=True)
                        except TypeError:
                            if p.exists():
                                p.unlink()
                    os.rmdir(tmp_dir)
                except Exception as cleanup_err:
                    logger.warning(f"清理 IP 质量临时文件失败: {cleanup_err}")
