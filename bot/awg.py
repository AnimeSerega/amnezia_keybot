"""Create AmneziaWG peers inside the running amnezia-awg2 container."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from vpnuri import ClientConfig, build_conf, encode_vpn_uri

AWG_DIR = "/opt/amnezia/awg"
CONF_PATH = f"{AWG_DIR}/awg0.conf"
CLIENTS_PATH = f"{AWG_DIR}/clientsTable"
SERVER_PUB_PATH = f"{AWG_DIR}/wireguard_server_public_key.key"
PSK_PATH = f"{AWG_DIR}/wireguard_psk.key"


@dataclass
class IssuedKey:
    name: str
    address: str
    public_key: str
    conf_text: str
    vpn_uri: str
    conf_filename: str


class AwgManager:
    def __init__(self) -> None:
        self.container = os.getenv("AWG_CONTAINER", "amnezia-awg2")
        endpoint = os.getenv("SERVER_ENDPOINT", "83.98.165.13:33432")
        host, port_s = endpoint.rsplit(":", 1)
        self.endpoint_host = host
        self.endpoint_port = int(port_s)
        self.dns1 = os.getenv("DNS1", "1.1.1.1")
        self.dns2 = os.getenv("DNS2", "1.0.0.1")
        self.mtu = os.getenv("MTU", "1280")
        self.keepalive = os.getenv("KEEPALIVE", "25")
        self.server_name = os.getenv("SERVER_NAME", "AmneziaWG")
        self._lock = asyncio.Lock()

    async def _docker(self, *args: str, input_text: str | None = None) -> str:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE if input_text is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdin_bytes = input_text.encode() if input_text is not None else None
        stdout, stderr = await proc.communicate(stdin_bytes)
        if proc.returncode != 0:
            raise RuntimeError(
                f"docker {' '.join(args)} failed ({proc.returncode}): "
                f"{stderr.decode().strip() or stdout.decode().strip()}"
            )
        return stdout.decode()

    async def _exec(self, *cmd: str, input_text: str | None = None) -> str:
        return await self._docker("exec", "-i", self.container, *cmd, input_text=input_text)

    async def _read(self, path: str) -> str:
        return (await self._exec("cat", path)).strip()

    async def _write(self, path: str, content: str) -> None:
        await self._exec("tee", path, input_text=content)

    def _parse_server_params(self, conf: str) -> dict[str, str]:
        params: dict[str, str] = {}
        in_iface = False
        for raw in conf.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                in_iface = line.lower() == "[interface]"
                continue
            if not in_iface or "=" not in line:
                continue
            key, value = line.split("=", 1)
            params[key.strip()] = value.strip()
        return params

    def _used_ips(self, conf: str) -> set[int]:
        used: set[int] = set()
        for match in re.finditer(r"AllowedIPs\s*=\s*10\.8\.1\.(\d+)/32", conf):
            used.add(int(match.group(1)))
        return used

    def _next_ip(self, used: set[int]) -> str:
        for host in range(1, 255):
            if host not in used:
                return f"10.8.1.{host}/32"
        raise RuntimeError("No free IPs left in 10.8.1.0/24")

    def _append_peer(self, conf: str, public_key: str, psk: str, address: str) -> str:
        peer = (
            "\n[Peer]\n"
            f"PublicKey = {public_key}\n"
            f"PresharedKey = {psk}\n"
            f"AllowedIPs = {address}\n"
        )
        return conf.rstrip() + "\n" + peer

    def _update_clients_table(self, table_raw: str, public_key: str, name: str, address: str) -> str:
        try:
            table = json.loads(table_raw) if table_raw.strip() else []
        except json.JSONDecodeError:
            table = []
        if not isinstance(table, list):
            table = []
        now = datetime.now(timezone.utc).astimezone().strftime("%a %b %d %H:%M:%S %Y")
        table.append(
            {
                "clientId": public_key,
                "userData": {
                    "clientName": name,
                    "creationDate": now,
                    "allowed_ips": address,
                },
            }
        )
        return json.dumps(table, ensure_ascii=False, indent=4)

    async def issue(self, client_name: str) -> IssuedKey:
        async with self._lock:
            conf = await self._read(CONF_PATH)
            server_pub = await self._read(SERVER_PUB_PATH)
            psk = await self._read(PSK_PATH)
            clients_raw = await self._read(CLIENTS_PATH)
            params = self._parse_server_params(conf)

            private_key = (await self._exec("awg", "genkey")).strip()
            public_key = (
                await self._exec("awg", "pubkey", input_text=private_key + "\n")
            ).strip()
            address = self._next_ip(self._used_ips(conf))

            new_conf = self._append_peer(conf, public_key, psk, address)
            new_clients = self._update_clients_table(clients_raw, public_key, client_name, address)

            await self._write(CONF_PATH, new_conf + "\n")
            await self._write(CLIENTS_PATH, new_clients + "\n")

            with tempfile.NamedTemporaryFile("w", delete=False) as tmp:
                tmp.write(psk + "\n")
                tmp_path = tmp.name
            try:
                remote_psk = f"/tmp/psk_{public_key[:8]}.key"
                await self._docker("cp", tmp_path, f"{self.container}:{remote_psk}")
                await self._exec(
                    "awg",
                    "set",
                    "awg0",
                    "peer",
                    public_key,
                    "preshared-key",
                    remote_psk,
                    "allowed-ips",
                    address,
                )
                await self._exec("rm", "-f", remote_psk)
            finally:
                Path(tmp_path).unlink(missing_ok=True)

            cfg = ClientConfig(
                private_key=private_key,
                public_key=public_key,
                address=address,
                server_public_key=server_pub,
                preshared_key=psk,
                endpoint_host=self.endpoint_host,
                endpoint_port=self.endpoint_port,
                dns1=self.dns1,
                dns2=self.dns2,
                mtu=self.mtu,
                keepalive=self.keepalive,
                jc=params.get("Jc", "5"),
                jmin=params.get("Jmin", "10"),
                jmax=params.get("Jmax", "50"),
                s1=params.get("S1", "12"),
                s2=params.get("S2", "12"),
                s3=params.get("S3", "12"),
                s4=params.get("S4", "12"),
                h1=params.get("H1", "1"),
                h2=params.get("H2", "2"),
                h3=params.get("H3", "3"),
                h4=params.get("H4", "4"),
                header_protection_key=params.get("HeaderProtectionKey", ""),
                rekey_after_time=params.get("RekeyAfterTime", "100-120"),
                rekey_timeout=params.get("RekeyTimeout", "3-7"),
                reject_after_time=params.get("RejectAfterTime", "150-180"),
                keepalive_timeout=params.get("KeepaliveTimeout", "5-15"),
                max_handshake_attempts=params.get("MaxHandshakeAttempts", "15-20"),
                random_trailers=params.get("RandomTrailers", "on"),
                disable_cookies=params.get("DisableCookies", "on"),
                description=f"{self.server_name} · {client_name}",
            )
            conf_text = build_conf(cfg)
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", client_name).strip("_") or "client"
            return IssuedKey(
                name=client_name,
                address=address,
                public_key=public_key,
                conf_text=conf_text,
                vpn_uri=encode_vpn_uri(cfg),
                conf_filename=f"amnezia_{safe_name}.conf",
            )
