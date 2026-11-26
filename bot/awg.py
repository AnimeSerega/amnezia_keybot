"""Create AmneziaWG peers on the local host or over SSH."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shlex
import socket
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from servers import ServerConfig, ServersDB
from vpnuri import ClientConfig, build_conf, encode_vpn_uri

log = logging.getLogger("amnezia_keybot.awg")

AWG_DIR = "/opt/amnezia/awg"
CONF_PATH = f"{AWG_DIR}/awg0.conf"
CLIENTS_PATH = f"{AWG_DIR}/clientsTable"
SERVER_PUB_PATH = f"{AWG_DIR}/wireguard_server_public_key.key"

SSH_IDENTITY_FILE = os.getenv("SSH_IDENTITY_FILE", "/ssh/id_ed25519")
SSH_KNOWN_HOSTS = os.getenv("SSH_KNOWN_HOSTS", "/data/known_hosts")
SSH_CONNECT_TIMEOUT = 15
DOCKER_BIN = os.getenv("DOCKER_BIN", "docker")

_CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,31}$")
_DNS_RE = re.compile(
    r"^(?=.{1,253}$)"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
    r"(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*$"
)
_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$")
_WG_KEY_RE = re.compile(r"^[A-Za-z0-9+/]{42,44}={0,2}$")
_PREFERRED_CONTAINERS = ("amnezia-awg2", "amnezia-awg")

_LOCKS: dict[str, asyncio.Lock] = {}
_LOCAL_HOSTS_CACHE: set[str] | None = None


class SshAuthError(RuntimeError):
    """SSH accepted the TCP connection and rejected the bot key."""

    def __init__(self, user: str, host: str, port: int, detail: str, public_key: str) -> None:
        self.user = user
        self.host = host
        self.port = port
        self.detail = detail.strip()
        self.public_key = public_key.strip()
        super().__init__(self.plain())

    def plain(self) -> str:
        key = self.public_key or "(файл /ssh/id_ed25519.pub не найден в контейнере бота)"
        where = "/root/.ssh/authorized_keys" if self.user == "root" else (
            f"/root/.ssh/authorized_keys (для пользователя {self.user} — его ~/.ssh/authorized_keys)"
        )
        return (
            "Не удалось создать ключ.\n\n"
            f"SSH не пускает на {self.user}@{self.host}:{self.port}.\n"
            f"{self.detail}\n\n"
            "Добавьте публичный ключ бота одной строкой в "
            f"{where} на этом сервере:\n\n"
            f"{key}\n\n"
            "После этого запросите ключ ещё раз."
        )

    def as_html(self) -> str:
        key = html.escape(self.public_key or "(файл /ssh/id_ed25519.pub не найден в контейнере бота)")
        user = html.escape(self.user)
        host = html.escape(self.host)
        detail = html.escape(self.detail)
        if self.user == "root":
            path = "<code>/root/.ssh/authorized_keys</code>"
        else:
            path = (
                "<code>/root/.ssh/authorized_keys</code> "
                f"(для пользователя <code>{user}</code> — его <code>~/.ssh/authorized_keys</code>)"
            )
        return (
            "Не удалось создать ключ.\n\n"
            f"SSH не пускает на <code>{user}@{host}:{self.port}</code>.\n"
            f"<code>{detail}</code>\n\n"
            "Добавьте публичный ключ бота одной строкой в "
            f"{path} на этом сервере:\n\n"
            f"<code>{key}</code>\n\n"
            "После этого запросите ключ ещё раз."
        )


def configured_endpoint() -> str:
    # change_ip.sh rewrites this default. Keep the call exactly once in this file.
    return os.getenv("SERVER_ENDPOINT", "83.98.165.13:33432")


def valid_ipv4(value: str) -> bool:
    parts = value.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
            return False
        if int(part) > 255:
            return False
    return True


def valid_host(value: str) -> bool:
    if not value or value.startswith("-") or ".." in value or any(ch.isspace() for ch in value):
        return False
    return valid_ipv4(value) or bool(_DNS_RE.fullmatch(value))


def valid_container(value: str) -> bool:
    return bool(value) and bool(_CONTAINER_RE.fullmatch(value))


def valid_user(value: str) -> bool:
    return bool(_USER_RE.fullmatch(value))


def valid_remote_path(value: str) -> bool:
    return bool(_PATH_RE.fullmatch(value))


def endpoint_port_for_client(configured_port: int, server_params: dict[str, str]) -> int:
    """UDP port an Amnezia client must dial.

    Amnezia stores that port as ListenPort and publishes the same port on the
    host. The endpoint saved in the bot can keep a stale port from another
    server, so the live ListenPort wins.
    """
    raw = (server_params.get("ListenPort") or "").strip()
    if raw.isdigit():
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    return configured_port


def parse_endpoint(endpoint: str) -> tuple[str, int]:
    raw = (endpoint or "").strip()
    if raw.startswith("["):
        raise ValueError("IPv6 endpoint пока не поддерживается. Укажите IPv4 или домен в виде host:port.")
    if raw.count(":") != 1:
        raise ValueError("Адрес должен быть в виде host:port, например 132.243.66.37:33432.")
    host, port_s = raw.split(":", 1)
    host = host.strip()
    if not port_s.isdigit():
        raise ValueError("Порт должен быть числом от 1 до 65535.")
    port = int(port_s)
    if not 1 <= port <= 65535:
        raise ValueError("Порт должен быть числом от 1 до 65535.")
    if not valid_host(host):
        raise ValueError("Некорректный host. Допустимы IPv4 или домен без пробелов и спецсимволов.")
    return host, port


def local_ips_from_fib(text: str) -> set[str]:
    """IPv4 addresses marked /32 host LOCAL in /proc/net/fib_trie."""
    found: set[str] = set()
    prev_ip = ""
    in_local = False
    for raw in text.splitlines():
        line = raw.strip()
        if line == "Local:":
            in_local = True
            prev_ip = ""
            continue
        if in_local and raw and not raw[0].isspace():
            break
        if not in_local:
            continue
        if line.startswith("|--"):
            prev_ip = line.split()[-1]
            continue
        if prev_ip and line.startswith("/32 host LOCAL") and valid_ipv4(prev_ip):
            found.add(prev_ip)
            prev_ip = ""
            continue
        if line.startswith("/"):
            prev_ip = ""
    return found


def _mounted_fib_text() -> str:
    fib_path = os.getenv("HOST_FIB_PATH", "/host/proc/net/fib_trie")
    try:
        return Path(fib_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _own_image_name() -> str:
    explicit = os.getenv("HOST_NET_IMAGE", "").strip()
    if explicit:
        return explicit
    try:
        cid = socket.gethostname()
    except OSError:
        return ""
    if not cid:
        return ""
    try:
        proc = subprocess.run(
            [DOCKER_BIN, "inspect", "-f", "{{.Config.Image}}", cid],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _fib_from_host_network(image: str) -> str:
    """A bind of /proc inside the bot shows the container network, not the host."""
    if not image:
        return ""
    try:
        proc = subprocess.run(
            [
                DOCKER_BIN,
                "run",
                "--rm",
                "--network",
                "host",
                "--entrypoint",
                "cat",
                image,
                "/proc/net/fib_trie",
            ],
            capture_output=True,
            text=True,
            timeout=40,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("host route lookup failed: %s", exc)
        return ""
    if proc.returncode != 0:
        log.warning("host route lookup failed: %s", proc.stderr.strip()[:300])
        return ""
    return proc.stdout


def _host_fib_text() -> str:
    mounted = _mounted_fib_text()
    try:
        endpoint_host, _port = parse_endpoint(configured_endpoint())
    except ValueError:
        endpoint_host = ""
    if endpoint_host and endpoint_host in mounted:
        return mounted
    discovered = _fib_from_host_network(_own_image_name())
    if endpoint_host and endpoint_host in discovered:
        return discovered
    if len(discovered) > len(mounted):
        return discovered
    return mounted


def _compute_local_hosts() -> set[str]:
    """Hosts that belong to this machine and must use the local docker socket."""
    hosts = {"localhost", "127.0.0.1", "::1"}
    try:
        host, _port = parse_endpoint(configured_endpoint())
        hosts.add(host.lower())
    except ValueError:
        pass
    hosts.update(ip.lower() for ip in local_ips_from_fib(_host_fib_text()))
    return hosts


def local_host_set() -> set[str]:
    global _LOCAL_HOSTS_CACHE
    if _LOCAL_HOSTS_CACHE is None:
        _LOCAL_HOSTS_CACHE = _compute_local_hosts()
    return set(_LOCAL_HOSTS_CACHE)


def endpoint_is_local(host: str) -> bool:
    return host.strip().lower() in local_host_set()


def pick_awg_container(configured: str, names: list[str]) -> str:
    """Choose a running AmneziaWG container without inventing a name."""
    valid: list[str] = []
    seen: set[str] = set()
    for name in names:
        cleaned = name.strip()
        if not valid_container(cleaned) or cleaned in seen:
            continue
        seen.add(cleaned)
        valid.append(cleaned)
    if configured and configured in seen:
        return configured
    for preferred in _PREFERRED_CONTAINERS:
        if preferred in seen:
            return preferred
    awg_names = [name for name in valid if "awg" in name.lower()]
    if len(awg_names) == 1:
        return awg_names[0]
    shown = ", ".join(valid) if valid else "нет запущенных контейнеров"
    raise RuntimeError(f"Не найден контейнер AmneziaWG. Сейчас запущены: {shown}")


def read_bot_public_key() -> str:
    path = Path(f"{SSH_IDENTITY_FILE}.pub")
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("ssh-"):
                return line
    except OSError:
        return ""
    return ""


def _auth_failure(text: str) -> bool:
    lowered = text.lower()
    markers = (
        "permission denied (publickey",
        "permission denied, please try again",
        "too many authentication failures",
        "no more authentication methods",
        "authentication failed",
    )
    return any(marker in lowered for marker in markers)


def _lock_for(key: str) -> asyncio.Lock:
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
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
    def __init__(
        self,
        server_config: ServerConfig | None = None,
        db: ServersDB | None = None,
    ) -> None:
        """Initialize with optional server config. If not provided, uses env vars."""
        self.db = db
        if server_config:
            self.server_id = server_config.id
            self.container = server_config.container or ""
            self.endpoint_host, self.endpoint_port = parse_endpoint(server_config.endpoint)
            self.dns1 = server_config.dns1
            self.dns2 = server_config.dns2
            self.mtu = server_config.mtu
            self.keepalive = server_config.keepalive
            self.server_name = server_config.server_name
            self.ssh_host = (server_config.ssh_host or "").strip()
            self.ssh_user = (server_config.ssh_user or "root").strip() or "root"
            self.ssh_port = int(server_config.ssh_port or 22)
        else:
            self.server_id = None
            self.container = os.getenv("AWG_CONTAINER", "amnezia-awg2")
            self.endpoint_host, self.endpoint_port = parse_endpoint(configured_endpoint())
            self.dns1 = os.getenv("DNS1", "1.1.1.1")
            self.dns2 = os.getenv("DNS2", "1.0.0.1")
            self.mtu = os.getenv("MTU", "1280")
            self.keepalive = os.getenv("KEEPALIVE", "25")
            self.server_name = os.getenv("SERVER_NAME", "AmneziaWG")
            self.ssh_host = ""
            self.ssh_user = "root"
            self.ssh_port = 22

    def uses_ssh(self) -> bool:
        # Empty ssh_host and an endpoint of this machine stay on the local socket.
        if not self.ssh_host:
            return False
        if endpoint_is_local(self.endpoint_host):
            return False
        return True

    def _lock_key(self) -> str:
        host = self.ssh_host.lower() if self.uses_ssh() else "local"
        return f"{host}|{self.endpoint_host.lower()}:{self.endpoint_port}"

    def _lock(self) -> asyncio.Lock:
        return _lock_for(self._lock_key())

    def _validate_remote(self) -> None:
        if not valid_user(self.ssh_user):
            raise RuntimeError(f"Некорректный SSH-пользователь: {self.ssh_user!r}")
        if not valid_host(self.ssh_host):
            raise RuntimeError(f"Некорректный SSH-хост: {self.ssh_host!r}")
        if not 1 <= int(self.ssh_port) <= 65535:
            raise RuntimeError(f"Некорректный SSH-порт: {self.ssh_port!r}")

    def _ssh_argv(self, docker_args: list[str]) -> list[str]:
        self._validate_remote()
        remote = shlex.join([DOCKER_BIN, *docker_args])
        return [
            "ssh",
            "-F",
            "/dev/null",
            "-i",
            SSH_IDENTITY_FILE,
            "-p",
            str(int(self.ssh_port)),
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={SSH_KNOWN_HOSTS}",
            "-o",
            "RequestTTY=no",
            f"{self.ssh_user}@{self.ssh_host}",
            remote,
        ]

    async def _run(self, argv: list[str], input_text: str | None, timeout: float = 45) -> str:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        payload = None if input_text is None else input_text.encode()
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            where = f"ssh {self.ssh_user}@{self.ssh_host}" if self.uses_ssh() else "local docker"
            raise RuntimeError(f"{where}: команда превысила таймаут {int(timeout)} с")
        if proc.returncode != 0:
            err = "\n".join(
                part
                for part in (
                    stderr.decode(errors="replace").strip(),
                    stdout.decode(errors="replace").strip(),
                )
                if part
            )
            if self.uses_ssh() and _auth_failure(err):
                raise SshAuthError(
                    self.ssh_user,
                    self.ssh_host,
                    int(self.ssh_port),
                    err,
                    read_bot_public_key(),
                )
            where = f"ssh {self.ssh_user}@{self.ssh_host}" if self.uses_ssh() else "local docker"
            shown = " ".join(argv[1:8]) if argv and argv[0] == "ssh" else " ".join(argv[:8])
            detail = err[:800]
            raise RuntimeError(f"{where}: {shown} failed ({proc.returncode}): {detail}")
        return stdout.decode(errors="replace")

    async def _docker(self, *args: str, input_text: str | None = None) -> str:
        if any("\x00" in arg or not isinstance(arg, str) for arg in args):
            raise RuntimeError("Некорректные аргументы docker")
        if self.uses_ssh():
            argv = self._ssh_argv(list(args))
        else:
            argv = [DOCKER_BIN, *args]
        return await self._run(argv, input_text)

    async def _exec(self, *cmd: str, input_text: str | None = None) -> str:
        if not valid_container(self.container):
            raise RuntimeError(
                f"Некорректное имя контейнера {self.container!r}. Команда не выполнена."
            )
        for part in cmd:
            if not isinstance(part, str) or "\x00" in part or "\n" in part:
                raise RuntimeError("Некорректный аргумент команды в контейнере")
        return await self._docker("exec", "-i", self.container, *cmd, input_text=input_text)

    async def _read(self, path: str) -> str:
        if not valid_remote_path(path):
            raise RuntimeError(f"Некорректный путь: {path!r}")
        return (await self._exec("cat", path)).strip()

    async def _write(self, path: str, content: str) -> None:
        if not valid_remote_path(path):
            raise RuntimeError(f"Некорректный путь: {path!r}")
        await self._exec("tee", path, input_text=content)

    async def _resolve_container_unlocked(self) -> str:
        raw = await self._docker("ps", "--format", "{{.Names}}")
        chosen = pick_awg_container(self.container, raw.splitlines())
        if chosen != self.container:
            log.info(
                "server %s endpoint %s container %s -> %s",
                self.server_id,
                self.endpoint_host,
                self.container or "-",
                chosen,
            )
            self.container = chosen
            if self.db is not None and self.server_id:
                self.db.update_server(self.server_id, container=chosen)
        else:
            self.container = chosen
        return chosen

    async def resolve_container(self) -> str:
        async with self._lock():
            return await self._resolve_container_unlocked()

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

    def _apply_listen_port(self, params: dict[str, str]) -> None:
        port = endpoint_port_for_client(self.endpoint_port, params)
        if port == self.endpoint_port:
            return
        log.warning(
            "server %s stored endpoint port %s but awg0.conf ListenPort is %s; using ListenPort",
            self.server_id,
            self.endpoint_port,
            port,
        )
        self.endpoint_port = port
        if self.db is not None and self.server_id:
            self.db.update_server(self.server_id, endpoint=f"{self.endpoint_host}:{port}")

    def _require_wg_key(self, value: str, label: str) -> str:
        cleaned = value.strip()
        if not _WG_KEY_RE.fullmatch(cleaned):
            raise RuntimeError(f"awg вернул некорректное значение ({label})")
        return cleaned

    async def issue(self, owner_label: str, owner_id: str) -> IssuedKey:
        async with self._lock():
            await self._resolve_container_unlocked()
            conf = await self._read(CONF_PATH)
            params = self._parse_server_params(conf)
            self._apply_listen_port(params)
            where = f"ssh {self.ssh_user}@{self.ssh_host}" if self.uses_ssh() else "local docker"
            log.info(
                "issue server=%s endpoint=%s via=%s container=%s",
                self.server_id,
                f"{self.endpoint_host}:{self.endpoint_port}",
                where,
                self.container,
            )
            server_pub = self._require_wg_key(await self._read(SERVER_PUB_PATH), "server public key")
            clients_raw = await self._read(CLIENTS_PATH)
            table = self._load_clients(clients_raw)

            private_key = self._require_wg_key(await self._exec("awg", "genkey"), "private key")
            public_key = self._require_wg_key(
                await self._exec("awg", "pubkey", input_text=private_key + "\n"),
                "public key",
            )
            psk = self._require_wg_key(await self._exec("awg", "genpsk"), "psk")
            address = self._next_ip(self._used_ips(conf))
            if not re.fullmatch(r"10\.8\.1\.(?:[1-9]|[1-9]\d|1\d{2}|2[0-4]\d|25[0-4])/32", address):
                raise RuntimeError(f"Некорректный адрес клиента: {address}")
            slot = self._next_slot_for_owner(table, owner_id)
            client_name = self._unique_client_name(owner_label, owner_id, slot, address)

            new_conf = self._append_peer(conf, public_key, psk, address)
            new_clients = self._update_clients_table(table, public_key, client_name, address)

            await self._write(CONF_PATH, new_conf + "\n")
            await self._write(CLIENTS_PATH, new_clients + "\n")

            suffix = re.sub(r"[^A-Za-z0-9]", "", public_key)[:12] or "peer"
            remote_psk = f"/tmp/psk_{suffix}.key"
            try:
                await self._write(remote_psk, psk + "\n")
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
                try:
                    await self._exec("rm", "-f", remote_psk)
                except Exception:
                    log.warning("temporary psk file was not removed for server %s", self.server_id)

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
