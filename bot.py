import asyncio
import hmac
import html as html_mod
import json
import logging
import os
import re as _re
import secrets
import time as _time
import traceback

from services.gemini import LAST_AI_MS, close_http_session

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import ErrorEvent, Update, CallbackQuery
from aiogram.filters import CommandStart
from aiohttp import web

from config import settings
from database.database import init_db
from database.crud import set_admin, set_permission, get_user, set_bot_active, set_materials_active, sync_core_settings_from_db, is_admin_user, get_all_required_channels, set_channel_verified, save_error_db
from database.quiz_crud import sync_quiz_settings_from_db
from handlers import start, messages, admin, materials, channels, ai, quiz
from middlewares import ThrottlingMiddleware, SubscriptionMiddleware, BotActiveMiddleware
from utils.logger import setup_logger, extract_project_location, redact_sensitive_text
from keyboards.reply import main_keyboard

logger = logging.getLogger(__name__)
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://university-bot-8vxq.onrender.com")
_WEBHOOK_SECRET = settings.WEBHOOK_SECRET or os.environ.get("WEBHOOK_SECRET") or secrets.token_urlsafe(36)
_UPDATE_SEMAPHORE = asyncio.Semaphore(64)


def _install_loop_exception_handler() -> None:
    loop = asyncio.get_running_loop()

    def _handler(lp: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        if isinstance(exc, asyncio.CancelledError):
            return
        msg = context.get("message", "Unhandled asyncio background exception")
        task = context.get("task") or context.get("future")
        task_name = ""
        if task is not None:
            coro = getattr(task, "get_coro", lambda: None)()
            coro_name = getattr(coro, "__qualname__", None) or getattr(coro, "__name__", None) or ""
            tname = getattr(task, "get_name", lambda: "")()
            task_name = f"{tname} ({coro_name})".strip()
        loc = "unknown"
        tb_str = ""
        if exc is not None:
            loc = extract_project_location(tb_obj=exc.__traceback__)
            tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
            tb_str = redact_sensitive_text("".join(tb_lines))[-2800:]
            err_title = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
        else:
            err_title = redact_sensitive_text(str(msg))
        detail = (
            f"النوع: {err_title}\n"
            f"الموقع الدقيق: {loc}\n"
            f"المهمة الخلفية: {task_name or msg}"
        )
        logger.error(
            "Asyncio background task error [%s]: %s",
            loc,
            err_title,
            exc_info=exc,
            extra={"skip_db_bridge": True},
        )
        try:
            lp.create_task(save_error_db("asyncio_bg_task", detail[:2000], traceback=tb_str or None))
        except Exception:
            pass

    loop.set_exception_handler(_handler)


async def on_startup(app: web.Application) -> None:
    _install_loop_exception_handler()
    bot = app["bot"]
    dp = app["dp"]
    await init_db()
    allowed = dp.resolve_used_update_types()
    if "poll_answer" not in allowed:
        allowed.append("poll_answer")
    await bot.set_webhook(
        f"{BASE_URL}/webhook",
        secret_token=_WEBHOOK_SECRET,
        drop_pending_updates=True,
        allowed_updates=allowed,
    )
    logger.info("Webhook set with allowed_updates=%s", allowed)
    await sync_core_settings_from_db()
    await sync_quiz_settings_from_db()
    for aid in settings.admin_ids:
        user = await get_user(aid)
        if user:
            await set_admin(aid, True, rank="super_admin")
    # Pre-warm hot caches in the background so first users respond in ~0ms
    async def _warm_caches() -> None:
        try:
            from database.crud import get_all_materials, get_unread_count, get_all_autoreplies, get_all_admins
            from database.quiz_crud import get_quiz_tree
            from middlewares.subscription import _get_channels_cached
            await asyncio.gather(
                get_all_materials(),
                get_unread_count(),
                get_all_autoreplies(),
                get_all_admins(),
                get_quiz_tree(),
                _get_channels_cached(),
                return_exceptions=True,
            )
        except Exception:
            pass
    asyncio.create_task(_warm_caches())

    async def _db_keepalive() -> None:
        from sqlalchemy import text as _sql
        from database.database import engine as _db_engine
        while True:
            await asyncio.sleep(45)
            try:
                async with _db_engine.connect() as conn:
                    await conn.execute(_sql("SELECT 1"))
            except asyncio.CancelledError:
                return
            except Exception:
                pass

    app["db_keepalive_task"] = asyncio.create_task(_db_keepalive())
    logger.info("Bot ready.")


async def on_shutdown(app: web.Application) -> None:
    ka = app.get("db_keepalive_task")
    if ka and not ka.done():
        ka.cancel()
    await close_http_session()
    await app["bot"].delete_webhook()


async def health(request: web.Request) -> web.Response:
    return web.Response(status=200, text="OK")


async def webhook_handler(request: web.Request) -> web.Response:
    token_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not token_hdr or not hmac.compare_digest(token_hdr, _WEBHOOK_SECRET):
        # Allow keep-alive / ping services to receive 200 OK so they keep Render awake,
        # while still blocking any non-Telegram request from reaching the bot dispatcher.
        return web.Response(status=200, text="OK")
    _t0 = _time.perf_counter()
    bot = request.app["bot"]
    dp = request.app["dp"]
    update: Update | None = None
    body = b""
    try:
        body = await request.read()
        update = Update.model_validate(json.loads(body))
    except Exception as e:
        raw_preview = body.decode("utf-8", errors="replace")[:250]
        logger.exception("Webhook parse error (payload=%s): %s", raw_preview, e)
        return web.Response(status=200)

    app = request.app
    asyncio.create_task(process_update(app, bot, dp, update, _t0))
    return web.Response(status=200)


_chat_locks: dict[int, asyncio.Lock] = {}
_chat_locks_guard = asyncio.Lock()

_SLOW_MS = 3000


def _update_summary(update: Update | None) -> str:
    if update is None:
        return "بدون تحديث (None)"
    msg = update.message or update.edited_message
    if msg:
        prefix = "تعديل رسالة" if update.edited_message else "رسالة"
        who = (msg.from_user.full_name or msg.from_user.username or str(msg.from_user.id)) if msg.from_user else "?"
        uid = msg.from_user.id if msg.from_user else "?"
        txt = (msg.text or msg.caption or "")[:100]
        extra_bits = [f"type={msg.content_type}"]
        if getattr(msg, "document", None) and msg.document.file_name:
            extra_bits.append(f"file={msg.document.file_name[:40]}")
        if getattr(msg, "forward_origin", None) or getattr(msg, "forward_from_chat", None):
            extra_bits.append("forwarded=True")
        return f"{prefix} من {who} (id:{uid}, chat:{msg.chat.id}, {', '.join(extra_bits)}): {txt or msg.content_type}"
    if update.callback_query:
        c = update.callback_query
        who = (c.from_user.full_name or c.from_user.username or str(c.from_user.id)) if c.from_user else "?"
        uid = c.from_user.id if c.from_user else "?"
        cid = c.message.chat.id if c.message else "?"
        mid = c.message.message_id if c.message else "?"
        return f"ضغطة زر من {who} (id:{uid}, chat:{cid}, msg:{mid}): {c.data or ''}"
    if update.poll_answer:
        pa = update.poll_answer
        uid = pa.user.id if pa.user else "?"
        who = (pa.user.full_name or pa.user.username or str(uid)) if pa.user else "?"
        return f"إجابة كويز (PollAnswer) من {who} (id:{uid}, poll:{pa.poll_id}, options:{pa.option_ids})"
    ch_post = update.channel_post or update.edited_channel_post
    if ch_post:
        return f"منشور قناة (chat:{ch_post.chat.id}, msg:{ch_post.message_id}): {(ch_post.text or ch_post.caption or ch_post.content_type or '')[:80]}"
    mcm = update.my_chat_member or update.chat_member
    if mcm:
        uid = mcm.from_user.id if mcm.from_user else "?"
        return f"تحديث عضوية (chat:{mcm.chat.id}, user:{uid})"
    try:
        return json.dumps(update.model_dump(exclude_none=True), ensure_ascii=False, default=str)[:300]
    except Exception:
        return str(update)[:300]


def _update_meta(update: Update | None) -> dict:
    meta = {
        "update_type": "unknown",
        "user_id": None,
        "chat_id": None,
        "content": "",
        "content_preview": "",
        "text": "",
    }
    if update is None:
        return meta
    msg = update.message or update.edited_message
    if msg:
        meta["update_type"] = "edited_message" if update.edited_message else "message"
        meta["user_id"] = msg.from_user.id if msg.from_user else None
        meta["chat_id"] = msg.chat.id
        meta["message_id"] = msg.message_id
        meta["content_type"] = msg.content_type
        meta["content"] = (msg.text or msg.caption or "")[:150] or msg.content_type
    elif update.callback_query:
        c = update.callback_query
        meta["update_type"] = "callback_query"
        meta["user_id"] = c.from_user.id if c.from_user else None
        meta["chat_id"] = c.message.chat.id if c.message else None
        meta["message_id"] = c.message.message_id if c.message else None
        meta["content"] = (c.data or "")[:150]
    elif update.poll_answer:
        pa = update.poll_answer
        meta["update_type"] = "poll_answer"
        meta["user_id"] = pa.user.id if pa.user else None
        meta["chat_id"] = pa.user.id if pa.user else None
        meta["content"] = f"poll={pa.poll_id} opts={pa.option_ids}"
    elif update.channel_post or update.edited_channel_post:
        cp = update.channel_post or update.edited_channel_post
        meta["update_type"] = "edited_channel_post" if update.edited_channel_post else "channel_post"
        meta["chat_id"] = cp.chat.id
        meta["message_id"] = cp.message_id
        meta["content"] = (cp.text or cp.caption or cp.content_type or "")[:120]
    elif update.my_chat_member or update.chat_member:
        mcm = update.my_chat_member or update.chat_member
        meta["update_type"] = "my_chat_member" if update.my_chat_member else "chat_member"
        meta["user_id"] = mcm.from_user.id if mcm.from_user else None
        meta["chat_id"] = mcm.chat.id
        meta["content"] = f"chat={mcm.chat.id}"
    return meta


async def _resolve_fsm_state(dp: Dispatcher | None, bot: Bot, chat_id: int | None, user_id: int | None) -> str:
    if dp is None or not chat_id or not user_id:
        return "بدون حالة"
    try:
        ctx = dp.fsm.resolve_context(bot=bot, chat_id=int(chat_id), user_id=int(user_id))
        st = await ctx.get_state()
        return st or "بدون حالة (None)"
    except Exception:
        return "غير متاح"


def _slow_detail(update: Update, ms: float, ai_ms: float, ai_model: str) -> str:
    meta = _update_meta(update)
    detail = f"بطء {ms:.0f}ms ({meta['update_type']}, user={meta.get('user_id')}, chat={meta.get('chat_id')}): {meta['content']}"
    if ai_ms > 0:
        share = ai_ms / ms * 100 if ms > 0 else 0
        detail += f"\n◾ مرحلة النموذج: {ai_ms:.0f}ms = {share:.0f}% من الزمن (النموذج: {ai_model})"
        if share > 50:
            detail += f"\n◾ التحليل: المسبب الرئيسي هو استجابة نموذج AI ({ai_ms:.0f}ms). باقي المعالجة {max(0.0, ms - ai_ms):.0f}ms فقط."
    else:
        detail += "\n◾ مرحلة النموذج: لم يُستدعَ AI"
        detail += "\n◾ التحليل: المسبب الرئيسي هو قاعدة البيانات/المعالجة البرمجية (استعلامات متسلسلة أو تحميل سيرفر)."
    detail += "\n\nTECH_JSON: " + json.dumps({
        "code": "SLOW_UPDATE",
        "total_ms": round(ms, 1),
        "ai_ms": round(ai_ms, 1),
        "ai_model": ai_model,
        **meta,
    }, ensure_ascii=False)
    return detail


async def _notify_admins(bot, text: str) -> None:
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(admin_id, text, parse_mode=None)
        except Exception:
            pass


async def _report_slow(bot, update, ms: float, ai_ms: float, ai_model: str) -> None:
    detail = _slow_detail(update, ms, ai_ms, ai_model)
    try:
        await save_error_db("SLOW_UPDATE", detail, user_id=_update_meta(update).get("user_id"))
    except Exception:
        pass
    # No admin notification for slow processing — only logged (سجل الأخطاء).


def _get_chat_lock(update: Update) -> asyncio.Lock | None:
    chat_id: int | None = None
    if update.message:
        chat_id = update.message.chat.id
    elif update.edited_message:
        chat_id = update.edited_message.chat.id
    elif update.callback_query:
        if update.callback_query.message:
            chat_id = update.callback_query.message.chat.id
        elif update.callback_query.from_user:
            chat_id = update.callback_query.from_user.id
    elif update.poll_answer and update.poll_answer.user:
        chat_id = update.poll_answer.user.id
    elif update.channel_post:
        chat_id = update.channel_post.chat.id
    elif update.edited_channel_post:
        chat_id = update.edited_channel_post.chat.id
    if chat_id is None:
        return None
    if len(_chat_locks) > 2000:
        stale = [cid for cid, lk in list(_chat_locks.items())[:500] if not lk.locked()]
        for cid in stale:
            _chat_locks.pop(cid, None)
    if chat_id not in _chat_locks:
        _chat_locks[chat_id] = asyncio.Lock()
    return _chat_locks[chat_id]


async def process_update(app, bot, dp, update, _t0) -> None:
    async with _UPDATE_SEMAPHORE:
        lock = _get_chat_lock(update)
        if lock is None:
            try:
                await dp.feed_update(bot, update)
            except Exception as e:
                logger.exception("Webhook error: %s", redact_sensitive_text(str(e)), extra={"skip_db_bridge": True})
                await _report_error(bot, dp, update, e)
            return
        slow_payload = None
        async with lock:
            try:
                _t_exec = _time.perf_counter()
                ai_before = LAST_AI_MS.get("ms", 0.0)
                await dp.feed_update(bot, update)
                now_pc = _time.perf_counter()
                ms = (now_pc - _t0) * 1000
                exec_ms = (now_pc - _t_exec) * 1000
                queue_ms = max(0.0, ms - exec_ms)
                ai_after = LAST_AI_MS.get("ms", 0.0)
                ai_ms = ai_after - ai_before
                if ai_ms < 0 or ai_ms > exec_ms:
                    ai_ms = ai_after if ai_after <= exec_ms else 0.0
                ai_model = LAST_AI_MS.get("model", "?")
                logger.info(
                    "webhook update processed in %.0fms (exec: %.0fms, queue: %.0fms, AI: %.0fms, %s)",
                    ms, exec_ms, queue_ms, ai_ms, ai_model,
                )
                if exec_ms > _SLOW_MS:
                    slow_payload = (exec_ms, ai_ms, ai_model)
            except Exception as e:
                logger.exception("Webhook error: %s", redact_sensitive_text(str(e)), extra={"skip_db_bridge": True})
                await _report_error(bot, dp, update, e)
        if slow_payload is not None:
            # Persist slow update log asynchronously OUTSIDE the per-chat lock so next tap is never delayed
            asyncio.create_task(_report_slow(bot, update, *slow_payload))


async def _report_error(bot, dp, update, e: Exception) -> None:
    loc = extract_project_location(tb_obj=e.__traceback__)
    meta = _update_meta(update)
    fsm_state = await _resolve_fsm_state(dp, bot, meta.get("chat_id"), meta.get("user_id"))
    tb_full = redact_sensitive_text("".join(traceback.format_exception(type(e), e, e.__traceback__)))
    safe_exc = redact_sensitive_text(str(e))
    try:
        from database.crud import save_error_db
        tech = {**meta, "fsm_state": fsm_state, "exc_type": type(e).__name__, "location": loc}
        detail = (
            f"النوع: {type(e).__name__}: {safe_exc}\n"
            f"الموقع الدقيق: {loc}\n"
            f"حالة المستخدم (FSM): {fsm_state}\n"
            f"التحديث: {_update_summary(update)}\n"
            f"TECH_JSON: {json.dumps(tech, ensure_ascii=False)}"
        )
        await save_error_db(
            "webhook",
            detail[:2000],
            user_id=meta.get("user_id"),
            traceback=tb_full[-2800:],
        )
    except Exception:
        pass
    await _notify_admins(
        bot,
        f"❌ خطأ أثناء معالجة تحديث:\n{type(e).__name__}: {safe_exc[:300]}\n"
        f"الموقع: {loc}\n"
        f"الحالة: {fsm_state}\n"
        f"{_update_summary(update)}\n\n"
        f"انظر سجل الأخطاء للتفاصيل الكاملة.",
    )


class SafeHTMLRequestMiddleware(BaseRequestMiddleware):
    """Global safety net: if any outgoing message or poll fails Telegram HTML entity parsing,
    log exact caller location to ErrorLog, strip HTML tags, disable all parse_mode fields, and retry cleanly."""
    _TAG_RE = _re.compile(r"</?[a-zA-Z][^>]*>")

    async def __call__(self, make_request, bot: Bot, method):
        try:
            return await make_request(bot, method)
        except TelegramNetworkError as net_exc:
            logger.warning("Transient TelegramNetworkError on %s (%s) — retrying once", type(method).__name__, net_exc)
            await asyncio.sleep(0.4)
            return await make_request(bot, method)
        except TelegramBadRequest as exc:
            if "can't parse entities" not in str(exc).lower():
                raise
            caller_loc = extract_project_location(stack_frames=traceback.extract_stack())
            sample_parts = []
            for attr in ("text", "caption", "question", "explanation"):
                val = getattr(method, attr, None)
                if val:
                    sample_parts.append(f"{attr}={str(val)[:120]}")
            if getattr(method, "options", None):
                opts_preview = [getattr(o, "text", str(o)) for o in method.options]
                sample_parts.append(f"options={str(opts_preview)[:180]}")
            raw_sample = " | ".join(sample_parts)[:350]
            target_chat = getattr(method, "chat_id", None)
            uid = int(target_chat) if isinstance(target_chat, int) and target_chat > 0 else None
            detail = (
                f"النوع: TelegramBadRequest (تم الإصلاح تلقائياً وإرسال الرسالة بدون HTML)\n"
                f"الخطأ الأصلي: {exc}\n"
                f"الموقع الدقيق: {caller_loc}\n"
                f"الطريقة: {type(method).__name__} (chat_id={target_chat})\n"
                f"عينة النص المسبب: {raw_sample}"
            )
            logger.warning("SafeHTML fallback triggered at %s on %s: %s", caller_loc, type(method).__name__, exc)
            try:
                asyncio.get_running_loop().create_task(
                    save_error_db("HTML_PARSE_FALLBACK", detail[:2000], user_id=uid)
                )
            except Exception:
                pass
            fields = getattr(type(method), "model_fields", {})
            retry_kwargs = {}
            for pm_field in ("parse_mode", "question_parse_mode", "explanation_parse_mode"):
                if pm_field in fields:
                    retry_kwargs[pm_field] = None
            if getattr(method, "text", None):
                cleaned = self._TAG_RE.sub("", method.text)
                retry_kwargs["text"] = html_mod.unescape(cleaned)
            if getattr(method, "caption", None):
                cleaned_cap = self._TAG_RE.sub("", method.caption)
                retry_kwargs["caption"] = html_mod.unescape(cleaned_cap)
            if "options" in fields and getattr(method, "options", None):
                from aiogram.types import InputPollOption
                retry_kwargs["options"] = [
                    InputPollOption(
                        text=html_mod.unescape(getattr(o, "text", str(o))),
                        text_parse_mode=None,
                    )
                    for o in method.options
                ]
            safe_method = method.model_copy(update=retry_kwargs)
            return await make_request(bot, safe_method)


async def main() -> None:
    setup_logger()

    bot = Bot(
        token=settings.BOT_TOKEN,
        session=AiohttpSession(timeout=15),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(SafeHTMLRequestMiddleware())
    dp = Dispatcher()
    dp.include_router(start.router)
    dp.include_router(quiz.router)
    dp.include_router(channels.router)
    dp.include_router(materials.router)
    dp.include_router(admin.router)
    dp.include_router(ai.router)
    dp.include_router(messages.router)
    dp.include_router(channels.channel_router)
    dp.message.middleware(BotActiveMiddleware())
    dp.callback_query.middleware(BotActiveMiddleware())
    dp.poll_answer.middleware(BotActiveMiddleware())
    dp.message.middleware(SubscriptionMiddleware())
    dp.callback_query.middleware(SubscriptionMiddleware())
    dp.message.middleware(ThrottlingMiddleware(rate_limit=0.25))
    dp.callback_query.middleware(ThrottlingMiddleware(rate_limit=0.25))

    @dp.callback_query(lambda c: c.data == "verify_subscription")
    async def verify_subscription_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        channels = await get_all_required_channels()
        if not channels:
            await callback.message.edit_text("❌ لا توجد قنوات مطلوبة حالياً.")
            await callback.answer()
            return

        pending = []
        for ch in channels:
            try:
                member = await bot.get_chat_member(ch.chat_id, user.id)
                if (
                    member.status in ("member", "creator", "administrator")
                    or (member.status == "restricted" and getattr(member, "is_member", False))
                ):
                    continue
            except Exception:
                pass
            pending.append(ch)

        if not pending:
            await set_channel_verified(user.id)
            await callback.message.edit_text(
                "✅ تم التحقق من اشتراكك في جميع القنوات!\nأرسل /start للبدء."
            )
            await callback.answer()
            return

        # Still not subscribed to some
        first = pending[0]
        link = first.invite_link or first.chat_id
        builder = InlineKeyboardBuilder()
        builder.button(text="لقد اشتركت", callback_data="verify_subscription")
        if first.invite_link and first.invite_link.startswith("http"):
            builder.button(text="اضغط للاشتراك", url=first.invite_link)
        builder.adjust(1)
        await callback.message.edit_text(
            f"❌ لم تشترك في القناة التالية بعد:\n\n{link}",
            reply_markup=builder.as_markup(),
        )
        await callback.answer()

    @dp.errors()
    async def global_error(event: ErrorEvent) -> None:
        exc = event.exception
        loc = extract_project_location(tb_obj=exc.__traceback__)
        tb = traceback.format_exception(type(exc), exc, exc.__traceback__)
        tb_full = redact_sensitive_text("".join(tb))
        tb_short = redact_sensitive_text("".join(tb[-6:]))
        safe_exc = redact_sensitive_text(str(exc))
        logger.exception("Unhandled error [%s]: %s", loc, safe_exc, extra={"skip_db_bridge": True})
        meta = _update_meta(event.update)
        user_id = meta.get("user_id")
        fsm_state = await _resolve_fsm_state(dp, bot, meta.get("chat_id"), user_id)
        try:
            from database.crud import save_error_db
            tech = {**meta, "fsm_state": fsm_state, "exc_type": type(exc).__name__, "location": loc}
            detail = (
                f"النوع: {type(exc).__name__}: {safe_exc}\n"
                f"الموقع الدقيق: {loc}\n"
                f"حالة المستخدم (FSM): {fsm_state}\n"
                f"التحديث: {_update_summary(event.update)}\n"
                f"TECH_JSON: {json.dumps(tech, ensure_ascii=False)}"
            )
            await save_error_db("global", detail[:2000], user_id=user_id, traceback=tb_full[-2800:])
        except Exception:
            pass
        try:
            if user_id and (user_id in settings.admin_ids or await is_admin_user(user_id)):
                msg = (
                    f"⚠️ خطأ ({html_mod.escape(type(exc).__name__)}):\n"
                    f"<b>الموقع:</b> <code>{html_mod.escape(loc)}</code>\n"
                    f"<b>الحالة:</b> <code>{html_mod.escape(fsm_state)}</code>\n\n"
                    f"<code>{html_mod.escape(tb_short[:1800])}</code>"
                )
            else:
                msg = "⚠️ عذراً، حدث خطأ داخلي. يرجى المحاولة لاحقاً."
            if event.update and event.update.message:
                await event.update.message.answer(msg)
            elif event.update and event.update.callback_query and event.update.callback_query.message:
                await event.update.callback_query.message.answer(msg)
        except Exception:
            pass

    app = web.Application(client_max_size=2 * 1024 * 1024)
    app["bot"] = bot
    app["dp"] = dp
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.router.add_post("/webhook", webhook_handler)
    app.router.add_get("/webhook", health)
    app.router.add_get("/healthz", health)
    app.router.add_get("/", health)

    port = int(os.environ.get("PORT", 10000))
    logger.info(f"Starting webhook server on port {port} …")
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Bot started (webhook mode).")
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
