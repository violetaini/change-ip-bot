import base64
import os
import re
import yaml
from typing import Any, Dict, Optional

PINNED_QUALITY_COMMIT = "a859d1aceac4142ddea5fa0b65574bc17af4c732"
PINNED_STREAM_COMMIT = "ef841d0a2910a44a6ca565e3a03de0f2282d83b3"

# 对上游 IPQuality 脚本的本地修正（下载后经 python3 打补丁再执行）：
# 1. Reddit：上游测内部接口 /svc/shreddit/reddit-chat，curl 指纹会被反爬 403 误判屏蔽；
#    改测首页，任一次成功即解锁，地区取不到时不显示空括号。
# 2. Netflix 原生/DNS 判定：上游数 DNS 记录条数（<=2 判 DNS）会浮动误判；
#    改为解析 www.netflix.com 最终 IP 并查 ASN，属于奈飞自有 ASN（AS2906/AS40027）
#    才算原生，查不到时默认原生不误判。
# 3. 流媒体表格下增加一行 YouTube CDN 节点（report_mapping 解析机场代码）。
# 4. YouTube Premium 检测只请求一次、10 秒超时，间歇性误报“失败”；
#    第一次没判定出来时换浏览器 UA、放宽到 20 秒重试一次。
# 5. 风险评分上游接口 ipinfo.check.place 已对所有查询回 403，报告降级 Lite、
#    评分只剩 DB-IP；在风险评分节补一行 ProxyCheck 风险值（免费接口，支持 IPv6）。
_QUALITY_PATCH = r'''
import sys
s = sys.stdin.read()
s = s.replace(
    "https://www.reddit.com/svc/shreddit/reddit-chat",
    "https://www.reddit.com/",
)
s = s.replace(
    'reddit[uregion]="  [$region]   "',
    'reddit[uregion]="${region:+  [$region]   }"',
)
s = s.replace(
    'reddit[ustatus]="${smedia[limited]}"',
    'reddit[ustatus]="${smedia[yes]}"',
)
s = s.replace(
    'local result2=$(Check_DNS_2 "www.netflix.com")',
    'local result2=$(nf_ip=$(dig +short www.netflix.com A | grep -E "^[0-9.]+$" | head -n 1); '
    'nf_asn=$(curl -s -m 5 "https://ipinfo.io/$nf_ip/org"); '
    'case "$nf_asn" in AS2906*|AS40027*|"") echo 1;; *) echo 0;; esac)',
)
s = s.replace(
    "youtube=()\n",
    "youtube=()\n"
    'youtube[cdnnode]=$(curl -$1 -s -m 10 https://redirector.googlevideo.com/report_mapping '
    '| sed -n "s/.*=> \\([a-z0-9-]*\\).*/\\1/p" | head -n 1)\n'
    'youtube[cdn]=$(echo "${youtube[cdnnode]}" '
    '| sed -E "s/^[a-z]{2}([a-z]{3})[a-z](-.*)?$/\\1/; s/^([a-z]{3})[0-9].*/\\1/" | tr a-z A-Z)\n',
    1,
)
s = s.replace(
    'echo -ne "\\r$Font_Cyan${smedia[type]}${tiktok[utype]}${disney[utype]}${netflix[utype]}'
    '${youtube[utype]}${amazon[utype]}${reddit[utype]}${chatgpt[utype]}$Font_Suffix\\n"\n}',
    'echo -ne "\\r$Font_Cyan${smedia[type]}${tiktok[utype]}${disney[utype]}${netflix[utype]}'
    '${youtube[utype]}${amazon[utype]}${reddit[utype]}${chatgpt[utype]}$Font_Suffix\\n"\n'
    '[[ -n ${youtube[cdn]} ]] && echo -ne "\\r${Font_Cyan}YouTube CDN：$Font_Green${youtube[cdn]}'
    '$Font_Suffix（节点 ${youtube[cdnnode]}）\\n"\n}',
)
s = s.replace(
    'if [[ $tmpresult == "curl"* ]];then\n'
    'youtube[ustatus]="${smedia[bad]}"',
    'if [[ $tmpresult == "curl"* ]] || ! grep -q "ad-free" <<<"$tmpresult";then\n'
    'tmpresult=$(curl $CurlARG -$1 --max-time 20 -sSL -A "$UA_Browser" '
    '-H "Accept-Language: en" "https://www.youtube.com/premium" 2>&1)\n'
    'fi\n'
    'if [[ $tmpresult == "curl"* ]];then\n'
    'youtube[ustatus]="${smedia[bad]}"',
    1,
)
s = s.replace(
    '[[ -n ${dbip[risk]} ]]&&echo -ne "\\r${Font_Cyan}DB-IP${sscore[colon]}$Font_White$Font_B'
    '${sscore[text1]}$Back_Green${sscore[text2]}$Back_Yellow${sscore[text3]}$Back_Red${sscore[text4]}'
    '$Font_Suffix${dbip[risk]}\\n"\n}',
    '[[ -n ${dbip[risk]} ]]&&echo -ne "\\r${Font_Cyan}DB-IP${sscore[colon]}$Font_White$Font_B'
    '${sscore[text1]}$Back_Green${sscore[text2]}$Back_Yellow${sscore[text3]}$Back_Red${sscore[text4]}'
    '$Font_Suffix${dbip[risk]}\\n"\n'
    'local pc_risk=$(curl -s -m 10 "https://proxycheck.io/v2/$IP?vpn=1&risk=1" '
    '| jq -r --arg ip "$IP" \'.[$ip].risk // empty\')\n'
    'if [[ -n $pc_risk ]];then\n'
    'local pc_label=${sscore[low]}\n'
    '[[ $pc_risk -ge 33 && $pc_risk -lt 66 ]]&&pc_label=${sscore[medium]}\n'
    '[[ $pc_risk -ge 66 ]]&&pc_label=${sscore[high]}\n'
    'sscore_text "$pc_risk" $pc_risk 33 66 100 12\n'
    'echo -ne "\\r${Font_Cyan}ProxyCheck${sscore[colon]}$Font_White$Font_B${sscore[text1]}'
    '$Back_Green${sscore[text2]}$Back_Yellow${sscore[text3]}$Back_Red${sscore[text4]}'
    '$Font_Suffix$pc_label\\n"\n'
    'fi\n}',
    1,
)
sys.stdout.write(s)
'''
_QUALITY_PATCH_B64 = base64.b64encode(_QUALITY_PATCH.encode()).decode()
DEFAULT_QUALITY_CMD = (
    f"bash <(curl -sL https://raw.githubusercontent.com/xykt/IPQuality/{PINNED_QUALITY_COMMIT}/ip.sh"
    f" | python3 -c \"import base64,sys;exec(base64.b64decode('{_QUALITY_PATCH_B64}'))\") -y"
)
DEFAULT_STREAM_CMD = f"bash <(curl -L -s https://raw.githubusercontent.com/1-stream/RegionRestrictionCheck/{PINNED_STREAM_COMMIT}/check.sh)"

DEFAULT_CONFIG = {
    "telegram_allowed_user_ids": "",
    "telegram_super_admin_user_ids": "",
    "telegram_admin_user_ids": "",
    "ip_check_cmd": "curl -s api-ipv4.ip.sb/ip",
    "ip_check_api": "",
    "ip_check_timeout": 60,
    "state_file": "/var/lib/vps-ip-bot/state.json",
    "ip_change_provider": "generic",
    "ip_change_api": "",
    "ip_change_poll_retries": 18,
    "ip_change_poll_delay": 5,
    "boil_api_base_url": "https://ippanel.boil.network",
    "boil_api_token": "",
    "ip_change_interval": 2,
    "ip_change_timeout": 600,
    "ip_change_verify_public_ip": True,
    "ip_change_verify_delay": 5,
    "ip_change_retry_verify_count": 3,
    "auto_change_enabled": False,
    "auto_change_interval_minutes": 360,
    "auto_change_time": "04:00",
    "auto_change_retry_count": 5,
    "auto_change_retry_delay_seconds": 60,
    "auto_change_notify": True,
    "auto_change_quality_report": True,
    "dns_verify_enabled": True,
    "dns_verify_delay_seconds": 60,
    "dns_verify_retry_count": 10,
    "dns_update_enabled": False,
    "dns_provider": "",
    "dns_zone_name": "",
    "dns_record_name": "",
    "dns_record_type": "A",
    "dns_ttl": 60,
    "cloudflare_api_token": "",
    "cloudflare_proxied": False,
    "aliyun_access_key_id": "",
    "aliyun_access_key_secret": "",
    "dnspod_login_token": "",
    "godaddy_api_key": "",
    "godaddy_api_secret": "",
    "porkbun_api_key": "",
    "porkbun_secret_api_key": "",
    "digitalocean_token": "",
    "huawei_dns_enabled": False,
    "huawei_ak": "",
    "huawei_sk": "",
    "huawei_dns_zone_name": "",
    "huawei_dns_record_name": "",
    "huawei_dns_record_type": "A",
    "huawei_dns_ttl": 60,
    "ping_target": "1.1.1.1",
    "ping_target_v6": "2606:4700:4700::1111",
    "ping_count": 10,
    "ip_quality_enabled": True,
    "ip_quality_cmd": DEFAULT_QUALITY_CMD,
    "stream_check_enabled": True,
    "stream_check_cmd": DEFAULT_STREAM_CMD,
    "stream_check_input": "2",
    "stream_check_timeout": 1200,
    "stream_check_auto_detect": True,
    "stream_check_api": "https://api.ip.sb/geoip?callback=getgeoip",
    "stream_check_api_timeout": 3,
    "daily_brief_enabled": True,
    "daily_brief_time": "08:00",
    "remote_ssh_enabled": False,
    "remote_ssh_host": "",
    "remote_ssh_port": 22,
    "remote_ssh_user": "root",
    "remote_ssh_key_path": "",
    "remote_ssh_password": "",
    "remote_ssh_timeout": 300,
}


def sanitize_command_sources(cfg: Dict[str, Any]) -> None:
    """自动将旧的易遭投毒/漂移的外部脚本源平滑迁移为锁死 Commit SHA 的官方不可变源"""
    q_cmd = str(cfg.get("ip_quality_cmd") or "").strip()
    if (
        "IP.Check.Place" in q_cmd
        or "xykt/IPQuality/main/ip.sh" in q_cmd
        or "xykt/IPQuality/master/ip.sh" in q_cmd
        # 旧版默认命令（锁旧 commit、无本地修正）平滑升级到当前默认
        or re.fullmatch(
            r"bash <\(curl -sL https://raw\.githubusercontent\.com/xykt/IPQuality/[0-9a-f]{40}/ip\.sh\) -y",
            q_cmd,
        )
        # 上一版默认命令（sed 版 Reddit 修正）同样升级
        or ("xykt/IPQuality/" in q_cmd and "shreddit" in q_cmd)
        # 旧版 python 补丁默认命令（补丁内容已更新）升级到当前默认
        or ("xykt/IPQuality/" in q_cmd and "base64.b64decode" in q_cmd and q_cmd != DEFAULT_QUALITY_CMD)
    ):
        cfg["ip_quality_cmd"] = DEFAULT_QUALITY_CMD

    s_cmd = str(cfg.get("stream_check_cmd") or "").strip()
    if (
        "1-stream/RegionRestrictionCheck/raw/main/check.sh" in s_cmd
        or "1-stream/RegionRestrictionCheck/raw/master/check.sh" in s_cmd
        or "1-stream/RegionRestrictionCheck/main/check.sh" in s_cmd
    ):
        cfg["stream_check_cmd"] = DEFAULT_STREAM_CMD


def _to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def load_config() -> Dict[str, Any]:
    config_paths = [
        "config.yaml",
        os.path.join(os.path.dirname(__file__), "..", "config.yaml"),
        "/etc/vps-ip-bot/config.yaml",
    ]

    user_config = None
    used_path = None

    for path in config_paths:
        real_path = os.path.abspath(path)
        if os.path.exists(real_path):
            with open(real_path, "r", encoding="utf-8") as f:
                user_config = yaml.safe_load(f) or {}
            used_path = real_path
            break

    if user_config is None:
        raise FileNotFoundError(
            f"未找到配置文件，请确认以下路径之一存在: {config_paths}"
        )

    config = {**DEFAULT_CONFIG, **user_config}

    for key, val in list(config.items()):
        if key.endswith("_user_ids") and val is None:
            config[key] = ""

    valid_providers = ("generic", "fachost", "boil", "classic")
    raw_provider = str(config.get("ip_change_provider") or "generic").strip().lower()
    if raw_provider == "classic":
        config["ip_change_provider"] = "fachost"
    elif raw_provider in valid_providers:
        config["ip_change_provider"] = raw_provider
    else:
        config["ip_change_provider"] = "generic"

    required_fields = ["telegram_bot_token", "telegram_chat_id"]
    for field in required_fields:
        if not config.get(field):
            raise ValueError(f"配置文件缺少必要字段: {field}")

    config["ip_change_verify_public_ip"] = _to_bool(config.get("ip_change_verify_public_ip"))
    config["auto_change_enabled"] = _to_bool(config.get("auto_change_enabled"))
    config["auto_change_notify"] = _to_bool(config.get("auto_change_notify"))
    config["dns_update_enabled"] = _to_bool(config.get("dns_update_enabled"))
    config["cloudflare_proxied"] = _to_bool(config.get("cloudflare_proxied"))
    config["huawei_dns_enabled"] = _to_bool(config.get("huawei_dns_enabled"))
    config["ip_quality_enabled"] = _to_bool(config.get("ip_quality_enabled"))
    config["stream_check_enabled"] = _to_bool(config.get("stream_check_enabled"))
    config["daily_brief_enabled"] = _to_bool(config.get("daily_brief_enabled", True))
    config["_loaded_from"] = used_path

    # 防投毒：自动将浮动分支/第三方短域平滑迁移至锁死 Commit SHA
    sanitize_command_sources(config)
    if isinstance(config.get("servers"), list):
        for s in config["servers"]:
            if isinstance(s, dict):
                sanitize_command_sources(s)

    # 保护配置文件只对当前所有者可读写 (POSIX 0600)
    if used_path and os.path.exists(used_path) and os.name != "nt":
        try:
            os.chmod(used_path, 0o600)
        except Exception:
            pass

    # 保护已配置的 SSH 私钥文件权限 (POSIX 0600)
    all_key_paths = [config.get("remote_ssh_key_path")]
    if isinstance(config.get("servers"), list):
        for s in config["servers"]:
            if isinstance(s, dict) and s.get("remote_ssh_key_path"):
                all_key_paths.append(s.get("remote_ssh_key_path"))
    for kp in all_key_paths:
        if kp and isinstance(kp, str) and os.path.exists(kp) and os.name != "nt":
            try:
                os.chmod(kp, 0o600)
            except Exception:
                pass

    return config


def normalize_server_config(server_raw: Dict[str, Any], global_cfg: Dict[str, Any], default_id: str = "default") -> Dict[str, Any]:
    merged = {**global_cfg, **server_raw}
    s_id = str(server_raw.get("id") or default_id).strip()
    s_name = str(server_raw.get("name") or s_id).strip()
    merged["id"] = s_id
    merged["name"] = s_name

    valid_providers = ("generic", "fachost", "boil", "classic")
    raw_provider = str(merged.get("ip_change_provider") or "generic").strip().lower()
    if raw_provider == "classic":
        merged["ip_change_provider"] = "fachost"
    elif raw_provider in valid_providers:
        merged["ip_change_provider"] = raw_provider
    else:
        merged["ip_change_provider"] = "generic"

    merged.pop("servers", None)
    sanitize_command_sources(merged)
    merged["remote_ssh_enabled"] = _to_bool(merged.get("remote_ssh_enabled"))
    merged["remote_ssh_port"] = int(merged.get("remote_ssh_port") or 22)
    merged["ip_change_interval"] = int(merged.get("ip_change_interval") or 2)
    merged["ip_change_timeout"] = int(merged.get("ip_change_timeout") or 600)
    merged["ip_change_poll_retries"] = int(merged.get("ip_change_poll_retries") or 18)
    merged["ip_change_poll_delay"] = int(merged.get("ip_change_poll_delay") or 5)
    merged["ip_change_verify_public_ip"] = _to_bool(merged.get("ip_change_verify_public_ip"))
    merged["auto_change_enabled"] = _to_bool(merged.get("auto_change_enabled"))
    merged["auto_change_notify"] = _to_bool(merged.get("auto_change_notify"))
    merged["auto_change_quality_report"] = _to_bool(merged.get("auto_change_quality_report"))
    merged["dns_update_enabled"] = _to_bool(merged.get("dns_update_enabled"))
    merged["cloudflare_proxied"] = _to_bool(merged.get("cloudflare_proxied"))
    merged["huawei_dns_enabled"] = _to_bool(merged.get("huawei_dns_enabled"))
    merged["ip_quality_enabled"] = _to_bool(merged.get("ip_quality_enabled"))
    merged["stream_check_enabled"] = _to_bool(merged.get("stream_check_enabled"))
    return merged


def get_servers(cfg: Optional[Dict[str, Any]] = None) -> list[Dict[str, Any]]:
    target_cfg = cfg if cfg is not None else config
    raw_servers = target_cfg.get("servers")
    if isinstance(raw_servers, list) and len(raw_servers) > 0:
        res = []
        for idx, item in enumerate(raw_servers):
            if isinstance(item, dict):
                norm = normalize_server_config(item, target_cfg, default_id=f"server_{idx + 1}")
                res.append(norm)
        if res:
            return res

    # 兼容单服务器旧配置
    single_raw = {
        "id": str(target_cfg.get("default_server_id") or "default").strip(),
        "name": str(target_cfg.get("default_server_name") or "默认服务器").strip(),
    }
    return [normalize_server_config(single_raw, target_cfg, default_id="default")]


def get_server_config(server_id: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    servers = get_servers(cfg)
    if not servers:
        return None
    if not server_id:
        return servers[0]

    clean_id = str(server_id).strip().lower()
    for s in servers:
        if s.get("id", "").strip().lower() == clean_id:
            return s
    for s in servers:
        if s.get("name", "").strip().lower() == clean_id:
            return s
    return None


def is_multi_server_mode(cfg: Optional[Dict[str, Any]] = None) -> bool:
    return len(get_servers(cfg)) > 1


try:
    config = load_config()
except FileNotFoundError:
    config = {**DEFAULT_CONFIG, "_loaded_from": None}


