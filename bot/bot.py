"""Telegram bot that issues AmneziaWG guest keys."""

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

manager = AwgManager()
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


def inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=BTN_VPN, callback_data="issue:vpn")],
            [InlineKeyboardButton(text=BTN_CONF, callback_data="issue:conf")],
            [InlineKeyboardButton(text=BTN_BOTH, callback_data="issue:both")],
        ]
    )


def allowed(user_id: int | None) -> bool:
    if not ADMIN_IDS:
        return True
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


async def send_issued(message: Message, mode: str, user) -> None:
    status = await message.answer("Создаю новый ключ AmneziaWG…")
    try:
        label, owner_id = owner_parts(user)
        issued = await manager.issue(label, owner_id)
    except Exception:
        logger.exception("Failed to issue key")
        await status.edit_text("Не удалось создать ключ. Смотри логи бота.")
        return

    caption = (
        f"Готово: <b>{issued.name}</b>\n"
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
        "Нужен ещё один ключ? Жми кнопку внизу.",
        reply_markup=reply_keyboard(),
    )


@dp.message(CommandStart())
@dp.message(Command("help"))
async def cmd_start(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return
    await message.answer(
        "Бот выдаёт новые гостевые ключи AmneziaWG на этом сервере.\n\n"
        "• vpn:// — вставляется в приложение AmneziaVPN\n"
        "• .conf — открывается в AmneziaWG или на роутере\n\n"
        "Выбери формат кнопкой внизу. Каждое нажатие создаёт новый peer.",
        reply_markup=reply_keyboard(),
    )
    await message.answer("Или нажми сюда:", reply_markup=inline_keyboard())


@dp.message(Command("key"))
async def cmd_key(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return
    await message.answer(
        "Выбери формат ключа:",
        reply_markup=reply_keyboard(),
    )


@dp.message(F.text.in_({BTN_VPN, BTN_CONF, BTN_BOTH}))
async def on_reply_button(message: Message) -> None:
    if not allowed(message.from_user.id if message.from_user else None):
        await message.answer("Нет доступа.")
        return
    mode = mode_from_text(message.text)
    if not mode:
        return
    await send_issued(message, mode, message.from_user)


@dp.callback_query(F.data.startswith("issue:"))
async def on_issue(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not allowed(user.id if user else None):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    mode = (callback.data or "").split(":", 1)[-1]
    await callback.answer()
    if callback.message:
        await send_issued(callback.message, mode, user)


async def main() -> None:
    bot = Bot(BOT_TOKEN)
    me = await bot.get_me()
    logger.info("Starting @%s", me.username)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
