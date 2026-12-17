import asyncio
from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery
from typing import Callable, Awaitable, Dict, Any

from config import settings
from database.crud import is_admin_user


class ThrottlingMiddleware(BaseMiddleware):
    def __init__(self, rate_limit: float = 0.25, max_entries: int = 5000):
        self.rate_limit = rate_limit
        self.max_entries = max_entries
        self.users: Dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[Message | CallbackQuery, Dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: Dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return
        if isinstance(event, Message) and event.chat.type != "private":
            return

        user_id = user.id
        if user_id in settings.admin_ids or await is_admin_user(user_id):
            return await handler(event, data)

        now = asyncio.get_running_loop().time()
        if len(self.users) > self.max_entries:
            cutoff = now - 60.0
            self.users = {uid: ts for uid, ts in self.users.items() if ts > cutoff}

        last_time = self.users.get(user_id, 0.0)
        wait = self.rate_limit - (now - last_time)

        if wait > 0:
            if isinstance(event, CallbackQuery):
                # Drop rapid duplicate button taps immediately instead of queueing tasks
                try:
                    await event.answer()
                except Exception:
                    pass
                return
            # Allow slight natural jitter (e.g. album items) up to 3x rate_limit, drop flood bursts beyond that
            if wait > self.rate_limit * 3:
                return
            self.users[user_id] = now + wait
            await asyncio.sleep(wait)
            return await handler(event, data)

        self.users[user_id] = now
        return await handler(event, data)
