import logging
import time as time_module

from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import settings
from database.crud import (
    get_all_required_channels,
    is_admin_user,
    is_channel_verified,
    set_channel_verified,
)

logger = logging.getLogger(__name__)

# Cooldown: don't re-prompt the same user more than once per 30 seconds
_last_prompt: dict[int, float] = {}
_MAX_PROMPT_CACHE = 4000

# Cache of required channels with a TTL (seconds) — invalidated immediately on add/remove/update
_channels_cache: list | None = None
_channels_cache_time: float = 0.0
_channels_cache_ttl = 1800.0


def invalidate_channels_cache() -> None:
    global _channels_cache, _channels_cache_time
    _channels_cache = None
    _channels_cache_time = 0.0


async def _get_channels_cached():
    global _channels_cache, _channels_cache_time
    now = time_module.time()
    if _channels_cache is not None and now - _channels_cache_time < _channels_cache_ttl:
        return _channels_cache
    _channels_cache = await get_all_required_channels()
    _channels_cache_time = now
    return _channels_cache


class SubscriptionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        is_cb = isinstance(event, CallbackQuery)
        is_msg = isinstance(event, Message)
        if not (is_msg or is_cb):
            return await handler(event, data)

        if is_cb and event.data == "verify_subscription":
            return await handler(event, data)

        if is_msg and (event.chat.type != "private" or getattr(event.chat, "is_direct_messages", False)):
            return

        user = event.from_user
        if user is None or user.is_bot or user.id in (777000, 1087968824, 136817688):
            return

        # Skip primary and DB admins
        if user.id in settings.admin_ids or await is_admin_user(user.id):
            return await handler(event, data)

        channels = await _get_channels_cached()
        if not channels:
            return await handler(event, data)

        # Already fully verified (24h cache)
        if await is_channel_verified(user.id):
            return await handler(event, data)

        # Find the first channel the user is NOT a valid member of
        pending_channel = None
        had_api_error = False
        for ch in channels:
            try:
                member = await event.bot.get_chat_member(ch.chat_id, user.id)
                is_valid_member = (
                    member.status in ("member", "creator", "administrator")
                    or (member.status == "restricted" and getattr(member, "is_member", False))
                )
                if is_valid_member:
                    continue
                pending_channel = ch
                break
            except Exception as exc:
                logger.warning("Subscription check failed for channel %s: %s", ch.chat_id, exc)
                had_api_error = True
                continue

        if pending_channel is None:
            # Only persist 24h verification when all channel checks succeeded without API errors
            if not had_api_error:
                await set_channel_verified(user.id)
            return await handler(event, data)

        link_display = pending_channel.invite_link or pending_channel.chat_id
        if pending_channel.custom_message:
            text = pending_channel.custom_message
        else:
            text = (
                f"❗️ يجب الاشتراك في القناة أولاً لاستخدام البوت:\n\n"
                f"{link_display}\n\n"
                "بعد الاشتراك، اضغط على زر التحقق."
            )

        builder = InlineKeyboardBuilder()
        builder.button(text="لقد اشتركت", callback_data="verify_subscription")
        if pending_channel.invite_link and pending_channel.invite_link.startswith("http"):
            builder.button(text="اضغط للاشتراك", url=pending_channel.invite_link)
        builder.adjust(1)

        if is_cb:
            try:
                await event.answer("❗️ يجب الاشتراك في القناة الإجبارية أولاً.", show_alert=True)
            except Exception:
                pass
            now = time_module.time()
            if event.message and now - _last_prompt.get(user.id, 0) >= 30:
                _last_prompt[user.id] = now
                await event.message.answer(text, reply_markup=builder.as_markup())
            return

        # Cooldown: don't spam the same user on repeated messages
        now = time_module.time()
        if len(_last_prompt) > _MAX_PROMPT_CACHE:
            cutoff = now - 120
            for uid_k in [k for k, ts in _last_prompt.items() if ts < cutoff]:
                _last_prompt.pop(uid_k, None)
        last = _last_prompt.get(user.id, 0)
        if now - last < 30:
            return
        _last_prompt[user.id] = now

        await event.answer(text, reply_markup=builder.as_markup())
        return
