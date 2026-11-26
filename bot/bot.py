"""Telegram bot that issues AmneziaWG guest keys from multiple servers."""

from __future__ import annotations

import asyncio
import logging
import os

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

from awg import AwgManager
from servers import ServersDB, ServerConfig

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("amnezia_keybot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

# UI Constants
BTN_VPN = "Ключ vpn://"
BTN_CONF = "Файл .conf"
BTN_BOTH = "Оба формата"

db = ServersDB("/data/servers.db")
dp = Dispatcher()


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
    if not ADMIN_IDS:
        return True
    return user_id is not None and user_id in ADMIN_IDS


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


async def send_issued(message: Message, mode: str, server_config: ServerConfig, user) -> None:
    status = await message.answer(f"Создаю новый ключ AmneziaWG на {server_config.name}…")
    try:
        label, owner_id = owner_parts(user)
        manager = AwgManager(server_config)
        issued = await manager.issue(label, owner_id)
    except Exception as e:
        logger.exception("Failed to issue key")
        await status.edit_text(f"Не удалось создать ключ: {str(e)}\n\nСмотри логи бота.")
        return

    caption = (
        f"Готово: <b>{issued.name}</b>\n"
        f"Сервер: <b>{server_config.name}</b>\n"
        f"IP: <code>{issued.address}</code>\n"
        f"Peer: <code>{issued.public_key[:20]}…</code>\n"
        f"Файл: <code>{issued.conf_filename}</code>"
    )

    if mode in {"vpn", "both"}:
        text = (
            f"{caption}\n\n"
            "Ключ для AmneziaVPN (vpn://):\n"
            f"<code>{issued.vpn_uri}</code>"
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
        await message.answer("❌ Нет доступных серверов. Свяжись с администратором.")
        return

    if len(servers) == 1:
        # Only one server, show key format directly
        srv = servers[0]
        await message.answer(
            f"Бот выдаёт новые гостевые ключи AmneziaWG с сервера <b>{srv.name}</b>.\n\n"
            "• vpn:// — вставляется в приложение AmneziaVPN\n"
            "• .conf — открывается в AmneziaWG или на роутере\n\n"
            "Выбери формат кнопкой внизу. Каждое нажатие создаёт новый peer.",
            reply_markup=reply_keyboard(),
            parse_mode="HTML",
        )
    else:
        # Multiple servers, choose first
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
        await message.answer("❌ Нет доступных серверов.")
        return

    if len(servers) == 1:
        await message.answer(
            "Выбери формат ключа:",
            reply_markup=reply_keyboard(),
        )
    else:
        await message.answer(
            "Выбери сервер:",
            reply_markup=servers_keyboard(),
        )


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("Доступ только для администраторов.")
        return

    await message.answer(
        "👨‍💼 Управление серверами:",
        reply_markup=admin_keyboard(),
    )


@dp.message(F.text.in_({BTN_VPN, BTN_CONF, BTN_BOTH}))
async def on_reply_button(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return

    servers = db.list_active_servers()
    if not servers:
        await message.answer("❌ Нет доступных серверов.")
        return

    mode = mode_from_text(message.text)
    if not mode:
        return

    # Use first server if only one, otherwise ask to choose
    if len(servers) == 1:
        await send_issued(message, mode, servers[0], message.from_user)
    else:
        await message.answer(
            "Выбери сервер:",
            reply_markup=servers_keyboard(),
        )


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
    await callback.message.edit_text(
        f"Выбран сервер: <b>{server.name}</b>\n\nВыбери формат ключа:",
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


# Admin callbacks
@dp.callback_query(F.data == "admin:add_server")
async def admin_add_server_start(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    await callback.answer()
    msg = await callback.message.answer(
        "Для добавления сервера отправь команду в формате:\n\n"
        "<code>/add_server name host:port</code>\n\n"
        "Например:\n"
        "<code>/add_server US 189.12.54.24:33432</code>\n\n"
        "Дополнительно можно указать DNS и другие параметры опциями:\n"
        "<code>/add_server name host:port --dns1 8.8.8.8 --dns2 8.8.4.4</code>",
        parse_mode="HTML",
    )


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
        text = "❌ Нет серверов в БД."
    else:
        lines = ["📋 Серверы:\n"]
        for srv in servers:
            status = "✅" if srv.is_active else "⛔"
            lines.append(f"{status} <b>ID {srv.id}: {srv.name}</b>\n"
                        f"   Контейнер: {srv.container}\n"
                        f"   Endpoint: {srv.endpoint}")
        text = "\n".join(lines)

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

    server_id = int((callback.data or "").split(":", 1)[-1])
    server = db.get_server(server_id)
    if not server:
        await callback.answer("Сервер не найден.", show_alert=True)
        return

    await callback.answer()
    buttons = [
        [InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"admin:del_do:{server_id}"),
         InlineKeyboardButton(text="❌ Отмена", callback_data="admin:remove_server")],
    ]

    await callback.message.edit_text(
        f"Удалить сервер <b>{server.name}</b>?\n\n"
        "Это действие необратимо.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("admin:del_do:"))
async def admin_delete_server(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    server_id = int((callback.data or "").split(":", 1)[-1])
    server = db.get_server(server_id)

    if db.remove_server(server_id):
        await callback.answer(f"✅ Сервер {server.name} удален.")
        await callback.message.edit_text(
            f"✅ Сервер <b>{server.name}</b> удален.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:back")]]
            ),
        )
    else:
        await callback.answer("❌ Ошибка при удалении.", show_alert=True)


@dp.callback_query(F.data == "admin:back")
async def admin_back(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Только для админов.", show_alert=True)
        return

    await callback.answer()
    await callback.message.edit_text(
        "👨‍💼 Управление серверами:",
        reply_markup=admin_keyboard(),
    )


@dp.message(Command("add_server"))
async def cmd_add_server(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("Доступ только для администраторов.")
        return

    args = message.text.split()
    if len(args) < 3:
        await message.answer(
            "Формат: <code>/add_server name host:port</code>\n\n"
            "Пример: <code>/add_server US 189.12.54.24:33432</code>",
            parse_mode="HTML",
        )
        return

    name = args[1]
    endpoint = args[2]

    # Parse optional parameters
    kwargs = {
        'dns1': '1.1.1.1',
        'dns2': '1.0.0.1',
        'mtu': '1280',
        'keepalive': '25',
        'server_name': 'AmneziaWG',
    }

    # Parse --key value pairs
    i = 3
    while i < len(args):
        if args[i].startswith('--'):
            key = args[i][2:]  # Remove --
            if i + 1 < len(args) and not args[i + 1].startswith('--'):
                kwargs[key] = args[i + 1]
                i += 2
            else:
                i += 1
        else:
            i += 1

    # Extract container name (default from endpoint IP or use name)
    container = f"amnezia-{name.lower()}"

    server = db.add_server(
        name=name,
        container=container,
        endpoint=endpoint,
        **kwargs
    )

    if server:
        await message.answer(
            f"✅ Сервер <b>{name}</b> добавлен!\n\n"
            f"ID: {server.id}\n"
            f"Контейнер: {server.container}\n"
            f"Endpoint: {server.endpoint}",
            parse_mode="HTML",
        )
    else:
        await message.answer(
            f"❌ Ошибка: сервер с именем <b>{name}</b> уже существует.",
            parse_mode="HTML",
        )


async def main() -> None:
    bot = Bot(BOT_TOKEN)
    me = await bot.get_me()
    logger.info("Starting @%s", me.username)

    # Initialize with default server if none exist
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
        logger.info(f"Created default server: {default_name}")

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
