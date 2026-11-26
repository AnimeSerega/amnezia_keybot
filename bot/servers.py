"""Server configuration storage and management."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_SERVER_COLUMNS = (
    "id, name, container, endpoint, dns1, dns2, mtu, keepalive, "
    "server_name, is_active, created_at, ssh_host, ssh_user, ssh_port"
)


@dataclass
class ServerConfig:
    """Configuration for a single Amnezia server."""

    id: int
    name: str
    container: str
    endpoint: str
    dns1: str = "1.1.1.1"
    dns2: str = "1.0.0.1"
    mtu: str = "1280"
    keepalive: str = "25"
    server_name: str = "AmneziaWG"
    is_active: bool = True
    created_at: str | None = None
    ssh_host: str = ""
    ssh_user: str = "root"
    ssh_port: int = 22


def _config_from_row(row: sqlite3.Row) -> ServerConfig:
    data = dict(row)
    port = data.get("ssh_port")
    if port is None or port == "":
        port = 22
    return ServerConfig(
        id=int(data["id"]),
        name=data["name"],
        container=data.get("container") or "",
        endpoint=data["endpoint"],
        dns1=data.get("dns1") or "1.1.1.1",
        dns2=data.get("dns2") or "1.0.0.1",
        mtu=str(data.get("mtu") or "1280"),
        keepalive=str(data.get("keepalive") or "25"),
        server_name=data.get("server_name") or "AmneziaWG",
        is_active=bool(data.get("is_active", 1)),
        created_at=data.get("created_at"),
        ssh_host=(data.get("ssh_host") or "").strip(),
        ssh_user=(data.get("ssh_user") or "root").strip() or "root",
        ssh_port=int(port),
    )


class ServersDB:
    """SQLite database for server configurations."""

    def __init__(self, db_path: str = "/data/servers.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        """Initialize database schema."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    container TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    dns1 TEXT DEFAULT '1.1.1.1',
                    dns2 TEXT DEFAULT '1.0.0.1',
                    mtu TEXT DEFAULT '1280',
                    keepalive TEXT DEFAULT '25',
                    server_name TEXT DEFAULT 'AmneziaWG',
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    ssh_host TEXT DEFAULT '',
                    ssh_user TEXT DEFAULT 'root',
                    ssh_port INTEGER DEFAULT 22
                )
                """
            )
            self._migrate(conn)
            conn.commit()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Add columns introduced after the first multi-server release."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(servers)")}
        additions = (
            ("ssh_host", "ssh_host TEXT DEFAULT ''"),
            ("ssh_user", "ssh_user TEXT DEFAULT 'root'"),
            ("ssh_port", "ssh_port INTEGER DEFAULT 22"),
        )
        for name, ddl in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE servers ADD COLUMN {ddl}")

    def add_server(
        self,
        name: str,
        container: str,
        endpoint: str,
        dns1: str = "1.1.1.1",
        dns2: str = "1.0.0.1",
        mtu: str = "1280",
        keepalive: str = "25",
        server_name: str = "AmneziaWG",
        ssh_host: str = "",
        ssh_user: str = "root",
        ssh_port: int = 22,
    ) -> Optional[ServerConfig]:
        """Add a new server configuration."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO servers
                    (name, container, endpoint, dns1, dns2, mtu, keepalive,
                     server_name, ssh_host, ssh_user, ssh_port)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        container,
                        endpoint,
                        dns1,
                        dns2,
                        mtu,
                        keepalive,
                        server_name,
                        ssh_host,
                        ssh_user or "root",
                        int(ssh_port),
                    ),
                )
                conn.commit()
                return self.get_server(cursor.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def remove_server(self, server_id: int) -> bool:
        """Remove a server configuration."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute("DELETE FROM servers WHERE id = ?", (server_id,))
            conn.commit()
            return cursor.rowcount > 0

    def get_server(self, server_id: int) -> Optional[ServerConfig]:
        """Get server config by ID."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                f"SELECT {_SERVER_COLUMNS} FROM servers WHERE id = ?",
                (server_id,),
            ).fetchone()
            if row:
                return _config_from_row(row)
        return None

    def list_active_servers(self) -> list[ServerConfig]:
        """List all active servers."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT {_SERVER_COLUMNS} FROM servers WHERE is_active = 1 ORDER BY name"
            ).fetchall()
            return [_config_from_row(row) for row in rows]

    def list_all_servers(self) -> list[ServerConfig]:
        """List all servers (including inactive)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT {_SERVER_COLUMNS} FROM servers ORDER BY name"
            ).fetchall()
            return [_config_from_row(row) for row in rows]

    def set_active(self, server_id: int, is_active: bool) -> bool:
        """Enable or disable a server."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                "UPDATE servers SET is_active = ? WHERE id = ?",
                (is_active, server_id),
            )
            conn.commit()
            return cursor.rowcount > 0

    def update_server(self, server_id: int, **kwargs) -> Optional[ServerConfig]:
        """Update server configuration fields."""
        allowed_fields = {
            "name",
            "container",
            "endpoint",
            "dns1",
            "dns2",
            "mtu",
            "keepalive",
            "server_name",
            "ssh_host",
            "ssh_user",
            "ssh_port",
        }
        updates = {key: value for key, value in kwargs.items() if key in allowed_fields}
        if not updates:
            return self.get_server(server_id)

        set_clause = ", ".join(f"{key} = ?" for key in updates)
        values = list(updates.values()) + [server_id]
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(f"UPDATE servers SET {set_clause} WHERE id = ?", values)
            conn.commit()
        return self.get_server(server_id)
