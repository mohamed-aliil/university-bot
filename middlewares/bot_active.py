from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery, PollAnswer

from config import settings
from database.crud import is_bot_active, is_bot_stop_notify, is_banned

# Telegram system / channel / anonymous group bot IDs that should never be replied to
_IGNORED_SENDER_IDS = {777000, 1087968824, 136817688}


class BotActiveMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user_id = None
        if isinstance(event, Message):
            # Only process regular private user chats — ignore groups, channels,
            # Channel Direct Messages (topic required), and Telegram system bots (e.g. 136817688).
            if (
                event.chat.type != "private"
                or getattr(event.chat, "is_direct_messages", False)
                or event.from_user is None
                or event.from_user.is_bot
                or event.from_user.id in _IGNORED_SENDER_IDS
            ):
                return
            user_id = event.from_user.id
        elif isinstance(event, CallbackQuery):
            if event.from_user is None or event.from_user.id in _IGNORED_SENDER_IDS:
                return
            user_id = event.from_user.id
        elif isinstance(event, PollAnswer):
            if event.user is None or event.user.id in _IGNORED_SENDER_IDS:
                return
            user_id = event.user.id

        # Completely ignore banned users across the entire bot (zero reply, zero alert, zero processing)
        if user_id and user_id not in settings.admin_ids and await is_banned(user_id):
            return

        if user_id and user_id not in settings.admin_ids and not is_bot_active():
            if is_bot_stop_notify():
                msg = "⛔ البوت متوقف حاليًا. يرجى المحاولة لاحقًا."
                if isinstance(event, Message):
                    await event.answer(msg)
                elif isinstance(event, CallbackQuery):
                    await event.answer(msg, show_alert=True)
            return

        return await handler(event, data)
