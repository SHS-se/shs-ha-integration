"""Run inside Home Assistant's container, using its installed aiohttp client.

The caller supplies a Home Assistant user's token on stdin, never in argv.
Only JSON goes to stdout; progress and actionable API errors go to stderr.
"""

import asyncio
import json
import sys

import aiohttp


class DeployError(Exception):
    """A deployment prerequisite or Marketplace operation failed."""


class Marketplace:
    def __init__(self, socket):
        self.socket = socket
        self.message_id = 0

    async def command(self, command, **data):
        self.message_id += 1
        await self.socket.send_json({"id": self.message_id, "type": command, **data})
        while True:
            message = await self.socket.receive_json()
            if message.get("id") != self.message_id:
                continue
            if not message.get("success"):
                error = message.get("error", {})
                raise DeployError(
                    f"{command}: {error.get('code', 'unknown')}: "
                    f"{error.get('message', 'Home Assistant rejected the request')}"
                )
            return message.get("result")

    async def repository(self, domain):
        repositories = await self.command(
            "marketplace/repositories/list", categories=["integration"]
        )
        matches = [item for item in repositories if item.get("domain") == domain]
        if len(matches) != 1 or not matches[0].get("installed"):
            raise DeployError(f"{domain} must be installed through Marketplace")
        return matches[0]

    async def deploy(self, mode, version, domain):
        config = await self.command("get_config")
        if config["state"] != "RUNNING":
            raise DeployError("wait for Home Assistant to finish starting, then run this again")
        repository = await self.repository(domain)
        installed = repository["installed_version"]
        if installed != version:
            info = await self.command("marketplace/info")
            if not info["warning_accepted"]:
                raise DeployError(
                    "the HA_TOKEN user must read and accept the warning in "
                    "Settings > Marketplace; use a token belonging to that same user"
                )
            if info["disabled_reason"] or info["stage"] != "running":
                raise DeployError(
                    f"Marketplace is not ready: {info['disabled_reason'] or info['stage']}"
                )
            if mode == "install":
                print(f"Replacing {installed} with {version} through Marketplace.", file=sys.stderr)
                await self.command(
                    "marketplace/repository/install", repository=repository["id"], version=version
                )
                repository = await self.repository(domain)
                if repository["installed_version"] != version:
                    raise DeployError(
                        f"Marketplace reports {repository['installed_version']} after downloading {version}"
                    )
        return {
            "installed_version": repository["installed_version"],
            "restart_required": repository["status"] == "pending-restart",
        }


async def run(mode, version, domain, token):
    async with aiohttp.ClientSession() as session:
        # Connect inside Core's container so Core authenticates the user's token.
        # Supervisor's WebSocket proxy accepts app tokens only.
        # Repository lists can exceed aiohttp's default 4 MiB message limit.
        async with session.ws_connect(
            "http://127.0.0.1:8123/api/websocket", max_msg_size=0
        ) as socket:
            if (await socket.receive_json()).get("type") != "auth_required":
                raise DeployError("Home Assistant did not request authentication")
            await socket.send_json({"type": "auth", "access_token": token})
            if (await socket.receive_json()).get("type") != "auth_ok":
                raise DeployError("HA_TOKEN must be a valid token for a Home Assistant administrator")
            return await Marketplace(socket).deploy(mode, version, domain)


async def main():
    mode, version, domain = sys.argv[1:]
    if mode not in {"check", "install"}:
        raise DeployError(f"unknown deployment operation: {mode}")
    token = sys.stdin.read().strip()
    if not token:
        raise DeployError("HA_TOKEN is required for Marketplace")
    async with asyncio.timeout(30 if mode == "check" else 1800):
        result = await run(mode, version, domain, token)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (DeployError, aiohttp.ClientError, aiohttp.WSMessageTypeError, TimeoutError, ValueError) as error:
        sys.exit(f"error: {error}")
