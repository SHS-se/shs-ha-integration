import importlib.util
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_FUNCTIONS = (ROOT / "scripts/deploy.sh").read_text().split('\ncd "$(git rev-parse --show-toplevel)"')[0]
spec = importlib.util.spec_from_file_location("deploy_marketplace", ROOT / "scripts/deploy-marketplace.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def repository(version="old", status="installed"):
    return {
        "id": "repository-id", "domain": "shs_energy", "installed": True,
        "installed_version": version, "status": status,
    }


class MarketplaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_token_authenticates_directly_with_core(self):
        socket = AsyncMock()
        socket.receive_json.side_effect = [{"type": "auth_required"}, {"type": "auth_ok"}]
        session = MagicMock()
        session.ws_connect.return_value.__aenter__.return_value = socket
        result = {"installed_version": "new-beta", "restart_required": False}
        with patch.object(deploy.aiohttp, "ClientSession") as factory, patch.object(
            deploy.Marketplace, "deploy", new_callable=AsyncMock, return_value=result
        ) as install:
            factory.return_value.__aenter__.return_value = session
            self.assertEqual(await deploy.run("check", "new-beta", "shs_energy", "user-token"), result)
        # Supervisor's proxy accepts app tokens only. A user's long-lived token
        # must reach Core's authentication endpoint without that proxy.
        session.ws_connect.assert_called_once_with("http://127.0.0.1:8123/api/websocket", max_msg_size=0)
        socket.send_json.assert_awaited_once_with({"type": "auth", "access_token": "user-token"})
        install.assert_awaited_once_with("check", "new-beta", "shs_energy")

    def client(self, *, installed="old", status="installed", warning=True, after=None, **info):
        client = deploy.Marketplace(None)
        listing = [repository(installed, status)]

        async def command(kind, **data):
            nonlocal listing
            if kind == "get_config":
                return {"state": "RUNNING"}
            if kind == "marketplace/repositories/list":
                return listing
            if kind == "marketplace/info":
                return {"warning_accepted": warning, "stage": "running", "disabled_reason": None, **info}
            if kind == "marketplace/repository/install":
                listing = [after or repository("new-beta", "pending-restart")]
                return None
            raise AssertionError(kind)

        client.command = AsyncMock(side_effect=command)
        return client

    async def test_preflight_has_no_install_side_effect(self):
        client = self.client()
        result = await client.deploy("check", "new-beta", "shs_energy")
        self.assertEqual(result, {"installed_version": "old", "restart_required": False})
        self.assertFalse(any(call.args[0].endswith("/install") for call in client.command.call_args_list))

    async def test_warning_names_the_same_user_and_editor_without_accepting_it(self):
        client = self.client(warning=False)
        with self.assertRaisesRegex(deploy.DeployError, "HA_TOKEN user.*Settings > Marketplace.*same user"):
            await client.deploy("install", "new-beta", "shs_energy")
        self.assertEqual(client.command.call_count, 3)

    async def test_install_exact_beta_and_report_restart(self):
        client = self.client()
        result = await client.deploy("install", "new-beta", "shs_energy")
        client.command.assert_any_await(
            "marketplace/repository/install", repository="repository-id", version="new-beta"
        )
        self.assertEqual(result, {"installed_version": "new-beta", "restart_required": True})

    async def test_running_version_needs_neither_download_nor_warning_acceptance(self):
        client = self.client(installed="new-beta", warning=False)
        result = await client.deploy("install", "new-beta", "shs_energy")
        self.assertFalse(result["restart_required"])
        self.assertEqual(client.command.call_count, 2)

    async def test_interrupted_deploy_restarts_downloaded_version_without_redownload(self):
        client = self.client(installed="new-beta", status="pending-restart", warning=False)
        result = await client.deploy("install", "new-beta", "shs_energy")
        self.assertTrue(result["restart_required"])
        self.assertEqual(client.command.call_count, 2)

    async def test_disabled_marketplace_stops_before_install(self):
        client = self.client(disabled_reason="invalid_token")
        with self.assertRaisesRegex(deploy.DeployError, "Marketplace is not ready: invalid_token"):
            await client.deploy("install", "new-beta", "shs_energy")
        self.assertEqual(client.command.call_count, 3)

    async def test_verify_download_before_allowing_restart(self):
        client = self.client(after=repository("old"))
        with self.assertRaisesRegex(deploy.DeployError, "reports old after downloading new-beta"):
            await client.deploy("install", "new-beta", "shs_energy")

    async def test_uninstalled_or_ambiguous_repository_is_rejected(self):
        for listing in ([], [{**repository(), "installed": False}], [repository(), repository()]):
            with self.subTest(listing=listing):
                client = deploy.Marketplace(None)
                client.command = AsyncMock(return_value=listing)
                with self.assertRaisesRegex(deploy.DeployError, "must be installed through Marketplace"):
                    await client.repository("shs_energy")

    async def test_startup_does_not_install(self):
        client = deploy.Marketplace(None)
        client.command = AsyncMock(return_value={"state": "STARTING"})
        with self.assertRaisesRegex(deploy.DeployError, "finish starting"):
            await client.deploy("install", "new-beta", "shs_energy")
        self.assertEqual(client.command.call_count, 1)

    async def test_api_error_code_and_message_reach_operator(self):
        socket = AsyncMock()
        socket.receive_json.side_effect = [
            {"type": "event", "id": 99},
            {"type": "result", "id": 1, "success": False,
             "error": {"code": "warning_not_accepted", "message": "Read the Marketplace warning first"}},
        ]
        client = deploy.Marketplace(socket)
        with self.assertRaisesRegex(deploy.DeployError, "warning_not_accepted: Read the Marketplace warning first"):
            await client.command("marketplace/repository/install", repository="repository-id", version="new-beta")
        socket.send_json.assert_awaited_once_with({
            "id": 1, "type": "marketplace/repository/install", "repository": "repository-id", "version": "new-beta",
        })


class RestartTests(unittest.TestCase):
    def run_restart(self, restart, config_result="valid"):
        with tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / "calls"
            script = DEPLOY_FUNCTIONS + '''
supervisor_api() {
  printf '%s %s\n' "$1" "$2" >> "$calls"
  case "$2" in
    core/api/config) echo '{"state":"RUNNING","version":"2026.11.3"}' ;;
    core/api/config/core/check_config) printf '{"result":"%s","errors":"Invalid configuration"}' "$config_result" ;;
    core/restart) echo '{}' ;;
    core/api/config/config_entries/entry*) echo '[{"state":"loaded","title":"SHS"}]' ;;
    core/logs/latest) echo '' ;;
    *) fail "unexpected API request: $2" ;;
  esac
}
restart_and_check_home_assistant new-beta shs_energy "$restart"
'''
            result = subprocess.run(
                ["bash", "-c", 'calls="$1"; restart="$2"; config_result="$3"; ' + script,
                 "test", str(calls), restart, config_result], text=True, capture_output=True,
            )
            return result, calls.read_text()

    def test_pending_restart_checks_config_and_restarts(self):
        result, calls = self.run_restart("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("POST core/api/config/core/check_config\nPOST core/restart", calls)

    def test_running_version_does_not_restart(self):
        result, calls = self.run_restart("false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("POST", calls)

    def test_invalid_configuration_prevents_restart(self):
        result, calls = self.run_restart("true", "invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("configuration is invalid", result.stderr)
        self.assertNotIn("POST core/restart", calls)

    def test_marketplace_ssh_quotes_source_and_keeps_token_on_stdin(self):
        code = (ROOT / "scripts/deploy-marketplace.py").read_text()
        token = "fake-token-for-stdin-only"
        with tempfile.TemporaryDirectory() as directory:
            command = Path(directory) / "command"
            credential = Path(directory) / "credential"
            script = DEPLOY_FUNCTIONS + '''
ssh() {
  printf '%s' "${@: -1}" > "$command_path"
  cat > "$token_path"
}
marketplace check
'''
            result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, env={
                **os.environ, "marketplace_client": code, "version": "new-beta", "HA_TOKEN": token,
                "command_path": str(command), "token_path": str(credential),
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(shlex.split(command.read_text()), [
                "docker", "exec", "-i", "homeassistant", "python", "-c", code, "check", "new-beta", "shs_energy",
            ])
            self.assertEqual(credential.read_text(), token)
            self.assertNotIn(token, command.read_text() + result.stdout + result.stderr)
