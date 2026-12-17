from pathlib import Path
import asyncio
from sqlalchemy import select, delete, func, text
from config import settings
from .database import async_session
from services.ai_context import clear_ai_context
from services.ttl_cache import ttl_cache, invalidate_cache, invalidate_cache_key, set_cache_key, peek_cache, patch_cache
from .models import User, Message, Attachment, AutoReply, ReplyLog, Folder, ContentItem, ContentLink, MonitoredChannel, MutedUser, SentNews, AdminNotification, QAPair, PDFContext, Article, CoursePrerequisite, CourseAlias, AILog, ErrorLog, SheetIndex, _utcnow

BOT_ACTIVE_FILE = Path(__file__).parent.parent / "data" / ".bot_active"
BOT_STOP_NOTIFY_FILE = Path(__file__).parent.parent / "data" / ".bot_stop_notify"
AI_ACTIVE_FILE = Path(__file__).parent.parent / "data" / ".ai_active"
AI_BUTTON_HIDDEN_FILE = Path(__file__).parent.parent / "data" / ".ai_hidden"
AI_SILENT_FILE = Path(__file__).parent.parent / "data" / ".ai_silent"
AGREED_DIR = Path(__file__).parent.parent / "data" / "agreed_ai"
ERRORS_FILE = Path(__file__).parent.parent / "data" / "errors.log"


def _persist_flag_bg(key: str, value: str) -> None:
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(set_bot_setting(key, value))
    except RuntimeError:
        pass


def is_bot_active() -> bool:
    return BOT_ACTIVE_FILE.exists()


def set_bot_active(active: bool, persist: bool = True) -> None:
    BOT_ACTIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if active:
        BOT_ACTIVE_FILE.touch()
        BOT_STOP_NOTIFY_FILE.unlink(missing_ok=True)
    else:
        BOT_ACTIVE_FILE.unlink(missing_ok=True)
    if persist:
        _persist_flag_bg("core_bot_active", "1" if active else "0")
        if active:
            _persist_flag_bg("core_bot_stop_notify", "0")


def is_bot_stop_notify() -> bool:
    return BOT_STOP_NOTIFY_FILE.exists()


def set_bot_stop_notify(notify: bool, persist: bool = True) -> None:
    BOT_STOP_NOTIFY_FILE.parent.mkdir(parents=True, exist_ok=True)
    if notify:
        BOT_STOP_NOTIFY_FILE.touch()
    else:
        BOT_STOP_NOTIFY_FILE.unlink(missing_ok=True)
    if persist:
        _persist_flag_bg("core_bot_stop_notify", "1" if notify else "0")


def is_ai_active() -> bool:
    # Active by default unless stop flag file exists
    return not AI_ACTIVE_FILE.exists()


def is_ai_silent() -> bool:
    return AI_SILENT_FILE.exists()


def set_ai_active(active: bool, persist: bool = True) -> None:
    AI_ACTIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if active:
        AI_ACTIVE_FILE.unlink(missing_ok=True)
        AI_SILENT_FILE.unlink(missing_ok=True)
    else:
        AI_ACTIVE_FILE.touch()
    if persist:
        _persist_flag_bg("core_ai_active", "1" if active else "0")
        if active:
            _persist_flag_bg("core_ai_silent", "0")


def set_ai_silent(persist: bool = True) -> None:
    AI_SILENT_FILE.parent.mkdir(parents=True, exist_ok=True)
    AI_SILENT_FILE.touch()
    AI_ACTIVE_FILE.touch()
    if persist:
        _persist_flag_bg("core_ai_active", "0")
        _persist_flag_bg("core_ai_silent", "1")


async def sync_core_settings_from_db() -> None:
    """Restore persisted bot/materials/AI state flags from BotSetting on startup (survives container restarts)."""
    try:
        from .models import BotSetting
        async with async_session() as session:
            res = await session.execute(select(BotSetting).where(BotSetting.key.like("core_%")))
            cfg = {row.key: row.value for row in res.scalars().all()}
    except Exception:
        cfg = {}

    set_bot_active(cfg.get("core_bot_active", "1") != "0", persist=False)
    if cfg.get("core_bot_active") == "0":
        set_bot_stop_notify(cfg.get("core_bot_stop_notify", "0") == "1", persist=False)
    set_materials_active(cfg.get("core_materials_active", "1") != "0", persist=False)
    if cfg.get("core_ai_silent") == "1":
        set_ai_silent(persist=False)
    elif "core_ai_active" in cfg:
        set_ai_active(cfg["core_ai_active"] != "0", persist=False)
    if "core_ai_hidden" in cfg:
        set_ai_hidden(cfg["core_ai_hidden"] == "1", persist=False)


async def has_agreed_ai(user_id: int) -> bool:
    try:
        async with async_session() as session:
            from .models import UserPreference
            result = await session.execute(select(UserPreference).where(UserPreference.user_id == user_id))
            pref = result.scalar_one_or_none()
            if pref is not None and pref.agreed_ai:
                return True
    except Exception:
        pass
    return (AGREED_DIR / str(user_id)).exists()


async def set_agreed_ai(user_id: int) -> None:
    AGREED_DIR.mkdir(parents=True, exist_ok=True)
    (AGREED_DIR / str(user_id)).touch()
    try:
        async with async_session() as session:
            from .models import UserPreference
            result = await session.execute(select(UserPreference).where(UserPreference.user_id == user_id))
            pref = result.scalar_one_or_none()
            if pref is None:
                pref = UserPreference(user_id=user_id, agreed_ai=True)
                session.add(pref)
            else:
                pref.agreed_ai = True
            await session.commit()
    except Exception:
        pass


def save_error(source: str, detail: str) -> None:
    ERRORS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ts = _utcnow().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"[{ts}] [{source}] {detail}\n"
    try:
        with open(ERRORS_FILE, "a", encoding="utf-8") as f:
            f.write(entry)
    except Exception:
        pass


def get_errors(limit: int = 10) -> str:
    if not ERRORS_FILE.exists():
        return "لا توجد أخطاء."
    try:
        with open(ERRORS_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        tail = lines[-limit:]
        return "".join(tail) or "لا توجد أخطاء."
    except Exception:
        return "خطأ في قراءة سجل الأخطاء."


def clear_errors() -> None:
    try:
        ERRORS_FILE.unlink(missing_ok=True)
    except Exception:
        pass


# ─── Error log (DB) ───


async def save_error_db(source: str, error_text: str, user_id: int | None = None, traceback: str | None = None) -> None:
    attempt = 0
    while True:
        try:
            async with async_session() as session:
                session.add(ErrorLog(source=source[:255] if source else None, user_id=user_id, error_text=error_text[:2000] if error_text else None, traceback=traceback[:3000] if traceback else None))
                await session.commit()
            return
        except Exception as exc:
            attempt += 1
            if attempt < 3:
                await asyncio.sleep(0.3 * attempt)
                continue
            _write_error_log_fallback(source, error_text, user_id, traceback, exc)
            return


def _write_error_log_fallback(source: str, error_text: str, user_id: int | None, tb: str | None, exc: Exception) -> None:
    try:
        import os
        os.makedirs("data", exist_ok=True)
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        line = f"\n[{ts}] source={source} user={user_id} db_error={exc}\n{error_text}\n{tb or ''}\n"
        with open("data/error_log_local.txt", "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


async def get_errors_db(limit: int = 20) -> str:
    try:
        async with async_session() as session:
            result = await session.execute(
                select(ErrorLog).order_by(ErrorLog.created_at.desc()).limit(limit)
            )
            rows = list(result.scalars().all())
            rows.reverse()
    except Exception:
        return "خطأ في قراءة سجل الأخطاء."

    if not rows:
        return "لا توجد أخطاء مسجلة."

    parts = []
    for r in rows:
        ts = r.created_at.strftime("%Y-%m-%d %H:%M:%S")
        uid = f" | user={r.user_id}" if r.user_id else ""
        src = f"[{r.source}]" if r.source else "[error]"
        header = f"━━ [{ts}] {src}{uid} ━━"
        body = (r.error_text or "").strip()
        tb = (r.traceback or "").strip()
        if body and tb and tb not in body:
            entry = f"{header}\n{body}\n--- Traceback ---\n{tb[-1200:]}"
        else:
            entry = f"{header}\n{body or tb or '—'}"
        parts.append(entry)

    return "\n\n".join(parts)


async def clear_errors_db() -> None:
    try:
        async with async_session() as session:
            await session.execute(delete(ErrorLog))
            await session.commit()
    except Exception:
        pass


# ─── AI action log ───


async def log_ai_action(user_id: int, user_name: str, action: str) -> None:
    try:
        async with async_session() as session:
            session.add(AILog(user_id=user_id, user_name=user_name, action=action))
            await session.commit()
    except Exception:
        pass


async def get_ai_log(limit: int | None = None) -> str:
    try:
        async with async_session() as session:
            stmt = select(AILog).order_by(AILog.created_at.desc())
            if limit is not None:
                stmt = stmt.limit(limit)
            result = await session.execute(stmt)
            rows = result.scalars().all()
            rows.reverse()
    except Exception:
        return "خطأ في قراءة سجل AI."

    if not rows:
        return "لا توجد سجلات AI بعد."

    groups = []
    for row in rows:
        if groups and groups[-1][0] == row.user_id and groups[-1][1] == row.user_name:
            groups[-1][2].append((row.created_at.strftime("%H:%M:%S"), row.action))
        else:
            groups.append((row.user_id, row.user_name, [(row.created_at.strftime("%H:%M:%S"), row.action)]))

    parts = []
    for uid, name, actions in groups:
        header = f"[{uid}] {name}"
        action_lines = [f"  [{ts}] {action}" for ts, action in actions]
        parts.append(header + "\n" + "\n".join(action_lines))

    return "\n\n".join(parts)


# ─── Bot settings (key-value) ───


async def get_bot_setting(key: str) -> str | None:
    try:
        async with async_session() as session:
            from .models import BotSetting
            result = await session.execute(select(BotSetting).where(BotSetting.key == key))
            row = result.scalar_one_or_none()
            return row.value if row else None
    except Exception:
        return None


async def set_bot_setting(key: str, value: str) -> None:
    try:
        async with async_session() as session:
            from .models import BotSetting
            result = await session.execute(select(BotSetting).where(BotSetting.key == key))
            row = result.scalar_one_or_none()
            if row:
                row.value = value
            else:
                session.add(BotSetting(key=key, value=value))
            await session.commit()
    except Exception:
        pass


async def get_news_channel_id() -> str | None:
    return await get_bot_setting("news_channel_id")


async def set_news_channel_id(channel_id: str) -> None:
    await set_bot_setting("news_channel_id", channel_id)


async def delete_news_channel_id() -> None:
    await delete_bot_setting("news_channel_id")


async def delete_bot_setting(key: str) -> None:
    try:
        async with async_session() as session:
            from .models import BotSetting
            await session.execute(delete(BotSetting).where(BotSetting.key == key))
            await session.commit()
    except Exception:
        pass


# ─── Required channels (multiple) ───


def _invalidate_required_channels_cache() -> None:
    invalidate_cache("is_channel_verified")
    try:
        import middlewares.subscription as _sub_mw
        _sub_mw.invalidate_channels_cache()
    except Exception:
        pass


async def add_required_channel(chat_id: str, invite_link: str, custom_message: str | None = None):
    """Add a required channel. Returns the new RequiredChannel object."""
    async with async_session() as session:
        from .models import RequiredChannel
        rc = RequiredChannel(chat_id=chat_id, invite_link=invite_link, custom_message=custom_message)
        session.add(rc)
        await session.commit()
        _invalidate_required_channels_cache()
        return rc


async def get_all_required_channels():
    """Return list of all RequiredChannel objects."""
    async with async_session() as session:
        from .models import RequiredChannel
        result = await session.execute(select(RequiredChannel).order_by(RequiredChannel.id))
        return result.scalars().all()


async def remove_required_channel(channel_id: int) -> None:
    async with async_session() as session:
        from .models import RequiredChannel
        await session.execute(delete(RequiredChannel).where(RequiredChannel.id == channel_id))
        await session.commit()
    _invalidate_required_channels_cache()


async def update_channel_message(channel_id: int, custom_message: str | None) -> None:
    async with async_session() as session:
        from .models import RequiredChannel
        result = await session.execute(select(RequiredChannel).where(RequiredChannel.id == channel_id))
        rc = result.scalar_one_or_none()
        if rc:
            rc.custom_message = custom_message
            await session.commit()
            _invalidate_required_channels_cache()


# ─── Publish channels (where the 📢 نشر button sends messages) ───

async def add_publish_channel(chat_id: str, title: str | None = None):
    """Add a publish channel. Returns the new PublishChannel object."""
    async with async_session() as session:
        from .models import PublishChannel
        pc = PublishChannel(chat_id=chat_id, title=title)
        session.add(pc)
        await session.commit()
        return pc


async def get_all_publish_channels():
    """Return list of all PublishChannel objects."""
    async with async_session() as session:
        from .models import PublishChannel
        result = await session.execute(select(PublishChannel).order_by(PublishChannel.id))
        return result.scalars().all()


async def get_publish_channel_by_id(channel_id: int):
    async with async_session() as session:
        from .models import PublishChannel
        result = await session.execute(select(PublishChannel).where(PublishChannel.id == channel_id))
        return result.scalar_one_or_none()


async def remove_publish_channel(channel_id: int) -> None:
    async with async_session() as session:
        from .models import PublishChannel
        await session.execute(delete(PublishChannel).where(PublishChannel.id == channel_id))
        await session.commit()


# ─── Channel verification (per user, cached in DB) ───


async def is_channel_verified(user_id: int) -> bool:
    return await _is_channel_verified_cached(user_id)


@ttl_cache("is_channel_verified", ttl=1800.0)
async def _is_channel_verified_cached(user_id: int) -> bool:
    try:
        async with async_session() as session:
            from .models import UserPreference
            from datetime import datetime, timedelta, timezone
            result = await session.execute(select(UserPreference).where(UserPreference.user_id == user_id))
            pref = result.scalar_one_or_none()
            if pref and pref.channel_verified and pref.channel_verified_at:
                age = datetime.now(timezone.utc).replace(tzinfo=None) - pref.channel_verified_at
                if age < timedelta(hours=24):
                    return True
        return False
    except Exception:
        return False


async def _persist_channel_verified_db(user_id: int) -> None:
    try:
        async with async_session() as session:
            from .models import UserPreference
            from datetime import datetime, timezone
            result = await session.execute(select(UserPreference).where(UserPreference.user_id == user_id))
            pref = result.scalar_one_or_none()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if pref:
                pref.channel_verified = True
                pref.channel_verified_at = now
            else:
                pref = UserPreference(user_id=user_id, channel_verified=True, channel_verified_at=now)
                session.add(pref)
            await session.commit()
    except Exception:
        pass


async def set_channel_verified(user_id: int) -> None:
    # Populate memory cache immediately (0ms) and persist to DB in background
    set_cache_key("is_channel_verified", True, user_id)
    try:
        asyncio.get_running_loop().create_task(_persist_channel_verified_db(user_id))
    except RuntimeError:
        await _persist_channel_verified_db(user_id)


def is_ai_hidden() -> bool:
    return AI_BUTTON_HIDDEN_FILE.exists()


def set_ai_hidden(hidden: bool, persist: bool = True) -> None:
    AI_BUTTON_HIDDEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if hidden:
        AI_BUTTON_HIDDEN_FILE.touch()
    else:
        AI_BUTTON_HIDDEN_FILE.unlink(missing_ok=True)
    if persist:
        _persist_flag_bg("core_ai_hidden", "1" if hidden else "0")

async def get_user(user_id: int) -> User | None:
    return await _get_user_cached(user_id)


@ttl_cache("get_user", ttl=600.0)
async def _get_user_cached(user_id: int) -> User | None:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.user_id == user_id))
        return result.scalar_one_or_none()


async def create_user(user_id: int, full_name: str, username: str | None = None) -> User:
    invalidate_cache("get_stats")
    async with async_session() as session:
        user = User(user_id=user_id, full_name=full_name, username=username)
        session.add(user)
        await session.commit()
        await session.refresh(user)
    set_cache_key("get_user", user, user_id)
    return user


ALLOWED_USER_UPDATE_FIELDS = {
    "full_name",
    "username",
    "is_admin",
    "is_banned",
    "rank",
    "can_reply",
    "can_ban",
    "can_manage",
    "can_view_logs",
    "can_control_bot",
}

ALLOWED_TOGGLE_PERMISSIONS = {
    "can_reply",
    "can_ban",
    "can_manage",
    "can_view_logs",
    "can_control_bot",
}


async def update_user(user_id: int, **kwargs) -> User | None:
    invalid_fields = set(kwargs.keys()) - ALLOWED_USER_UPDATE_FIELDS
    if invalid_fields:
        raise ValueError(f"Disallowed User update fields: {sorted(invalid_fields)}")
    invalidate_cache_key("get_user", user_id)
    if any(k in kwargs for k in ("is_admin", "rank", "can_reply", "can_ban", "can_manage", "can_view_logs", "can_control_bot")):
        invalidate_cache("get_all_admins")
    if "is_banned" in kwargs or "is_admin" in kwargs:
        invalidate_cache("get_stats")
    async with async_session() as session:
        result = await session.execute(select(User).where(User.user_id == user_id))
        user = result.scalar_one_or_none()
        if user:
            for key, value in kwargs.items():
                setattr(user, key, value)
            await session.commit()
            await session.refresh(user)
            set_cache_key("get_user", user, user_id)
        return user


async def get_or_create_user(user_id: int, full_name: str, username: str | None = None) -> User:
    user = await get_user(user_id)
    if user:
        if user.full_name != full_name or user.username != username:
            # Non-blocking profile sync so /start responds immediately
            asyncio.create_task(update_user(user_id, full_name=full_name, username=username))
        return user
    return await create_user(user_id, full_name, username)


async def is_banned(user_id: int) -> bool:
    user = await get_user(user_id)
    return user.is_banned if user else False


async def ban_user(user_id: int) -> bool:
    if user_id in settings.admin_ids:
        return False
    user = await update_user(user_id, is_banned=True)
    if user is None:
        # Allow pre-banning a numeric user_id even before their first /start
        async with async_session() as session:
            user = User(user_id=user_id, full_name=str(user_id), username=None, is_banned=True)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        invalidate_cache_key("get_user", user_id)
        invalidate_cache("get_stats")
    # Immediately stop any active quiz session / background batch polls for this user
    try:
        from handlers.quiz import _cleanup_session
        _cleanup_session(user_id)
    except Exception:
        pass
    try:
        from handlers.ai import _USER_CHAT_HISTORY
        _USER_CHAT_HISTORY.pop(user_id, None)
    except Exception:
        pass
    return True


async def unban_user(user_id: int) -> bool:
    user = await update_user(user_id, is_banned=False)
    return user is not None


async def unban_all_users() -> int:
    from sqlalchemy import update
    async with async_session() as session:
        res = await session.execute(
            update(User).where(User.is_banned == True).values(is_banned=False)
        )
        await session.commit()
        count = res.rowcount or 0
    invalidate_cache("get_user")
    invalidate_cache("get_stats")
    return count


async def mute_user_notifications(user_id: int, muted: bool = True) -> bool:
    invalidate_cache_key("is_notifications_muted", user_id)
    async with async_session() as session:
        if muted:
            exists = await session.execute(select(MutedUser).where(MutedUser.user_id == user_id))
            if not exists.scalar_one_or_none():
                session.add(MutedUser(user_id=user_id))
                await session.commit()
            return True
        else:
            result = await session.execute(delete(MutedUser).where(MutedUser.user_id == user_id))
            await session.commit()
            return result.rowcount > 0


@ttl_cache("is_notifications_muted", ttl=120.0)
async def is_notifications_muted(user_id: int) -> bool:
    async with async_session() as session:
        result = await session.execute(select(MutedUser).where(MutedUser.user_id == user_id))
        return result.scalar_one_or_none() is not None


async def get_all_users() -> list[User]:
    async with async_session() as session:
        result = await session.execute(select(User))
        return list(result.scalars().all())


@ttl_cache("get_all_admins", ttl=600.0)
async def get_all_admins() -> list[User]:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.is_admin == True))
        return list(result.scalars().all())


async def save_message(
    user_id: int,
    message_type: str,
    content: str | None = None,
    file_id: str | None = None,
    file_unique_id: str | None = None,
    caption: str | None = None,
) -> Message:
    async with async_session() as session:
        msg = Message(
            user_id=user_id,
            message_type=message_type,
            content=content,
            file_id=file_id,
            file_unique_id=file_unique_id,
            caption=caption,
        )
        session.add(msg)
        await session.commit()
        await session.refresh(msg)
    invalidate_cache("get_unread_count")
    invalidate_cache("get_stats")
    return msg


async def save_or_replace_user_message(
    user_id: int,
    content: str,
    message_type: str = "materials_action",
    full_name: str | None = None,
    username: str | None = None,
) -> Message:
    async with async_session() as session:
        user_exists = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one_or_none()
        if not user_exists:
            session.add(User(user_id=user_id, full_name=full_name or "مستخدم", username=username))
            await session.flush()

        existing = (
            await session.execute(
                select(Message).where(Message.user_id == user_id, Message.message_type == "materials_action").order_by(Message.created_at.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if existing:
            existing.content = content
            existing.caption = None
            existing.file_id = None
            existing.file_unique_id = None
            existing.message_type = message_type
            existing.created_at = _utcnow()
            await session.commit()
            await session.refresh(existing)
            return existing
        msg = Message(
            user_id=user_id,
            message_type=message_type,
            content=content,
            is_read=True if message_type == "materials_action" else False,
        )
        session.add(msg)
        await session.commit()
        await session.refresh(msg)
        return msg


async def save_attachment(
    message_id: int,
    file_type: str,
    file_id: str,
    file_unique_id: str | None = None,
    caption: str | None = None,
) -> Attachment:
    async with async_session() as session:
        att = Attachment(
            message_id=message_id,
            file_type=file_type,
            file_id=file_id,
            file_unique_id=file_unique_id,
            caption=caption,
        )
        session.add(att)
        await session.commit()
        await session.refresh(att)
        return att


RANK_PERMISSIONS = {
    "super_admin": {"can_reply": True, "can_ban": True, "can_manage": True, "can_view_logs": True, "can_control_bot": True},
    "admin": {"can_reply": True, "can_ban": True, "can_manage": True, "can_view_logs": True, "can_control_bot": False},
    "moderator": {"can_reply": True, "can_ban": False, "can_manage": False, "can_view_logs": False, "can_control_bot": False},
}


def get_rank_permissions(rank: str) -> dict:
    return RANK_PERMISSIONS.get(rank, {"can_reply": False, "can_ban": False, "can_manage": False, "can_view_logs": False, "can_control_bot": False})


async def set_admin(user_id: int, is_admin: bool = True, rank: str = "moderator") -> bool:
    if user_id in settings.admin_ids and not is_admin:
        return False
    if is_admin and rank not in RANK_PERMISSIONS:
        return False
    kwargs = {"is_admin": is_admin}
    if is_admin:
        kwargs["rank"] = rank
        perms = get_rank_permissions(rank)
        kwargs.update(perms)
    else:
        kwargs["rank"] = "user"
        kwargs["can_reply"] = False
        kwargs["can_ban"] = False
        kwargs["can_manage"] = False
        kwargs["can_view_logs"] = False
        kwargs["can_control_bot"] = False
    user = await update_user(user_id, **kwargs)
    invalidate_cache("get_stats")
    return user is not None


async def set_permission(user_id: int, perm: str, value: bool) -> bool:
    if perm not in ALLOWED_TOGGLE_PERMISSIONS or user_id in settings.admin_ids:
        return False
    user = await update_user(user_id, **{perm: bool(value)})
    return user is not None


async def get_admin_permissions(user_id: int) -> dict | None:
    user = await get_user(user_id)
    if not user or not user.is_admin:
        return None
    return {
        "is_admin": True,
        "can_reply": user.can_reply,
        "can_ban": user.can_ban,
        "can_manage": user.can_manage,
        "can_view_logs": user.can_view_logs,
        "can_control_bot": user.can_control_bot,
        "rank": user.rank or "admin",
    }


async def is_admin_user(user_id: int) -> bool:
    user = await get_user(user_id)
    return user.is_admin if user else False


async def add_autoreply(trigger: str, response: str) -> AutoReply:
    invalidate_cache("get_all_autoreplies")
    async with async_session() as session:
        ar = AutoReply(trigger=trigger, response=response)
        session.add(ar)
        await session.commit()
        await session.refresh(ar)
        return ar


async def remove_autoreply(reply_id: int) -> bool:
    invalidate_cache("get_all_autoreplies")
    async with async_session() as session:
        result = await session.execute(select(AutoReply).where(AutoReply.id == reply_id))
        ar = result.scalar_one_or_none()
        if ar:
            await session.delete(ar)
            await session.commit()
            return True
        return False


async def get_all_autoreplies() -> list[AutoReply]:
    return await _get_all_autoreplies_cached()


@ttl_cache("get_all_autoreplies", ttl=600.0)
async def _get_all_autoreplies_cached() -> list[AutoReply]:
    async with async_session() as session:
        result = await session.execute(select(AutoReply))
        return list(result.scalars().all())


@ttl_cache("get_unread_count", ttl=120.0)
async def get_unread_count() -> int:
    async with async_session() as session:
        cnt = (
            await session.execute(
                select(func.count(Message.id)).where(
                    Message.is_read == False,
                    Message.message_type != "materials_action",
                )
            )
        ).scalar()
        return cnt or 0


@ttl_cache("get_stats", ttl=15.0)
async def get_stats() -> dict:
    async with async_session() as session:
        stmt = select(
            select(func.count(User.id)).scalar_subquery(),
            select(func.count(User.id)).where(User.is_banned == True).scalar_subquery(),
            select(func.count(Message.id)).where(Message.message_type != "materials_action").scalar_subquery(),
            select(func.count(Message.id)).where(Message.is_read == False, Message.message_type != "materials_action").scalar_subquery(),
            select(func.count(User.id)).where(User.is_admin == True).scalar_subquery(),
            select(func.count(AutoReply.id)).scalar_subquery(),
        )
        row = (await session.execute(stmt)).one()
        return {
            "users": row[0] or 0,
            "banned": row[1] or 0,
            "messages": row[2] or 0,
            "unread": row[3] or 0,
            "admins": row[4] or 0,
            "replies": row[5] or 0,
        }


async def get_unread_messages() -> list[Message]:
    async with async_session() as session:
        result = await session.execute(
            select(Message).where(Message.is_read == False, Message.message_type != "materials_action").order_by(Message.created_at.asc())
        )
        return list(result.scalars().all())


async def get_message_by_id(msg_id: int) -> Message | None:
    async with async_session() as session:
        result = await session.execute(select(Message).where(Message.id == msg_id))
        return result.scalar_one_or_none()


async def mark_message_read(message_id: int) -> None:
    async with async_session() as session:
        result = await session.execute(select(Message).where(Message.id == message_id))
        msg = result.scalar_one_or_none()
        if msg:
            msg.is_read = True
            await session.commit()
    invalidate_cache("get_unread_count")
    invalidate_cache("get_stats")


async def mark_user_messages_read(user_id: int) -> None:
    async with async_session() as session:
        from sqlalchemy import update
        await session.execute(
            update(Message)
            .where(Message.user_id == user_id, Message.is_read == False)
            .values(is_read=True)
        )
        await session.commit()
    invalidate_cache("get_unread_count")
    invalidate_cache("get_stats")


async def get_user_messages(user_id: int) -> list[Message]:
    async with async_session() as session:
        result = await session.execute(
            select(Message).where(Message.user_id == user_id, Message.message_type != "materials_action").order_by(Message.created_at.desc())
        )
        return list(result.scalars().all())


async def get_all_user_messages(limit: int = 30) -> list[Message]:
    async with async_session() as session:
        result = await session.execute(
            select(Message).order_by(Message.created_at.desc()).limit(limit)
        )
        return list(result.scalars().all())


async def get_reply_log_by_id(log_id: int) -> ReplyLog | None:
    async with async_session() as session:
        return await session.get(ReplyLog, log_id)


async def save_reply_log(
    user_id: int,
    user_name: str,
    admin_id: int,
    admin_name: str,
    user_message_id: int,
    user_message: str | None,
    user_message_type: str,
    admin_reply: str,
    action_type: str = "reply",
    details: str | None = None,
) -> ReplyLog:
    async with async_session() as session:
        log = ReplyLog(
            user_id=user_id,
            user_name=user_name,
            admin_id=admin_id,
            admin_name=admin_name,
            user_message_id=user_message_id,
            user_message=user_message,
            user_message_type=user_message_type,
            admin_reply=admin_reply,
            action_type=action_type,
            details=details,
        )
        session.add(log)
        await session.commit()
        await session.refresh(log)
        return log


async def save_admin_action(
    admin_id: int,
    admin_name: str,
    action_type: str,
    details: str | None = None,
    target_id: int | None = None,
    target_name: str | None = None,
) -> ReplyLog:
    async with async_session() as session:
        log = ReplyLog(
            user_id=target_id,
            user_name=target_name,
            admin_id=admin_id,
            admin_name=admin_name,
            action_type=action_type,
            details=details,
            admin_reply=details,
        )
        session.add(log)
        await session.commit()
        await session.refresh(log)
        return log


async def get_reply_logs(admin_id: int | None = None, limit: int = 30) -> list[ReplyLog]:
    async with async_session() as session:
        query = select(ReplyLog).order_by(ReplyLog.replied_at.desc())
        if admin_id:
            query = query.where(ReplyLog.admin_id == admin_id)
        result = await session.execute(query.limit(limit))
        return list(result.scalars().all())


async def reset_all_data() -> dict:
    from config import settings
    async with async_session() as session:
        counts = {}
        result = await session.execute(select(func.count(Message.id)))
        counts["messages"] = result.scalar() or 0
        await session.execute(delete(Message))

        result = await session.execute(select(func.count(Attachment.id)))
        counts["attachments"] = result.scalar() or 0
        await session.execute(delete(Attachment))

        result = await session.execute(select(func.count(AutoReply.id)))
        counts["replies"] = result.scalar() or 0
        await session.execute(delete(AutoReply))

        result = await session.execute(select(func.count(ReplyLog.id)))
        counts["logs"] = result.scalar() or 0
        await session.execute(delete(ReplyLog))

        result = await session.execute(select(func.count(User.id)))
        total_users = result.scalar() or 0
        await session.execute(
            delete(User).where(User.user_id.notin_(settings.admin_ids)),
        )
        kept = len([aid for aid in settings.admin_ids])
        counts["users_deleted"] = total_users - kept
        counts["users_kept"] = kept

        await session.commit()
    clear_ai_context()
    invalidate_cache()
    return counts


# ─── Materials System (recursive tree) ───


def _materials_tree() -> dict | None:
    """Return a shallow-copied snapshot dict of the cached materials tree (or None if not cached)."""
    cur = peek_cache("get_all_materials")
    if cur is None:
        return None
    return {
        "folders": list(cur["folders"]),
        "items": list(cur["items"]),
        "links": list(cur["links"]),
    }


def _patch_materials_tree(tree: dict) -> None:
    """Replace the in-memory materials tree with `tree` (keeps next views instant)."""
    if tree is not None:
        patch_cache("get_all_materials", tree)


def _folder_ids_subtree(folder_id: int, tree: dict) -> set[int]:
    """All folder ids under `folder_id` (including itself), keeping in-memory view right."""
    ids = {folder_id}
    stack = [folder_id]
    while stack:
        pid = stack.pop()
        for f in tree["folders"]:
            if f.parent_id == pid and f.id not in ids:
                ids.add(f.id)
                stack.append(f.id)
    return ids


async def add_folder(name: str, parent_id: int = None) -> Folder:
    clear_ai_context()
    async with async_session() as session:
        if parent_id is None:
            cond = Folder.parent_id.is_(None)
        else:
            cond = Folder.parent_id == parent_id
        max_ord = (
            await session.execute(select(func.coalesce(func.max(Folder.order_index), 0)).where(cond))
        ).scalar() or 0
        f = Folder(name=name, parent_id=parent_id, order_index=int(max_ord) + 1)
        session.add(f)
        await session.commit()
        await session.refresh(f)
    tree = _materials_tree()
    if tree is not None:
        tree["folders"].append(f)
        _patch_materials_tree(tree)
    invalidate_cache("get_folders")
    return f


async def reorder_folders(parent_id: int | None, ordered_folder_ids: list[int]) -> bool:
    """Persist custom display order (1..N) for Folders at any level (root or inside a parent) and patch cache."""
    if not ordered_folder_ids:
        return False
    clear_ai_context()
    order_map = {fid: idx for idx, fid in enumerate(ordered_folder_ids, 1)}
    async with async_session() as session:
        cond = Folder.parent_id.is_(None) if parent_id is None else (Folder.parent_id == parent_id)
        rows = (await session.execute(select(Folder).where(cond))).scalars().all()
        if not rows:
            return False
        next_idx = len(order_map) + 1
        for row in rows:
            if row.id in order_map:
                row.order_index = order_map[row.id]
            else:
                row.order_index = next_idx
                next_idx += 1
        await session.commit()
        updated_by_id = {row.id: row.order_index for row in rows}
    tree = _materials_tree()
    if tree is not None:
        for f in tree["folders"]:
            if f.id in updated_by_id:
                f.order_index = updated_by_id[f.id]
        _patch_materials_tree(tree)
    invalidate_cache("get_folders")
    invalidate_cache("get_folder")
    return True


async def remove_folder(folder_id: int) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_articles")
    async with async_session() as session:
        obj = await session.get(Folder, folder_id)
        if not obj:
            return False
        folder_name = (obj.name or "").strip()
        if folder_name:
            arts = (await session.execute(select(Article).where(Article.title.like("📘 شيت:%")))).scalars().all()
            for a in arts:
                if folder_name in (a.title or ""):
                    await session.delete(a)
        await session.delete(obj)
        await session.commit()
    tree = _materials_tree()
    if tree is not None:
        doomed = _folder_ids_subtree(folder_id, tree)
        tree["folders"] = [f for f in tree["folders"] if f.id not in doomed]
        tree["items"] = [it for it in tree["items"] if it.folder_id not in doomed]
        tree["links"] = [ln for ln in tree["links"] if ln.content_item_id in {it.id for it in tree["items"]}]
        _patch_materials_tree(tree)
    return True


async def get_folders(parent_id: int = None) -> list[Folder]:
    return await _get_folders_cached(parent_id)


@ttl_cache("get_folders", ttl=300.0)
async def _get_folders_cached(parent_id: int = None) -> list[Folder]:
    async with async_session() as session:
        if parent_id is None:
            result = await session.execute(select(Folder).where(Folder.parent_id.is_(None)).order_by(Folder.order_index, Folder.id))
        else:
            result = await session.execute(select(Folder).where(Folder.parent_id == parent_id).order_by(Folder.order_index, Folder.id))
        return list(result.scalars().all())


async def get_folder(folder_id: int) -> Folder | None:
    return await _get_folder_cached(folder_id)


@ttl_cache("get_folder", ttl=300.0)
async def _get_folder_cached(folder_id: int) -> Folder | None:
    async with async_session() as session:
        return await session.get(Folder, folder_id)


async def get_all_materials() -> dict:
    """Fetch the entire materials tree in 3 queries total (folders, items,
    links) instead of one query per node/child. Used by the AI context builder."""
    return await _get_all_materials_cached()


@ttl_cache("get_all_materials", ttl=3600.0)
async def _get_all_materials_cached() -> dict:
    async with async_session() as session:
        folders = (await session.execute(select(Folder))).scalars().all()
        items = (await session.execute(select(ContentItem))).scalars().all()
        links = (await session.execute(select(ContentLink))).scalars().all()
    return {"folders": list(folders), "items": list(items), "links": list(links)}


async def rename_folder(folder_id: int, new_name: str) -> bool:
    clear_ai_context()
    async with async_session() as session:
        f = await session.get(Folder, folder_id)
        if not f:
            return False
        f.name = new_name
        await session.commit()
        await session.refresh(f)
    tree = _materials_tree()
    if tree is not None:
        tree["folders"] = [f if x.id == folder_id else x for x in tree["folders"]]
        _patch_materials_tree(tree)
    invalidate_cache_key("get_folder", folder_id)
    invalidate_cache("get_folders")
    return True


async def update_folder_reply(folder_id: int, reply_text: str) -> bool:
    clear_ai_context()
    async with async_session() as session:
        f = await session.get(Folder, folder_id)
        if not f:
            return False
        f.reply_text = reply_text if reply_text.strip() else None
        await session.commit()
        await session.refresh(f)
    tree = _materials_tree()
    if tree is not None:
        tree["folders"] = [f if x.id == folder_id else x for x in tree["folders"]]
        _patch_materials_tree(tree)
    invalidate_cache_key("get_folder", folder_id)
    invalidate_cache("get_folders")
    return True


async def add_content_item(folder_id: int, title: str = None) -> ContentItem:
    clear_ai_context()
    async with async_session() as session:
        max_ord = (
            await session.execute(
                select(func.coalesce(func.max(ContentItem.order_index), 0)).where(ContentItem.folder_id == folder_id)
            )
        ).scalar() or 0
        ci = ContentItem(folder_id=folder_id, title=title, order_index=int(max_ord) + 1)
        session.add(ci)
        await session.commit()
        await session.refresh(ci)
    tree = _materials_tree()
    if tree is not None:
        tree["items"].append(ci)
        _patch_materials_tree(tree)
    return ci


async def reorder_content_items(folder_id: int, ordered_item_ids: list[int]) -> bool:
    """Persist custom display order (1..N) for ContentItems inside a folder and patch cache."""
    if not ordered_item_ids:
        return False
    clear_ai_context()
    order_map = {item_id: idx for idx, item_id in enumerate(ordered_item_ids, 1)}
    async with async_session() as session:
        rows = (
            await session.execute(
                select(ContentItem).where(ContentItem.folder_id == folder_id)
            )
        ).scalars().all()
        if not rows:
            return False
        next_idx = len(order_map) + 1
        for row in rows:
            if row.id in order_map:
                row.order_index = order_map[row.id]
            else:
                row.order_index = next_idx
                next_idx += 1
        await session.commit()
        updated_by_id = {row.id: row.order_index for row in rows}
    tree = _materials_tree()
    if tree is not None:
        for it in tree["items"]:
            if it.id in updated_by_id:
                it.order_index = updated_by_id[it.id]
        _patch_materials_tree(tree)
    invalidate_cache_key("get_content_items", folder_id)
    invalidate_cache("get_content_items")
    return True


async def remove_content_item(item_id: int) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_articles")
    invalidate_cache("get_all_sheet_indices")
    async with async_session() as session:
        obj = await session.get(ContentItem, item_id)
        if not obj:
            return False
        await session.execute(delete(SheetIndex).where(SheetIndex.content_item_id == item_id))
        ititle = (obj.title or "").strip()
        fobj = await session.get(Folder, obj.folder_id) if obj.folder_id else None
        fname = (fobj.name or "").strip() if fobj else ""
        if ititle:
            arts = (await session.execute(select(Article).where(Article.title.like("📘 شيت:%")))).scalars().all()
            for a in arts:
                at = (a.title or "").strip()
                if at.endswith(f"/ {ititle}") and (not fname or fname in at):
                    await session.delete(a)
        await session.delete(obj)
        await session.commit()
    tree = _materials_tree()
    if tree is not None:
        tree["items"] = [it for it in tree["items"] if it.id != item_id]
        tree["links"] = [ln for ln in tree["links"] if ln.content_item_id != item_id]
        _patch_materials_tree(tree)
    return True


async def get_content_items(folder_id: int) -> list[ContentItem]:
    return await _get_content_items_cached(folder_id)


@ttl_cache("get_content_items", ttl=300.0)
async def _get_content_items_cached(folder_id: int) -> list[ContentItem]:
    async with async_session() as session:
        result = await session.execute(
            select(ContentItem)
            .where(ContentItem.folder_id == folder_id)
            .order_by(ContentItem.order_index.asc(), ContentItem.id.asc())
        )
        return list(result.scalars().all())


async def get_content_item(item_id: int) -> ContentItem | None:
    async with async_session() as session:
        return await session.get(ContentItem, item_id)


async def add_content_link(content_item_id: int, link: str, channel_username: str = None, channel_message_id: int = None) -> ContentLink:
    clear_ai_context()
    async with async_session() as session:
        max_ord = (
            await session.execute(
                select(func.coalesce(func.max(ContentLink.order_index), 0)).where(ContentLink.content_item_id == content_item_id)
            )
        ).scalar() or 0
        cl = ContentLink(
            content_item_id=content_item_id,
            link=link,
            channel_username=channel_username,
            channel_message_id=channel_message_id,
            order_index=int(max_ord) + 1,
        )
        session.add(cl)
        await session.commit()
        await session.refresh(cl)
    tree = _materials_tree()
    if tree is not None:
        tree["links"].append(cl)
        _patch_materials_tree(tree)
    return cl


async def reorder_content_links(content_item_id: int, ordered_link_ids: list[int]) -> bool:
    """Persist custom delivery order (1..N) for ContentLinks inside a ContentItem and patch cache."""
    if not ordered_link_ids:
        return False
    clear_ai_context()
    order_map = {link_id: idx for idx, link_id in enumerate(ordered_link_ids, 1)}
    async with async_session() as session:
        rows = (
            await session.execute(
                select(ContentLink).where(ContentLink.content_item_id == content_item_id)
            )
        ).scalars().all()
        if not rows:
            return False
        next_idx = len(order_map) + 1
        for row in rows:
            if row.id in order_map:
                row.order_index = order_map[row.id]
            else:
                row.order_index = next_idx
                next_idx += 1
        await session.commit()
        updated_by_id = {row.id: row.order_index for row in rows}
    tree = _materials_tree()
    if tree is not None:
        for ln in tree["links"]:
            if ln.id in updated_by_id:
                ln.order_index = updated_by_id[ln.id]
        _patch_materials_tree(tree)
    invalidate_cache_key("get_content_links", content_item_id)
    invalidate_cache("get_content_links")
    return True


async def get_content_links(content_item_id: int) -> list[ContentLink]:
    return await _get_content_links_cached(content_item_id)


@ttl_cache("get_content_links", ttl=300.0)
async def _get_content_links_cached(content_item_id: int) -> list[ContentLink]:
    async with async_session() as session:
        result = await session.execute(
            select(ContentLink)
            .where(ContentLink.content_item_id == content_item_id)
            .order_by(ContentLink.order_index.asc(), ContentLink.id.asc())
        )
        return list(result.scalars().all())


async def remove_content_link(link_id: int) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_articles")
    async with async_session() as session:
        obj = await session.get(ContentLink, link_id)
        if not obj:
            return False
        item_id = obj.content_item_id
        await session.delete(obj)
        await session.flush()
        remaining = (
            await session.execute(select(ContentLink).where(ContentLink.content_item_id == item_id))
        ).scalars().all()
        if not remaining and item_id:
            it_obj = await session.get(ContentItem, item_id)
            if it_obj and it_obj.title:
                ititle = it_obj.title.strip()
                fobj = await session.get(Folder, it_obj.folder_id) if it_obj.folder_id else None
                fname = (fobj.name or "").strip() if fobj else ""
                arts = (await session.execute(select(Article).where(Article.title.like("📘 شيت:%")))).scalars().all()
                for a in arts:
                    at = (a.title or "").strip()
                    if at.endswith(f"/ {ititle}") and (not fname or fname in at):
                        await session.delete(a)
        await session.commit()
    tree = _materials_tree()
    if tree is not None:
        tree["links"] = [ln for ln in tree["links"] if ln.id != link_id]
        _patch_materials_tree(tree)
    return True


async def update_content_item_title(item_id: int, title: str) -> bool:
    clear_ai_context()
    async with async_session() as session:
        obj = await session.get(ContentItem, item_id)
        if not obj:
            return False
        obj.title = title
        await session.commit()
        await session.refresh(obj)
    tree = _materials_tree()
    if tree is not None:
        tree["items"] = [obj if it.id == item_id else it for it in tree["items"]]
        _patch_materials_tree(tree)
    return True


async def update_content_link(link_id: int, new_link: str) -> bool:
    clear_ai_context()
    async with async_session() as session:
        obj = await session.get(ContentLink, link_id)
        if not obj:
            return False
        obj.link = new_link
        await session.commit()
        await session.refresh(obj)
    tree = _materials_tree()
    if tree is not None:
        tree["links"] = [obj if ln.id == link_id else ln for ln in tree["links"]]
        _patch_materials_tree(tree)
    return True


async def update_content_link_target(
    link_id: int,
    new_link: str,
    channel_username: str,
    channel_message_id: int,
) -> bool:
    """Update a ContentLink to point to a migrated warehouse supergroup/channel message."""
    clear_ai_context()
    async with async_session() as session:
        obj = await session.get(ContentLink, link_id)
        if not obj:
            return False
        obj.link = new_link
        obj.channel_username = channel_username
        obj.channel_message_id = int(channel_message_id)
        await session.commit()
        await session.refresh(obj)
    tree = _materials_tree()
    if tree is not None:
        tree["links"] = [obj if ln.id == link_id else ln for ln in tree["links"]]
        _patch_materials_tree(tree)
    invalidate_cache_key("get_content_links", obj.content_item_id)
    invalidate_cache("get_content_links")
    return True


MATERIALS_ACTIVE_FILE = Path(__file__).parent.parent / "data" / ".materials_active"


def is_materials_active() -> bool:
    return MATERIALS_ACTIVE_FILE.exists()


def set_materials_active(active: bool, persist: bool = True) -> None:
    MATERIALS_ACTIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if active:
        MATERIALS_ACTIVE_FILE.touch()
    else:
        MATERIALS_ACTIVE_FILE.unlink(missing_ok=True)
    if persist:
        _persist_flag_bg("core_materials_active", "1" if active else "0")


# ─── Monitored Channels ───

async def add_monitored_channel(channel_id: str, channel_username: str = None, title: str = None, monitor_mode: str = "manual", target_folder_id: int = None) -> MonitoredChannel:
    async with async_session() as session:
        mc = MonitoredChannel(
            channel_id=channel_id,
            channel_username=channel_username,
            title=title,
            monitor_mode=monitor_mode,
            target_folder_id=target_folder_id,
        )
        session.add(mc)
        await session.commit()
        await session.refresh(mc)
        return mc


async def get_all_monitored_channels() -> list[MonitoredChannel]:
    async with async_session() as session:
        result = await session.execute(select(MonitoredChannel).order_by(MonitoredChannel.created_at.desc()))
        return list(result.scalars().all())


async def remove_monitored_channel(channel_id: str) -> bool:
    async with async_session() as session:
        result = await session.execute(select(MonitoredChannel).where(MonitoredChannel.channel_id == channel_id))
        mc = result.scalar_one_or_none()
        if mc:
            await session.delete(mc)
            await session.commit()
            return True
        return False


async def get_auto_monitored_channels() -> list[MonitoredChannel]:
    async with async_session() as session:
        result = await session.execute(
            select(MonitoredChannel).where(MonitoredChannel.monitor_mode == "auto").order_by(MonitoredChannel.created_at.desc())
        )
        return list(result.scalars().all())


async def get_monitored_channel_by_username(username: str) -> MonitoredChannel | None:
    async with async_session() as session:
        result = await session.execute(
            select(MonitoredChannel).where(MonitoredChannel.channel_username == username)
        )
        return result.scalar_one_or_none()


async def get_monitored_channel_by_channel_id(channel_id: str) -> MonitoredChannel | None:
    async with async_session() as session:
        result = await session.execute(
            select(MonitoredChannel).where(MonitoredChannel.channel_id == channel_id)
        )
        return result.scalar_one_or_none()


async def save_sent_news(channel_message_id: int, template: str = None, content: str = None) -> SentNews:
    async with async_session() as session:
        sn = SentNews(channel_message_id=channel_message_id, template=template, content=content)
        session.add(sn)
        await session.commit()
        await session.refresh(sn)
        return sn


async def get_recent_sent_news(limit: int = 10) -> list[SentNews]:
    async with async_session() as session:
        result = await session.execute(
            select(SentNews).order_by(SentNews.sent_at.desc()).limit(limit)
        )
        return list(result.scalars().all())


async def delete_sent_news(news_id: int) -> bool:
    async with async_session() as session:
        obj = await session.get(SentNews, news_id)
        if not obj:
            return False
        await session.delete(obj)
        await session.commit()
        return True


async def save_admin_notification(db_message_id: int, admin_id: int, chat_id: int, notification_message_id: int) -> AdminNotification:
    async with async_session() as session:
        an = AdminNotification(db_message_id=db_message_id, admin_id=admin_id, chat_id=chat_id, notification_message_id=notification_message_id)
        session.add(an)
        await session.commit()
        await session.refresh(an)
        return an


async def get_admin_notifications(db_message_id: int) -> list[AdminNotification]:
    async with async_session() as session:
        result = await session.execute(
            select(AdminNotification).where(AdminNotification.db_message_id == db_message_id)
        )
        return list(result.scalars().all())


async def delete_admin_notifications(db_message_id: int) -> None:
    async with async_session() as session:
        await session.execute(
            delete(AdminNotification).where(AdminNotification.db_message_id == db_message_id)
        )
        await session.commit()


async def cleanup_old_data(days: int = 60) -> dict:
    """حذف الرسائل والسجلات الأقدم من 60 يوم."""
    from datetime import datetime, timedelta
    from database.models import LIBYA_TZ
    cutoff = datetime.now(LIBYA_TZ).replace(tzinfo=None) - timedelta(days=days)
    counts = {}
    async with async_session() as session:
        for model, name in [(Message, "messages"), (ReplyLog, "reply_logs")]:
            result = await session.execute(
                select(func.count(model.id)).where(model.created_at < cutoff)
            )
            counts[name] = result.scalar() or 0
            await session.execute(
                delete(model).where(model.created_at < cutoff)
            )
        await session.commit()
    return counts


async def get_db_table_stats() -> dict:
    """إحصائيات حجم الجداول الأساسية."""
    stats = {"rows": {}, "sizes": {}}
    async with async_session() as session:
        result = await session.execute(text("SELECT pg_database_size(current_database())"))
        stats["db_total_bytes"] = result.scalar() or 0

        for model, name, table in [
            (Message, "messages", "messages"),
            (ReplyLog, "reply_logs", "reply_logs"),
            (Attachment, "attachments", "attachments"),
            (User, "users", "users"),
            (AdminNotification, "admin_notifications", "admin_notifications"),
        ]:
            result = await session.execute(select(func.count(model.id)))
            stats["rows"][name] = result.scalar() or 0

            result = await session.execute(text(f"SELECT pg_total_relation_size('{table}')"))
            stats["sizes"][name] = result.scalar() or 0

    return stats


def _fmt_size(bytes_val: int) -> str:
    """تحويل البايت إلى وحدة مناسبة."""
    if bytes_val >= 1073741824:
        return f"{bytes_val / 1073741824:.1f} GB"
    elif bytes_val >= 1048576:
        return f"{bytes_val / 1048576:.1f} MB"
    elif bytes_val >= 1024:
        return f"{bytes_val / 1024:.1f} KB"
    return f"{bytes_val} B"


async def add_qa(question: str, answer: str) -> QAPair:
    clear_ai_context()
    invalidate_cache("get_all_qa")
    async with async_session() as session:
        qa = QAPair(question=question, answer=answer)
        session.add(qa)
        await session.commit()
        await session.refresh(qa)
        return qa


async def delete_qa(qa_id: int) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_qa")
    async with async_session() as session:
        result = await session.execute(select(QAPair).where(QAPair.id == qa_id))
        qa = result.scalar_one_or_none()
        if qa:
            await session.delete(qa)
            await session.commit()
            return True
        return False


async def update_qa(qa_id: int, question: str, answer: str) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_qa")
    async with async_session() as session:
        qa = await session.get(QAPair, qa_id)
        if not qa:
            return False
        qa.question = question
        qa.answer = answer
        await session.commit()
        return True


async def get_all_qa() -> list[QAPair]:
    return await _get_all_qa_cached()


@ttl_cache("get_all_qa", ttl=300.0)
async def _get_all_qa_cached() -> list[QAPair]:
    async with async_session() as session:
        result = await session.execute(select(QAPair).order_by(QAPair.created_at.desc()))
        return list(result.scalars().all())


async def save_pdf_context(name: str, file_path: str) -> PDFContext:
    clear_ai_context()
    async with async_session() as session:
        pdf = PDFContext(name=name, file_path=file_path)
        session.add(pdf)
        await session.commit()
        await session.refresh(pdf)
        return pdf


async def delete_pdf_context(pdf_id: int) -> bool:
    clear_ai_context()
    async with async_session() as session:
        result = await session.execute(select(PDFContext).where(PDFContext.id == pdf_id))
        pdf = result.scalar_one_or_none()
        if pdf:
            await session.delete(pdf)
            await session.commit()
            return True
        return False


async def get_all_pdfs() -> list[PDFContext]:
    async with async_session() as session:
        result = await session.execute(select(PDFContext).order_by(PDFContext.created_at.desc()))
        return list(result.scalars().all())


# ─── Articles ───

async def add_article(title: str, content: str) -> Article:
    clear_ai_context()
    invalidate_cache("get_all_articles")
    async with async_session() as session:
        article = Article(title=title, content=content)
        session.add(article)
        await session.commit()
        await session.refresh(article)
        return article


async def delete_article(article_id: int) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_articles")
    async with async_session() as session:
        result = await session.execute(select(Article).where(Article.id == article_id))
        article = result.scalar_one_or_none()
        if article:
            await session.delete(article)
            await session.commit()
            return True
        return False


async def update_article(article_id: int, title: str | None = None, content: str | None = None) -> bool:
    clear_ai_context()
    invalidate_cache("get_all_articles")
    async with async_session() as session:
        article = await session.get(Article, article_id)
        if not article:
            return False
        if title is not None:
            article.title = title
        if content is not None:
            article.content = content
        await session.commit()
        return True


async def get_all_articles() -> list[Article]:
    return await _get_all_articles_cached()


@ttl_cache("get_all_articles", ttl=300.0)
async def _get_all_articles_cached() -> list[Article]:
    async with async_session() as session:
        result = await session.execute(select(Article).order_by(Article.created_at.desc()))
        return list(result.scalars().all())


# ─── Course Prerequisites ───

async def clear_prerequisites() -> None:
    clear_ai_context()
    async with async_session() as session:
        await session.execute(delete(CoursePrerequisite))
        await session.commit()


async def add_prerequisite(course_code: str, course_name: str, prerequisite_code: str, prerequisite_name: str) -> CoursePrerequisite:
    clear_ai_context()
    async with async_session() as session:
        cp = CoursePrerequisite(
            course_code=course_code,
            course_name=course_name,
            prerequisite_code=prerequisite_code,
            prerequisite_name=prerequisite_name,
        )
        session.add(cp)
        await session.commit()
        await session.refresh(cp)
        return cp


async def get_all_prerequisites() -> list[CoursePrerequisite]:
    return await _get_all_prerequisites_cached()


@ttl_cache("get_all_prerequisites", ttl=300.0)
async def _get_all_prerequisites_cached() -> list[CoursePrerequisite]:
    async with async_session() as session:
        result = await session.execute(select(CoursePrerequisite).order_by(CoursePrerequisite.course_code))
        return list(result.scalars().all())


async def get_prerequisites_for(course_code: str) -> list[CoursePrerequisite]:
    async with async_session() as session:
        result = await session.execute(
            select(CoursePrerequisite).where(CoursePrerequisite.course_code == course_code)
        )
        return list(result.scalars().all())


async def get_courses_opened_by(prerequisite_code: str) -> list[CoursePrerequisite]:
    async with async_session() as session:
        result = await session.execute(
            select(CoursePrerequisite).where(CoursePrerequisite.prerequisite_code == prerequisite_code)
        )
        return list(result.scalars().all())


async def add_alias(alias: str, course_code: str, course_name: str) -> CourseAlias:
    clear_ai_context()
    clean_alias = alias.strip()
    async with async_session() as session:
        existing = (
            await session.execute(select(CourseAlias).where(CourseAlias.alias == clean_alias))
        ).scalar_one_or_none()
        if existing:
            existing.course_code = course_code
            existing.course_name = course_name
            await session.commit()
            await session.refresh(existing)
            return existing
        ca = CourseAlias(alias=clean_alias, course_code=course_code, course_name=course_name)
        session.add(ca)
        await session.commit()
        await session.refresh(ca)
        return ca


async def get_course_by_alias(alias: str) -> CourseAlias | None:
    async with async_session() as session:
        result = await session.execute(
            select(CourseAlias).where(CourseAlias.alias == alias.strip())
        )
        return result.scalar_one_or_none()


async def get_all_aliases() -> list[CourseAlias]:
    return await _get_all_aliases_cached()


@ttl_cache("get_all_aliases", ttl=300.0)
async def _get_all_aliases_cached() -> list[CourseAlias]:
    async with async_session() as session:
        result = await session.execute(select(CourseAlias).order_by(CourseAlias.created_at))
        return list(result.scalars().all())


async def delete_alias(alias_id: int) -> bool:
    clear_ai_context()
    async with async_session() as session:
        obj = await session.get(CourseAlias, alias_id)
        if not obj:
            return False
        await session.delete(obj)
        await session.commit()
        return True


# ─── Dedicated Sheet Knowledge Index (separate from Articles) ───

@ttl_cache("get_all_sheet_indices", ttl=120.0)
async def get_all_sheet_indices() -> list[SheetIndex]:
    async with async_session() as session:
        result = await session.execute(select(SheetIndex).order_by(SheetIndex.content_item_id))
        return list(result.scalars().all())


async def upsert_sheet_index(
    content_item_id: int,
    folder_path: str,
    item_title: str,
    links_signature: str,
    content: str,
    append: bool = False,
) -> SheetIndex:
    async with async_session() as session:
        existing = (
            await session.execute(
                select(SheetIndex).where(SheetIndex.content_item_id == content_item_id)
            )
        ).scalar_one_or_none()
        if existing:
            existing.folder_path = folder_path[:500]
            existing.item_title = item_title[:250]
            if links_signature:
                existing.links_signature = links_signature[:500]
            if append and existing.content and content[:120] not in existing.content:
                existing.content = (existing.content + "\n\n" + content)[:24000]
            else:
                existing.content = content[:24000]
            existing.updated_at = _utcnow()
            await session.commit()
            await session.refresh(existing)
            row = existing
        else:
            row = SheetIndex(
                content_item_id=content_item_id,
                folder_path=folder_path[:500],
                item_title=item_title[:250],
                links_signature=(links_signature or "")[:500],
                content=content[:24000],
                updated_at=_utcnow(),
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
    clear_ai_context()
    return row


async def cleanup_orphan_sheet_indices(valid_item_ids: set[int]) -> int:
    """Remove SheetIndex entries whose ContentItem is no longer in the Materials tree,
    and purge legacy auto-generated '📘 شيت:' entries from Articles."""
    removed = 0
    async with async_session() as session:
        all_idx = (await session.execute(select(SheetIndex))).scalars().all()
        for row in all_idx:
            if row.content_item_id not in valid_item_ids:
                await session.delete(row)
                removed += 1
        legacy_arts = (
            await session.execute(
                select(Article).where(
                    (Article.title.like("📘 شيت:%"))
                    | (Article.title == "📚 الفهرس الشامل لشيتات وملفات المواد في القنوات")
                )
            )
        ).scalars().all()
        for la in legacy_arts:
            await session.delete(la)
            removed += 1
        if removed:
            await session.commit()
    if removed:
        clear_ai_context()
    return removed
