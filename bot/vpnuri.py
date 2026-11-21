"""Encode AmneziaVPN vpn:// links from AmneziaWG client configs."""

from __future__ import annotations

import base64
import json
import struct
import zlib
from dataclasses import dataclass


@dataclass
class ClientConfig:
    private_key: str
    public_key: str
    address: str
    server_public_key: str
    preshared_key: str
    endpoint_host: str
    endpoint_port: int
    dns1: str = "1.1.1.1"
    dns2: str = "1.0.0.1"
    mtu: str = "1280"
    keepalive: str = "25"
    jc: str = "5"
    jmin: str = "10"
    jmax: str = "50"
    s1: str = "12"
    s2: str = "12"
    s3: str = "12"
    s4: str = "12"
    h1: str = "1"
    h2: str = "2"
    h3: str = "3"
    h4: str = "4"
    header_protection_key: str = ""
    rekey_after_time: str = "100-120"
    rekey_timeout: str = "3-7"
    reject_after_time: str = "150-180"
    keepalive_timeout: str = "5-15"
    max_handshake_attempts: str = "15-20"
    random_trailers: str = "on"
    disable_cookies: str = "on"
    description: str = "AmneziaWG"


def build_conf(cfg: ClientConfig) -> str:
    lines = [
        "[Interface]",
        f"PrivateKey = {cfg.private_key}",
        f"Address = {cfg.address}",
        f"DNS = {cfg.dns1}, {cfg.dns2}",
        f"MTU = {cfg.mtu}",
        f"Jc = {cfg.jc}",
        f"Jmin = {cfg.jmin}",
        f"Jmax = {cfg.jmax}",
        f"S1 = {cfg.s1}",
        f"S2 = {cfg.s2}",
        f"S3 = {cfg.s3}",
        f"S4 = {cfg.s4}",
        f"H1 = {cfg.h1}",
        f"H2 = {cfg.h2}",
        f"H3 = {cfg.h3}",
        f"H4 = {cfg.h4}",
    ]
    if cfg.header_protection_key:
        lines.append(f"HeaderProtectionKey = {cfg.header_protection_key}")
    if cfg.rekey_after_time:
        lines.append(f"RekeyAfterTime = {cfg.rekey_after_time}")
    if cfg.rekey_timeout:
        lines.append(f"RekeyTimeout = {cfg.rekey_timeout}")
    if cfg.reject_after_time:
        lines.append(f"RejectAfterTime = {cfg.reject_after_time}")
    if cfg.keepalive_timeout:
        lines.append(f"KeepaliveTimeout = {cfg.keepalive_timeout}")
    if cfg.max_handshake_attempts:
        lines.append(f"MaxHandshakeAttempts = {cfg.max_handshake_attempts}")
    if cfg.random_trailers:
        lines.append(f"RandomTrailers = {cfg.random_trailers}")
    if cfg.disable_cookies:
        lines.append(f"DisableCookies = {cfg.disable_cookies}")

    lines.extend(
        [
            "",
            "[Peer]",
            f"PublicKey = {cfg.server_public_key}",
            f"PresharedKey = {cfg.preshared_key}",
            f"Endpoint = {cfg.endpoint_host}:{cfg.endpoint_port}",
            "AllowedIPs = 0.0.0.0/0, ::/0",
            f"PersistentKeepalive = {cfg.keepalive}",
            "",
        ]
    )
    return "\n".join(lines)


def _qcompress(data: bytes) -> bytes:
    compressed = zlib.compress(data, 9)
    return struct.pack(">I", len(data)) + compressed


def encode_vpn_uri(cfg: ClientConfig) -> str:
    conf = build_conf(cfg)
    last_config = {
        "config": conf,
        "hostName": cfg.endpoint_host,
        "port": cfg.endpoint_port,
        "client_ip": cfg.address.split("/")[0],
        "client_priv_key": cfg.private_key,
        "client_pub_key": cfg.public_key,
        "clientId": cfg.public_key,
        "server_pub_key": cfg.server_public_key,
        "psk_key": cfg.preshared_key,
        "mtu": cfg.mtu,
        "persistent_keep_alive": cfg.keepalive,
        "allowed_ips": ["0.0.0.0/0", "::/0"],
        "isObfuscationEnabled": True,
        "Jc": cfg.jc,
        "Jmin": cfg.jmin,
        "Jmax": cfg.jmax,
        "S1": cfg.s1,
        "S2": cfg.s2,
        "S3": cfg.s3,
        "S4": cfg.s4,
        "H1": cfg.h1,
        "H2": cfg.h2,
        "H3": cfg.h3,
        "H4": cfg.h4,
        "I1": "",
        "I2": "",
        "I3": "",
        "I4": "",
        "I5": "",
        "HeaderProtectionKey": cfg.header_protection_key,
        "RekeyAfterTime": cfg.rekey_after_time,
        "RekeyTimeout": cfg.rekey_timeout,
        "RejectAfterTime": cfg.reject_after_time,
        "KeepaliveTimeout": cfg.keepalive_timeout,
        "MaxHandshakeAttempts": cfg.max_handshake_attempts,
        "RandomTrailers": cfg.random_trailers,
        "DisableCookies": cfg.disable_cookies,
    }

    awg = {
        "last_config": json.dumps(last_config, ensure_ascii=False, indent=2),
        "port": str(cfg.endpoint_port),
        "transport_proto": "udp",
        "protocol_version": "3.1" if cfg.header_protection_key else "2",
        "isThirdPartyConfig": True,
        "Jc": cfg.jc,
        "Jmin": cfg.jmin,
        "Jmax": cfg.jmax,
        "S1": cfg.s1,
        "S2": cfg.s2,
        "S3": cfg.s3,
        "S4": cfg.s4,
        "H1": cfg.h1,
        "H2": cfg.h2,
        "H3": cfg.h3,
        "H4": cfg.h4,
        "I1": "",
        "I2": "",
        "I3": "",
        "I4": "",
        "I5": "",
        "HeaderProtectionKey": cfg.header_protection_key,
        "RekeyAfterTime": cfg.rekey_after_time,
        "RekeyTimeout": cfg.rekey_timeout,
        "RejectAfterTime": cfg.reject_after_time,
        "KeepaliveTimeout": cfg.keepalive_timeout,
        "MaxHandshakeAttempts": cfg.max_handshake_attempts,
        "RandomTrailers": cfg.random_trailers,
        "DisableCookies": cfg.disable_cookies,
    }

    outer = {
        "containers": [
            {
                "container": "amnezia-awg2",
                "awg": awg,
            }
        ],
        "defaultContainer": "amnezia-awg2",
        "description": cfg.description,
        "dns1": cfg.dns1,
        "dns2": cfg.dns2,
        "hostName": cfg.endpoint_host,
        "nameOverriddenByUser": True,
    }

    payload = _qcompress(json.dumps(outer, ensure_ascii=False).encode("utf-8"))
    return "vpn://" + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
