from aiogram.filters import BaseFilter
from aiogram.types import Message, CallbackQuery
from config import settings
from database.crud import is_admin_user, get_admin_permissions

# Admins currently browsing the bot in regular user/student mode (in-memory, zero DB load)
_USER_MODE_ADMINS: set[int] = set()


def is_in_user_mode(user_id: int | None) -> bool:
    return bool(user_id and user_id in _USER_MODE_ADMINS)


def set_user_mode(user_id: int, enabled: bool) -> None:
    if enabled:
        _USER_MODE_ADMINS.add(user_id)
    else:
        _USER_MODE_ADMINS.discard(user_id)


async def is_real_admin(user_id: int) -> bool:
    if user_id in settings.admin_ids:
        return True
    return await is_admin_user(user_id)


class UserModeAdminFilter(BaseFilter):
    """Matches only real admins who are currently in user/student mode."""
    async def __call__(self, obj: Message | CallbackQuery) -> bool:
        if not obj.from_user or not is_in_user_mode(obj.from_user.id):
            return False
        return await is_real_admin(obj.from_user.id)


class AdminFilter(BaseFilter):
    async def __call__(self, obj: Message | CallbackQuery) -> bool:
        if not obj.from_user or is_in_user_mode(obj.from_user.id):
            return False
        if obj.from_user.id in settings.admin_ids:
            return True
        return await is_admin_user(obj.from_user.id)


class OwnerFilter(BaseFilter):
    """Matches strictly primary bot owners configured in settings.ADMIN_IDS."""
    async def __call__(self, obj: Message | CallbackQuery) -> bool:
        if not obj.from_user or is_in_user_mode(obj.from_user.id):
            return False
        return obj.from_user.id in settings.admin_ids


class SuperAdminFilter(BaseFilter):
    async def __call__(self, obj: Message | CallbackQuery) -> bool:
        if not obj.from_user or is_in_user_mode(obj.from_user.id):
            return False
        if obj.from_user.id in settings.admin_ids:
            return True
        perms = await get_admin_permissions(obj.from_user.id)
        return perms is not None and perms.get("is_admin", False) and perms.get("rank") == "super_admin"


class PermissionFilter(BaseFilter):
    def __init__(self, permission: str) -> None:
        self.permission = permission

    async def __call__(self, obj: Message | CallbackQuery) -> bool:
        if not obj.from_user or is_in_user_mode(obj.from_user.id):
            return False
        if obj.from_user.id in settings.admin_ids:
            return True
        perms = await get_admin_permissions(obj.from_user.id)
        return perms is not None and perms.get("is_admin", False) and perms.get(self.permission, False)
