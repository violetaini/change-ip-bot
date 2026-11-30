import asyncio
import datetime as dt
import ipaddress
import json
import shlex
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests

from config import config, get_server_config, get_servers, is_multi_server_mode
from services.dns_update_service import update_dns_if_enabled
from utils.logger import logger
from utils.network import (
    BoilAPIError,
    ChangeIPTimeoutError,
    call_boil_change_ip,
    call_boil_get_ip,
    call_change_ip_api,
    get_current_ip,
    is_valid_ipv4,
    parse_change_ip_result,
    verify_public_ip_matches,
)
from utils.redact import redact_text
from utils.remote_ssh import is_remote_ssh_enabled, run_remote_ssh_command
from utils.state import (
    get_last_change_time,
    load_server_state,
    load_state,
    update_change_state,
    update_server_change_state,
    update_server_state_keys,
    update_state_keys,
)

from utils.task_locks import get_task_lock, reset_task_locks


class _ServerChangeLocksProxy(dict):
    def __getitem__(self, key):
        return get_task_lock("change", key)

    def __contains__(self, key):
        from utils.task_locks import _TASK_LOCKS
        return key in _TASK_LOCKS.get("change", {})

    def get(self, key, default=None):
        return get_task_lock("change", key)

    def clear(self):
        reset_task_locks()


_SERVER_CHANGE_LOCKS = _ServerChangeLocksProxy()
BOIL_CONFIRM_WINDOW_SECONDS = 30 * 60


def get_server_change_lock(server_id: str) -> asyncio.Lock:
    return get_task_lock("change", server_id)


@dataclass
class ChangeResult:
    success: bool
    status: str
    message: str
    old_ip: str = ""
    new_ip: str = ""
    dns_message: str = ""
    trigger: str = "manual"
    raw: Optional[dict] = None
    server_id: str = "default"
    server_name: str = ""


def _check_interval(server_config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    cfg = server_config if server_config is not None else config
    sid = str(cfg.get("id") or "default").strip()
    interval = int(cfg.get("ip_change_interval", 2))
    last_change = get_last_change_time(sid)
    if not last_change:
        return None

    diff_minutes = (time.time() - last_change) / 60
    if diff_minutes < interval:
        remaining = max(1, int(interval - diff_minutes))
        return f"距离上次更换IP不足 {interval} 分钟，请等待约 {remaining} 分钟后再试"
    return None


def build_result_message(result: ChangeResult) -> str:
    title = f"【{result.server_name}】" if (result.server_name and is_multi_server_mode()) else ""
    if result.success:
        return (
            f"{title}IP更换成功\n"
            f"状态: {result.status}\n"
            f"说明: {result.message}\n"
            f"旧IP: {result.old_ip or '未知'}\n"
            f"新IP: {result.new_ip or '未知'}\n"
            f"DNS结果: {result.dns_message or '未执行'}"
        )
    heading = {
        "BOIL_PENDING": "IP更换结果待确认",
        "BOIL_ALREADY_PENDING": "IP更换结果待确认",
        "BOIL_UNCONFIRMED": "IP更换结果未确认",
    }.get(result.status, "IP更换失败")
    return (
        f"{title}{heading}\n"
        f"状态: {result.status}\n"
        f"说明: {result.message}\n"
        f"旧IP: {result.old_ip or '未知'}\n"
        f"新IP: {result.new_ip or '未知'}"
    )


async def _wait_for_public_ip_change(old_ip: str, retries: int = 12, delay: int = 10, server_config: Optional[Dict[str, Any]] = None) -> str:
    if not old_ip:
        return ""
    for idx in range(retries):
        await asyncio.sleep(delay)
        try:
            current_ip = await asyncio.to_thread(get_active_public_ipv4, 8, server_config)
            logger.info(f"超时兜底校验第 {idx + 1}/{retries} 次，当前公网IP: {current_ip}")
            if current_ip and current_ip != old_ip:
                return current_ip
        except Exception as e:
            logger.warning(f"超时兜底校验第 {idx + 1}/{retries} 次获取公网IP失败: {e}")
    return ""


async def _wait_for_boil_ip_change(old_ip: str, base_url: str, token: str, retries: int = 2, delay: int = 5) -> str:
    for idx in range(retries):
        await asyncio.sleep(delay)
        try:
            current_ip = await asyncio.to_thread(call_boil_get_ip, base_url, token, 5)
            logger.info(f"Boil API 轮询第 {idx + 1}/{retries} 次，当前返回IP: {current_ip}")
            if current_ip and current_ip != old_ip:
                return current_ip
        except Exception as e:
            logger.warning(f"Boil API 轮询第 {idx + 1}/{retries} 次获取IP失败: {e}")
    return ""


async def _verify_changed_ip(target_ip: str, server_config: Optional[Dict[str, Any]] = None) -> bool:
    cfg = server_config if server_config is not None else config
    if not cfg.get("ip_change_verify_public_ip", True):
        return True

    await asyncio.sleep(int(cfg.get("ip_change_verify_delay", 5)))
    retry_count = int(cfg.get("ip_change_retry_verify_count", 3))
    for _ in range(retry_count):
        curr = await asyncio.to_thread(get_active_public_ipv4, 8, server_config)
        if curr and curr == target_ip:
            return True
        if await asyncio.to_thread(verify_public_ip_matches, target_ip):
            return True
        await asyncio.sleep(3)
    return False


def _update_dns_safely(new_ip: str, server_config: Optional[Dict[str, Any]] = None) -> str:
    cfg = server_config if server_config is not None else config
    # 换IP成功并获得新IP后，立即更新本地内存DNS映射，防止SmartDNS/本地DNS缓存滞后
    try:
        from utils.remote_ssh import set_cached_host_ip
        for host_key in ("dns_record_name", "huawei_dns_record_name", "remote_ssh_host"):
            hostname = str(cfg.get(host_key) or "").strip().rstrip(".")
            if hostname:
                set_cached_host_ip(hostname, new_ip)
    except Exception as ex:
        logger.debug(f"更新本地DNS映射异常: {ex}")

    provider = get_ip_change_provider_name(cfg)
    # 核心规则：当开启了远程 SSH，且使用的是 generic 或 fachost 模式时，不支持/跳过由 Bot 更新 DDNS
    if is_remote_ssh_enabled(cfg) and provider in ("generic", "fachost", "classic"):
        msg = "远程 SSH 模式下不执行 DDNS 更新（由远端主机独立 DDNS 维护）"
        logger.info(msg)
        return msg

    try:
        if server_config is not None:
            return update_dns_if_enabled(new_ip, server_config=server_config)
        return update_dns_if_enabled(new_ip)
    except Exception as dns_error:
        dns_message = f"DNS更新失败: {dns_error}"
        logger.error(dns_message)
        return dns_message


def get_active_public_ipv4(timeout: int = 8, server_config: Optional[Dict[str, Any]] = None) -> str:
    """获取当前目标的公网 IPv4 地址。若启用远程 SSH 则在目标机执行，否则在本地执行。优先使用 curl -4 ip.sb"""
    if is_remote_ssh_enabled(server_config):
        try:
            cmd = "curl -4 -s --connect-timeout 4 -m 6 api-ipv4.ip.sb/ip || curl -4 -s --connect-timeout 4 -m 6 https://api.ipify.org"
            code, out = run_remote_ssh_command(cmd, timeout=timeout + 4, server_config=server_config)
            if code == 0:
                for line in reversed(out.strip().splitlines()):
                    candidate = line.strip()
                    if is_valid_ipv4(candidate):
                        return candidate
        except Exception as e:
            logger.debug(f"SSH 获取公网 IPv4 异常: {e}")
        return ""

    import subprocess
    # 本地执行 curl -4 -s api-ipv4.ip.sb/ip
    try:
        res = subprocess.run(
            ["curl", "-4", "-s", "--connect-timeout", "4", "-m", "6", "api-ipv4.ip.sb/ip"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        for line in reversed(res.stdout.strip().splitlines()):
            candidate = line.strip()
            if is_valid_ipv4(candidate):
                return candidate
    except Exception:
        pass

    # 本地执行备用源
    try:
        res = subprocess.run(
            ["curl", "-4", "-s", "--connect-timeout", "4", "-m", "6", "https://api.ipify.org"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        for line in reversed(res.stdout.strip().splitlines()):
            candidate = line.strip()
            if is_valid_ipv4(candidate):
                return candidate
    except Exception:
        pass

    try:
        ip = get_current_ip()
        if is_valid_ipv4(ip):
            return ip
    except Exception:
        pass
    return ""


def get_ip_change_provider_name(server_config: Optional[Dict[str, Any]] = None) -> str:
    cfg = server_config if server_config is not None else config
    p = str(cfg.get("ip_change_provider") or "generic").strip().lower()
    if p == "classic":
        return "fachost"
    return p


def is_private_or_local_target(url: str) -> bool:
    """判断目标 URL 是否为内网/局域网私有地址 (如 192.168.x.x, 10.x.x.x, 127.0.0.1, .local 等)"""
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or url.split("/")[0].split(":")[0]
        clean_host = host.strip().lower()
        if clean_host in ("localhost", "127.0.0.1", "::1") or clean_host.endswith(".local") or clean_host.endswith(".lan"):
            return True
        try:
            ip_obj = ipaddress.ip_address(clean_host)
            return ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
        except ValueError:
            return False
    except Exception:
        return False


async def _perform_generic_ip_change(server_config: Optional[Dict[str, Any]] = None, trigger: str = "manual") -> ChangeResult:
    cfg = server_config if server_config is not None else config
    sid = str(cfg.get("id") or "default").strip()
    sname = str(cfg.get("name") or sid).strip()

    interval_error = _check_interval(cfg)
    if interval_error:
        return ChangeResult(
            success=False,
            status="RATE_LIMITED",
            message=interval_error,
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    api_url = str(cfg.get("ip_change_api", "")).strip()
    if not api_url:
        return ChangeResult(
            success=False,
            status="CONFIG_ERROR",
            message="未配置 ip_change_api",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    # 1. 换 IP 前记录旧 IP
    old_ip = await asyncio.to_thread(get_active_public_ipv4, 8, cfg)
    logger.info(f"[{sname} Generic通用模式] 换IP前当前出口IP: {old_ip or '未知'}")

    # 2. 触发通用换 IP API
    timeout = int(cfg.get("ip_change_timeout", 60))
    is_private_api = is_private_or_local_target(api_url)

    if is_remote_ssh_enabled(cfg) and is_private_api:
        logger.info(f"[{sname} Generic通用模式] 换IP API为内网地址 ({api_url})，通过远程 SSH 隧道在家宽内部执行 curl 触发...")
        try:
            cmd = f"curl -s -m 10 {shlex.quote(api_url)}"
            code, out = await asyncio.to_thread(
                run_remote_ssh_command,
                cmd,
                timeout=15,
                allow_retry_on_ip_change=False,
                server_config=cfg,
            )
            logger.info(f"[{sname} Generic通用模式] 远程 SSH 触发完成，返回码: {code}")
        except Exception as e:
            logger.warning(f"[{sname} Generic通用模式] 远程 SSH 触发请求中断（通常因路由器/接口立即重启导致）: {e}")
    else:
        logger.info(f"[{sname} Generic通用模式] 换IP API为公网地址 ({api_url})，由外部服务器直接请求触发...")
        try:
            def _trigger():
                resp = requests.get(api_url, timeout=timeout)
                return resp.status_code, resp.text[:200]
            code, text = await asyncio.to_thread(_trigger)
            logger.info(f"[{sname} Generic通用模式] 换IP API触发成功，响应 HTTP {code}: {redact_text(text)}")
        except requests.exceptions.RequestException as e:
            logger.warning(f"[{sname} Generic通用模式] 换IP API 请求断开或超时（通常因路由器/接口立即重启导致）: {e}")

    # 3. 轮询探测新公网 IP (使用 curl -4 ip.sb 轮询)
    poll_retries = int(cfg.get("ip_change_poll_retries", 18))
    poll_delay = int(cfg.get("ip_change_poll_delay", 5))
    new_ip = ""

    for attempt in range(1, poll_retries + 1):
        await asyncio.sleep(poll_delay)

        # 若启用远程 SSH，每次轮询时强制刷新 1.1.1.1 DoH 解析，以实时跟踪家宽域名的最新动态 IP
        if is_remote_ssh_enabled(cfg):
            raw_host = str(cfg.get("remote_ssh_host") or "").strip()
            if raw_host:
                from utils.remote_ssh import resolve_target_host
                refreshed_host_ip = await asyncio.to_thread(resolve_target_host, raw_host, True, cfg)
                logger.debug(f"[{sname} Generic通用模式] 轮询第 {attempt} 次，实时刷新目标主机 DoH 解析: {raw_host} -> {refreshed_host_ip}")

        curr = await asyncio.to_thread(get_active_public_ipv4, 8, cfg)
        logger.info(f"[{sname} Generic通用模式] 轮询探测新IP 第 {attempt}/{poll_retries} 次: {curr}")
        if curr and is_valid_ipv4(curr):
            if old_ip and curr != old_ip:
                new_ip = curr
                break
            elif not old_ip:
                new_ip = curr
                break

    if not new_ip:
        return ChangeResult(
            success=False,
            status="TIMEOUT",
            message=f"已触发换IP接口，但在 {poll_retries * poll_delay} 秒内未能检测到公网IP变化 (原IP: {old_ip or '未知'})",
            old_ip=old_ip,
            new_ip="",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    # 4. 更新 DNS
    dns_message = await asyncio.to_thread(_update_dns_safely, new_ip, server_config)

    return ChangeResult(
        success=True,
        status="IP_CHANGED",
        message="已通过 curl -4 ip.sb 成功探测到新IP",
        old_ip=old_ip,
        new_ip=new_ip,
        dns_message=dns_message,
        trigger=trigger,
        server_id=sid,
        server_name=sname,
    )


async def _perform_fachost_ip_change(server_config: Optional[Dict[str, Any]] = None, trigger: str = "manual") -> ChangeResult:
    cfg = server_config if server_config is not None else config
    sid = str(cfg.get("id") or "default").strip()
    sname = str(cfg.get("name") or sid).strip()

    interval_error = _check_interval(cfg)
    if interval_error:
        return ChangeResult(
            success=False,
            status="RATE_LIMITED",
            message=interval_error,
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    api_url = str(cfg.get("ip_change_api", "")).strip()
    if not api_url:
        return ChangeResult(
            success=False,
            status="CONFIG_ERROR",
            message="未配置 ip_change_api",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    public_old_ip = ""
    try:
        public_old_ip = await asyncio.to_thread(get_active_public_ipv4, 8, cfg)
    except Exception as e:
        logger.warning(f"更换前获取公网IP失败，将尽量按接口响应判断: {e}")

    try:
        is_private_api = is_private_or_local_target(api_url)
        if is_remote_ssh_enabled(cfg) and is_private_api:
            logger.info(f"[{sname} Fachost模式] 换IP API为内网地址 ({api_url})，通过远程 SSH 在家宽内部调用 curl 触发...")
            timeout_sec = int(cfg.get("ip_change_timeout", 600))
            code, out = await asyncio.to_thread(
                run_remote_ssh_command,
                f"curl -s -m {timeout_sec} {shlex.quote(api_url)}",
                timeout=timeout_sec + 10,
                allow_retry_on_ip_change=False,
                server_config=cfg,
            )
            try:
                api_data = json.loads(out)
            except Exception:
                raise RuntimeError(f"远程 SSH 触发换IP API 返回的不是 JSON: {out[:200]}")
        else:
            api_data = await asyncio.to_thread(
                call_change_ip_api,
                api_url,
                int(cfg.get("ip_change_timeout", 600)),
            )

        parsed = parse_change_ip_result(api_data)
        status = parsed["status"]
        old_ip = parsed["old_ip"] or public_old_ip
        new_ip = parsed["new_ip"]

        if status == "IP unchanged":
            return ChangeResult(
                success=False,
                status=status,
                message="换IP接口返回 IP unchanged，IP未变化",
                old_ip=old_ip,
                new_ip=new_ip,
                trigger=trigger,
                raw=api_data,
                server_id=sid,
                server_name=sname,
            )

        if status != "IP changed":
            return ChangeResult(
                success=False,
                status=status or "UNKNOWN",
                message=f"换IP接口返回未知状态: {status or '空'}",
                old_ip=old_ip,
                new_ip=new_ip,
                trigger=trigger,
                raw=api_data,
                server_id=sid,
                server_name=sname,
            )

        verified = await _verify_changed_ip(new_ip, cfg)
        if not verified:
            logger.warning(f"API返回已更换，但公网IP暂未校验通过: {new_ip}")

        dns_message = await asyncio.to_thread(_update_dns_safely, new_ip, server_config)

        return ChangeResult(
            success=True,
            status=status,
            message="接口返回 IP changed",
            old_ip=old_ip,
            new_ip=new_ip,
            dns_message=dns_message,
            trigger=trigger,
            raw=api_data,
            server_id=sid,
            server_name=sname,
        )

    except ChangeIPTimeoutError as e:
        logger.warning(f"换IP接口超时，转入公网IP兜底判断: {e}")
        fallback_new_ip = await _wait_for_public_ip_change(public_old_ip, server_config=cfg)
        if fallback_new_ip:
            dns_message = await asyncio.to_thread(_update_dns_safely, fallback_new_ip, server_config)
            return ChangeResult(
                success=True,
                status="TIMEOUT_BUT_IP_CHANGED",
                message="换IP接口超时，但公网IP已变化，按成功处理",
                old_ip=public_old_ip,
                new_ip=fallback_new_ip,
                dns_message=dns_message,
                trigger=trigger,
                server_id=sid,
                server_name=sname,
            )

        return ChangeResult(
            success=False,
            status="TIMEOUT",
            message=f"换IP接口超时，且在兜底校验期间未发现公网IP变化: {e}",
            old_ip=public_old_ip,
            new_ip="",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    except Exception as e:
        logger.exception(f"执行IP更换失败: {e}")
        return ChangeResult(
            success=False,
            status="EXCEPTION",
            message=f"更换IP时出错: {redact_text(str(e))}",
            old_ip=public_old_ip,
            new_ip="",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )


async def _finish_boil_ip_change(result: ChangeResult, new_ip: str, server_config: Optional[Dict[str, Any]]) -> None:
    uses_left = (result.raw or {}).get("uses_left")
    uses_info = f"；今日剩余配额: {uses_left}次" if uses_left is not None else ""
    result.dns_message = await asyncio.to_thread(_update_dns_safely, new_ip, server_config)
    result.success = True
    result.status = "BOIL_SUCCESS"
    result.message = f"Boil 换IP成功{uses_info}"
    result.new_ip = new_ip


async def _perform_boil_ip_change(
    server_config: Optional[Dict[str, Any]] = None,
    trigger: str = "manual",
    chat_ids: tuple[str, ...] = (),
) -> ChangeResult:
    cfg = server_config if server_config is not None else config
    sid = str(cfg.get("id") or "default").strip()
    sname = str(cfg.get("name") or sid).strip()

    state = load_server_state(sid)
    pending = state.get("boil_pending_change")
    if pending:
        return ChangeResult(
            success=False,
            status="BOIL_ALREADY_PENDING",
            message="已有一次 Boil 换IP待确认，正在后台查询新IP。",
            old_ip=pending["old_ip"],
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    now = time.time()
    next_allowed_at = float(state.get("boil_next_allowed_at", 0) or 0)
    if now < next_allowed_at:
        wait_sec = max(1, int(next_allowed_at - now))
        next_dt = dt.datetime.fromtimestamp(next_allowed_at).strftime("%H:%M:%S")
        return ChangeResult(
            success=False,
            status="COOLDOWN_PROTECTION",
            message=f"Boil 频率限制冷却中，还需等待 {wait_sec} 秒（预计可用时间: {next_dt}），已自动拦截以防扣减API配额",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    token = str(cfg.get("boil_api_token", "")).strip()
    base_url = str(cfg.get("boil_api_base_url", "https://ippanel.boil.network")).strip()
    if not token:
        return ChangeResult(
            success=False,
            status="CONFIG_ERROR",
            message="未配置 boil_api_token，请使用 /set_boil_token 设置或在 config.yaml 中配置",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    try:
        boil_old_ip = await asyncio.to_thread(call_boil_get_ip, base_url, token, 5)
        logger.info(f"[{sname} Boil] 更换前当前IP: {boil_old_ip}")
    except Exception as e:
        return ChangeResult(
            success=False,
            status="BOIL_PREFLIGHT_ERROR",
            message=f"无法通过 Boil 查询当前IP，换IP请求未发送。请检查目标机器的 Token 和 Boil 接口：{redact_text(str(e))}",
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    pending = {
        "old_ip": boil_old_ip,
        "trigger": trigger,
        "chat_ids": list(chat_ids),
        "expires_at": time.time() + BOIL_CONFIRM_WINDOW_SECONDS,
    }
    update_server_state_keys(sid, {"boil_pending_change": pending})
    result = ChangeResult(
        success=False,
        status="BOIL_PENDING",
        message="Boil 换IP请求的响应未能确认，正在后台查询新IP。",
        old_ip=boil_old_ip,
        trigger=trigger,
        server_id=sid,
        server_name=sname,
    )
    try:
        api_data = await asyncio.to_thread(call_boil_change_ip, base_url, token, 30)
    except BoilAPIError as e:
        update_server_state_keys(sid, {"boil_pending_change": None})
        result.status = "BOIL_ERROR"
        result.message = f"Boil 换IP请求被拒绝：{redact_text(str(e))}"
        return result
    except Exception as e:
        logger.error(f"调用 Boil 换IP接口失败: {e}")
        return result

    uses_left = api_data.get("uses_left")
    next_allowed = api_data.get("next_allowed_at")
    pending["uses_left"] = uses_left
    update_server_state_keys(sid, {
        "boil_pending_change": pending,
        "boil_next_allowed_at": next_allowed if isinstance(next_allowed, (int, float)) else 0,
        "boil_uses_left": uses_left if uses_left is not None else -1,
    })

    result.raw = api_data
    uses_info = f"；今日剩余配额: {uses_left}次" if uses_left is not None else ""
    result.message = f"Boil 已接受换IP请求，正在后台查询新IP{uses_info}。"
    new_ip = await _wait_for_boil_ip_change(boil_old_ip, base_url, token)
    if new_ip:
        await _finish_boil_ip_change(result, new_ip, server_config)
        update_server_state_keys(sid, {"boil_pending_change": None})
    return result


async def reconcile_boil_change(server_config: Dict[str, Any]) -> Optional[tuple[ChangeResult, list[str]]]:
    if get_ip_change_provider_name(server_config) != "boil":
        return
    sid = str(server_config.get("id") or "default").strip()
    lock = get_server_change_lock(sid)
    if lock.locked():
        return

    async with lock:
        state = load_server_state(sid)
        pending = state.get("boil_pending_change")
        if not pending or state.get("sending_notify"):
            return
        token = str(server_config.get("boil_api_token", "")).strip()
        base_url = str(server_config.get("boil_api_base_url", "https://ippanel.boil.network")).strip()
        old_ip = pending["old_ip"]
        new_ip = ""
        if token:
            try:
                new_ip = await asyncio.to_thread(call_boil_get_ip, base_url, token, 5)
            except Exception as e:
                logger.warning(f"[{sid} Boil] 后台查询新IP失败: {e}")
        if not new_ip or new_ip == old_ip:
            if time.time() < pending["expires_at"]:
                return
            new_ip = ""

        result = ChangeResult(
            success=False,
            status="BOIL_UNCONFIRMED",
            message="查询结束时仍未确认新IP，请在 Boil 面板核对本次换IP结果。",
            old_ip=old_ip,
            trigger=pending["trigger"],
            raw={"uses_left": pending.get("uses_left")},
            server_id=sid,
            server_name=str(server_config.get("name") or sid),
        )
        if new_ip:
            await _finish_boil_ip_change(result, new_ip, server_config)
        if load_server_state(sid).get("sending_notify"):
            return
        chat_ids = pending["chat_ids"]
        await persist_result_for_notification(
            result,
            chat_id=chat_ids[0] if chat_ids else "",
            pending_chat_ids=chat_ids,
            pending_notify=bool(chat_ids),
            clear_boil_pending=True,
        )
        return result, chat_ids


_perform_classic_ip_change = _perform_fachost_ip_change


async def perform_ip_change(
    trigger: str = "manual",
    server_id: Optional[str] = None,
    server_config: Optional[Dict[str, Any]] = None,
    chat_ids: tuple[str, ...] = (),
) -> ChangeResult:
    if server_id is None and server_config is None and not is_multi_server_mode():
        target_cfg = None
        sid = "default"
        sname = ""
    else:
        target_cfg = server_config or get_server_config(server_id)
        if target_cfg is None:
            target_cfg = config
        sid = str(target_cfg.get("id") or "default").strip()
        sname = str(target_cfg.get("name") or sid).strip()

    lock = get_server_change_lock(sid)
    if lock.locked():
        lock_msg = f"服务器 [{sname or sid}] 正在执行换IP任务，请勿重复发起" if is_multi_server_mode() else "正在执行换IP任务，请勿重复发起"
        return ChangeResult(
            success=False,
            status="LOCKED",
            message=lock_msg,
            trigger=trigger,
            server_id=sid,
            server_name=sname,
        )

    async with lock:
        cfg_for_prov = target_cfg if target_cfg is not None else config
        provider = get_ip_change_provider_name(cfg_for_prov)
        if provider == "boil":
            res = await _perform_boil_ip_change(server_config=target_cfg, trigger=trigger, chat_ids=chat_ids)
        elif provider == "generic":
            res = await _perform_generic_ip_change(server_config=target_cfg, trigger=trigger)
        else:
            res = await _perform_fachost_ip_change(server_config=target_cfg, trigger=trigger)
        res.server_id = sid
        res.server_name = sname
        return res


async def persist_result_for_notification(
    result: ChangeResult,
    chat_id: str = "",
    *,
    pending_chat_ids: Optional[list[str]] = None,
    pending_notify: bool = True,
    clear_boil_pending: bool = False,
) -> str:
    text = build_result_message(result)
    sid = result.server_id or "default"
    update_server_change_state(
        server_id=sid,
        old_ip=result.old_ip,
        new_ip=result.new_ip,
        status=result.status,
        trigger=result.trigger,
        dns_result=result.dns_message,
        message=text,
        success=result.success,
        chat_id=str(chat_id) if chat_id else "",
        pending_notify=pending_notify,
        pending_chat_ids=pending_chat_ids,
        clear_boil_pending=clear_boil_pending,
    )
    return text
