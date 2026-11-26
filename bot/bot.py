"""Telegram bot that issues AmneziaWG guest keys from multiple servers."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import shlex

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from awg import (
    AwgManager,
    SshAuthError,
    endpoint_is_local,
    parse_endpoint,
    valid_container,
    valid_host,
    valid_user,
)
from servers import ServerConfig, ServersDB

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("amnezia_keybot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

BTN_VPN = "Ключ vpn://"
BTN_CONF = "Файл .conf"
BTN_BOTH = "Оба формата"

ADD_SERVER_HELP = (
    "Формат: <code>/add_server имя host:port</code>\n"
    "[--container имя] [--ssh-host host] [--ssh-user root] [--ssh-port 22]\n"
    "[--dns1 1.1.1.1] [--dns2 1.0.0.1] [--mtu 1280] [--keepalive 25]\n\n"
    "Пример:\n"
    "<code>/add_server ES 132.243.66.37:33432</code>\n\n"
    "Если host — это другой сервер, бот подключается к нему по SSH и "
    "сам выбирает запущенный контейнер AmneziaWG "
    "(сначала указанный --container, затем amnezia-awg2, amnezia-awg "
    "или единственный контейнер с awg в имени).\n"
    "На удалённый сервер нужно один раз добавить публичный ключ бота "
    "в <code>/root/.ssh/authorized_keys</code>."
)

_ADD_OPTIONS = {
    "dns1",
    "dns2",
    "mtu",
    "keepalive",
    "server_name",
    "container",
    "ssh_host",
    "ssh_user",
    "ssh_port",
}

db = ServersDB("/data/servers.db")
dp = Dispatcher()


class CommandUsage(Exception):
    pass


def reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_VPN), KeyboardButton(text=BTN_CONF)],
            [KeyboardButton(text=BTN_BOTH)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выбери формат ключа",
    )


def servers_keyboard() -> InlineKeyboardMarkup | None:
    """Create keyboard with available servers."""
    servers = db.list_active_servers()
    if not servers:
        return None
    buttons = [
        [InlineKeyboardButton(text=srv.name, callback_data=f"server:{srv.id}")]
        for srv in servers
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def key_format_keyboard(server_id: int) -> InlineKeyboardMarkup:
    """Create keyboard for key format selection."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=BTN_VPN, callback_data=f"issue:vpn:{server_id}")],
            [InlineKeyboardButton(text=BTN_CONF, callback_data=f"issue:conf:{server_id}")],
            [InlineKeyboardButton(text=BTN_BOTH, callback_data=f"issue:both:{server_id}")],
        ]
    )


def admin_keyboard() -> InlineKeyboardMarkup:
    """Admin management keyboard."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить сервер", callback_data="admin:add_server")],
            [InlineKeyboardButton(text="🗑️ Удалить сервер", callback_data="admin:remove_server")],
            [InlineKeyboardButton(text="📋 Список серверов", callback_data="admin:list_servers")],
        ]
    )


def allowed(user_id: int | None) -> bool:
    """Любой пользователь Telegram может получить ключ. ADMIN_IDS — только админка."""
    return user_id is not None


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMIN_IDS


def owner_parts(message_from) -> tuple[str, str]:
    """Return (human label with telegram id, bare telegram id)."""
    owner_id = str(message_from.id)
    parts = []
    if message_from.username:
        parts.append(f"@{message_from.username}")
    name = " ".join(
        x for x in [message_from.first_name, message_from.last_name] if x
    ).strip()
    if name:
        parts.append(name)
    parts.append(owner_id)
    return " · ".join(parts), owner_id


def mode_from_text(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = text.strip()
    mapping = {
        BTN_VPN: "vpn",
        BTN_CONF: "conf",
        BTN_BOTH: "both",
        "ключ": "vpn",
        "ключ vpn://": "vpn",
        "файл": "conf",
        "файл .conf": "conf",
        "оба": "both",
        "оба формата": "both",
    }
    return mapping.get(cleaned.lower(), mapping.get(cleaned))


def valid_server_name(value: str) -> bool:
    if not value or len(value) > 40:
        return False
    if any(ord(ch) < 32 or ch.isspace() for ch in value):
        return False
    return not any(ch in "\\\"'`$;&|<>(){}[]!*?~" for ch in value)


def valid_title(value: str) -> bool:
    if not value or len(value) > 64:
        return False
    return all(ch.isprintable() and ch not in "\r\n" for ch in value)


def valid_number(value: str, low: int, high: int) -> bool:
    return value.isdigit() and low <= int(value) <= high


def access_text(server: ServerConfig) -> str:
    host = server.endpoint.split(":", 1)[0]
    if server.ssh_host and not endpoint_is_local(host):
        return f"SSH {server.ssh_user}@{server.ssh_host}:{server.ssh_port}"
    return "локальный Docker"


def parse_add_server(text: str) -> dict:
    try:
        args = shlex.split(text or "")
    except ValueError as exc:
        raise ValueError("Не удалось разобрать аргументы. Проверьте кавычки.") from exc
    if not args:
        raise CommandUsage()
    args[0] = args[0].split("@", 1)[0]
    if len(args) < 3:
        raise CommandUsage()

    name = args[1]
    endpoint = args[2]
    if not valid_server_name(name):
        raise ValueError(
            "Имя сервера: до 40 символов, без пробелов и символов оболочки "
            "($, ;, |, кавычки и т.п.)."
        )

    options: dict[str, str] = {}
    index = 3
    while index < len(args):
        token = args[index]
        if not token.startswith("--"):
            raise ValueError(f"Лишний аргумент: {token}")
        key = token[2:].replace("-", "_")
        if key not in _ADD_OPTIONS:
            raise ValueError(
                f"Неизвестная опция --{key.replace('_', '-')}. "
                "Доступны: --container, --ssh-host, --ssh-user, --ssh-port, "
                "--dns1, --dns2, --mtu, --keepalive, --server-name."
            )
        if index + 1 >= len(args) or args[index + 1].startswith("--"):
            raise ValueError(f"У опции --{key.replace('_', '-')} нет значения.")
        options[key] = args[index + 1]
        index += 2

    endpoint_host, endpoint_port = parse_endpoint(endpoint)
    normalized_endpoint = f"{endpoint_host}:{endpoint_port}"

    container = options.get("container", "")
    if container and not valid_container(container):
        raise ValueError(
            "Имя контейнера может содержать только буквы, цифры, точку, _ и -."
        )

    explicit_ssh_host = options.get("ssh_host")
    if explicit_ssh_host is not None:
        if not valid_host(explicit_ssh_host):
            raise ValueError("Некорректный --ssh-host.")
        ssh_host = explicit_ssh_host
    elif endpoint_is_local(endpoint_host):
        ssh_host = ""
    else:
        ssh_host = endpoint_host

    ssh_user = options.get("ssh_user", "root")
    if not valid_user(ssh_user):
        raise ValueError("Некорректный --ssh-user.")

    ssh_port_s = options.get("ssh_port", "22")
    if not valid_number(ssh_port_s, 1, 65535):
        raise ValueError("SSH-порт должен быть числом от 1 до 65535.")

    dns1 = options.get("dns1", "1.1.1.1")
    dns2 = options.get("dns2", "1.0.0.1")
    if not valid_host(dns1) or not valid_host(dns2):
        raise ValueError("DNS должен быть IPv4 или доменом.")

    mtu = options.get("mtu", "1280")
    keepalive = options.get("keepalive", "25")
    if not valid_number(mtu, 576, 9000):
        raise ValueError("MTU должен быть числом от 576 до 9000.")
    if not valid_number(keepalive, 0, 65535):
        raise ValueError("Keepalive должен быть числом от 0 до 65535.")

    server_name = options.get("server_name", "AmneziaWG")
    if not valid_title(server_name):
        raise ValueError("Некорректное имя в --server-name.")

    return {
        "name": name,
        "container": container,
        "endpoint": normalized_endpoint,
        "dns1": dns1,
        "dns2": dns2,
        "mtu": mtu,
        "keepalive": keepalive,
        "server_name": server_name,
        "ssh_host": ssh_host,
        "ssh_user": ssh_user,
        "ssh_port": int(ssh_port_s),
    }


async def send_issued(message: Message, mode: str, server_config: ServerConfig, user) -> None:
    status = await message.answer(f"Создаю новый ключ AmneziaWG на {server_config.name}…")
    try:
        label, owner_id = owner_parts(user)
        manager = AwgManager(server_config, db)
        issued = await manager.issue(label, owner_id)
    except SshAuthError as exc:
        logger.warning("SSH auth failed for %s@%s", exc.user, exc.host)
        await status.edit_text(exc.as_html(), parse_mode="HTML")
        return
    except Exception as exc:
        logger.exception("Failed to issue key")
        await status.edit_text(f"Не удалось создать ключ:\n{exc}")
        return

    caption = (
        f"Готово: <b>{html.escape(issued.name)}</b>\n"
        f"Сервер: <b>{html.escape(server_config.name)}</b>\n"
        f"Endpoint: <code>{html.escape(manager.endpoint_host)}:{manager.endpoint_port}</code>\n"
        f"IP: <code>{html.escape(issued.address)}</code>\n"
        f"Peer: <code>{html.escape(issued.public_key[:20])}…</code>\n"
        f"Файл: <code>{html.escape(issued.conf_filename)}</code>"
    )

    if mode in {"vpn", "both"}:
        text = (
            f"{caption}\n\n"
            "Ключ для AmneziaVPN (vpn://):\n"
            f"<code>{html.escape(issued.vpn_uri)}</code>"
        )
        if len(text) <= 4000:
            await status.edit_text(text, parse_mode="HTML")
        else:
            await status.edit_text(
                f"{caption}\n\nКлюч слишком длинный для сообщения — отправляю файлом.",
                parse_mode="HTML",
            )
        vpn_name = issued.conf_filename.replace(".conf", ".vpn")
        await message.answer_document(
            BufferedInputFile(
                issued.vpn_uri.encode("utf-8"),
                filename=vpn_name,
            ),
            caption="Импортируй в AmneziaVPN",
        )

    if mode in {"conf", "both"}:
        if mode == "conf":
            await status.edit_text(caption, parse_mode="HTML")
        await message.answer_document(
            BufferedInputFile(
                issued.conf_text.encode("utf-8"),
                filename=issued.conf_filename,
            ),
            caption="Файл для AmneziaWG / роутера",
        )

    await message.answer(
        "Нужен ещё один ключ? Выбери сервер и формат.",
        reply_markup=reply_keyboard(),
    )


@dp.message(CommandStart())
@dp.message(Command("help"))
async def cmd_start(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return

    servers = db.list_active_servers()
    if not servers:
        await message.answer("Нет доступных серверов. Свяжись с администратором.")
        return

    if len(servers) == 1:
        srv = servers[0]
        await message.answer(
            f"Бот выдаёт новые гостевые ключи AmneziaWG с сервера <b>{html.escape(srv.name)}</b>.\n\n"
            "• vpn:// — вставляется в приложение AmneziaVPN\n"
            "• .conf — открывается в AmneziaWG или на роутере\n\n"
            "Выбери формат кнопкой внизу. Каждое нажатие создаёт новый peer.",
            reply_markup=reply_keyboard(),
            parse_mode="HTML",
        )
        return

    await message.answer(
        "Бот выдаёт новые гостевые ключи AmneziaWG.\n\n"
        "• vpn:// — вставляется в приложение AmneziaVPN\n"
        "• .conf — открывается в AmneziaWG или на роутере\n\n"
        "Выбери сервер:",
        reply_markup=servers_keyboard(),
        parse_mode="HTML",
    )


@dp.message(Command("key"))
async def cmd_key(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return

    servers = db.list_active_servers()
    if not servers:
        await message.answer("Нет доступных серверов.")
        return

    if len(servers) == 1:
        await message.answer("Выбери формат ключа:", reply_markup=reply_keyboard())
        return

    await message.answer("Выбери сервер:", reply_markup=servers_keyboard())


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("Доступ только для администраторов.")
        return

    await message.answer("Управление серверами:", reply_markup=admin_keyboard())


@dp.message(F.text.in_({BTN_VPN, BTN_CONF, BTN_BOTH}))
async def on_reply_button(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return

    servers = db.list_active_servers()
    if not servers:
        await message.answer("Нет доступных серверов.")
        return

    mode = mode_from_text(message.text)
    if not mode:
        return

    if len(servers) == 1:
        await send_issued(message, mode, servers[0], message.from_user)
        return

    await message.answer("Выбери сервер:", reply_markup=servers_keyboard())


@dp.callback_query(F.data.startswith("server:"))
async def on_server_select(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not allowed(user.id if user else None):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    server_id = int((callback.data or "").split(":", 1)[-1])
    server = db.get_server(server_id)
    if not server:
        await callback.answer("Сервер не найден.", show_alert=True)
        return

    await callback.answer()
    if callback.message:
        await callback.message.edit_text(
            f"Выбран сервер: <b>{html.escape(server.name)}</b>\n\nВыбери формат ключа:",
            reply_markup=key_format_keyboard(server_id),
            parse_mode="HTML",
        )


@dp.callback_query(F.data.startswith("issue:"))
async def on_issue(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not allowed(user.id if user else None):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) < 3:
        await callback.answer("Ошибка параметров.", show_alert=True)
        return

    mode = parts[1]
    server_id = int(parts[2])
    server = db.get_server(server_id)
    if not server:
        await callback.answer("Сервер не найден.", show_alert=True)
        return

    await callback.answer()
    if callback.message:
        await send_issued(callback.message, mode, server, user)


@dp.callback_query(F.data == "admin:add_server")
async def admin_add_server_start(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    await callback.answer()
    if callback.message:
        await callback.message.answer(ADD_SERVER_HELP, parse_mode="HTML")


@dp.callback_query(F.data == "admin:remove_server")
async def admin_remove_server_start(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    servers = db.list_all_servers()
    if not servers:
        await callback.answer("Нет серверов.", show_alert=True)
        return

    await callback.answer()
    buttons = [
        [InlineKeyboardButton(text=f"❌ {srv.name}", callback_data=f"admin:del_confirm:{srv.id}")]
        for srv in servers
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:back")])
    if callback.message:
        await callback.message.edit_text(
            "Выбери сервер для удаления:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )


@dp.callback_query(F.data == "admin:list_servers")
async def admin_list_servers(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    servers = db.list_all_servers()
    await callback.answer()
    if not servers:
        text = "Нет серверов в БД."
    else:
        lines = ["Серверы:\n"]
        for srv in servers:
            status = "✅" if srv.is_active else "⛔"
            container = srv.container or "определится при выдаче"
            lines.append(
                f"{status} <b>ID {srv.id}: {html.escape(srv.name)}</b>\n"
                f"   Контейнер: <code>{html.escape(container)}</code>\n"
                f"   Endpoint: <code>{html.escape(srv.endpoint)}</code>\n"
                f"   Доступ: {html.escape(access_text(srv))}"
            )
        text = "\n".join(lines)

    if callback.message:
        await callback.message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:back")]]
            ),
        )


@dp.callback_query(F.data.startswith("admin:del_confirm:"))
async def admin_confirm_delete(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    server_id = int((callback.data or "").rsplit(":", 1)[-1])
    server = db.get_server(server_id)
    if not server:
        await callback.answer("Сервер не найден.", show_alert=True)
        return

    await callback.answer()
    buttons = [
        [
            InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"admin:del_do:{server_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="admin:remove_server"),
        ],
    ]
    if callback.message:
        await callback.message.edit_text(
            f"Удалить сервер <b>{html.escape(server.name)}</b>?\n\nЭто действие необратимо.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )


@dp.callback_query(F.data.startswith("admin:del_do:"))
async def admin_delete_server(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    server_id = int((callback.data or "").rsplit(":", 1)[-1])
    server = db.get_server(server_id)
    if server is None:
        await callback.answer("Сервер не найден.", show_alert=True)
        return

    if db.remove_server(server_id):
        await callback.answer(f"Сервер {server.name} удалён.")
        if callback.message:
            await callback.message.edit_text(
                f"Сервер <b>{html.escape(server.name)}</b> удалён.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:back")]]
                ),
            )
        return

    await callback.answer("Ошибка при удалении.", show_alert=True)


@dp.callback_query(F.data == "admin:back")
async def admin_back(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    await callback.answer()
    if callback.message:
        await callback.message.edit_text(
            "Управление серверами:",
            reply_markup=admin_keyboard(),
        )


@dp.message(Command("add_server"))
async def cmd_add_server(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("Доступ только для администраторов.")
        return

    try:
        fields = parse_add_server(message.text or "")
    except CommandUsage:
        await message.answer(ADD_SERVER_HELP, parse_mode="HTML")
        return
    except ValueError as exc:
        await message.answer(str(exc))
        return

    name = fields.pop("name")
    server = db.add_server(name=name, **fields)
    if server is None:
        await message.answer(
            f"Сервер с именем {name} уже существует.",
        )
        return

    manager = AwgManager(server, db)
    try:
        container = await manager.resolve_container()
    except SshAuthError as exc:
        logger.warning("SSH auth failed while adding %s", exc.host)
        await message.answer(
            f"Сервер <b>{html.escape(name)}</b> записан.\n\n{exc.as_html()}",
            parse_mode="HTML",
        )
        return
    except Exception as exc:
        logger.exception("Failed to resolve container while adding a server")
        await message.answer(
            f"Сервер {name} записан, но контейнер AmneziaWG пока не найден:\n{exc}\n\n"
            "Когда контейнер будет запущен, запросите ключ ещё раз — бот найдёт его сам."
        )
        return

    saved = db.get_server(server.id) or server
    container_label = container or "определится при выдаче"
    access = access_text(saved)
    await message.answer(
        f"Сервер <b>{html.escape(saved.name)}</b> добавлен.\n\n"
        f"ID: {saved.id}\n"
        f"Контейнер: <code>{html.escape(container_label)}</code>\n"
        f"Endpoint: <code>{html.escape(saved.endpoint)}</code>\n"
        f"Доступ: {html.escape(access)}",
        parse_mode="HTML",
    )


def repair_ssh_targets() -> None:
    """A remote endpoint without ssh_host would be edited on this machine."""
    for srv in db.list_all_servers():
        try:
            host, _port = parse_endpoint(srv.endpoint)
        except ValueError:
            logger.warning("Skip server %s: bad endpoint %s", srv.name, srv.endpoint)
            continue
        if (srv.ssh_host or "").strip() or endpoint_is_local(host):
            continue
        db.update_server(
            srv.id,
            ssh_host=host,
            ssh_user=srv.ssh_user or "root",
            ssh_port=int(srv.ssh_port or 22),
        )
        logger.info("SSH target for %s set to %s", srv.name, host)


async def main() -> None:
    bot = Bot(BOT_TOKEN)
    me = await bot.get_me()
    logger.info("Starting @%s", me.username)
    repair_ssh_targets()

    servers = db.list_active_servers()
    if not servers:
        default_container = os.getenv("AWG_CONTAINER", "amnezia-awg2")
        default_endpoint = os.getenv("SERVER_ENDPOINT", "83.98.165.13:33432")
        default_name = os.getenv("SERVER_NAME", "Default")
        db.add_server(
            name=default_name,
            container=default_container,
            endpoint=default_endpoint,
            dns1=os.getenv("DNS1", "1.1.1.1"),
            dns2=os.getenv("DNS2", "1.0.0.1"),
            mtu=os.getenv("MTU", "1280"),
            keepalive=os.getenv("KEEPALIVE", "25"),
            server_name=default_name,
        )
        logger.info("Created default server: %s", default_name)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
