"""Create AmneziaWG peers inside the running amnezia-awg2 container."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from vpnuri import ClientConfig, build_conf, encode_vpn_uri
from servers import ServerConfig

AWG_DIR = "/opt/amnezia/awg"
CONF_PATH = f"{AWG_DIR}/awg0.conf"
CLIENTS_PATH = f"{AWG_DIR}/clientsTable"
SERVER_PUB_PATH = f"{AWG_DIR}/wireguard_server_public_key.key"
PSK_PATH = f"{AWG_DIR}/wireguard_psk.key"
PREFERRED_CONTAINERS = ("amnezia-awg2", "amnezia-awg", "amnezia-wireguard")
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ISSUE_LOCKS: dict[str, asyncio.Lock] = {}


def pick_awg_container(names: list[str], preferred: str = "") -> str:
    """Choose the real AmneziaWG container. A country label is not a container name."""
    cleaned = [name.strip() for name in names if name.strip()]
    if preferred and preferred in cleaned:
        return preferred
    for name in PREFERRED_CONTAINERS:
        if name in cleaned:
            return name
    awg = [name for name in cleaned if "awg" in name.lower()]
    if len(awg) == 1:
        return awg[0]
    shown = ", ".join(cleaned) if cleaned else "ничего не запущено"
    raise RuntimeError(f"Не нашёл контейнер AmneziaWG. Сейчас запущено: {shown}")


def _issue_lock(key: str) -> asyncio.Lock:
    lock = _ISSUE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ISSUE_LOCKS[key] = lock
    return lock


@dataclass
class IssuedKey:
    name: str
    address: str
    public_key: str
    conf_text: str
    vpn_uri: str
    conf_filename: str


class AwgManager:
    def __init__(self, server_config: ServerConfig | None = None) -> None:
        """Initialize with optional server config. If not provided, uses env vars."""
        if server_config:
            self.container = server_config.container
            host, port_s = server_config.endpoint.rsplit(":", 1)
            self.endpoint_host = host
            self.endpoint_port = int(port_s)
            self.dns1 = server_config.dns1
            self.dns2 = server_config.dns2
            self.mtu = server_config.mtu
            self.keepalive = server_config.keepalive
            self.server_name = server_config.server_name
            self.ssh_host = (server_config.ssh_host or "").strip()
            self.ssh_user = (server_config.ssh_user or "root").strip() or "root"
            self.ssh_port = int(server_config.ssh_port or 22)
        else:
            # Fallback to env vars for backward compatibility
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
            self.ssh_host = ""
            self.ssh_user = "root"
            self.ssh_port = 22
        self.ssh_key = os.getenv("SSH_IDENTITY", "/ssh/id_ed25519")
        self.known_hosts = os.getenv("SSH_KNOWN_HOSTS", "/data/known_hosts")

    @property
    def remote(self) -> bool:
        return bool(self.ssh_host)

    def _public_key_line(self) -> str:
        try:
            return Path(self.ssh_key + ".pub").read_text().strip()
        except OSError:
            return f"(публичный ключ не найден рядом с {self.ssh_key})"

    def _explain(self, text: str, code: int) -> str:
        text = text.strip()
        if self.remote and ("Permission denied" in text or "publickey" in text):
            return (
                f"Нет SSH-доступа к {self.ssh_user}@{self.ssh_host}:{self.ssh_port}.\n"
                "На этом сервере добавь ключ бота в /root/.ssh/authorized_keys:\n"
                f"{self._public_key_line()}"
            )
        if any(
            part in text
            for part in (
                "Connection refused",
                "timed out",
                "No route",
                "Could not resolve",
                "Network is unreachable",
            )
        ):
            target = f"{self.ssh_host}:{self.ssh_port}" if self.remote else "локальный Docker"
            return f"Сервер {target} недоступен: {text}"
        if "No such container" in text:
            return text
        return f"Команда не выполнилась ({code}): {text}"

    async def _run(self, argv: list[str], input_text: str | None = None) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if input_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdin_bytes = input_text.encode() if input_text is not None else None
        stdout, stderr = await proc.communicate(stdin_bytes)
        return proc.returncode or 0, stdout.decode(), stderr.decode()

    async def _docker(self, *args: str, input_text: str | None = None) -> str:
        if self.remote:
            if not _HOST_RE.fullmatch(self.ssh_host) or not _HOST_RE.fullmatch(self.ssh_user):
                raise RuntimeError("Некорректный SSH-адрес сервера.")
            if not 1 <= self.ssh_port <= 65535:
                raise RuntimeError("Некорректный SSH-порт.")
            if not os.path.isfile(self.ssh_key):
                raise RuntimeError(
                    f"Нет SSH-ключа бота ({self.ssh_key}). "
                    "Ключ должен лежать на хосте и монтироваться в контейнер."
                )
            argv = [
                "ssh",
                "-i", self.ssh_key,
                "-o", "BatchMode=yes",
                "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ConnectTimeout=12",
                "-o", f"UserKnownHostsFile={self.known_hosts}",
                "-p", str(self.ssh_port),
                f"{self.ssh_user}@{self.ssh_host}",
                "docker " + shlex.join(args),
            ]
        else:
            argv = ["docker", *args]
        code, stdout, stderr = await self._run(argv, input_text)
        if code != 0:
            raise RuntimeError(self._explain(stderr or stdout, code))
        return stdout

    async def resolve_container(self) -> str:
        """Find the running AmneziaWG container on this server and remember its name."""
        listing = await self._docker("ps", "--format", "{{.Names}}")
        names = [line.strip() for line in listing.splitlines() if line.strip()]
        self.container = pick_awg_container(names, self.container)
        return self.container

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

    def _load_clients(self, table_raw: str) -> list:
        try:
            table = json.loads(table_raw) if table_raw.strip() else []
        except json.JSONDecodeError:
            table = []
        return table if isinstance(table, list) else []

    def _next_slot_for_owner(self, table: list, owner_id: str) -> int:
        """Count how many keys this Telegram user already has, return next #."""
        seen = 0
        for entry in table:
            name = str((entry or {}).get("userData", {}).get("clientName", ""))
            if re.search(rf"(?:^| · ){re.escape(owner_id)}(?:$| · )", name):
                seen += 1
        return seen + 1

    def _unique_client_name(self, owner_label: str, owner_id: str, slot: int, address: str) -> str:
        ip = address.split("/")[0]
        # Keep the human label + telegram id, and make every extra key distinct.
        return f"{owner_label} · #{slot} · {ip}"

    def _update_clients_table(self, table: list, public_key: str, name: str, address: str) -> str:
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

    async def issue(self, owner_label: str, owner_id: str) -> IssuedKey:
        lock_key = f"{self.ssh_host or 'local'}|{self.endpoint_host}:{self.endpoint_port}"
        async with _issue_lock(lock_key):
            await self.resolve_container()
            conf = await self._read(CONF_PATH)
            server_pub = await self._read(SERVER_PUB_PATH)
            clients_raw = await self._read(CLIENTS_PATH)
            params = self._parse_server_params(conf)
            table = self._load_clients(clients_raw)

            private_key = (await self._exec("awg", "genkey")).strip()
            public_key = (
                await self._exec("awg", "pubkey", input_text=private_key + "\n")
            ).strip()
            # Fresh PSK per peer so keys stay independent even for the same person.
            psk = (await self._exec("awg", "genpsk")).strip()
            address = self._next_ip(self._used_ips(conf))
            slot = self._next_slot_for_owner(table, owner_id)
            client_name = self._unique_client_name(owner_label, owner_id, slot, address)

            new_conf = self._append_peer(conf, public_key, psk, address)
            new_clients = self._update_clients_table(table, public_key, client_name, address)

            await self._write(CONF_PATH, new_conf + "\n")
            await self._write(CLIENTS_PATH, new_clients + "\n")

            remote_psk = f"/tmp/psk_{public_key[:8].replace('/', '_')}.key"
            await self._exec("tee", remote_psk, input_text=psk + "\n")
            try:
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
            finally:
                await self._exec("rm", "-f", remote_psk)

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
            ip_tag = address.split("/")[0].replace(".", "-")
            safe_owner = re.sub(r"[^A-Za-z0-9._-]+", "_", owner_label).strip("_") or "client"
            return IssuedKey(
                name=client_name,
                address=address,
                public_key=public_key,
                conf_text=conf_text,
                vpn_uri=encode_vpn_uri(cfg),
                conf_filename=f"amnezia_{safe_owner}_{slot}_{ip_tag}.conf",
            )
