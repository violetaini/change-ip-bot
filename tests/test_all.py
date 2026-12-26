import asyncio
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure src is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

# Mock external packages if not installed in current environment
for mod in [
    "loguru",
    "telegram",
    "telegram.ext",
    "huaweicloudsdkcore",
    "huaweicloudsdkcore.auth",
    "huaweicloudsdkcore.auth.credentials",
    "huaweicloudsdkdns",
    "huaweicloudsdkdns.v2",
    "huaweicloudsdkdns.v2.region",
    "huaweicloudsdkdns.v2.region.dns_region",
    "huaweicloudsdkdns.v2.model",
    "huaweicloudsdkdns.v2.model.list_public_zones_request",
    "huaweicloudsdkdns.v2.model.list_record_sets_by_zone_request",
    "huaweicloudsdkdns.v2.model.update_record_set_request",
    "huaweicloudsdkdns.v2.model.update_record_set_req",
]:
    if mod not in sys.modules:
        try:
            __import__(mod)
        except ImportError:
            sys.modules[mod] = MagicMock()

if isinstance(sys.modules.get("telegram"), MagicMock):
    class FakeBotCommand:
        def __init__(self, command, description=""):
            self.command = command
            self.description = description
    sys.modules["telegram"].BotCommand = FakeBotCommand

    class FakeInlineKeyboardButton:
        def __init__(self, text, callback_data=None, url=None):
            self.text = text
            self.callback_data = callback_data
            self.url = url
    sys.modules["telegram"].InlineKeyboardButton = FakeInlineKeyboardButton

    class FakeInlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard
    sys.modules["telegram"].InlineKeyboardMarkup = FakeInlineKeyboardMarkup

from utils.network import (
    ChangeIPTimeoutError,
    call_boil_change_ip,
    call_boil_get_ip,
    call_change_ip_api,
    is_valid_ipv4,
    parse_change_ip_result,
)
from utils.redact import redact_text
from utils.state import (
    load_state,
    save_state,
    update_change_state,
    update_state_keys,
)
from services.ip_change_service import (
    ChangeResult,
    get_ip_change_provider_name,
    perform_ip_change,
)
from config import DEFAULT_CONFIG, load_config


class TestConfigAndRedact(unittest.TestCase):
    def test_default_config_fields(self):
        self.assertIn("ip_change_provider", DEFAULT_CONFIG)
        self.assertIn("boil_api_base_url", DEFAULT_CONFIG)
        self.assertIn("boil_api_token", DEFAULT_CONFIG)
        self.assertIn("remote_ssh_enabled", DEFAULT_CONFIG)
        self.assertIn("remote_ssh_host", DEFAULT_CONFIG)
        self.assertIn("remote_ssh_port", DEFAULT_CONFIG)
        self.assertEqual(DEFAULT_CONFIG["ip_change_provider"], "generic")
        self.assertFalse(DEFAULT_CONFIG["remote_ssh_enabled"])

    def test_redact_sensitive_tokens(self):
        text = "Request with Bearer my_secret_token_123456789 and telegram_bot_token=123456:abcdefghijklmnopqrstuvwxyz and remote_ssh_password=super_secret_ssh_pass"
        redacted = redact_text(text)
        self.assertNotIn("my_secret_token_123456789", redacted)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", redacted)
        self.assertNotIn("super_secret_ssh_pass", redacted)
        self.assertIn("<redacted>", redacted)


class TestStateManagement(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.tmp_dir, "state.json")
        os.environ["VPS_IP_BOT_STATE_FILE"] = self.state_file

    def tearDown(self):
        if os.path.exists(self.state_file):
            os.remove(self.state_file)
        if os.path.isdir(self.tmp_dir):
            os.rmdir(self.tmp_dir)

    def test_default_state_fields(self):
        st = load_state()
        self.assertEqual(st.get("boil_next_allowed_at"), 0)
        self.assertEqual(st.get("boil_uses_left"), -1)

    def test_update_state_keys_atomic(self):
        update_state_keys({"boil_next_allowed_at": 1782732942, "boil_uses_left": 3})
        st = load_state()
        self.assertEqual(st.get("boil_next_allowed_at"), 1782732942)
        self.assertEqual(st.get("boil_uses_left"), 3)


class TestBoilNetworkUtils(unittest.TestCase):
    def test_is_valid_ipv4(self):
        self.assertTrue(is_valid_ipv4("1.1.1.1"))
        self.assertTrue(is_valid_ipv4("192.168.1.100"))
        self.assertFalse(is_valid_ipv4("256.0.0.1"))
        self.assertFalse(is_valid_ipv4("abc"))
        self.assertFalse(is_valid_ipv4(""))

    @patch("requests.post")
    def test_call_boil_change_ip_success(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.ok = True
        mock_resp.json.return_value = {
            "ok": True,
            "message": "正在執行更換IP",
            "uses_left": 2,
            "next_allowed_at": 1782732942,
        }
        mock_post.return_value = mock_resp

        res = call_boil_change_ip("https://ippanel.boil.network", "test_token")
        self.assertTrue(res["ok"])
        self.assertEqual(res["uses_left"], 2)
        self.assertEqual(res["next_allowed_at"], 1782732942)

        # Check headers
        called_headers = mock_post.call_args[1]["headers"]
        self.assertEqual(called_headers["Authorization"], "Bearer test_token")
        self.assertEqual(mock_post.call_args.args[0], "https://ippanel.boil.network/api/v1/changeIP/")
        self.assertFalse(mock_post.call_args.kwargs["allow_redirects"])

    @patch("requests.post")
    def test_call_boil_change_ip_error_400(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.ok = False
        mock_resp.json.return_value = {
            "error": "當日更換IP次數已用完：5/5次"
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(RuntimeError) as ctx:
            call_boil_change_ip("https://ippanel.boil.network", "test_token")
        self.assertIn("當日更換IP次數已用完", str(ctx.exception))

    @patch("requests.post")
    def test_call_boil_change_ip_error_405(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 405
        mock_resp.ok = False
        mock_resp.json.return_value = {
            "error": "僅允許POST"
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(RuntimeError) as ctx:
            call_boil_change_ip("https://ippanel.boil.network", "test_token")
        self.assertIn("僅允許POST", str(ctx.exception))

    @patch("requests.post")
    def test_call_boil_get_ip_success(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.ok = True
        mock_resp.json.return_value = {"ok": True, "ip": "103.150.12.34"}
        mock_post.return_value = mock_resp

        ip = call_boil_get_ip("https://ippanel.boil.network", "test_token")
        self.assertEqual(ip, "103.150.12.34")
        self.assertEqual(mock_post.call_args.args[0], "https://ippanel.boil.network/api/v1/getIP")


class TestIPChangeService(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from config import config
        self._orig_config = config.copy()
        self.tmp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.tmp_dir, "state.json")
        os.environ["VPS_IP_BOT_STATE_FILE"] = self.state_file

    def tearDown(self):
        from config import config
        config.clear()
        config.update(self._orig_config)
        if os.path.exists(self.state_file):
            os.remove(self.state_file)
        if os.path.isdir(self.tmp_dir):
            os.rmdir(self.tmp_dir)

    async def test_boil_cooldown_interception(self):
        from config import config
        config["ip_change_provider"] = "boil"
        config["boil_api_token"] = "valid_token"

        future_timestamp = time.time() + 120
        update_state_keys({"boil_next_allowed_at": future_timestamp})

        result = await perform_ip_change(trigger="test")
        self.assertFalse(result.success)
        self.assertEqual(result.status, "COOLDOWN_PROTECTION")
        self.assertIn("频率限制冷却中", result.message)

    async def test_boil_missing_token(self):
        from config import config
        config["ip_change_provider"] = "boil"
        config["boil_api_token"] = ""
        update_state_keys({"boil_next_allowed_at": 0})

        result = await perform_ip_change(trigger="test")
        self.assertFalse(result.success)
        self.assertEqual(result.status, "CONFIG_ERROR")
        self.assertIn("boil_api_token", result.message)

    @patch("services.ip_change_service.call_boil_change_ip")
    @patch("services.ip_change_service.call_boil_get_ip")
    @patch("services.ip_change_service._wait_for_boil_ip_change")
    @patch("services.ip_change_service._update_dns_safely")
    async def test_boil_success_flow(self, mock_dns, mock_wait, mock_get_ip, mock_api):
        from config import config
        config["ip_change_provider"] = "boil"
        config["boil_api_token"] = "valid_token"
        update_state_keys({"boil_next_allowed_at": 0})

        mock_get_ip.return_value = "1.1.1.1"
        mock_api.return_value = {
            "ok": True,
            "message": "正在執行更換IP",
            "uses_left": 3,
            "next_allowed_at": time.time() + 300,
        }
        mock_wait.return_value = "2.2.2.2"
        mock_dns.return_value = "DNS OK"

        result = await perform_ip_change(trigger="test")
        self.assertTrue(result.success)
        self.assertEqual(result.status, "BOIL_SUCCESS")
        self.assertEqual(result.old_ip, "1.1.1.1")
        self.assertEqual(result.new_ip, "2.2.2.2")
        self.assertIn("今日剩余配额: 3次", result.message)

        st = load_state()
        self.assertEqual(st.get("boil_uses_left"), 3)

    @patch("services.ip_change_service.call_boil_change_ip")
    @patch("services.ip_change_service.call_boil_get_ip", side_effect=RuntimeError("invalid token"))
    async def test_boil_preflight_failure_does_not_submit_change(self, mock_get_ip, mock_api):
        cfg = {"id": "boil", "ip_change_provider": "boil", "boil_api_token": "test_token"}
        result = await perform_ip_change(server_config=cfg)
        self.assertEqual(result.status, "BOIL_PREFLIGHT_ERROR")
        mock_api.assert_not_called()

    @patch("services.ip_change_service._update_dns_safely", return_value="Cloudflare synced")
    @patch("services.ip_change_service._wait_for_boil_ip_change", return_value="")
    @patch("services.ip_change_service.call_boil_change_ip", return_value={"ok": True, "uses_left": 3})
    @patch("services.ip_change_service.call_boil_get_ip")
    async def test_boil_recovers_after_disconnect_without_submitting_again(self, mock_get_ip, mock_api, mock_wait, mock_dns):
        from bot import VPSChangeIPBot
        from services.ip_change_service import build_result_message, reconcile_boil_change
        from utils.state import load_server_state

        cfg = {"id": "boil", "ip_change_provider": "boil", "boil_api_token": "test_token"}
        mock_get_ip.side_effect = ["192.0.2.1", RuntimeError("offline"), "192.0.2.2"]
        result = await perform_ip_change(server_config=cfg, chat_ids=("123", "456"))
        self.assertEqual(result.status, "BOIL_PENDING")
        self.assertIn("待确认", build_result_message(result))
        self.assertEqual((await perform_ip_change(server_config=cfg)).status, "BOIL_ALREADY_PENDING")
        self.assertIsNone(await reconcile_boil_change(cfg))
        mock_dns.assert_not_called()

        completed, chat_ids = await reconcile_boil_change(cfg)
        self.assertEqual(completed.status, "BOIL_SUCCESS")
        self.assertEqual(chat_ids, ["123", "456"])
        mock_api.assert_called_once()
        mock_dns.assert_called_once_with("192.0.2.2", cfg)
        state = load_server_state("boil")
        self.assertIsNone(state["boil_pending_change"])
        self.assertTrue(state["pending_notify"])
        self.assertEqual(state["last_new_ip"], "192.0.2.2")
        context = MagicMock()
        context.bot.send_message = AsyncMock()
        await VPSChangeIPBot().try_send_pending_notifications(context)
        self.assertEqual(
            [call.kwargs["chat_id"] for call in context.bot.send_message.await_args_list],
            ["123", "456"],
        )
        self.assertFalse(load_server_state("boil")["pending_notify"])

    @patch("services.ip_change_service.call_boil_change_ip")
    @patch("services.ip_change_service.call_boil_get_ip", return_value="192.0.2.1")
    async def test_boil_explicit_failure_and_transport_timeout_have_different_outcomes(self, mock_get_ip, mock_api):
        from utils.network import BoilAPIError, ChangeIPTimeoutError
        from utils.state import load_server_state

        cfg = {"id": "boil", "ip_change_provider": "boil", "boil_api_token": "test_token"}
        mock_api.side_effect = [BoilAPIError("HTTP 400"), ChangeIPTimeoutError("offline")]
        self.assertEqual((await perform_ip_change(server_config=cfg)).status, "BOIL_ERROR")
        self.assertIsNone(load_server_state("boil")["boil_pending_change"])
        self.assertEqual((await perform_ip_change(server_config=cfg)).status, "BOIL_PENDING")
        self.assertEqual(load_server_state("boil")["boil_pending_change"]["old_ip"], "192.0.2.1")

    @patch("requests.get")
    @patch("services.ip_change_service.get_active_public_ipv4")
    @patch("services.ip_change_service._update_dns_safely")
    async def test_generic_mode_success_flow(self, mock_dns, mock_get_ip, mock_get_req):
        from config import config
        config["ip_change_provider"] = "generic"
        config["remote_ssh_enabled"] = False
        config["ip_change_api"] = "https://api.example.com/reconnect"
        config["ip_change_interval"] = 0
        config["ip_change_poll_retries"] = 3
        config["ip_change_poll_delay"] = 0

        # First call is pre-check (1.1.1.1), second call is polling (2.2.2.2)
        mock_get_ip.side_effect = ["1.1.1.1", "2.2.2.2"]
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "OK"
        mock_get_req.return_value = mock_resp
        mock_dns.return_value = "DNS OK"

        result = await perform_ip_change(trigger="test")
        self.assertTrue(result.success)
        self.assertEqual(result.status, "IP_CHANGED")
        self.assertEqual(result.old_ip, "1.1.1.1")
        self.assertEqual(result.new_ip, "2.2.2.2")
        self.assertIn("curl -4 ip.sb", result.message)

    @patch("services.ip_change_service.call_change_ip_api")
    @patch("services.ip_change_service._verify_changed_ip")
    @patch("services.ip_change_service._update_dns_safely")
    async def test_fachost_mode_success_flow(self, mock_dns, mock_verify, mock_api):
        from config import config
        config["ip_change_provider"] = "fachost"
        config["remote_ssh_enabled"] = False
        config["ip_change_api"] = "https://panel.fachost.com/change_ip"
        config["ip_change_interval"] = 0

        mock_api.return_value = {
            "status": "IP changed",
            "old_ip": "1.1.1.1",
            "new_ip": "2.2.2.2",
        }
        mock_verify.return_value = True
        mock_dns.return_value = "DNS OK"

        result = await perform_ip_change(trigger="test")
        self.assertTrue(result.success)
        self.assertEqual(result.status, "IP changed")
        self.assertEqual(result.new_ip, "2.2.2.2")
        self.assertEqual(result.old_ip, "1.1.1.1")

    @patch("services.ip_change_service.run_remote_ssh_command")
    @patch("services.ip_change_service.get_active_public_ipv4")
    @patch("services.ip_change_service._update_dns_safely")
    async def test_generic_mode_lan_api_via_ssh(self, mock_dns, mock_get_ip, mock_ssh):
        from config import config
        from services.ip_change_service import is_private_or_local_target

        self.assertTrue(is_private_or_local_target("http://192.168.1.1/reconnect"))
        self.assertTrue(is_private_or_local_target("http://127.0.0.1:8080/reconnect"))
        self.assertTrue(is_private_or_local_target("http://router.local/api"))
        self.assertFalse(is_private_or_local_target("https://api.ipify.org"))
        self.assertFalse(is_private_or_local_target("https://panel.fachost.com/api"))

        config["ip_change_provider"] = "generic"
        config["remote_ssh_enabled"] = True
        config["ip_change_api"] = "http://192.168.1.1/cgi-bin/reconnect"
        config["ip_change_interval"] = 0
        config["ip_change_poll_retries"] = 2
        config["ip_change_poll_delay"] = 0

        mock_get_ip.side_effect = ["1.1.1.1", "2.2.2.2"]
        mock_ssh.return_value = (0, "OK")
        mock_dns.return_value = "DNS OK"

        result = await perform_ip_change(trigger="test")
        self.assertTrue(result.success)
        self.assertEqual(result.new_ip, "2.2.2.2")
        # Verify SSH was called for the LAN API trigger
        ssh_calls = [c[0][0] for c in mock_ssh.call_args_list]
        self.assertTrue(any("192.168.1.1" in c for c in ssh_calls))

    @patch("services.ip_change_service.update_dns_if_enabled")
    def test_ssh_mode_skips_ddns_for_generic_and_fachost(self, mock_update_dns):
        from config import config
        from services.ip_change_service import _update_dns_safely

        # 1. SSH is enabled, provider is generic -> DDNS skipped
        config["remote_ssh_enabled"] = True
        config["ip_change_provider"] = "generic"
        msg = _update_dns_safely("1.2.3.4")
        self.assertIn("远程 SSH 模式下不执行 DDNS 更新", msg)
        mock_update_dns.assert_not_called()

        # 2. SSH is enabled, provider is fachost -> DDNS skipped
        config["ip_change_provider"] = "fachost"
        msg2 = _update_dns_safely("1.2.3.4")
        self.assertIn("远程 SSH 模式下不执行 DDNS 更新", msg2)
        mock_update_dns.assert_not_called()

        # 3. SSH is enabled, provider is boil -> DDNS is allowed
        config["ip_change_provider"] = "boil"
        mock_update_dns.return_value = "DNS updated successfully"
        msg3 = _update_dns_safely("1.2.3.4")
        self.assertEqual(msg3, "DNS updated successfully")
        mock_update_dns.assert_called_once_with("1.2.3.4")

        # 4. SSH is disabled, provider is generic -> DDNS is allowed
        mock_update_dns.reset_mock()
        config["remote_ssh_enabled"] = False
        config["ip_change_provider"] = "generic"
        mock_update_dns.return_value = "DNS updated successfully"
        msg4 = _update_dns_safely("1.2.3.4")
        self.assertEqual(msg4, "DNS updated successfully")
        mock_update_dns.assert_called_once_with("1.2.3.4")


class TestBotHelpers(unittest.TestCase):
    def test_admin_id_parsing(self):
        from bot import _get_admin_id_list, _get_super_admin_id_list
        from config import config

        # Test when None
        config["telegram_admin_user_ids"] = None
        config["telegram_super_admin_user_ids"] = None
        self.assertEqual(_get_admin_id_list(), [])
        self.assertEqual(_get_super_admin_id_list(), [])

        # Test when empty string
        config["telegram_admin_user_ids"] = ""
        self.assertEqual(_get_admin_id_list(), [])

        # Test when normal IDs
        config["telegram_admin_user_ids"] = " 123456 , 789012 "
        self.assertEqual(_get_admin_id_list(), ["123456", "789012"])

        # Test that super admin ID is filtered out from normal admin list to prevent role overlap
        config["telegram_super_admin_user_ids"] = "123456"
        config["telegram_admin_user_ids"] = "123456, 789012, 789012"
        self.assertEqual(_get_super_admin_id_list(), ["123456"])
        self.assertEqual(_get_admin_id_list(), ["789012"])

    def test_role_permissions_and_anti_privilege_escalation(self):
        from config import config
        from handlers.user_check import get_user_role

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222, 11111"

        mock_update_super = MagicMock()
        mock_update_super.effective_user.id = 11111
        self.assertEqual(get_user_role(mock_update_super), "super_admin")

        mock_update_admin = MagicMock()
        mock_update_admin.effective_user.id = 22222
        self.assertEqual(get_user_role(mock_update_admin), "admin")

        mock_update_other = MagicMock()
        mock_update_other.effective_user.id = 99999
        self.assertEqual(get_user_role(mock_update_other), "")

    def test_persist_config_value(self):
        from bot import persist_config_value
        from config import config

        tmp_yaml = tempfile.NamedTemporaryFile("w+", delete=False, suffix=".yaml", encoding="utf-8")
        tmp_yaml.write("ip_change_provider: classic\nboil_api_token: \"\"\n# comments\n")
        tmp_yaml.close()

        orig_loaded_from = config.get("_loaded_from")
        try:
            config["_loaded_from"] = tmp_yaml.name
            persist_config_value("ip_change_provider", "boil")
            persist_config_value("boil_api_token", "my_new_token")

            with open(tmp_yaml.name, "r", encoding="utf-8") as f:
                content = f.read()

            self.assertIn('ip_change_provider: "boil"', content)
            self.assertIn('boil_api_token: "my_new_token"', content)
            self.assertIn("# comments", content)

            # Test that YAML parses it accurately back to strings
            import yaml
            parsed = yaml.safe_load(content)
            self.assertEqual(parsed["ip_change_provider"], "boil")
            self.assertEqual(parsed["boil_api_token"], "my_new_token")
        finally:
            if os.path.exists(tmp_yaml.name):
                os.remove(tmp_yaml.name)
            if orig_loaded_from is not None:
                config["_loaded_from"] = orig_loaded_from
            else:
                config.pop("_loaded_from", None)

    def test_persist_config_values_batch(self):
        from bot import persist_config_values
        from config import config

        tmp_yaml = tempfile.NamedTemporaryFile("w+", delete=False, suffix=".yaml", encoding="utf-8")
        tmp_yaml.write("dns_provider: \"\"\ndns_update_enabled: false\ntelegram_admin_user_ids: \"\"\n")
        tmp_yaml.close()

        orig_loaded_from = config.get("_loaded_from")
        try:
            config["_loaded_from"] = tmp_yaml.name
            persist_config_values({
                "dns_provider": "cloudflare",
                "dns_update_enabled": True,
                "telegram_admin_user_ids": "123,456",
            })

            with open(tmp_yaml.name, "r", encoding="utf-8") as f:
                content = f.read()

            self.assertIn('dns_provider: "cloudflare"', content)
            self.assertIn('dns_update_enabled: true', content)
            self.assertIn('telegram_admin_user_ids: "123,456"', content)

            import yaml
            parsed = yaml.safe_load(content)
            self.assertEqual(parsed["dns_provider"], "cloudflare")
            self.assertTrue(parsed["dns_update_enabled"])
            self.assertEqual(parsed["telegram_admin_user_ids"], "123,456")
        finally:
            if os.path.exists(tmp_yaml.name):
                os.remove(tmp_yaml.name)
            if orig_loaded_from is not None:
                config["_loaded_from"] = orig_loaded_from
            else:
                config.pop("_loaded_from", None)


class TestAdminPermissionsAsync(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from config import config
        self._orig_config = config.copy()

    def tearDown(self):
        from config import config
        config.clear()
        config.update(self._orig_config)

    async def test_permission_enforcement(self):
        from config import config
        from handlers.user_check import check_super_admin_permission, check_user_permission

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        # Super admin passes super admin check and user check
        mock_super = MagicMock()
        mock_super.callback_query = None
        mock_super.effective_user.id = 11111
        self.assertTrue(await check_super_admin_permission(mock_super))
        self.assertTrue(await check_user_permission(mock_super))

        # Normal admin fails super admin check, passes user check
        mock_admin = MagicMock()
        mock_admin.callback_query = None
        mock_admin.effective_user.id = 22222
        mock_admin.message.reply_text = AsyncMock()
        self.assertFalse(await check_super_admin_permission(mock_admin))
        mock_admin.message.reply_text.assert_called_once()
        self.assertIn("权限不足", mock_admin.message.reply_text.call_args[0][0])
        self.assertTrue(await check_user_permission(mock_admin))

        # Unauthorized fails both
        mock_other = MagicMock()
        mock_other.callback_query = None
        mock_other.effective_user.id = 33333
        mock_other.message.reply_text = AsyncMock()
        self.assertFalse(await check_user_permission(mock_other))
        self.assertIn("未授权的用户", mock_other.message.reply_text.call_args[0][0])

    async def test_admins_handler_output(self):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()

        await bot.admins_handler(mock_update, MagicMock())
        mock_update.message.reply_text.assert_called_once()
        sent_text = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("超级管理员列表", sent_text)
        self.assertIn("11111", sent_text)
        self.assertIn("普通管理员列表", sent_text)
        self.assertIn("22222", sent_text)
        self.assertIn("👑 超级管理员", sent_text)

    async def test_help_command_role_based_pruning(self):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()

        # Super admin sees full command text list including management
        mock_super = MagicMock()
        mock_super.callback_query = None
        mock_super.effective_user.id = 11111
        mock_super.message.reply_text = AsyncMock()
        await bot.help(mock_super, MagicMock())
        mock_super.message.reply_text.assert_called_once()
        super_text = mock_super.message.reply_text.call_args[0][0]
        self.assertIn("👑 超级管理员", super_text)
        self.assertIn("/manage_users", super_text)
        self.assertIn("/add_super_admin", super_text)
        self.assertIn("/dns_status", super_text)
        self.assertIn("【系统与DNS配置（超级管理员）】", super_text)

        # Normal admin sees pruned command text list without super admin commands
        mock_admin = MagicMock()
        mock_admin.callback_query = None
        mock_admin.effective_user.id = 22222
        mock_admin.message.reply_text = AsyncMock()
        await bot.help(mock_admin, MagicMock())
        mock_admin.message.reply_text.assert_called_once()
        admin_text = mock_admin.message.reply_text.call_args[0][0]
        self.assertIn("👤 普通管理员", admin_text)
        self.assertIn("/check", admin_text)
        self.assertIn("/admins", admin_text)
        self.assertNotIn("/manage_users", admin_text)
        self.assertNotIn("/add_super_admin", admin_text)
        self.assertNotIn("/dns_status", admin_text)
        self.assertNotIn("【系统与DNS配置（超级管理员）】", admin_text)
        self.assertNotIn("/auto_start", admin_text)

    async def test_start_command_only_buttons_no_text_wall(self):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        bot = VPSChangeIPBot()

        mock_update = MagicMock()
        mock_update.callback_query = None
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        await bot.start(mock_update, MagicMock())
        mock_update.message.reply_text.assert_called_once()
        sent_text = mock_update.message.reply_text.call_args[0][0]
        self.assertEqual(sent_text, "👇 请选择功能：")
        self.assertNotIn("【VPS IP 运维交互式控制台】", sent_text)
        # Verify /start does NOT contain the wall of command descriptions
        self.assertNotIn("/manage_users -", sent_text)
        self.assertNotIn("/add_super_admin [USER_ID", sent_text)
        # Verify it has reply_markup
        kwargs = mock_update.message.reply_text.call_args[1]
        self.assertIn("reply_markup", kwargs)

    def test_user_management_text_and_keyboard(self):
        from bot import VPSChangeIPBot
        from config import config
        from telegram import InlineKeyboardButton

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.effective_user.id = 11111

        text = bot.user_management_text(mock_update)
        self.assertIn("超级管理员", text)
        self.assertIn("11111", text)
        self.assertIn("普通管理员", text)
        self.assertIn("22222", text)

        kb = bot.user_management_keyboard()
        if isinstance(InlineKeyboardButton, MagicMock):
            btn_args = [str(call[0][0]) for call in InlineKeyboardButton.call_args_list if call[0]]
            self.assertTrue(any("22222" in a for a in btn_args))
            self.assertTrue(any("11111" in a for a in btn_args))
        else:
            buttons_flat = [b.text for row in kb.inline_keyboard for b in row]
            self.assertTrue(any("22222" in b for b in buttons_flat))
            self.assertTrue(any("11111" in b for b in buttons_flat))

        # Test selection highlighting
        bot._user_management_selected_admin_id = "11111"
        kb_sel = bot.user_management_keyboard()
        if isinstance(InlineKeyboardButton, MagicMock):
            btn_args = [str(call[0][0]) for call in InlineKeyboardButton.call_args_list if call[0]]
            self.assertTrue(any("✅ 👑 11111" in a for a in btn_args))
            self.assertTrue(any("删除选中 (11111)" in a for a in btn_args))
            self.assertTrue(any("一键转为普通管理员 (11111)" in a for a in btn_args))
        else:
            buttons_flat_sel = [b.text for row in kb_sel.inline_keyboard for b in row]
            self.assertTrue(any("✅ 👑 11111" in b for b in buttons_flat_sel))
            self.assertTrue(any("删除选中 (11111)" in b for b in buttons_flat_sel))
            self.assertTrue(any("一键转为普通管理员 (11111)" in b for b in buttons_flat_sel))

        bot._user_management_selected_admin_id = "22222"
        kb_sel_normal = bot.user_management_keyboard()
        if isinstance(InlineKeyboardButton, MagicMock):
            btn_args = [str(call[0][0]) for call in InlineKeyboardButton.call_args_list if call[0]]
            self.assertTrue(any("一键转为超级管理员 (22222)" in a for a in btn_args))
        else:
            buttons_flat_normal = [b.text for row in kb_sel_normal.inline_keyboard for b in row]
            self.assertTrue(any("一键转为超级管理员 (22222)" in b for b in buttons_flat_normal))

    @patch("bot.persist_config_value")
    async def test_user_management_delete_super_admin_blocked_when_only_one(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.callback_query = MagicMock()
        mock_update.callback_query.data = "manage_users:delete_selected"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.user_data = {"selected_admin_id": "11111"}

        await bot.manage_users_callback(mock_update, mock_context)

        mock_update.callback_query.edit_message_text.assert_called_once()
        sent_text = mock_update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("超级管理员至少必须保留 1 个", sent_text)
        mock_persist.assert_not_called()
        self.assertEqual(config["telegram_super_admin_user_ids"], "11111")

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_user_management_delete_super_admin_success_when_multiple(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111,99999"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.callback_query = MagicMock()
        mock_update.callback_query.data = "manage_users:delete_selected"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.user_data = {"selected_admin_id": "99999"}

        await bot.manage_users_callback(mock_update, mock_context)

        mock_update.callback_query.edit_message_text.assert_called_once()
        sent_text = mock_update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("已成功删除超级管理员: `99999`", sent_text)
        mock_persist_vals.assert_called_once_with({"telegram_super_admin_user_ids": "11111"})
        self.assertEqual(config["telegram_super_admin_user_ids"], "11111")

    @patch("bot.persist_config_value")
    async def test_user_management_delete_regular_admin_success(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222,33333"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.callback_query = MagicMock()
        mock_update.callback_query.data = "manage_users:delete_selected"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.user_data = {"selected_admin_id": "22222"}

        await bot.manage_users_callback(mock_update, mock_context)

        mock_update.callback_query.edit_message_text.assert_called_once()
        sent_text = mock_update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("已成功删除普通管理员: `22222`", sent_text)
        mock_persist.assert_called_once_with("telegram_admin_user_ids", "33333")
        self.assertEqual(config["telegram_admin_user_ids"], "33333")

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_add_super_admin_and_promote_regular_admin(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = MagicMock()
        mock_update.message.reply_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.args = ["22222"]

        await bot.add_super_admin(mock_update, mock_context)

        mock_update.message.reply_text.assert_called_once()
        sent_text = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("已成功添加超级管理员: `22222`", sent_text)
        self.assertIn("22222", config["telegram_super_admin_user_ids"])
        self.assertNotIn("22222", config["telegram_admin_user_ids"])

    @patch("bot.persist_config_value")
    async def test_remove_admin_command_single_super_admin_blocked(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = MagicMock()
        mock_update.message.reply_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.args = ["11111"]

        await bot.remove_admin(mock_update, mock_context)

        mock_update.message.reply_text.assert_called_once()
        sent_text = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("超级管理员至少必须保留 1 个", sent_text)
        mock_persist.assert_not_called()
        self.assertEqual(config["telegram_super_admin_user_ids"], "11111")

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_user_management_promote_callback(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.callback_query = MagicMock()
        mock_update.callback_query.data = "manage_users:promote:22222"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.user_data = {}

        await bot.manage_users_callback(mock_update, mock_context)

        mock_update.callback_query.edit_message_text.assert_called_once()
        sent_text = mock_update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("升为超级管理员", sent_text)
        self.assertIn("22222", config["telegram_super_admin_user_ids"])
        self.assertNotIn("22222", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("22222", "super_admin")

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_user_management_demote_callback_success(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111,99999"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.callback_query = MagicMock()
        mock_update.callback_query.data = "manage_users:demote:99999"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.user_data = {}

        await bot.manage_users_callback(mock_update, mock_context)

        mock_update.callback_query.edit_message_text.assert_called_once()
        sent_text = mock_update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("降为普通管理员", sent_text)
        self.assertNotIn("99999", config["telegram_super_admin_user_ids"])
        self.assertIn("99999", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("99999", "admin")

    @patch("bot.persist_config_value")
    async def test_user_management_demote_callback_blocked_when_only_one(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.callback_query = MagicMock()
        mock_update.callback_query.data = "manage_users:demote:11111"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_update.effective_user.id = 11111

        mock_context = MagicMock()
        mock_context.user_data = {}

        await bot.manage_users_callback(mock_update, mock_context)

        mock_update.callback_query.edit_message_text.assert_called_once()
        sent_text = mock_update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("超级管理员至少必须保留 1 个", sent_text)
        self.assertEqual(config["telegram_super_admin_user_ids"], "11111")
        bot.sync_user_bot_commands.assert_not_called()

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_demote_admin_command(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111,99999"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        # Success case when multiple super admins
        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = ["99999"]

        await bot.demote_admin(mock_update, mock_context)
        mock_update.message.reply_text.assert_called_once()
        sent_text = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("降为普通管理员", sent_text)
        self.assertNotIn("99999", config["telegram_super_admin_user_ids"])
        self.assertIn("99999", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("99999", "admin")

        # Blocked when only 1 super admin left
        bot.sync_user_bot_commands.reset_mock()
        mock_update.message.reply_text.reset_mock()
        mock_context.args = ["11111"]
        await bot.demote_admin(mock_update, mock_context)
        sent_text = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("超级管理员至少必须保留 1 个", sent_text)
        bot.sync_user_bot_commands.assert_not_called()

    def test_get_scoped_commands(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        super_cmds, normal_cmds, public_cmds = bot.get_scoped_commands()

        # Public commands must only contain start and help
        public_names = {c.command for c in public_cmds}
        self.assertEqual(public_names, {"start", "help"})

        # Normal admin commands must contain daily operational tools but NOT sensitive admin commands
        normal_names = {c.command for c in normal_cmds}
        self.assertIn("check", normal_names)
        self.assertIn("change", normal_names)
        self.assertIn("quality", normal_names)
        self.assertNotIn("manage_users", normal_names)
        self.assertNotIn("auto_start", normal_names)
        self.assertNotIn("set_ip_mode", normal_names)

        # Super admin commands must contain full commands
        super_names = {c.command for c in super_cmds}
        self.assertIn("manage_users", super_names)
        self.assertIn("auto_start", super_names)
        self.assertIn("set_ip_mode", super_names)

    async def test_sync_user_bot_commands_deleted_user(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        bot.app = MagicMock()
        bot.app.bot = MagicMock()
        bot.app.bot.set_my_commands = AsyncMock()
        bot.app.bot.set_chat_menu_button = AsyncMock()

        # When role is empty (user deleted or revoked), must set only public commands (/start, /help)
        await bot.sync_user_bot_commands("987654", "")
        bot.app.bot.set_my_commands.assert_called_once()
        passed_cmds = bot.app.bot.set_my_commands.call_args[0][0]
        passed_names = {c.command for c in passed_cmds}
        self.assertEqual(passed_names, {"start", "help"})


class TestSystemDeps(unittest.TestCase):
    def test_get_system_dependency_status(self):
        from utils.system_deps import get_system_dependency_status
        status = get_system_dependency_status()
        self.assertIn("cairo", status)
        self.assertIn("font", status)
        self.assertIn("curl", status)
        self.assertIn("speedtest", status)
        self.assertIn("is_root", status)

    @patch("utils.system_deps.platform.system")
    def test_ensure_system_dependencies_non_linux(self, mock_platform):
        mock_platform.return_value = "Windows"
        import utils.system_deps as sd
        sd._AUTO_INSTALL_ATTEMPTED = False
        res = sd.ensure_system_dependencies()
        self.assertEqual(res.get("status"), "skipped")
        self.assertEqual(res.get("reason"), "non-linux")

    @patch("utils.system_deps.platform.system")
    @patch("utils.system_deps.is_root_user")
    @patch("utils.system_deps.get_system_dependency_status")
    def test_ensure_system_dependencies_not_root(self, mock_status, mock_root, mock_platform):
        mock_platform.return_value = "Linux"
        mock_root.return_value = False
        mock_status.return_value = {
            "cairo": {"ok": False, "detail": "missing"},
            "font": {"ok": False, "detail": "missing"},
            "curl": {"ok": False, "detail": "missing"},
        }
        import utils.system_deps as sd
        sd._AUTO_INSTALL_ATTEMPTED = False
        res = sd.ensure_system_dependencies()
        self.assertEqual(res.get("status"), "skipped")
        self.assertEqual(res.get("reason"), "not_root")


class TestQualityDegradation(unittest.IsolatedAsyncioTestCase):
    IPV6_LITE = (
        "\r\x1b[1mIP质量体检报告(Lite)：\x1b[36m2001:db8:12:*:*:*:*:*\x1b[0m\n"
        "\r基础信息：IPv6\n"
        "\r========================================================================\n"
        "\r检测次数汇总\n\n"
        "stderr: progress output\n"
    )
    MIXED_REPORTS = (
        "\r########################################################################\n"
        "\r\x1b[1mIP质量体检报告：\x1b[36m192.0.*.*\x1b[0m\n"
        "\r基础信息：IPv4\n"
        "\r========================================================================\n"
        "\r检测次数汇总\n"
        "\r原始报告: https://Report.Check.Place/ip/V4.svg\n"
        "\r########################################################################\n"
    ) + IPV6_LITE

    @patch("handlers.ip_quality.check_user_permission")
    @patch("handlers.ip_quality.run_quality_command")
    @patch("handlers.ip_quality.render_svg_url_to_png")
    async def test_ip_quality_render_fail_graceful_degradation(self, mock_render, mock_cmd, mock_perm):
        mock_perm.return_value = True
        mock_cmd.return_value = (0, "Check passed: https://ip.check.place/report.svg")
        mock_render.side_effect = RuntimeError("libcairo.so.2 not found")

        from handlers.ip_quality import ip_quality_handler

        update = MagicMock()
        update.effective_user.id = 123456
        update.effective_user.username = "test"
        update.effective_user.full_name = "Test User"
        update.message.reply_text = MagicMock()
        # Async mock for reply_text
        fut = asyncio.Future()
        fut.set_result(None)
        update.message.reply_text.return_value = fut

        context = MagicMock()

        await ip_quality_handler(update, context)

        # Ensure reply_text was called with the fallback link
        found_link = False
        for call in update.message.reply_text.call_args_list:
            arg = str(call[0][0]) if call[0] else ""
            if "https://ip.check.place/report.svg" in arg and "自动降级为报告链接" in arg:
                found_link = True
                break
        self.assertTrue(found_link, "Fallback message should contain SVG link and downgrade notice")

    def test_patch_svg_cjk_font(self):
        from handlers.ip_quality import patch_svg_cjk_font
        raw_svg = b'<svg><style>* { font-family: SimHei, Consolas, DejaVu Sans Mono, monospace; }</style></svg>'
        patched = patch_svg_cjk_font(raw_svg)
        self.assertIn(b"WenQuanYi Zen Hei Mono", patched)
        self.assertIn(b"DejaVu Sans Mono", patched)

    def test_extract_svg_urls_dual_stack(self):
        from handlers.ip_quality import extract_svg_url, extract_svg_urls
        sample_output = (
            "Testing IPv4...\n"
            "Report: https://Report.Check.Place/ip/ABC123V4.svg\n"
            "Testing IPv6...\n"
            "Report: https://Report.Check.Place/ip/XYZ789V6.svg\n"
        )
        urls = extract_svg_urls(sample_output)
        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0], "https://Report.Check.Place/ip/ABC123V4.svg")
        self.assertEqual(urls[1], "https://Report.Check.Place/ip/XYZ789V6.svg")
        self.assertEqual(extract_svg_url(sample_output), "https://Report.Check.Place/ip/ABC123V4.svg")

    def test_extract_quality_reports_keeps_unlinked_ipv6_and_excludes_progress(self):
        from handlers.ip_quality import extract_quality_reports

        ipv4, ipv6 = extract_quality_reports(self.MIXED_REPORTS.replace("\r", "\n"))
        self.assertEqual(ipv4.label, "IPv4")
        self.assertEqual(ipv4.url, "https://Report.Check.Place/ip/V4.svg")
        self.assertEqual(ipv6.label, "IPv6")
        self.assertEqual(ipv6.url, "")
        self.assertTrue(ipv4.body.startswith("#"))
        self.assertTrue(ipv6.body.startswith("#"))
        self.assertIn("基础信息：IPv6", ipv6.body)
        self.assertIn("检测次数汇总", ipv6.body)
        self.assertNotIn("\n\n", ipv6.body)
        self.assertNotIn("stderr:", ipv6.body)
        self.assertIn("\x1b[36m", ipv6.body)
        self.assertNotIn("\x1b", ipv6.link_or_text())

    def test_quality_text_image_uses_original_ansi_colors_and_background(self):
        from PIL import Image
        from handlers.ip_quality import render_quality_text_to_jpg

        body = "\x1b[32mOK\x1b[0m  \x1b[41m    \x1b[0m"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ansi-color.jpg")
            render_quality_text_to_jpg(body, path)
            with Image.open(path) as image:
                self.assertEqual(image.getpixel((0, 0)), (0, 0, 0))
                colors = {image.getpixel((x, y)) for x in range(14, min(400, image.width)) for y in range(14, 50)}
        self.assertTrue(any(r < 25 and g > 145 and b < 25 for r, g, b in colors))
        self.assertTrue(any(r > 145 and g < 25 and b < 25 for r, g, b in colors))

    @patch("handlers.ip_quality.check_user_permission", return_value=True)
    @patch("handlers.ip_quality.run_quality_command")
    @patch("handlers.ip_quality.render_svg_url_to_png")
    @patch("handlers.ip_quality.crop_report_area")
    async def test_quality_sends_local_ipv6_jpeg_with_online_ipv4(self, mock_crop, mock_render, mock_cmd, mock_perm):
        from PIL import Image
        from handlers.ip_quality import ip_quality_handler

        mock_cmd.return_value = (0, self.MIXED_REPORTS)
        mock_crop.side_effect = lambda _, jpg_path: Image.new("RGB", (600, 600)).save(jpg_path)
        update = MagicMock(callback_query=None)
        update.message.reply_text = AsyncMock()
        update.message.reply_media_group = AsyncMock()
        context = MagicMock(args=[])

        await ip_quality_handler(update, context)

        mock_render.assert_called_once()
        media = update.message.reply_media_group.await_args.kwargs["media"]
        self.assertEqual(len(media), 2)
        self.assertIn("V4.svg", media[0].caption)
        self.assertIn("IPv6", media[1].caption)
        self.assertIn("本地生成", media[1].caption)
        from io import BytesIO
        with Image.open(BytesIO(media[1].media.input_file_content)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertGreater(image.width, 500)

    @patch("bot.run_quality_command")
    async def test_auto_quality_sends_ipv6_photo_when_only_lite_text_is_available(self, mock_cmd):
        from bot import VPSChangeIPBot

        mock_cmd.return_value = (0, self.IPV6_LITE)
        context = MagicMock()
        context.bot.send_photo = AsyncMock()

        await VPSChangeIPBot().send_auto_quality_report(context, ["123"], {"id": "default"})

        caption = context.bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("IPv6", caption)
        self.assertIn("本地生成", caption)

    @patch("handlers.ip_quality.check_user_permission")
    @patch("handlers.ip_quality.run_quality_command")
    @patch("handlers.ip_quality.render_svg_url_to_png")
    @patch("handlers.ip_quality.crop_report_area")
    async def test_ip_quality_dual_stack_send_media_group(self, mock_crop, mock_render, mock_cmd, mock_perm):
        mock_perm.return_value = True
        mock_cmd.return_value = (
            0,
            "IPv4: https://Report.Check.Place/ip/V4.svg\nIPv6: https://Report.Check.Place/ip/V6.svg"
        )
        def create_dummy_jpg(png_p, jpg_p):
            with open(jpg_p, "wb") as f:
                f.write(b"dummy_jpg_bytes")
        mock_crop.side_effect = create_dummy_jpg

        from handlers.ip_quality import ip_quality_handler

        update = MagicMock()
        update.effective_user.id = 123456
        update.effective_user.username = "test"
        update.effective_user.full_name = "Test User"
        update.message.reply_text = MagicMock()
        fut_text = asyncio.Future()
        fut_text.set_result(None)
        update.message.reply_text.return_value = fut_text

        update.message.reply_media_group = MagicMock()
        fut_mg = asyncio.Future()
        fut_mg.set_result(None)
        update.message.reply_media_group.return_value = fut_mg

        context = MagicMock()
        context.args = []

        await ip_quality_handler(update, context)

        update.message.reply_media_group.assert_called_once()
        called_media = update.message.reply_media_group.call_args[1]["media"]
        self.assertEqual(len(called_media), 2)
        from telegram import InputMediaPhoto
        if hasattr(InputMediaPhoto, "call_args_list") and InputMediaPhoto.call_args_list:
            c0 = InputMediaPhoto.call_args_list[-2][1].get("caption", "")
            c1 = InputMediaPhoto.call_args_list[-1][1].get("caption", "")
            self.assertIn("IPv4", c0)
            self.assertIn("IPv6", c1)
        else:
            self.assertIn("IPv4", str(called_media[0].caption))
            self.assertIn("IPv6", str(called_media[1].caption))


class TestRemoteSSH(unittest.TestCase):
    def setUp(self):
        from config import config
        self._orig_config = config.copy()
        config["ip_change_provider"] = "generic"
        from utils.remote_ssh import _DNS_LOCAL_CACHE
        _DNS_LOCAL_CACHE.clear()

    def tearDown(self):
        from config import config
        config.clear()
        config.update(self._orig_config)
        from utils.remote_ssh import _DNS_LOCAL_CACHE
        _DNS_LOCAL_CACHE.clear()

    def test_dns_local_cache(self):
        from utils.remote_ssh import get_cached_host_ip, set_cached_host_ip
        self.assertEqual(get_cached_host_ip("residential.example.com"), "")
        set_cached_host_ip("RESIDENTIAL.example.com.", "198.51.100.1")
        self.assertEqual(get_cached_host_ip("residential.example.com"), "198.51.100.1")

    @patch("requests.get")
    def test_resolve_via_cloudflare_doh_success(self, mock_get):
        from utils.remote_ssh import resolve_via_cloudflare_doh
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {
            "Status": 0,
            "Answer": [
                {"name": "residential.example.com.", "type": 1, "TTL": 60, "data": "198.51.100.1"}
            ]
        }
        mock_get.return_value = mock_resp

        ip = resolve_via_cloudflare_doh("residential.example.com")
        self.assertEqual(ip, "198.51.100.1")
        mock_get.assert_called_once_with(
            "https://1.1.1.1/dns-query?name=residential.example.com&type=A",
            headers={"Accept": "application/dns-json"},
            timeout=5,
        )

    @patch("requests.get")
    def test_resolve_via_cloudflare_doh_failure(self, mock_get):
        from utils.remote_ssh import resolve_via_cloudflare_doh
        mock_get.side_effect = Exception("network timeout")
        ip = resolve_via_cloudflare_doh("residential.example.com")
        self.assertEqual(ip, "")

    @patch("utils.remote_ssh.resolve_via_cloudflare_doh")
    def test_resolve_target_host(self, mock_doh):
        from utils.remote_ssh import get_cached_host_ip, resolve_target_host, set_cached_host_ip
        # 1. Direct IP
        self.assertEqual(resolve_target_host("1.2.3.4"), "1.2.3.4")

        # 2. Local cache hit
        set_cached_host_ip("mytest.com", "9.9.9.9")
        self.assertEqual(resolve_target_host("mytest.com"), "9.9.9.9")
        mock_doh.assert_not_called()

        # 3. DoH resolution fallback
        mock_doh.return_value = "8.8.8.8"
        self.assertEqual(resolve_target_host("newhost.com"), "8.8.8.8")
        self.assertEqual(get_cached_host_ip("newhost.com"), "8.8.8.8")

    def test_build_ssh_command_prefix(self):
        from utils.remote_ssh import build_ssh_command_prefix
        cfg = {
            "host": "1.2.3.4",
            "port": 2222,
            "user": "root",
            "key_path": "",
        }
        cmd = build_ssh_command_prefix(cfg)
        self.assertIn("ssh", cmd)
        self.assertIn("-p", cmd)
        self.assertIn("2222", cmd)
        self.assertIn("StrictHostKeyChecking=no", cmd)
        self.assertIn("UserKnownHostsFile=/dev/null", cmd)
        self.assertIn("root@1.2.3.4", cmd)

    @patch("subprocess.run")
    def test_run_remote_ssh_command(self, mock_run):
        from config import config
        from utils.remote_ssh import run_remote_ssh_command
        config["remote_ssh_host"] = "1.2.3.4"
        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = "output text"
        mock_res.stderr = ""
        mock_run.return_value = mock_res

        code, out = run_remote_ssh_command("uname -a")
        self.assertEqual(code, 0)
        self.assertEqual(out, "output text")

    def test_dns_local_cache_ttl(self):
        from utils.remote_ssh import get_cached_host_ip, set_cached_host_ip
        set_cached_host_ip("node.example.com", "1.1.1.1")
        # Within TTL
        self.assertEqual(get_cached_host_ip("node.example.com", max_age=10), "1.1.1.1")
        # Expired TTL
        self.assertEqual(get_cached_host_ip("node.example.com", max_age=-1), "")

    def test_invalidate_cached_host_ip(self):
        from utils.remote_ssh import get_cached_host_ip, invalidate_cached_host_ip, set_cached_host_ip
        set_cached_host_ip("node.example.com", "1.1.1.1")
        invalidate_cached_host_ip("node.example.com")
        self.assertEqual(get_cached_host_ip("node.example.com"), "")

    @patch("utils.remote_ssh.resolve_via_cloudflare_doh")
    def test_resolve_target_host_force_refresh(self, mock_doh):
        from utils.remote_ssh import get_cached_host_ip, resolve_target_host, set_cached_host_ip
        set_cached_host_ip("fresh.example.com", "10.0.0.1")
        mock_doh.return_value = "10.0.0.2"

        # Without force_refresh, returns cached
        self.assertEqual(resolve_target_host("fresh.example.com", force_refresh=False), "10.0.0.1")
        mock_doh.assert_not_called()

        # With force_refresh, calls resolver and updates cache
        self.assertEqual(resolve_target_host("fresh.example.com", force_refresh=True), "10.0.0.2")
        self.assertEqual(get_cached_host_ip("fresh.example.com"), "10.0.0.2")

    @patch("utils.network.call_boil_get_ip")
    def test_resolve_target_host_boil_mode(self, mock_boil_get):
        from config import config
        from utils.remote_ssh import resolve_target_host
        config["ip_change_provider"] = "boil"
        config["boil_api_token"] = "fake_token"
        mock_boil_get.return_value = "103.150.12.34"

        ip = resolve_target_host("dynamic.boil.net", force_refresh=True)
        self.assertEqual(ip, "103.150.12.34")
        mock_boil_get.assert_called_once()

    @patch("subprocess.run")
    @patch("utils.remote_ssh.resolve_target_host")
    def test_run_remote_ssh_command_self_healing(self, mock_resolve, mock_run):
        from config import config
        from utils.remote_ssh import run_remote_ssh_command
        config["remote_ssh_host"] = "dynamic.example.com"

        # 1st call: initial resolve -> old IP
        # 2nd call: force_refresh on failure -> new IP
        # 3rd call: initial resolve on retry -> new IP
        mock_resolve.side_effect = ["192.168.1.1", "192.168.1.2", "192.168.1.2"]

        # First subprocess run returns code 255 (SSH failure), second run returns code 0 (success)
        fail_res = MagicMock(returncode=255, stdout="", stderr="Connection refused")
        succ_res = MagicMock(returncode=0, stdout="success output", stderr="")
        mock_run.side_effect = [fail_res, succ_res]

        code, output = run_remote_ssh_command("uname -a")
        self.assertEqual(code, 0)
        self.assertEqual(output, "success output")
        self.assertEqual(mock_run.call_count, 2)


class TestStreamCheckDualStack(unittest.TestCase):
    def test_split_sections_and_summary_dual_stack(self):
        from handlers.stream_check import build_stream_summary, split_sections_by_ip_version
        sample_output = (
            " ** 正在测试IPv4解锁情况 \n"
            "--------------------------------\n"
            " ** 您的网络为: AS4760 HKTIMS-AP (218.103.206.0/24)\n"
            " Netflix: Yes (Region: HK)\n"
            " Disney+: Yes (Region: HK)\n"
            " YouTube Premium: Yes (Region: HK)\n"
            " ** 正在测试IPv6解锁情况 \n"
            "--------------------------------\n"
            " ** 您的网络为: AS4760 HKTIMS-AP (2404:c804::/32)\n"
            " Netflix: Yes (Region: HK)\n"
            " Disney+: Yes (Region: HK)\n"
            " YouTube Premium: Yes (Region: HK)\n"
            "本次测试已结束\n"
        )
        summary = build_stream_summary(0, sample_output, 18.5)
        self.assertIn("双栈", summary)
        self.assertIn("🌐 IPv4", summary)
        self.assertIn("218.103.206.0/24", summary)
        self.assertIn("🌐 IPv6", summary)
        self.assertIn("2404:c804::/32", summary)
        self.assertIn("✅ Netflix · HK", summary)

    def test_single_stack_v4_summary(self):
        from handlers.stream_check import build_stream_summary
        sample_output = (
            " ** 正在测试IPv4解锁情况 \n"
            " ** 您的网络为: AS12345 TestISP (1.2.3.4)\n"
            " Netflix: Yes (Region: US)\n"
        )
        summary = build_stream_summary(0, sample_output, 10.0)
        self.assertIn("单栈 IPv4", summary)
        self.assertIn("🌐 IPv4", summary)
        self.assertNotIn("🌐 IPv6", summary)

    def test_regional_block_results_not_swallowed(self):
        # Regression: regional (Hong Kong) services used to vanish from the
        # summary -- Now E/HOY TV/NBA TV were not in the parser whitelist, and
        # Viu.TV/MyTVSuper were deduped against global Viu.com/TVBAnywhere+.
        from handlers.stream_check import build_stream_summary
        sample_output = (
            " ** 正在测试IPv4解锁情况 \n"
            " ** 您的网络为: AS4760 HKTIMS-AP (218.103.206.0/24)\n"
            "============[ Multination ]============\n"
            "Netflix: Yes (Region: HK)\n"
            "TVBAnywhere+: Serviced by MyTvSuper (Region: HK)\n"
            "Viu.com: Yes (Region: HK)\n"
            "YouTube CDN: NCHKGA in Aalborg\n"
            "=======================================\n"
            "=============[ Hong Kong ]=============\n"
            "Now E: Failed (Unexpected Result: )\n"
            "Viu.TV: Yes\n"
            "MyTVSuper: Yes\n"
            "HBO Max: No\n"
            "HOY TV: Yes\n"
            "Bahamut Anime: Yes (Region: HK/MO)\n"
            "NBA TV: Yes\n"
            "=======================================\n"
            " ** 正在测试IPv6解锁情况 \n"
            " ** 您的网络为: AS4760 HKTIMS-AP (2404:c804::/32)\n"
            "============[ Multination ]============\n"
            "Netflix: Yes (Region: HK)\n"
            "=======================================\n"
            "=============[ Hong Kong ]=============\n"
            "HBO Max: No\n"
            "HOY TV: Yes\n"
            "jq: parse error: Invalid numeric literal at line 1, column 10\n"
            "=======================================\n"
        )
        summary = build_stream_summary(0, sample_output, 13.0)
        self.assertIn("🌍 跨国平台", summary)
        self.assertIn("🇭🇰 香港平台", summary)
        for expected in (
            "✅ Viu.com · HK",
            "✅ Viu.TV",
            "✅ MyTVSuper",
            "✅ HOY TV",
            "✅ Bahamut Anime · HK/MO",
            "✅ NBA TV",
        ):
            self.assertIn(expected, summary)
        # Upstream mis-parses the GGC node nchkga-as as Aalborg; real code HKG.
        self.assertIn("🔹 YouTube CDN · HKG", summary)
        self.assertNotIn("Aalborg", summary)
        # Now E shut down in 2025; its always-Failed line is hidden.
        self.assertNotIn("Now E", summary)
        # Not-offered services (❌) are hidden and not counted.
        self.assertNotIn("HBO Max", summary)
        self.assertNotIn("❌", summary)
        # Upstream stderr noise must not leak into the summary.
        self.assertNotIn("jq", summary)
        self.assertNotIn("parse error", summary)
        # Regional block comes after the global block within IPv4.
        self.assertLess(summary.index("🌍 跨国平台"), summary.index("🇭🇰 香港平台"))

    def test_parse_country_code_from_response(self):
        from handlers.stream_check import parse_country_code_from_response
        jsonp_sample = 'getgeoip({"region":"Kwai Tsing District","country":"Hong Kong","country_code":"HK","ip":"2403:18c0:5:301::1"});\n'
        self.assertEqual(parse_country_code_from_response(jsonp_sample), "HK")

        pure_json = '{"country_code": "jp", "country": "Japan"}'
        self.assertEqual(parse_country_code_from_response(pure_json), "JP")

        self.assertIsNone(parse_country_code_from_response(""))
        self.assertIsNone(parse_country_code_from_response("<html>502 Bad Gateway</html>"))
        self.assertIsNone(parse_country_code_from_response('{"error": "rate limited"}'))

    def test_country_to_region_input_mapping(self):
        from handlers.stream_check import COUNTRY_TO_REGION_INPUT
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("TW"), "1")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("HK"), "2")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("MO"), "2")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("JP"), "3")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("US"), "4")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("CA"), "4")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("BR"), "5")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("GB"), "6")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("DE"), "6")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("AU"), "7")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("KR"), "8")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("SG"), "9")
        self.assertEqual(COUNTRY_TO_REGION_INPUT.get("ZA"), "11")

    def test_detect_ip_country_code_local(self):
        from handlers.stream_check import detect_ip_country_code
        with patch("requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.ok = True
            mock_resp.text = 'getgeoip({"country_code":"US"});'
            mock_get.return_value = mock_resp

            code = detect_ip_country_code(server_config={"remote_ssh_enabled": False})
            self.assertEqual(code, "US")

    def test_detect_ip_country_code_remote_ssh(self):
        from handlers.stream_check import detect_ip_country_code
        with patch("utils.remote_ssh.is_remote_ssh_enabled", return_value=True), \
             patch("utils.remote_ssh.run_remote_ssh_command", return_value=(0, 'getgeoip({"country_code":"HK"});\n')):
            code = detect_ip_country_code(server_config={"remote_ssh_enabled": True})
            self.assertEqual(code, "HK")

    def test_stream_check_handler_auto_detect_flow(self):
        from handlers.stream_check import stream_check_handler
        update = MagicMock()
        update.effective_user.id = 6256565801
        msg = AsyncMock()
        update.message = msg
        update.callback_query = None

        context = MagicMock()
        context.args = []  # No args -> trigger auto detect

        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)), \
             patch("handlers.stream_check.resolve_target_server", new=AsyncMock(return_value=({"id": "srv1", "name": "香港节点", "remote_ssh_enabled": False}, False, False))), \
             patch("handlers.stream_check.detect_ip_country_code", return_value="JP"), \
             patch("handlers.stream_check.run_stream_command", return_value=(0, "Netflix: Yes (Region: JP)", 12.0)) as mock_run:

            asyncio.run(stream_check_handler(update, context))

            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][1], "3")
            self.assertTrue(any("自动识别: JP" in call.args[0] for call in msg.reply_text.call_args_list))

    def test_stream_check_handler_manual_arg_overrides(self):
        from handlers.stream_check import stream_check_handler
        update = MagicMock()
        update.effective_user.id = 6256565801
        msg = AsyncMock()
        update.message = msg
        update.callback_query = None

        context = MagicMock()
        context.args = ["1"]  # User manually passed 1 (Taiwan)

        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)), \
             patch("handlers.stream_check.resolve_target_server", new=AsyncMock(return_value=({"id": "srv1", "name": "香港节点", "remote_ssh_enabled": False}, False, False))), \
             patch("handlers.stream_check.detect_ip_country_code") as mock_detect, \
             patch("handlers.stream_check.run_stream_command", return_value=(0, "Netflix: Yes (Region: TW)", 10.0)) as mock_run:

            asyncio.run(stream_check_handler(update, context))

            mock_detect.assert_not_called()
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][1], "1")

    def test_stream_check_caching_and_timeout_fallback(self):
        from handlers.stream_check import (
            get_cached_country_code,
            set_cached_country_code,
            stream_check_handler,
        )
        set_cached_country_code("srv_test_cache", "HK")
        self.assertEqual(get_cached_country_code("srv_test_cache"), "HK")

        update = MagicMock()
        update.effective_user.id = 6256565801
        msg = AsyncMock()
        update.message = msg
        update.callback_query = None

        context = MagicMock()
        context.args = []

        # Simulate API detection timeout (detect_ip_country_code returns None)
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)), \
             patch("handlers.stream_check.resolve_target_server", new=AsyncMock(return_value=({"id": "srv_test_cache", "name": "香港节点", "remote_ssh_enabled": False}, False, False))), \
             patch("handlers.stream_check.detect_ip_country_code", return_value=None), \
             patch("handlers.stream_check.run_stream_command", return_value=(0, "Netflix: Yes (Region: HK)", 12.0)) as mock_run:

            asyncio.run(stream_check_handler(update, context))

            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][1], "2")
            self.assertTrue(any("使用缓存: HK" in call.args[0] for call in msg.reply_text.call_args_list))

    def test_stream_check_manual_mode_no_detect(self):
        from handlers.stream_check import stream_check_handler
        update = MagicMock()
        update.effective_user.id = 6256565801
        msg = AsyncMock()
        update.message = msg
        update.callback_query = None

        context = MagicMock()
        context.args = []

        # stream_check_auto_detect is False
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)), \
             patch("handlers.stream_check.resolve_target_server", new=AsyncMock(return_value=({"id": "srv_manual", "name": "手动节点", "stream_check_auto_detect": False, "stream_check_input": "4", "remote_ssh_enabled": False}, False, False))), \
             patch("handlers.stream_check.detect_ip_country_code") as mock_detect, \
             patch("handlers.stream_check.run_stream_command", return_value=(0, "Netflix: Yes (Region: US)", 10.0)) as mock_run:

            asyncio.run(stream_check_handler(update, context))

            mock_detect.assert_not_called()
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][1], "4")
            self.assertTrue(any("管理员固定设定" in call.args[0] for call in msg.reply_text.call_args_list))

    def test_validate_and_normalize_region(self):
        from handlers.stream_check import validate_and_normalize_region
        # Valid cases
        self.assertEqual(validate_and_normalize_region("auto"), (True, "auto", None))
        self.assertEqual(validate_and_normalize_region("API"), (True, "auto", None))
        self.assertEqual(validate_and_normalize_region("2"), (True, "2", None))
        self.assertEqual(validate_and_normalize_region("0"), (True, "0", None))
        self.assertEqual(validate_and_normalize_region("99"), (True, "99", None))
        self.assertEqual(validate_and_normalize_region("HK"), (True, "2", None))
        self.assertEqual(validate_and_normalize_region("jp"), (True, "3", None))
        self.assertEqual(validate_and_normalize_region("US"), (True, "4", None))
        self.assertEqual(validate_and_normalize_region("tw"), (True, "1", None))

        # Invalid cases
        ok, norm, err = validate_and_normalize_region("")
        self.assertFalse(ok)
        ok, norm, err = validate_and_normalize_region("999")
        self.assertFalse(ok)
        ok, norm, err = validate_and_normalize_region("invalid_xyz")
        self.assertFalse(ok)
        self.assertIn("无效的位置参数", err)

    def test_apply_stream_region_setting_mutual_exclusivity(self):
        from config import config
        from handlers.stream_check import apply_stream_region_setting
        # Fix region to 3 (JP) -> auto_detect must become False (mutually exclusive)
        msg = apply_stream_region_setting("3")
        self.assertFalse(config["stream_check_auto_detect"])
        self.assertEqual(config["stream_check_input"], "3")
        self.assertIn("互斥机制生效", msg)

        # Restore auto -> auto_detect must become True
        msg2 = apply_stream_region_setting("auto")
        self.assertTrue(config["stream_check_auto_detect"])
        self.assertIn("API 自动探测模式", msg2)

    def test_stream_check_interactive_selection_user_clicks(self):
        from handlers.stream_check import _PENDING_STREAM_SELECTIONS, stream_check_handler, stream_select_callback
        update = MagicMock()
        update.effective_user.id = 6256565801
        msg = AsyncMock()
        prompt_msg = AsyncMock()
        msg.reply_text = AsyncMock(return_value=prompt_msg)
        update.message = msg
        update.callback_query = None

        context = MagicMock()
        context.args = []

        async def simulate_user_click():
            await asyncio.sleep(0.05)
            token = list(_PENDING_STREAM_SELECTIONS.keys())[0]
            cb_update = MagicMock()
            query = AsyncMock()
            query.data = f"stream_sel:srv_interactive:{token}:1"
            cb_update.callback_query = query
            await stream_select_callback(cb_update, context)

        # Neither API nor cache available -> triggers prompt
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)), \
             patch("handlers.stream_check.resolve_target_server", new=AsyncMock(return_value=({"id": "srv_interactive", "name": "待测节点", "stream_check_auto_detect": True, "remote_ssh_enabled": False}, False, False))), \
             patch("handlers.stream_check.detect_ip_country_code", return_value=None), \
             patch("handlers.stream_check.get_cached_country_code", return_value=None), \
             patch("handlers.stream_check.run_stream_command", return_value=(0, "Netflix: Yes (Region: TW)", 12.0)) as mock_run:

            async def run_flow():
                click_task = asyncio.create_task(simulate_user_click())
                await stream_check_handler(update, context)
                await click_task

            asyncio.run(run_flow())

            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][1], "1")
            prompt_msg.edit_text.assert_called_once()

    def test_stream_check_interactive_selection_timeout_fallback_to_plan2(self):
        from handlers.stream_check import stream_check_handler
        update = MagicMock()
        update.effective_user.id = 6256565801
        msg = AsyncMock()
        prompt_msg = AsyncMock()
        msg.reply_text = AsyncMock(return_value=prompt_msg)
        update.message = msg
        update.callback_query = None

        context = MagicMock()
        context.args = []

        async def fake_wait_for(fut, timeout):
            if asyncio.iscoroutine(fut):
                fut.close()
            raise asyncio.TimeoutError()

        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)), \
             patch("handlers.stream_check.resolve_target_server", new=AsyncMock(return_value=({"id": "srv_timeout", "name": "超时节点", "stream_check_auto_detect": True, "remote_ssh_enabled": False}, False, False))), \
             patch("handlers.stream_check.detect_ip_country_code", return_value=None), \
             patch("handlers.stream_check.get_cached_country_code", return_value=None), \
             patch("asyncio.wait_for", side_effect=fake_wait_for), \
             patch("handlers.stream_check.run_stream_command", return_value=(0, "Netflix: Yes", 12.0)) as mock_run:

            asyncio.run(stream_check_handler(update, context))

            prompt_msg.delete.assert_called_once()
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][1], "0")
            self.assertTrue(any("选择超时未作答，自动按通用方案执行" in call.args[0] for call in msg.reply_text.call_args_list))

    def test_set_stream_region_handler_and_callback(self):
        from handlers.stream_check import set_stream_region_callback, set_stream_region_handler
        update = MagicMock()
        msg = AsyncMock()
        update.message = msg
        update.callback_query = None

        # 1. Admin sends command with arg /set_stream_region JP
        context = MagicMock()
        context.args = ["JP"]
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)):
            asyncio.run(set_stream_region_handler(update, context))
            msg.reply_text.assert_called_once()
            self.assertIn("互斥机制生效", msg.reply_text.call_args[0][0])

        # 2. Admin sends command without args -> shows keyboard
        context.args = []
        msg.reset_mock()
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)):
            asyncio.run(set_stream_region_handler(update, context))
            msg.reply_text.assert_called_once()
            self.assertIn("流媒体检测区域设置", msg.reply_text.call_args[0][0])
            self.assertIsNotNone(msg.reply_text.call_args[1].get("reply_markup"))

        # 3. Callback query click: set_stream_reg:auto
        cb_update = MagicMock()
        query = AsyncMock()
        query.data = "set_stream_reg:auto"
        cb_update.callback_query = query
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=True)):
            asyncio.run(set_stream_region_callback(cb_update, context))
            query.edit_message_text.assert_called_once()
            self.assertIn("API 自动探测模式", query.edit_message_text.call_args[0][0])


class TestPingDualStack(unittest.TestCase):
    def test_parse_ping_params_defaults(self):
        from handlers.ping import parse_ping_params
        target, count, ip_version, warning = parse_ping_params([])
        self.assertEqual(target, "1.1.1.1")
        self.assertEqual(count, 10)
        self.assertEqual(ip_version, 4)
        self.assertEqual(warning, "")

    def test_parse_ping_params_v6_flag(self):
        from handlers.ping import parse_ping_params
        target, count, ip_version, warning = parse_ping_params(["-6"])
        self.assertEqual(target, "2606:4700:4700::1111")
        self.assertEqual(count, 10)
        self.assertEqual(ip_version, 6)

        target, count, ip_version, warning = parse_ping_params(["-6", "2400:3200::1"])
        self.assertEqual(target, "2400:3200::1")
        self.assertEqual(ip_version, 6)

    def test_parse_ping_params_auto_detect_colon(self):
        from handlers.ping import parse_ping_params
        target, count, ip_version, warning = parse_ping_params(["2001:4860:4860::8888"])
        self.assertEqual(target, "2001:4860:4860::8888")
        self.assertEqual(ip_version, 6)

    def test_parse_ping_params_count_and_custom(self):
        from handlers.ping import parse_ping_params
        target, count, ip_version, warning = parse_ping_params(["-c", "5", "-6", "2400:3200::1"])
        self.assertEqual(target, "2400:3200::1")
        self.assertEqual(count, 5)
        self.assertEqual(ip_version, 6)

        # Count clamp
        target, count, ip_version, warning = parse_ping_params(["-c", "150"])
        self.assertEqual(count, 100)
        self.assertIn("最大值 100", warning)

    def test_format_ping_result_linux(self):
        from handlers.ping import format_ping_result
        sample_output = (
            "PING 2606:4700:4700::1111 (2606:4700:4700::1111) 56 data bytes\n"
            "64 bytes from 2606:4700:4700::1111: icmp_seq=1 ttl=58 time=3.46 ms\n"
            "--- 2606:4700:4700::1111 ping statistics ---\n"
            "3 packets transmitted, 3 received, 0% packet loss, time 2003ms\n"
            "rtt min/avg/max/mdev = 3.459/3.733/4.185/0.321 ms\n"
        )
        msg = format_ping_result("2606:4700:4700::1111", 6, sample_output)
        self.assertIn("Ping 结果 (2606:4700:4700::1111 [IPv6])", msg)
        self.assertIn("发送: 3", msg)
        self.assertIn("接收: 3", msg)
        self.assertIn("丢包率: 0%", msg)
        self.assertIn("平均: 3.733 ms", msg)

    def test_format_ping_result_fallback_unreachable(self):
        from handlers.ping import format_ping_result
        err_output = "ping: connect: Network is unreachable"
        msg = format_ping_result("2606:4700:4700::1111", 6, err_output)
        self.assertEqual(msg, "ping: connect: Network is unreachable")


class TestSpeedtestFormatting(unittest.TestCase):
    def test_format_speedtest_result_ipv6(self):
        from handlers.speedtest import format_speedtest_result
        data = {
            "server": {"name": "Misaka", "location": "Hong Kong", "country": "Hong Kong"},
            "download": {"bandwidth": 50000000},
            "upload": {"bandwidth": 25000000},
            "ping": {"latency": 4.5},
            "result": {"url": "https://speedtest.net/result/123"},
            "interface": {"externalIp": "2001:db8::1"},
        }
        res = format_speedtest_result(data)
        self.assertIn("客户端出口: 2001:db8::1 (IPv6)", res)
        self.assertIn("400.00 Mbps", res)
        self.assertIn("200.00 Mbps", res)
        self.assertIn("4.50 ms", res)
        self.assertIn("https://speedtest.net/result/123", res)

    def test_format_speedtest_result_ipv4(self):
        from handlers.speedtest import format_speedtest_result
        data = {
            "server": {"name": "STC", "location": "Hong Kong", "country": "Hong Kong"},
            "download": {"bandwidth": 12500000},
            "upload": {"bandwidth": 12500000},
            "ping": {"latency": 2.1},
            "result": {"url": "https://speedtest.net/result/456"},
            "interface": {"externalIp": "198.51.100.1"},
        }
        res = format_speedtest_result(data)
        self.assertIn("客户端出口: 198.51.100.1 (IPv4)", res)
        self.assertIn("100.00 Mbps", res)
        self.assertIn("100.00 Mbps", res)

    def test_format_speedtest_result_missing_interface(self):
        from handlers.speedtest import format_speedtest_result
        data = {}
        res = format_speedtest_result(data)
        self.assertIn("测速结果:", res)
        self.assertNotIn("客户端出口:", res)
        self.assertIn("0.00 Mbps", res)


class TestMainlandDomesticProbe(unittest.TestCase):
    def test_resolve_mainland_target(self):
        from utils.network import resolve_mainland_target
        v4, v6 = resolve_mainland_target()
        self.assertTrue(bool(v4))
        self.assertTrue(bool(v6))
        self.assertIn(".", v4)
        self.assertIn(":", v6)

    def test_probe_domestic_http_retry_success(self):
        from utils.network import probe_domestic_http
        mock_ssh = MagicMock()
        # 1st attempt fails, 2nd attempt succeeds with HTTP 200 and 150ms latency
        mock_ssh.side_effect = [
            (1, ""),
            (0, "200|0.150234"),
        ]
        ok, desc, ms = probe_domestic_http("198.51.100.1", 4, retries=3, timeout=2, run_ssh_fn=mock_ssh)
        self.assertTrue(ok)
        self.assertEqual(ms, 150)
        self.assertIn("正常 (HTTP 200, 握手 150ms)", desc)
        self.assertEqual(mock_ssh.call_count, 2)

    def test_probe_domestic_http_all_failed(self):
        from utils.network import probe_domestic_http
        mock_ssh = MagicMock()
        mock_ssh.return_value = (1, "")
        ok, desc, ms = probe_domestic_http("198.51.100.1", 4, retries=3, timeout=1, run_ssh_fn=mock_ssh)
        self.assertFalse(ok)
        self.assertEqual(ms, 0)
        self.assertIn("重试3次均失败", desc)
        self.assertEqual(mock_ssh.call_count, 3)

    def test_probe_domestic_http_v6(self):
        from utils.network import probe_domestic_http
        mock_ssh = MagicMock()
        mock_ssh.return_value = (0, "200|0.280123")
        ok, desc, ms = probe_domestic_http("2001:db8::1", 6, retries=2, timeout=2, run_ssh_fn=mock_ssh)
        self.assertTrue(ok)
        self.assertEqual(ms, 280)
        self.assertIn("正常 (HTTP 200, 握手 280ms)", desc)



class TestMultiServerManagement(unittest.TestCase):
    def test_single_server_backward_compatibility(self):
        from config import get_server_config, get_servers, is_multi_server_mode

        cfg = {
            "telegram_bot_token": "token123",
            "telegram_chat_id": "111,222",
            "ip_change_provider": "generic",
            "ip_change_api": "https://example.com/change",
        }
        self.assertFalse(is_multi_server_mode(cfg))
        servers = get_servers(cfg)
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]["id"], "default")
        self.assertEqual(servers[0]["name"], "默认服务器")
        self.assertEqual(servers[0]["ip_change_provider"], "generic")
        self.assertEqual(servers[0]["ip_change_api"], "https://example.com/change")

        # get_server_config
        self.assertIsNotNone(get_server_config("default", cfg))
        self.assertIsNone(get_server_config("other", cfg))

    def test_multi_server_configuration_and_overrides(self):
        from config import get_server_config, get_servers, is_multi_server_mode

        cfg = {
            "telegram_bot_token": "token123",
            "telegram_chat_id": "111",
            "ip_change_provider": "generic",
            "auto_change_enabled": True,
            "servers": [
                {
                    "id": "hkt",
                    "name": "香港 HKT 家宽",
                    "ip_change_provider": "generic",
                    "ip_change_api": "http://192.168.1.100/change",
                    "remote_ssh_enabled": True,
                    "remote_ssh_host": "192.168.1.100",
                    "auto_change_time": "03:30",
                },
                {
                    "id": "tokyo_boil",
                    "name": "东京 Boil 住宅",
                    "ip_change_provider": "boil",
                    "boil_api_token": "tokyo_token",
                    "auto_change_enabled": False,
                },
            ],
        }
        self.assertTrue(is_multi_server_mode(cfg))
        servers = get_servers(cfg)
        self.assertEqual(len(servers), 2)

        s1 = servers[0]
        self.assertEqual(s1["id"], "hkt")
        self.assertEqual(s1["name"], "香港 HKT 家宽")
        self.assertEqual(s1["ip_change_api"], "http://192.168.1.100/change")
        self.assertTrue(s1["remote_ssh_enabled"])
        self.assertEqual(s1["auto_change_time"], "03:30")
        self.assertEqual(s1["telegram_bot_token"], "token123")  # Inherited from root

        s2 = servers[1]
        self.assertEqual(s2["id"], "tokyo_boil")
        self.assertEqual(s2["name"], "东京 Boil 住宅")
        self.assertEqual(s2["ip_change_provider"], "boil")
        self.assertEqual(s2["boil_api_token"], "tokyo_token")
        self.assertFalse(s2["auto_change_enabled"])  # Override
        self.assertFalse(s2.get("remote_ssh_enabled", False))

        # Lookup by id (case-insensitive)
        self.assertEqual(get_server_config("HKT", cfg)["id"], "hkt")
        self.assertEqual(get_server_config("tokyo_boil", cfg)["id"], "tokyo_boil")
        self.assertIsNone(get_server_config("unknown", cfg))

    def test_state_partitioning_per_server(self):
        import tempfile
        from utils.state import (
            get_all_pending_notifications,
            get_user_selected_server,
            load_server_state,
            mark_notification_sent,
            mark_sending_notify,
            save_server_state,
            set_user_selected_server,
            update_server_change_state,
        )

        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".json") as f:
            temp_state_path = f.name

        from config import config
        orig_state_file = config.get("state_file")
        config["state_file"] = temp_state_path

        try:
            # 1. Test isolated state saves
            save_server_state("srv1", {"custom_prop": 100})
            save_server_state("srv2", {"custom_prop": 200})

            s1 = load_server_state("srv1")
            s2 = load_server_state("srv2")
            self.assertEqual(s1.get("custom_prop"), 100)
            self.assertEqual(s2.get("custom_prop"), 200)

            # 2. Test update_server_change_state
            update_server_change_state(
                server_id="srv1",
                success=True,
                status="成功",
                old_ip="1.1.1.1",
                new_ip="1.1.1.2",
            )
            s1_after = load_server_state("srv1")
            s2_after = load_server_state("srv2")
            self.assertEqual(s1_after.get("last_new_ip"), "1.1.1.2")
            self.assertEqual(s2_after.get("last_new_ip"), "")

            # 3. Test pending notification across servers
            mark_sending_notify(False, server_id="srv1")
            save_server_state("srv1", {"pending_notify": True, "last_message": "Msg srv1"})
            save_server_state("srv2", {"pending_notify": True, "last_message": "Msg srv2"})

            pending_all = get_all_pending_notifications()
            p_sids = {sid for sid, _ in pending_all}
            self.assertIn("srv1", p_sids)
            self.assertIn("srv2", p_sids)

            # Mark one sent
            mark_notification_sent(server_id="srv1")
            pending_after = get_all_pending_notifications()
            p_sids_after = {sid for sid, _ in pending_after}
            self.assertNotIn("srv1", p_sids_after)
            self.assertIn("srv2", p_sids_after)

            # 4. User server selection
            set_user_selected_server(999888, "srv2")
            self.assertEqual(get_user_selected_server(999888), "srv2")
            self.assertIsNone(get_user_selected_server(111111))
        finally:
            config["state_file"] = orig_state_file
            if os.path.exists(temp_state_path):
                os.remove(temp_state_path)

    def test_per_server_change_lock_isolation(self):
        from services.ip_change_service import get_server_change_lock

        lock1 = get_server_change_lock("node_1")
        lock2 = get_server_change_lock("node_2")
        lock1_again = get_server_change_lock("node_1")

        self.assertIsNot(lock1, lock2)
        self.assertIs(lock1, lock1_again)


class TestIPChangeServiceMultiServer(unittest.IsolatedAsyncioTestCase):
    @patch("services.ip_change_service.get_last_change_time", return_value=0)
    @patch("services.ip_change_service.get_active_public_ipv4")
    @patch("services.ip_change_service._update_dns_safely", return_value="DNS 更新成功")
    @patch("services.ip_change_service.get_current_ip", return_value="10.0.0.1")
    @patch("requests.get")
    async def test_perform_ip_change_with_server_config(
        self,
        mock_requests_get,
        mock_get_ip,
        mock_update_dns,
        mock_get_active_ip,
        mock_last_time,
    ):
        from services.ip_change_service import perform_ip_change

        server_cfg = {
            "id": "tokyo_vps",
            "name": "东京 VPS 节点",
            "ip_change_provider": "generic",
            "ip_change_api": "https://example.com/tokyo/change",
            "ip_change_interval": 1,
            "ip_change_poll_delay": 0,
            "dns_update_enabled": True,
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "ok"
        mock_requests_get.return_value = mock_resp
        mock_get_active_ip.side_effect = ["10.0.0.1", "10.0.0.2"]

        result = await perform_ip_change(trigger="manual", server_config=server_cfg)

        self.assertTrue(result.success)
        self.assertEqual(result.server_id, "tokyo_vps")
        self.assertEqual(result.server_name, "东京 VPS 节点")
        self.assertEqual(result.new_ip, "10.0.0.2")
        self.assertEqual(result.old_ip, "10.0.0.1")
        mock_requests_get.assert_called_once_with("https://example.com/tokyo/change", timeout=60)


class TestServerSelection(unittest.IsolatedAsyncioTestCase):
    @patch("config.config", {
        "servers": [
            {"id": "hkt", "name": "香港 HKT"},
            {"id": "tokyo", "name": "东京"},
        ]
    })
    async def test_resolve_target_server_by_arg(self):
        from handlers.server_selection import resolve_target_server

        update = MagicMock()
        update.effective_user.id = 12345
        context = MagicMock()
        context.args = ["hkt"]

        cfg, is_all, prompt = await resolve_target_server(update, context, "check", allow_all=True)
        self.assertFalse(prompt)
        self.assertFalse(is_all)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["id"], "hkt")
        self.assertEqual(context.args, [])  # Arg consumed

    @patch("config.config", {
        "servers": [
            {"id": "hkt", "name": "香港 HKT"},
            {"id": "tokyo", "name": "东京"},
        ]
    })
    async def test_resolve_target_server_all(self):
        from handlers.server_selection import resolve_target_server

        update = MagicMock()
        update.effective_user.id = 12345
        context = MagicMock()
        context.args = ["all"]

        cfg, is_all, prompt = await resolve_target_server(update, context, "change", allow_all=True)
        self.assertFalse(prompt)
        self.assertTrue(is_all)
        self.assertIsNone(cfg)

    @patch("config.config", {
        "servers": [
            {"id": "hkt", "name": "香港 HKT"},
            {"id": "tokyo", "name": "东京"},
        ]
    })
    async def test_resolve_target_server_prompt_when_none(self):
        from handlers.server_selection import resolve_target_server
        from utils.state import set_user_selected_server

        update = MagicMock()
        update.effective_user.id = 777888
        update.message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = []

        cfg, is_all, prompt = await resolve_target_server(update, context, "ping", allow_all=False)
        self.assertTrue(prompt)
        self.assertFalse(is_all)
        self.assertIsNone(cfg)
        update.message.reply_text.assert_called_once()

    @patch("config.config", {
        "ip_change_provider": "generic",
        "ip_change_api": "https://example.com/change",
    })
    async def test_resolve_target_server_single_server_no_prompt(self):
        from handlers.server_selection import resolve_target_server

        update = MagicMock()
        update.effective_user.id = 12345
        update.message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = []

        cfg, is_all, prompt = await resolve_target_server(update, context, "check", allow_all=True)
        self.assertFalse(prompt)
        self.assertFalse(is_all)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["id"], "default")
        update.message.reply_text.assert_not_called()


class TestBugFixesAndEdgeCases(unittest.IsolatedAsyncioTestCase):
    def test_state_concurrency(self):
        import concurrent.futures
        from utils.state import update_server_state_keys, load_server_state

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            temp_state_file = f.name

        try:
            with patch.dict(os.environ, {"VPS_IP_BOT_STATE_FILE": temp_state_file}):
                def worker(idx):
                    sid = f"node_{idx % 3}"
                    update_server_state_keys(sid, {"counter": idx, "worker": True})

                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                    futures = [executor.submit(worker, i) for i in range(30)]
                    for fut in concurrent.futures.as_completed(futures):
                        fut.result()

                for i in range(3):
                    data = load_server_state(f"node_{i}")
                    self.assertTrue(data.get("worker"))
        finally:
            if os.path.exists(temp_state_file):
                os.unlink(temp_state_file)

    def test_remote_ssh_host_validation(self):
        from utils.remote_ssh import run_remote_ssh_command, build_ssh_command_prefix

        # Empty host raises ValueError
        with self.assertRaises(ValueError):
            run_remote_ssh_command("echo 1", server_config={"remote_ssh_host": ""})

        # BatchMode in build_ssh_command_prefix
        prefix = build_ssh_command_prefix({
            "host": "192.168.1.1",
            "port": 22,
            "user": "root",
            "key_path": "",
            "password": "",
        })
        self.assertIn("BatchMode=yes", prefix)

    def test_persist_config_value_preserves_nested_servers(self):
        from bot import persist_config_value
        import config

        sample_yaml = (
            "ip_change_provider: generic\n"
            "servers:\n"
            "  - id: hkt\n"
            "    ip_change_provider: fachost\n"
            "  - id: tokyo\n"
            "    ip_change_provider: boil\n"
        )
        with tempfile.NamedTemporaryFile("w+", suffix=".yaml", delete=False, encoding="utf-8") as f:
            f.write(sample_yaml)
            tmp_cfg_path = f.name

        try:
            with patch.dict(config.config, {"_loaded_from": tmp_cfg_path}):
                persist_config_value("ip_change_provider", "boil")
                with open(tmp_cfg_path, "r", encoding="utf-8") as rf:
                    content = rf.read()
                # Top level must be updated
                self.assertTrue(content.startswith('ip_change_provider: "boil"\n'))
                # Indented server provider must NOT be changed to boil
                self.assertIn("  - id: hkt\n    ip_change_provider: fachost", content)
        finally:
            if os.path.exists(tmp_cfg_path):
                os.unlink(tmp_cfg_path)

    async def test_ip_quality_callback_support(self):
        from handlers.ip_quality import ip_quality_handler

        update = MagicMock()
        update.message = None
        mock_msg = AsyncMock()
        update.callback_query = MagicMock()
        update.callback_query.message = mock_msg
        context = MagicMock()
        context.args = []

        with patch("handlers.ip_quality.check_user_permission", return_value=True), \
             patch("handlers.ip_quality.resolve_target_server", return_value=({"id": "default"}, False, False)), \
             patch("handlers.ip_quality.run_quality_command", return_value=(0, "No SVG here")):
            await ip_quality_handler(update, context)
            mock_msg.reply_text.assert_called()

    async def test_single_server_locked_message(self):
        from services.ip_change_service import get_server_change_lock, perform_ip_change
        lock = get_server_change_lock("default")
        await lock.acquire()
        try:
            with patch("services.ip_change_service.is_multi_server_mode", return_value=False):
                res = await perform_ip_change(trigger="manual")
                self.assertFalse(res.success)
                self.assertEqual(res.status, "LOCKED")
                self.assertEqual(res.message, "正在执行换IP任务，请勿重复发起")
                self.assertNotIn("[default]", res.message)
        finally:
            lock.release()


class TestUserCacheAndUsernameAdmin(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from config import config
        self._orig_config = config.copy()
        from utils.user_cache import _reset_cache_for_testing
        _reset_cache_for_testing()

    def tearDown(self):
        from config import config
        config.clear()
        config.update(self._orig_config)
        from utils.user_cache import _reset_cache_for_testing
        _reset_cache_for_testing()

    def test_clean_username(self):
        from utils.user_cache import clean_username
        self.assertEqual(clean_username("@alice"), "alice")
        self.assertEqual(clean_username("alice"), "alice")
        self.assertEqual(clean_username("https://t.me/Alice_123"), "alice_123")
        self.assertEqual(clean_username("http://t.me/Alice_123/"), "alice_123")
        self.assertEqual(clean_username("t.me/Alice_123?start=1"), "alice_123")
        self.assertEqual(clean_username("tg://resolve?domain=Alice_123"), "alice_123")
        self.assertEqual(clean_username("telegram.me/alice"), "alice")
        # Invalid
        self.assertEqual(clean_username(""), "")
        self.assertEqual(clean_username("@a"), "")
        self.assertEqual(clean_username("bad-user-name"), "")

    @patch("utils.user_cache.save_state")
    @patch("utils.user_cache.load_state")
    def test_record_and_find_user(self, mock_load, mock_save):
        from utils.user_cache import (
            find_user_id_by_username,
            format_user_with_id,
            get_known_user,
            record_known_user,
        )
        mock_load.return_value = {"known_users": {}}

        record_known_user(12345678, "Alice_Bot", "Alice Smith")
        mock_save.assert_called_once()

        self.assertEqual(find_user_id_by_username("alice_bot"), "12345678")
        self.assertEqual(find_user_id_by_username("@alice_bot"), "12345678")
        self.assertEqual(find_user_id_by_username("https://t.me/Alice_Bot"), "12345678")
        self.assertIsNone(find_user_id_by_username("bob"))

        info = get_known_user("12345678")
        self.assertIsNotNone(info)
        self.assertEqual(info["u"], "alice_bot")
        self.assertEqual(info["n"], "Alice Smith")

        self.assertEqual(format_user_with_id("12345678"), "`12345678` (@alice\\_bot)")
        self.assertEqual(format_user_with_id("12345678", escape_markdown=False), "`12345678` (@alice_bot)")
        self.assertEqual(format_user_with_id("88888888"), "`88888888`")

    @patch("utils.user_cache.save_state")
    @patch("utils.user_cache.load_state")
    def test_parse_and_resolve_user_id(self, mock_load, mock_save):
        from utils.user_cache import parse_and_resolve_user_id, record_known_user
        mock_load.return_value = {"known_users": {}}
        record_known_user("123456", "my_admin", "Admin User")

        # 1. Pure digits
        uid, uname, err = parse_and_resolve_user_id("987654321")
        self.assertEqual(uid, "987654321")
        self.assertIsNone(err)

        # 2. Known username
        uid, uname, err = parse_and_resolve_user_id("@my_admin")
        self.assertEqual(uid, "123456")
        self.assertEqual(uname, "my_admin")
        self.assertIsNone(err)

        # 3. Known t.me link
        uid, uname, err = parse_and_resolve_user_id("t.me/my_admin")
        self.assertEqual(uid, "123456")
        self.assertEqual(uname, "my_admin")
        self.assertIsNone(err)

        # 4. Unknown username
        uid, uname, err = parse_and_resolve_user_id("@stranger_person")
        self.assertIsNone(uid)
        self.assertEqual(uname, "stranger_person")
        self.assertIn("未在机器人本地记录中找到用户 @stranger_person", err)
        self.assertIn("/start", err)

        # 5. Invalid input
        uid, uname, err = parse_and_resolve_user_id("invalid!input#")
        self.assertIsNone(uid)
        self.assertIn("输入格式无效", err)

    def test_extract_user_from_forward(self):
        from utils.user_cache import extract_user_from_forward

        # 1. Modern API 7.0+ (forward_origin with user)
        msg_modern = MagicMock()
        msg_modern.forward_origin = MagicMock()
        msg_modern.forward_origin.type = "user"
        msg_modern.forward_origin.sender_user.id = 556677
        msg_modern.forward_origin.sender_user.username = "sender_uname"
        msg_modern.forward_origin.sender_user.full_name = "Sender Name"

        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            uid, uname, err = extract_user_from_forward(msg_modern)
            self.assertEqual(uid, "556677")
            self.assertEqual(uname, "sender_uname")
            self.assertIsNone(err)

        # 2. Modern API 7.0+ (hidden_user)
        msg_hidden = MagicMock()
        msg_hidden.forward_origin = MagicMock()
        msg_hidden.forward_origin.type = "hidden_user"
        uid, uname, err = extract_user_from_forward(msg_hidden)
        self.assertIsNone(uid)
        self.assertIn("隐私保护", err)

        # 3. Legacy forward_from
        msg_legacy = MagicMock()
        msg_legacy.forward_origin = None
        msg_legacy.forward_from.id = 889900
        msg_legacy.forward_from.username = "legacy_user"
        msg_legacy.forward_from.full_name = "Legacy User"
        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            uid, uname, err = extract_user_from_forward(msg_legacy)
            self.assertEqual(uid, "889900")
            self.assertEqual(uname, "legacy_user")
            self.assertIsNone(err)

    @patch("bot.persist_config_value")
    async def test_add_admin_with_username_success(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config
        from utils.user_cache import record_known_user

        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            record_known_user("44444", "alice_new", "Alice")

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = ["@alice_new"]

        await bot.add_admin(mock_update, mock_context)
        mock_update.message.reply_text.assert_called_once()
        sent = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("已成功添加普通管理员", sent)
        self.assertIn("44444", sent)
        self.assertIn("@alice\\_new", sent)
        self.assertIn("44444", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("44444", "admin")

    @patch("bot.persist_config_value")
    async def test_add_admin_with_unknown_username_rejected(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = ["@ghost_user"]

        await bot.add_admin(mock_update, mock_context)
        mock_update.message.reply_text.assert_called_once()
        sent = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("未在机器人本地记录中找到用户 @ghost_user", sent)
        self.assertNotIn("ghost_user", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_not_called()

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_add_super_admin_with_username_success(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config
        from utils.user_cache import record_known_user

        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            record_known_user("77777", "super_bob", "Bob")

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = ["t.me/super_bob"]

        await bot.add_super_admin(mock_update, mock_context)
        mock_update.message.reply_text.assert_called_once()
        sent = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("已成功添加超级管理员", sent)
        self.assertIn("77777", sent)
        self.assertIn("77777", config["telegram_super_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("77777", "super_admin")

    @patch("bot.persist_config_value")
    async def test_remove_admin_with_username_success(self, mock_persist):
        from bot import VPSChangeIPBot
        from config import config
        from utils.user_cache import record_known_user

        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            record_known_user("22222", "admin_charlie", "Charlie")

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = ["@admin_charlie"]

        await bot.remove_admin(mock_update, mock_context)
        mock_update.message.reply_text.assert_called_once()
        sent = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("已成功删除普通管理员", sent)
        self.assertIn("22222", sent)
        self.assertNotIn("22222", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("22222", "")

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_manage_users_add_text_with_username_and_forward(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config
        from utils.user_cache import record_known_user

        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            record_known_user("33333", "dave_user", "Dave")

        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        # 1. Text input with @username
        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.text = "@dave_user"
        mock_update.message.forward_origin = None
        mock_update.message.forward_from = None
        mock_update.message.forward_sender_name = None
        mock_update.message.reply_text = AsyncMock()

        mock_context = MagicMock()
        mock_context.user_data = {"awaiting_add_admin": True, "awaiting_add_role": "admin"}

        await bot.manage_users_add_text(mock_update, mock_context)
        mock_update.message.reply_text.assert_called_once()
        sent = mock_update.message.reply_text.call_args[0][0]
        self.assertIn("已成功添加普通管理员", sent)
        self.assertIn("33333", sent)
        self.assertIn("33333", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_once_with("33333", "admin")

        # 2. Forwarded message input
        mock_update2 = MagicMock()
        mock_update2.effective_user.id = 11111
        mock_update2.message.text = "Hello world"
        mock_update2.message.forward_origin = MagicMock()
        mock_update2.message.forward_origin.type = "user"
        mock_update2.message.forward_origin.sender_user.id = 66666
        mock_update2.message.forward_origin.sender_user.username = "eve_forward"
        mock_update2.message.forward_origin.sender_user.full_name = "Eve"
        mock_update2.message.reply_text = AsyncMock()

        mock_context2 = MagicMock()
        mock_context2.user_data = {"awaiting_add_admin": True, "awaiting_add_role": "admin"}

        with patch("utils.user_cache.save_state"), patch("utils.user_cache.load_state", return_value={"known_users": {}}):
            await bot.manage_users_add_text(mock_update2, mock_context2)
        mock_update2.message.reply_text.assert_called_once()
        sent2 = mock_update2.message.reply_text.call_args[0][0]
        self.assertIn("已成功添加普通管理员", sent2)
        self.assertIn("66666", sent2)
        self.assertIn("66666", config["telegram_admin_user_ids"])
        bot.sync_user_bot_commands.assert_called_with("66666", "admin")


class TestSecurityAndSanitization(unittest.IsolatedAsyncioTestCase):
    def test_is_valid_ping_target(self):
        from handlers.ping import is_valid_ping_target
        # Valid targets
        self.assertTrue(is_valid_ping_target("1.1.1.1"))
        self.assertTrue(is_valid_ping_target("8.8.8.8"))
        self.assertTrue(is_valid_ping_target("2606:4700:4700::1111"))
        self.assertTrue(is_valid_ping_target("::1"))
        self.assertTrue(is_valid_ping_target("google.com"))
        self.assertTrue(is_valid_ping_target("one.one.one.one"))
        self.assertTrue(is_valid_ping_target("localhost"))

        # Malicious targets (command injection attempts)
        self.assertFalse(is_valid_ping_target("1.1.1.1; whoami"))
        self.assertFalse(is_valid_ping_target("1.1.1.1 && reboot"))
        self.assertFalse(is_valid_ping_target("1.1.1.1 | cat /etc/passwd"))
        self.assertFalse(is_valid_ping_target("1.1.1.1 $(id)"))
        self.assertFalse(is_valid_ping_target("`id`"))
        self.assertFalse(is_valid_ping_target("-c 5"))
        self.assertFalse(is_valid_ping_target("-i 0.2"))
        self.assertFalse(is_valid_ping_target("1.1.1.1\nreboot"))
        self.assertFalse(is_valid_ping_target(""))
        self.assertFalse(is_valid_ping_target("   "))

    def test_parse_ping_params_sanitization(self):
        from handlers.ping import parse_ping_params
        target, count, v, warn = parse_ping_params(["1.1.1.1; id"])
        self.assertEqual(target, "")
        self.assertIn("无效的目标地址", warn)

        target, count, v, warn = parse_ping_params(["8.8.8.8", "-c", "5"])
        self.assertEqual(target, "8.8.8.8")
        self.assertEqual(count, 5)

    @patch("utils.remote_ssh.run_remote_ssh_command")
    @patch("subprocess.run")
    async def test_ping_handler_rejects_injection(self, mock_subp, mock_ssh):
        from handlers.ping import ping_handler
        mock_update = MagicMock()
        mock_update.effective_user.id = 12345
        mock_update.message.reply_text = AsyncMock()

        mock_context = MagicMock()
        mock_context.args = ["1.1.1.1; whoami"]

        with patch("handlers.ping.check_user_permission", return_value=True), \
             patch("handlers.ping.resolve_target_server", return_value=({"id": "default"}, False, False)):
            await ping_handler(mock_update, mock_context)

        mock_ssh.assert_not_called()
        mock_subp.assert_not_called()
        mock_update.message.reply_text.assert_called_once()
        self.assertIn("无效的目标地址", mock_update.message.reply_text.call_args[0][0])

    async def test_speedtest_callback_sanitization(self):
        from handlers.speedtest import speedtest_callback
        mock_update = MagicMock()
        mock_update.callback_query.data = "speedtest_1234; rm -rf /"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text = AsyncMock()

        mock_context = MagicMock()
        with patch("handlers.speedtest.check_user_permission", return_value=True), \
             patch("utils.remote_ssh.run_remote_ssh_command") as mock_ssh, \
             patch("subprocess.run") as mock_subp:
            await speedtest_callback(mock_update, mock_context)
            mock_ssh.assert_not_called()
            mock_subp.assert_not_called()
            mock_update.callback_query.edit_message_text.assert_called_once_with("无效的测速节点ID")

    async def test_set_ip_api_validation(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message.reply_text = AsyncMock()

        mock_context = MagicMock()
        mock_context.args = ["javascript:alert(1)"]

        with patch("bot.check_super_admin_permission", return_value=True):
            await bot.set_ip_api(mock_update, mock_context)
            self.assertIn("无效的 URL 格式", mock_update.message.reply_text.call_args[0][0])

        # Valid URL
        mock_context.args = ["https://api.example.com/change-ip"]
        with patch("bot.check_super_admin_permission", return_value=True), \
             patch("bot.persist_config_value"):
            await bot.set_ip_api(mock_update, mock_context)
            self.assertIn("已成功设置并保存", mock_update.message.reply_text.call_args[0][0])

    async def test_set_boil_token_validation(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message.delete = AsyncMock()
        mock_update.effective_chat.send_message = AsyncMock()

        # Whitespace token
        mock_context = MagicMock()
        mock_context.args = ["   "]
        with patch("bot.check_super_admin_permission", return_value=True):
            await bot.set_boil_token(mock_update, mock_context)
            self.assertIn("格式无效", mock_update.effective_chat.send_message.call_args[0][0])

        # Valid token
        mock_context.args = ["valid_secret_token_12345"]
        with patch("bot.check_super_admin_permission", return_value=True), \
             patch("bot.persist_config_value"):
            await bot.set_boil_token(mock_update, mock_context)
            self.assertIn("已成功设置并保存", mock_update.effective_chat.send_message.call_args[0][0])

    def test_probe_domestic_http_sanitization(self):
        from utils.network import probe_domestic_http
        # Injected target
        ok, desc, _ = probe_domestic_http("1.1.1.1; reboot", 4)
        self.assertFalse(ok)
        self.assertIn("无效的探测目标", desc)

    def test_build_ssh_command_prefix_rejects_flag_host(self):
        from utils.remote_ssh import build_ssh_command_prefix
        with self.assertRaises(ValueError):
            build_ssh_command_prefix({"host": "-oProxyCommand=calc.exe", "port": 22})

    def test_huawei_dns_client_per_server_config(self):
        from services.huawei_dns import HuaweiDNSClient
        srv = {
            "huawei_ak": "ak_server1",
            "huawei_sk": "sk_server1",
            "huawei_dns_zone_name": "example.com",
            "huawei_dns_record_name": "sub.example.com",
            "huawei_dns_record_type": "AAAA",
            "huawei_dns_ttl": 120,
        }
        client = HuaweiDNSClient(server_config=srv)
        self.assertEqual(client.ak, "ak_server1")
        self.assertEqual(client.sk, "sk_server1")
        self.assertEqual(client.record_type, "AAAA")
        self.assertEqual(client.ttl, 120)

    @patch("services.dns_update_service._request_json")
    def test_dns_update_cloudflare_multiserver_proxied(self, mock_req):
        from services.dns_update_service import update_dns_if_enabled
        from config import config

        srv = {
            "dns_provider": "cloudflare",
            "dns_update_enabled": True,
            "dns_zone_name": "example.com",
            "dns_record_name": "node.example.com",
            "cloudflare_api_token": "token123",
            "cloudflare_proxied": True,
        }
        mock_req.side_effect = [
            {"result": [{"id": "zone_123"}]},  # zones
            {"result": [{"id": "rec_456"}]},   # records
            {"success": True},                  # PUT
        ]

        res = update_dns_if_enabled("1.2.3.4", server_config=srv)
        self.assertIn("node.example.com -> 1.2.3.4", res)
        # Check PUT call payload has proxied=True
        put_call = mock_req.call_args_list[2]
        self.assertEqual(put_call[0][0], "PUT")
        self.assertTrue(put_call[1]["json"]["proxied"])

    @patch("bot.persist_config_values")
    @patch("bot.persist_config_value")
    async def test_remove_admin_cleans_duplicate_admin_ids(self, mock_persist, mock_persist_vals):
        from bot import VPSChangeIPBot
        from config import config

        config["telegram_super_admin_user_ids"] = "11111,22222"
        config["telegram_admin_user_ids"] = "22222,33333"  # 22222 mistakenly in both lists

        bot = VPSChangeIPBot()
        bot.sync_user_bot_commands = AsyncMock()

        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = ["22222"]

        await bot.remove_admin(mock_update, mock_context)

        # 22222 should be removed from super admins AND cleaned from normal admins
        self.assertNotIn("22222", config["telegram_super_admin_user_ids"])
        self.assertNotIn("22222", config["telegram_admin_user_ids"])
        self.assertIn("33333", config["telegram_admin_user_ids"])
        mock_persist_vals.assert_called_once_with({
            "telegram_super_admin_user_ids": "11111",
            "telegram_admin_user_ids": "33333",
        })


class TestMainMenuDashboardAsync(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from config import config
        self._orig_cfg = dict(config)
        config["telegram_super_admin_user_ids"] = "11111"
        config["telegram_admin_user_ids"] = "22222"

    def tearDown(self):
        from config import config
        config.clear()
        config.update(self._orig_cfg)

    def test_build_main_menu_keyboard_super_admin(self):
        from bot import build_main_menu_keyboard
        markup = build_main_menu_keyboard("super_admin")
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:check", callbacks)
        self.assertIn("main_menu:change", callbacks)
        self.assertIn("main_menu:ip_status", callbacks)
        self.assertIn("main_menu:stream", callbacks)
        self.assertIn("main_menu:quality", callbacks)
        self.assertIn("main_menu:speedtest", callbacks)
        self.assertIn("main_menu:ping", callbacks)
        self.assertIn("main_menu:stream_region", callbacks)
        self.assertIn("main_menu:admins", callbacks)
        self.assertIn("main_menu:auto_status", callbacks)
        self.assertIn("main_menu:health", callbacks)
        self.assertIn("main_menu:set_ip_mode", callbacks)
        self.assertIn("main_menu:dns_status", callbacks)
        self.assertIn("main_menu:manage_users", callbacks)
        self.assertIn("main_menu:logs", callbacks)
        self.assertIn("main_menu:help", callbacks)
        self.assertIn("main_menu:refresh", callbacks)

    def test_build_main_menu_keyboard_admin(self):
        from bot import build_main_menu_keyboard
        markup = build_main_menu_keyboard("admin")
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:check", callbacks)
        self.assertIn("main_menu:stream", callbacks)
        self.assertIn("main_menu:help", callbacks)
        self.assertIn("main_menu:refresh", callbacks)
        self.assertNotIn("main_menu:set_ip_mode", callbacks)
        self.assertNotIn("main_menu:dns_status", callbacks)
        self.assertNotIn("main_menu:manage_users", callbacks)
        self.assertNotIn("main_menu:logs", callbacks)

    async def test_start_command_attaches_keyboard(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.callback_query = None
        mock_update.effective_user.id = 11111
        mock_update.message.reply_text = AsyncMock()

        await bot.start(mock_update, MagicMock())
        mock_update.message.reply_text.assert_called_once()
        kwargs = mock_update.message.reply_text.call_args[1]
        self.assertIn("reply_markup", kwargs)
        markup = kwargs["reply_markup"]
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:check", callbacks)

    async def test_start_via_callback_query_edits_message(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.edit_message_text = AsyncMock()

        await bot.start(mock_update, MagicMock())
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        self.assertIn("reply_markup", kwargs)

    @patch("bot.check_ip_status", new_callable=AsyncMock)
    @patch("bot.change_ip_handler", new_callable=AsyncMock)
    @patch("bot.stream_check_handler", new_callable=AsyncMock)
    async def test_main_menu_callback_dispatch(self, mock_stream, mock_change, mock_check):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        bot.help = AsyncMock()
        bot.ip_status = AsyncMock()
        bot.admins_handler = AsyncMock()
        bot.auto_status = AsyncMock()
        bot.health = AsyncMock()

        mock_update = MagicMock()
        mock_update.effective_user.id = 11111
        mock_update.callback_query.data = "main_menu:check"
        mock_update.callback_query.answer = AsyncMock()
        mock_context = MagicMock()

        await bot.main_menu_callback(mock_update, mock_context)
        mock_update.callback_query.answer.assert_called_once()
        mock_check.assert_called_once()

        mock_update.callback_query.data = "main_menu:change"
        background_tasks = []
        mock_context.application.create_task.side_effect = lambda coro, **_: background_tasks.append(asyncio.create_task(coro))
        await bot.main_menu_callback(mock_update, mock_context)
        mock_context.application.create_task.assert_called_once()
        await background_tasks[0]
        mock_change.assert_awaited_once()

        mock_update.callback_query.data = "main_menu:stream"
        await bot.main_menu_callback(mock_update, mock_context)
        mock_stream.assert_called_once()

        mock_update.callback_query.data = "main_menu:health"
        await bot.main_menu_callback(mock_update, mock_context)
        bot.health.assert_called_once()

        mock_update.callback_query.data = "main_menu:help"
        await bot.main_menu_callback(mock_update, mock_context)
        bot.help.assert_called_once()

    async def test_help_in_place_edit_and_back_button(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()

        await bot.help(mock_update, MagicMock())
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

    async def test_auto_status_in_place_edit_and_back_button(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()

        await bot.auto_status(mock_update, MagicMock())
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

    async def test_dns_status_in_place_edit_and_back_button(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()

        await bot.dns_status(mock_update, MagicMock())
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

    async def test_health_in_place_edit_and_back_button(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()

        await bot.health(mock_update, MagicMock())
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

    async def test_ip_status_in_place_edit_and_back_button(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()

        await bot.ip_status(mock_update, MagicMock())
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

    async def test_set_ip_mode_in_place_edit_and_back_button(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = []

        await bot.set_ip_mode(mock_update, mock_context)
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

    async def test_stream_region_handler_and_callback_in_place(self):
        from handlers.stream_check import set_stream_region_handler, set_stream_region_callback
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = []

        await set_stream_region_handler(mock_update, mock_context)
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs = mock_update.callback_query.edit_message_text.call_args[1]
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks)

        # Callback test
        mock_update.callback_query.data = "set_stream_reg:3"
        mock_update.callback_query.answer = AsyncMock()
        mock_update.callback_query.edit_message_text.reset_mock()
        await set_stream_region_callback(mock_update, mock_context)
        mock_update.callback_query.edit_message_text.assert_called_once()
        kwargs_cb = mock_update.callback_query.edit_message_text.call_args[1]
        markup_cb = kwargs_cb.get("reply_markup")
        self.assertIsNotNone(markup_cb)
        callbacks_cb = [btn.callback_data for row in markup_cb.inline_keyboard for btn in row]
        self.assertIn("main_menu:refresh", callbacks_cb)
        self.assertIn("main_menu:stream_region", callbacks_cb)

    async def test_change_ip_in_place_edit_and_back_button(self):
        from handlers.ip_change import change_ip_handler
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = []

        with patch("handlers.ip_change.do_change_single_server", new_callable=AsyncMock) as mock_do_change:
            from services.ip_change_service import ChangeResult
            mock_do_change.return_value = ChangeResult(
                success=True,
                status="OK",
                message="换IP成功",
                old_ip="1.1.1.1",
                new_ip="2.2.2.2",
            )
            await change_ip_handler(mock_update, mock_context)
            # 验证第一次编辑为 loading 提示，第二次编辑为最终结果带返回按钮
            self.assertGreaterEqual(mock_update.callback_query.edit_message_text.call_count, 1)
            # 获取最后一次 edit_text 调用
            final_call = mock_update.callback_query.message.edit_text.call_args or mock_update.callback_query.edit_message_text.call_args
            self.assertIsNotNone(final_call)
            kwargs = final_call[1]
            markup = kwargs.get("reply_markup")
            self.assertIsNotNone(markup)
            callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
            self.assertIn("main_menu:refresh", callbacks)
            self.assertIn("main_menu:change", callbacks)

    async def test_change_ip_lock_collision_in_place(self):
        from handlers.ip_change import change_ip_handler
        from utils.task_locks import get_task_lock
        lock = get_task_lock("change", "default")
        await lock.acquire()
        try:
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()
            mock_context = MagicMock()
            mock_context.args = []

            await change_ip_handler(mock_update, mock_context)
            mock_update.callback_query.edit_message_text.assert_called_once()
            args, kwargs = mock_update.callback_query.edit_message_text.call_args
            self.assertIn("正在运行", args[0])
            markup = kwargs.get("reply_markup")
            self.assertIsNotNone(markup)
            callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
            self.assertIn("main_menu:refresh", callbacks)
        finally:
            lock.release()

    async def test_ip_quality_in_place_edit_and_back_button(self):
        from handlers.ip_quality import ip_quality_handler
        mock_update = MagicMock()
        mock_update.message = None
        mock_update.effective_user.id = 11111
        mock_update.callback_query.message = MagicMock()
        mock_update.callback_query.edit_message_text = AsyncMock()
        mock_context = MagicMock()
        mock_context.args = []

        with patch("handlers.ip_quality.run_quality_command", return_value=(0, "无SVG输出")):
            await ip_quality_handler(mock_update, mock_context)
            # 无 SVG 链接时就地编辑提示并提供返回主菜单按钮
            self.assertGreaterEqual(mock_update.callback_query.edit_message_text.call_count, 1)
            final_call = mock_update.callback_query.edit_message_text.call_args
            kwargs = final_call[1]
            markup = kwargs.get("reply_markup")
            self.assertIsNotNone(markup)
            callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
            self.assertIn("main_menu:refresh", callbacks)
            self.assertIn("main_menu:quality", callbacks)


class TestTaskMutexLocksAsync(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from utils.task_locks import reset_task_locks
        reset_task_locks()

    def tearDown(self):
        from utils.task_locks import reset_task_locks
        reset_task_locks()

    def test_get_task_lock_isolation_and_reuse(self):
        from utils.task_locks import get_task_lock, is_task_locked, reset_task_locks
        lock_q1 = get_task_lock("quality", "node_1")
        lock_q1_dup = get_task_lock("quality", "node_1")
        self.assertIs(lock_q1, lock_q1_dup)

        lock_q2 = get_task_lock("quality", "node_2")
        self.assertIsNot(lock_q1, lock_q2)

        lock_stream1 = get_task_lock("stream", "node_1")
        self.assertIsNot(lock_q1, lock_stream1)

        self.assertFalse(is_task_locked("quality", "node_1"))
        reset_task_locks()
        lock_q1_fresh = get_task_lock("quality", "node_1")
        self.assertIsNot(lock_q1, lock_q1_fresh)

    async def test_ip_quality_mutex_lock(self):
        from handlers.ip_quality import ip_quality_handler
        from utils.task_locks import get_task_lock

        lock = get_task_lock("quality", "default")
        await lock.acquire()
        try:
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()

            mock_context = MagicMock()
            mock_context.args = []

            with patch("handlers.ip_quality.run_quality_command") as mock_exec:
                await ip_quality_handler(mock_update, mock_context)
                mock_exec.assert_not_called()
                mock_update.callback_query.edit_message_text.assert_called_once()
                args, kwargs = mock_update.callback_query.edit_message_text.call_args
                msg_text = args[0] if args else kwargs.get("text", "")
                self.assertIn("正在运行的【IP 质量检测】任务", msg_text)
                markup = kwargs.get("reply_markup")
                self.assertIsNotNone(markup)
                cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
                self.assertIn("main_menu:refresh", cbs)
        finally:
            lock.release()

    async def test_stream_check_mutex_lock(self):
        from handlers.stream_check import stream_check_handler
        from utils.task_locks import get_task_lock

        lock = get_task_lock("stream", "default")
        await lock.acquire()
        try:
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()

            mock_context = MagicMock()
            mock_context.args = []

            with patch("handlers.stream_check.run_stream_command") as mock_exec:
                await stream_check_handler(mock_update, mock_context)
                mock_exec.assert_not_called()
                mock_update.callback_query.edit_message_text.assert_called_once()
                args, kwargs = mock_update.callback_query.edit_message_text.call_args
                msg_text = args[0] if args else kwargs.get("text", "")
                self.assertIn("正在运行的【流媒体解锁检测】任务", msg_text)
                markup = kwargs.get("reply_markup")
                self.assertIsNotNone(markup)
                cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
                self.assertIn("main_menu:refresh", cbs)
        finally:
            lock.release()

    async def test_speedtest_mutex_lock(self):
        from handlers.speedtest import speedtest_handler, speedtest_callback
        from utils.task_locks import get_task_lock

        lock = get_task_lock("speedtest", "default")
        await lock.acquire()
        try:
            # Test handler
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()

            mock_context = MagicMock()
            mock_context.args = []
            mock_context.user_data = {}

            with patch("subprocess.run") as mock_sub:
                await speedtest_handler(mock_update, mock_context)
                mock_sub.assert_not_called()
                mock_update.callback_query.edit_message_text.assert_called_once()
                args, kwargs = mock_update.callback_query.edit_message_text.call_args
                msg_text = args[0] if args else kwargs.get("text", "")
                self.assertIn("正在运行的【网络测速】任务", msg_text)

            # Test callback
            mock_update.callback_query.reset_mock()
            mock_update.callback_query.data = "speedtest_auto"
            mock_update.callback_query.answer = AsyncMock()
            with patch("subprocess.run") as mock_sub:
                await speedtest_callback(mock_update, mock_context)
                mock_sub.assert_not_called()
                mock_update.callback_query.answer.assert_called()
        finally:
            lock.release()

    async def test_ip_check_mutex_lock(self):
        from handlers.ip_check import check_ip_status, do_check_single_server
        from utils.task_locks import get_task_lock

        lock = get_task_lock("check", "default")
        await lock.acquire()
        try:
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()

            mock_context = MagicMock()
            mock_context.args = []

            await check_ip_status(mock_update, mock_context)
            mock_update.callback_query.edit_message_text.assert_called_once()
            args, kwargs = mock_update.callback_query.edit_message_text.call_args
            msg_text = args[0] if args else kwargs.get("text", "")
            self.assertIn("正在运行的【IP 连通性检查】任务", msg_text)

            # do_check_single_server directly
            res = await do_check_single_server({"id": "default", "name": "默认节点"})
            self.assertIn("正在进行的【IP 连通性检查】任务", res)
        finally:
            lock.release()

    async def test_ping_mutex_lock(self):
        from handlers.ping import ping_handler
        from utils.task_locks import get_task_lock

        lock = get_task_lock("ping", "default")
        await lock.acquire()
        try:
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()

            mock_context = MagicMock()
            mock_context.args = []

            with patch("subprocess.run") as mock_sub:
                await ping_handler(mock_update, mock_context)
                mock_sub.assert_not_called()
                mock_update.callback_query.edit_message_text.assert_called_once()
                args, kwargs = mock_update.callback_query.edit_message_text.call_args
                msg_text = args[0] if args else kwargs.get("text", "")
                self.assertIn("正在运行的【Ping 延迟测试】任务", msg_text)
                markup = kwargs.get("reply_markup")
                self.assertIsNotNone(markup)
                cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
                self.assertIn("main_menu:refresh", cbs)
        finally:
            lock.release()

    async def test_health_mutex_lock(self):
        from bot import VPSChangeIPBot
        from utils.task_locks import get_task_lock

        lock = get_task_lock("health", "global")
        await lock.acquire()
        try:
            bot = VPSChangeIPBot()
            mock_update = MagicMock()
            mock_update.message = None
            mock_update.effective_user.id = 11111
            mock_update.callback_query.message = MagicMock()
            mock_update.callback_query.edit_message_text = AsyncMock()

            await bot.health(mock_update, MagicMock())
            mock_update.callback_query.edit_message_text.assert_called_once()
            args, kwargs = mock_update.callback_query.edit_message_text.call_args
            msg_text = args[0] if args else kwargs.get("text", "")
            self.assertIn("正在进行的【系统体检】任务", msg_text)
            markup = kwargs.get("reply_markup")
            self.assertIsNotNone(markup)
            cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
            self.assertIn("main_menu:refresh", cbs)
        finally:
            lock.release()



class TestSecurityHardening(unittest.TestCase):
    def test_ssh_user_validation_rejects_flags_and_special_chars(self):
        from utils.remote_ssh import build_ssh_command_prefix

        # Valid users
        valid_cfg = {"user": "ubuntu", "host": "1.2.3.4", "port": 22}
        prefix = build_ssh_command_prefix(valid_cfg)
        self.assertIn("ubuntu@1.2.3.4", prefix)

        valid_cfg2 = {"user": "app-user_01.prod", "host": "1.2.3.4", "port": 22}
        prefix2 = build_ssh_command_prefix(valid_cfg2)
        self.assertIn("app-user_01.prod@1.2.3.4", prefix2)

        # Invalid users with leading dashes or special characters
        for bad_user in ("-oProxyCommand=calc", "-F/etc/passwd", "user;rm -rf", "user&calc", "user`calc`", "user$PATH", "user name"):
            bad_cfg = {"user": bad_user, "host": "1.2.3.4", "port": 22}
            with self.assertRaises(ValueError):
                build_ssh_command_prefix(bad_cfg)

    def test_probe_domestic_http_subprocess_list(self):
        from utils.network import probe_domestic_http
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="200|0.050")
            ok, desc, ms = probe_domestic_http("119.29.29.29", 4, domain="v.qq.com", retries=1)
            self.assertTrue(ok)
            self.assertEqual(ms, 50)
            mock_run.assert_called_once()
            called_args = mock_run.call_args[0][0]
            self.assertIsInstance(called_args, list)
            self.assertEqual(called_args[0], "curl")
            # Ensure shell=True was NOT passed
            called_kwargs = mock_run.call_args[1]
            self.assertFalse(called_kwargs.get("shell", False))

    def test_redact_text_masks_multi_server_credentials(self):
        from utils.redact import redact_text
        server_secret = "secret_token_server_999888"
        server_pwd = "my_custom_ssh_password_123"
        with patch("config.get_servers", return_value=[{"id": "s1", "boil_api_token": server_secret, "remote_ssh_password": server_pwd}]):
            raw = f"Server credentials are {server_secret} and server password is {server_pwd}"
            redacted = redact_text(raw)
            self.assertNotIn(server_secret, redacted)
            self.assertNotIn(server_pwd, redacted)
            self.assertIn("<redacted:boil_api_token>", redacted)
            self.assertIn("<redacted:remote_ssh_password>", redacted)

    def test_stream_select_callback_permission_denied(self):
        from handlers.stream_check import stream_select_callback, _PENDING_STREAM_SELECTIONS
        mock_update = MagicMock()
        mock_update.callback_query.data = "stream_sel:s1:token123:1"
        mock_update.callback_query.answer = AsyncMock()

        _PENDING_STREAM_SELECTIONS["token123"] = {"selected_input": None, "event": asyncio.Event()}
        with patch("handlers.stream_check.check_user_permission", new=AsyncMock(return_value=False)):
            asyncio.run(stream_select_callback(mock_update, MagicMock()))
            # Since permission was denied, event should not be set and state should remain unchanged
            self.assertIsNone(_PENDING_STREAM_SELECTIONS["token123"]["selected_input"])
            self.assertFalse(_PENDING_STREAM_SELECTIONS["token123"]["event"].is_set())
        _PENDING_STREAM_SELECTIONS.pop("token123", None)

    def test_sanitize_command_sources_migrates_risky_floating_urls(self):
        from config import sanitize_command_sources, DEFAULT_QUALITY_CMD, DEFAULT_STREAM_CMD, PINNED_QUALITY_COMMIT, PINNED_STREAM_COMMIT
        cfg = {
            "ip_quality_cmd": "bash <(curl -sL https://IP.Check.Place) -y",
            "stream_check_cmd": "bash <(curl -L -s https://github.com/1-stream/RegionRestrictionCheck/raw/main/check.sh)",
        }
        sanitize_command_sources(cfg)
        self.assertEqual(cfg["ip_quality_cmd"], DEFAULT_QUALITY_CMD)
        self.assertIn(PINNED_QUALITY_COMMIT, cfg["ip_quality_cmd"])
        self.assertEqual(cfg["stream_check_cmd"], DEFAULT_STREAM_CMD)
        self.assertIn(PINNED_STREAM_COMMIT, cfg["stream_check_cmd"])

    def test_sanitize_migrates_old_pinned_quality_cmd(self):
        from config import sanitize_command_sources, DEFAULT_QUALITY_CMD
        cfg = {"ip_quality_cmd": "bash <(curl -sL https://raw.githubusercontent.com/xykt/IPQuality/87397e2c3196ec796f5477c83343c2354df601ea/ip.sh) -y"}
        sanitize_command_sources(cfg)
        self.assertEqual(cfg["ip_quality_cmd"], DEFAULT_QUALITY_CMD)
        self.assertIn("python3", cfg["ip_quality_cmd"])
        sed_cfg = {"ip_quality_cmd": "bash <(curl -sL https://raw.githubusercontent.com/xykt/IPQuality/a859d1aceac4142ddea5fa0b65574bc17af4c732/ip.sh | sed -e 's|https://www.reddit.com/svc/shreddit/reddit-chat|https://www.reddit.com/|g') -y"}
        sanitize_command_sources(sed_cfg)
        self.assertEqual(sed_cfg["ip_quality_cmd"], DEFAULT_QUALITY_CMD)
        custom = {"ip_quality_cmd": "my-custom-quality-cmd"}
        sanitize_command_sources(custom)
        self.assertEqual(custom["ip_quality_cmd"], "my-custom-quality-cmd")

    def test_quality_patch_fixes_reddit_netflix_and_adds_ytcdn(self):
        import subprocess, sys
        from config import _QUALITY_PATCH
        fixture = (
            'resp=$(curl "https://www.reddit.com/svc/shreddit/reddit-chat")\n'
            'local result2=$(Check_DNS_2 "www.netflix.com")\n'
            'youtube=()\n'
            'tmpresult=$(curl $CurlARG -$1 --user-agent "$UA_Browser" --max-time 10 -sSL '
            '-H "Accept-Language: en" -b "CONSENT=YES+cb" "https://www.youtube.com/premium" 2>&1)\n'
            'rc=$?\n'
            '_fmt_media_row "Wiki"     "${wikipedia[ustatus]}" "${wikipedia[uregion]}" "${wikipedia[utype]}" "Reddit"  "${reddit[ustatus]}"          "${reddit[uregion]}"          "${reddit[utype]}"\n}\n'
        )
        out = subprocess.run([sys.executable, "-c", _QUALITY_PATCH], input=fixture,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("shreddit", out.stdout)
        self.assertIn("AS40027", out.stdout)
        self.assertIn("youtube[cdnnode]", out.stdout)
        self.assertIn("YouTube CDN：", out.stdout)
        self.assertIn("max-time 20", out.stdout)

    def test_stream_summary_extra_ai_block_gemini_hk_unlocked(self):
        from handlers.stream_check import build_stream_summary
        output = (
            "正在测试 IPv4\n=== [ Multination ] ===\nNetflix: Yes (Region: HK)\n"
            "正在测试 IPv4\n=== [ AI ] ===\n"
            "Meta: Yes (Region: HK)\nGemini: Yes (Region: HK)\n"
            "Claude: No (Region: HK)\nGrok: Yes (Region: HK)\n"
        )
        summary = build_stream_summary(0, output, 10)
        self.assertIn("✅ Meta · HK", summary)
        self.assertIn("✅ Gemini · HK", summary)
        self.assertIn("✅ Grok · HK", summary)
        self.assertNotIn("Claude", summary)

    def test_run_quality_and_stream_commands_clean_env(self):
        from handlers.ip_quality import run_quality_command
        from handlers.stream_check import run_stream_command

        with patch.dict("os.environ", {"SECRET_TOKEN": "super_secret_123", "API_KEY": "secret_api_key"}):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout="OK", stderr="")
                run_quality_command("echo test", server_config={"remote_ssh_enabled": False})
                mock_run.assert_called_once()
                passed_env = mock_run.call_args[1].get("env", {})
                self.assertNotIn("SECRET_TOKEN", passed_env)
                self.assertNotIn("API_KEY", passed_env)
                self.assertIn("PATH", passed_env)

            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout="OK", stderr="")
                run_stream_command("echo test", timeout=30, auto_input="1\n", server_config={"remote_ssh_enabled": False})
                self.assertGreaterEqual(mock_run.call_count, 1)
                passed_env = mock_run.call_args_list[0][1].get("env", {})
                self.assertNotIn("SECRET_TOKEN", passed_env)
                self.assertNotIn("API_KEY", passed_env)
                self.assertIn("PATH", passed_env)

    def test_nobody_privilege_dropping_on_posix_root(self):
        from handlers.ip_quality import run_quality_command
        from handlers.stream_check import run_stream_command

        mock_pwd = MagicMock()
        mock_pwd.getpwnam.return_value = MagicMock()
        with patch.dict("sys.modules", {"pwd": mock_pwd}):
            with patch("os.name", "posix"):
                with patch("os.path.exists", return_value=True):
                    with patch("os.geteuid", return_value=0, create=True):
                        with patch("subprocess.run") as mock_run:
                            mock_run.return_value = MagicMock(returncode=0, stdout="OK", stderr="")
                            run_quality_command("echo test", server_config={"remote_ssh_enabled": False})
                            kwargs = mock_run.call_args[1]
                            self.assertEqual(kwargs.get("user"), "nobody")
                            self.assertEqual(kwargs.get("group"), "nogroup")
                            self.assertEqual(kwargs.get("cwd"), "/tmp")

                        with patch("subprocess.run") as mock_run:
                            mock_run.return_value = MagicMock(returncode=0, stdout="OK", stderr="")
                            run_stream_command("echo test", timeout=30, auto_input="1\n", server_config={"remote_ssh_enabled": False})
                            kwargs = mock_run.call_args_list[0][1]
                            self.assertEqual(kwargs.get("user"), "nobody")
                            self.assertEqual(kwargs.get("group"), "nogroup")
                            self.assertEqual(kwargs.get("cwd"), "/tmp")


class TestDailyBrief(unittest.TestCase):
    def test_parse_brief_time(self):
        from handlers.daily_brief import parse_brief_time
        t = parse_brief_time("09:30")
        self.assertEqual((t.hour, t.minute), (9, 30))
        with self.assertRaises(ValueError):
            parse_brief_time("25:00")
        with self.assertRaises(ValueError):
            parse_brief_time("abc")

    def test_admin_chat_ids_dedupes(self):
        from config import config
        from handlers.daily_brief import admin_chat_ids
        old_super = config.get("telegram_super_admin_user_ids")
        old_admin = config.get("telegram_admin_user_ids")
        try:
            config["telegram_super_admin_user_ids"] = "111,222"
            config["telegram_admin_user_ids"] = "222,333"
            self.assertEqual(admin_chat_ids(), [111, 222, 333])
        finally:
            config["telegram_super_admin_user_ids"] = old_super
            config["telegram_admin_user_ids"] = old_admin

    def test_brief_commands_admin_only_in_menu(self):
        from bot import VPSChangeIPBot
        bot = VPSChangeIPBot()
        super_cmds, normal_cmds, public_cmds = bot.get_scoped_commands()
        for cmds in (super_cmds, normal_cmds):
            names = {c.command for c in cmds}
            self.assertTrue({"brief", "brief_on", "brief_off", "brief_time"} <= names)
        public_names = {c.command for c in public_cmds}
        self.assertFalse({"brief", "brief_on", "brief_off", "brief_time"} & public_names)

    def test_brief_caption_fits_telegram_limit(self):
        from handlers.daily_brief import build_brief_caption
        stream = "🎬 流媒体解锁检测（双栈）\n" + "✅ Disney+ · HK\n" * 80 + "🔹 YouTube CDN · HKG\n" * 20
        caption = build_brief_caption("📰 每日简报 · 12月18日 周五 08:00", stream, [])
        self.assertLessEqual(len(caption), 1024)
        self.assertTrue(caption.startswith("📰 每日简报"))

    def test_merge_report_images_stacks_vertically(self):
        import tempfile
        from pathlib import Path
        from PIL import Image
        from handlers.daily_brief import merge_report_images
        with tempfile.TemporaryDirectory() as tmp:
            a, b, out = Path(tmp)/"a.jpg", Path(tmp)/"b.jpg", Path(tmp)/"out.jpg"
            Image.new("RGB", (800, 600), (10, 10, 10)).save(a)
            Image.new("RGB", (400, 300), (20, 20, 20)).save(b)
            merge_report_images([str(a), str(b)], str(out))
            with Image.open(out) as merged:
                self.assertEqual(merged.width, 800)
                self.assertEqual(merged.height, 600 + 12 + 600)

    def test_brief_header(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from handlers.daily_brief import brief_header
        now = datetime(2026, 12, 18, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(brief_header(now=now), "📰 每日简报 · 12月18日 周五 08:00")


if __name__ == "__main__":
    unittest.main()


