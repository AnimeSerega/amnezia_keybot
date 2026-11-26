"""Server configuration storage and management."""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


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


class ServersDB:
    """SQLite database for server configurations."""

    def __init__(self, db_path: str = "/data/servers.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        """Initialize database schema."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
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
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(servers)")}
            alters = {
                "ssh_host": "TEXT NOT NULL DEFAULT ''",
                "ssh_user": "TEXT NOT NULL DEFAULT 'root'",
                "ssh_port": "INTEGER NOT NULL DEFAULT 22",
            }
            for column, ddl in alters.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE servers ADD COLUMN {column} {ddl}")
            conn.commit()

    def add_server(self, name: str, container: str, endpoint: str,
                   dns1: str = "1.1.1.1", dns2: str = "1.0.0.1",
                   mtu: str = "1280", keepalive: str = "25",
                   server_name: str = "AmneziaWG",
                   ssh_host: str = "", ssh_user: str = "root",
                   ssh_port: int = 22) -> Optional[ServerConfig]:
        """Add a new server configuration."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.execute("""
                    INSERT INTO servers
                    (name, container, endpoint, dns1, dns2, mtu, keepalive, server_name,
                     ssh_host, ssh_user, ssh_port)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    name, container, endpoint, dns1, dns2, mtu, keepalive, server_name,
                    ssh_host, ssh_user, ssh_port,
                ))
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
                "SELECT * FROM servers WHERE id = ?", (server_id,)
            ).fetchone()
            if row:
                return ServerConfig(**dict(row))
        return None

    def list_active_servers(self) -> list[ServerConfig]:
        """List all active servers."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM servers WHERE is_active = 1 ORDER BY name"
            ).fetchall()
            return [ServerConfig(**dict(row)) for row in rows]

    def list_all_servers(self) -> list[ServerConfig]:
        """List all servers (including inactive)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM servers ORDER BY name"
            ).fetchall()
            return [ServerConfig(**dict(row)) for row in rows]

    def set_active(self, server_id: int, is_active: bool) -> bool:
        """Enable or disable a server."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                "UPDATE servers SET is_active = ? WHERE id = ?",
                (is_active, server_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    def update_server(self, server_id: int, **kwargs) -> Optional[ServerConfig]:
        """Update server configuration fields."""
        # Only allow specific fields to be updated
        allowed_fields = {
            'name', 'container', 'endpoint', 'dns1', 'dns2',
            'mtu', 'keepalive', 'server_name',
            'ssh_host', 'ssh_user', 'ssh_port',
        }
        updates = {k: v for k, v in kwargs.items() if k in allowed_fields}

        if not updates:
            return self.get_server(server_id)

        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        values = list(updates.values()) + [server_id]

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(f"UPDATE servers SET {set_clause} WHERE id = ?", values)
            conn.commit()

        return self.get_server(server_id)
