import asyncio
import logging
import html as html_mod
import re
import traceback
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from filters import AdminFilter, OwnerFilter, SuperAdminFilter, PermissionFilter
from database.crud import get_errors_db
from database.crud import (
    ban_user, unban_user, get_user, set_admin, get_all_admins,
    unban_all_users, add_autoreply, remove_autoreply, get_all_autoreplies,
    set_permission, get_admin_permissions, get_all_users, get_stats,
    get_unread_messages, get_user_messages, mark_message_read, mark_user_messages_read,
    save_reply_log, save_admin_action,
    cleanup_old_data, get_db_table_stats, _fmt_size,
    is_ai_active, set_ai_active, is_ai_hidden, set_ai_hidden,
)
from keyboards.reply import cancel_keyboard, main_keyboard, moderator_keyboard, admin_keyboard, super_admin_keyboard, admin_panel_keyboard, permission_keyboard, admins_panel_keyboard, replies_panel_keyboard, bans_panel_keyboard, users_panel_keyboard, rank_keyboard, message_review_keyboard, admin_management_keyboard, communication_keyboard, settings_keyboard, bot_controls_keyboard, stop_choice_keyboard, admins_management_keyboard, users_management_keyboard, replies_management_keyboard, quick_reply_inline_keyboard, quick_reply_keyboard, news_keyboard, customize_news_keyboard, news_channel_keyboard, logs_type_keyboard, confirm_cleanup_keyboard, review_reply_keyboard, ai_settings_keyboard, ai_stop_choice_keyboard, main_keyboard
from handlers.messages import ReplyState
from services.news import load_templates, add_template, remove_template
from config import settings

logger = logging.getLogger(__name__)
router = Router()

_CRED_REDACT_RE = re.compile(
    r"(postgresql(?:\+asyncpg)?://[^\s\"'<>]+|AIza[0-9A-Za-z_-]{20,}|gsk_[0-9A-Za-z_-]{20,}|\b\d{8,11}:[A-Za-z0-9_-]{30,}\b)"
)


def _safe_err_str(exc: Exception, max_len: int = 220) -> str:
    s = _CRED_REDACT_RE.sub("[REDACTED]", str(exc or "خطأ داخلي"))
    return s[:max_len]


async def admin_main_keyboard(user_id: int = 0) -> ReplyKeyboardMarkup:
    from database.crud import get_unread_count
    unread = await get_unread_count()
    if user_id in settings.admin_ids:
        return super_admin_keyboard(unread_count=unread)
    if user_id:
        perms = await get_admin_permissions(user_id)
        if perms:
            rank = perms.get("rank", "moderator")
            if rank == "super_admin":
                return super_admin_keyboard(unread_count=unread)
            if rank == "admin":
                return admin_keyboard(unread_count=unread)
            return moderator_keyboard(unread_count=unread)
    return main_keyboard(user_id)


class AddAdminState(StatesGroup):
    waiting_for_id = State()


class RemoveAdminState(StatesGroup):
    waiting_for_id = State()


class AddReplyState(StatesGroup):
    waiting_for_trigger = State()
    waiting_for_response = State()


class RestoreState(StatesGroup):
    waiting_zip = State()


class RemoveReplyState(StatesGroup):
    waiting_for_id = State()


class AddAdminRank(StatesGroup):
    waiting_for_rank = State()


class SendMsgState(StatesGroup):
    waiting_for_id = State()
    waiting_for_msg = State()


class BroadcastState(StatesGroup):
    waiting_for_msg = State()


# ─── Quick error log command (debug) ───
async def _send_formatted_error_log(message: Message, errors: str, title: str = "سجل الأخطاء") -> None:
    from keyboards.reply import errors_view_keyboard
    raw = (errors or "لا توجد أخطاء مسجلة.").strip()
    max_raw = 3000
    if len(raw) <= max_raw:
        await message.answer(
            f"<b>{html_mod.escape(title)}:</b>\n\n<code>{html_mod.escape(raw)}</code>",
            reply_markup=errors_view_keyboard(),
        )
        return
    chunks: list[str] = []
    cur = ""
    for block in raw.split("\n\n"):
        candidate = f"{cur}\n\n{block}" if cur else block
        if len(candidate) <= max_raw:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
                cur = ""
            if len(block) <= max_raw:
                cur = block
            else:
                for i in range(0, len(block), max_raw):
                    chunks.append(block[i:i + max_raw])
    if cur:
        chunks.append(cur)
    for idx, ch in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        header = f"<b>{html_mod.escape(title)} ({idx + 1}/{len(chunks)}):</b>\n\n"
        await message.answer(
            f"{header}<code>{html_mod.escape(ch)}</code>",
            reply_markup=errors_view_keyboard() if is_last else None,
        )


@router.message(SuperAdminFilter(), F.text == "/errors")
async def errors_cmd(message: Message, state: FSMContext) -> None:
    from database.crud import get_errors_db
    errors = await get_errors_db(20)
    await state.update_data(in_errors_view=True)
    await _send_formatted_error_log(message, errors, title="آخر 20 خطأ")


class BanUserState(StatesGroup):
    waiting_for_id = State()


class UnbanUserState(StatesGroup):
    waiting_for_id = State()


class EditPermsState(StatesGroup):
    waiting_for_id = State()


class LogsState(StatesGroup):
    waiting_for_id = State()


class UserSearchState(StatesGroup):
    waiting_for_query = State()


class NewsState(StatesGroup):
    waiting_template = State()
    waiting_content = State()


class AddNewsTemplateState(StatesGroup):
    waiting_name = State()


class RemoveNewsTemplateState(StatesGroup):
    waiting_name = State()


class QuickNewsState(StatesGroup):
    waiting_content = State()


class NewsChannelState(StatesGroup):
    waiting_channel = State()


class ReviewState(StatesGroup):
    browsing = State()


# ─── لوحة التحكم الرئيسية ───

@router.message(SuperAdminFilter(), F.text == "/panel")
async def admin_panel(message: Message) -> None:
    await message.answer(
        "🔧 لوحة التحكم - اختر ما تريد إدارته:",
        reply_markup=admin_panel_keyboard(),
    )


@router.callback_query(SuperAdminFilter(), F.data.in_(["panel:admins", "panel:replies", "panel:bans", "panel:users"]))
async def panel_actions(callback: CallbackQuery) -> None:
    action = callback.data.split(":", 1)[1]

    if action == "admins":
        await show_admins_panel(callback)
    elif action == "replies":
        await show_replies_panel(callback)
    elif action == "bans":
        await show_bans_panel(callback)
    elif action == "users":
        await show_users_panel(callback)

    await callback.answer()


async def show_admins_panel(callback: CallbackQuery) -> None:
    text = "👥 إدارة المشرفين\n\n"
    text += "👑 المشرفون الأساسيون:\n"
    for aid in settings.admin_ids:
        user = await get_user(aid)
        name = user.full_name if user else str(aid)
        text += f"• {name} ({aid})\n"

    text += "\n➕ المشرفون المضافون:\n"
    db_admins = await get_all_admins()
    db_admins = [a for a in db_admins if a.user_id not in settings.admin_ids]
    if db_admins:
        for a in db_admins:
            perms = await get_admin_permissions(a.user_id)
            p = []
            if perms and perms["can_reply"]: p.append("💬")
            if perms and perms["can_ban"]: p.append("🚫")
            if perms and perms["can_manage"]: p.append("⚙️")
            perm_str = " ".join(p) if p else "❌ بدون صلاحيات"
            text += f"• {a.full_name} (@{a.username or 'لا يوجد'}) - {a.user_id}\n  الصلاحيات: {perm_str}\n"
    else:
        text += "• لا يوجد\n"

    await callback.message.answer(text, reply_markup=admins_panel_keyboard())


async def show_replies_panel(callback: CallbackQuery) -> None:
    replies = await get_all_autoreplies()
    if not replies:
        text = "🤖 لا يوجد ردود سريعة بعد."
    else:
        text = "🤖 الردود السريعة:\n\n"
        for ar in replies:
            text += f"• [{ar.id}] 🔑 {ar.trigger}\n  💬 {ar.response}\n\n"
    await callback.message.answer(text, reply_markup=replies_panel_keyboard())


async def show_bans_panel(callback: CallbackQuery) -> None:
    from database.crud import get_all_users
    users = await get_all_users()
    banned = [u for u in users if u.is_banned]
    if not banned:
        text = "🚫 لا يوجد مستخدمين محظورين."
    else:
        text = "🚫 المستخدمين المحظورين:\n\n"
        for u in banned:
            text += f"• {u.full_name} (@{u.username or 'لا يوجد'}) - {u.user_id}\n"
    await callback.message.answer(text, reply_markup=bans_panel_keyboard())


async def show_users_panel(callback: CallbackQuery) -> None:
    from database.crud import get_all_users
    users = await get_all_users()
    stats = await get_stats()
    text = (
        "📊 إحصائيات البوت\n"
        f"👤 المستخدمين: {stats['users']}\n"
        f"💬 الرسائل: {stats['messages']}\n"
        f"📩 غير مقروء: {stats['unread']}\n"
        f"🚫 المحظورين: {stats['banned']}\n"
        f"👑 المشرفين: {stats['admins']}\n"
        f"🤖 الردود: {stats['replies']}\n\n"
        "📋 قائمة المستخدمين:\n"
    )
    if not users:
        text += "لا يوجد مستخدمين بعد."
        await callback.message.answer(text, reply_markup=users_panel_keyboard())
        return
    lines = []
    for u in users:
        status = "🚫" if u.is_banned else "✅"
        role = "👑" if u.user_id in settings.admin_ids else "👤"
        safe_name = html_mod.escape(u.full_name)
        lines.append(f"{role} {safe_name} - {u.user_id} {status}")
    total = len(lines)
    chunk = text + f"({total} مستخدم)\n"
    for line in lines:
        if len(chunk) + len(line) + 1 > 4000:
            await callback.message.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await callback.message.answer(chunk)
    await callback.message.answer("👥 اختر:", reply_markup=users_panel_keyboard())


# ─── الرد على المستخدمين مع التحقق من الصلاحية ───

@router.callback_query(AdminFilter(), F.data.startswith("reply:"))
async def reply_to_user(callback: CallbackQuery, state: FSMContext) -> None:
    _, user_id, user_name = callback.data.split(":", 2)
    user_id = int(user_id)
    admin_id = callback.from_user.id

    if admin_id not in settings.admin_ids:
        perms = await get_admin_permissions(admin_id)
        if not perms or not perms["can_reply"]:
            await callback.answer("❌ ليس لديك صلاحية الرد على المستخدمين.", show_alert=True)
            return

    await state.set_state(ReplyState.waiting_for_reply)
    await state.update_data(
        reply_user_id=user_id,
        reply_user_name=user_name,
        reply_msg_id=None,
        notif_chat_id=callback.message.chat.id if callback.message else None,
        notif_msg_id=callback.message.message_id if callback.message else None,
    )
    kb = await quick_reply_keyboard()
    await callback.message.answer(
        f"💬 اختر رداً سريعاً للمستخدم {user_name} أو اكتب رداً مخصصاً:",
        reply_markup=kb,
        parse_mode=None,
    )
    await callback.answer()


@router.callback_query(AdminFilter(), F.data.startswith("ban:"))
async def ban_user_handler(callback: CallbackQuery) -> None:
    _, user_id = callback.data.split(":", 1)
    user_id = int(user_id)
    admin_id = callback.from_user.id

    if admin_id not in settings.admin_ids:
        perms = await get_admin_permissions(admin_id)
        if not perms or not perms["can_ban"]:
            await callback.answer("❌ ليس لديك صلاحية حظر المستخدمين.", show_alert=True)
            return

    if user_id in settings.admin_ids:
        await callback.answer("لا يمكن حظر المالك الأساسي للبوت.", show_alert=True)
        return

    success = await ban_user(user_id)
    user = await get_user(user_id)
    user_name = user.full_name if user else str(user_id)
    if success:
        await mark_user_messages_read(user_id)
        await save_admin_action(
            admin_id=admin_id,
            admin_name=callback.from_user.full_name or "مشرف",
            action_type="ban",
            details=f"حظر المستخدم {user_name}",
            target_id=user_id,
            target_name=user_name,
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="إلغاء حظر", callback_data=f"unban:{user_id}")
        ]])
        await callback.message.answer(
            f"✅ تم حظر المستخدم {html_mod.escape(user_name)} (<code>{user_id}</code>) بنجاح، ولن يستجيب له البوت نهائياً.",
            reply_markup=kb,
        )
    else:
        await callback.message.answer("❌ لم يتم العثور على المستخدم.")
    await callback.answer()


@router.callback_query(AdminFilter(), F.data.startswith("unban:"))
async def unban_user_inline_handler(callback: CallbackQuery) -> None:
    _, user_id = callback.data.split(":", 1)
    user_id = int(user_id)
    admin_id = callback.from_user.id

    if admin_id not in settings.admin_ids:
        perms = await get_admin_permissions(admin_id)
        if not perms or not perms["can_ban"]:
            await callback.answer("❌ ليس لديك صلاحية إلغاء حظر المستخدمين.", show_alert=True)
            return

    success = await unban_user(user_id)
    user = await get_user(user_id)
    user_name = user.full_name if user else str(user_id)
    if success:
        await save_admin_action(
            admin_id=admin_id,
            admin_name=callback.from_user.full_name or "مشرف",
            action_type="unban",
            details=f"إلغاء حظر المستخدم {user_name}",
            target_id=user_id,
            target_name=user_name,
        )
        await callback.message.answer(
            f"✅ تم إلغاء حظر المستخدم {html_mod.escape(user_name)} (<code>{user_id}</code>)."
        )
    else:
        await callback.message.answer("❌ لم يتم العثور على المستخدم.")
    await callback.answer()


@router.callback_query(PermissionFilter("can_reply"), F.data.startswith("ignore:"))
async def ignore_user_handler(callback: CallbackQuery) -> None:
    _, user_id = callback.data.split(":", 1)
    user_id = int(user_id)
    await mark_user_messages_read(user_id)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer("✅ تم حذف الرسالة من البريد.")


@router.callback_query(PermissionFilter("can_ban"), F.data.startswith("mute:"))
async def mute_user_notifications_handler(callback: CallbackQuery) -> None:
    from database.crud import mute_user_notifications as mute_fn
    _, user_id = callback.data.split(":", 1)
    user_id = int(user_id)
    await mute_fn(user_id, muted=True)
    await mark_user_messages_read(user_id)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer("✅ تم كتم إشعارات هذا المستخدم.", show_alert=True)


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("forward:"))
async def forward_to_channel_handler(callback: CallbackQuery) -> None:
    _, user_id, user_name = callback.data.split(":", 2)
    user_id = int(user_id)

    from database.crud import get_user_messages
    user_messages = await get_user_messages(user_id)
    if not user_messages:
        await callback.answer("❌ لا توجد رسائل لهذا المستخدم.", show_alert=True)
        return

    channel_id = await _publish_channel_target(callback, f"notify:{user_id}")
    if channel_id is None:
        return

    try:
        await _publish_msg_to_channel(callback.bot, channel_id, user_messages[0])
        await mark_user_messages_read(user_id)
        await save_admin_action(
            admin_id=callback.from_user.id,
            admin_name=callback.from_user.full_name or "مشرف",
            action_type="forward",
            details="تحويل رسالة مستخدم إلى القناة",
        )
        await callback.message.answer("✅ تم تحويل الرسالة إلى القناة بنجاح.")
    except Exception as e:
        logger.error(f"Failed to forward to channel: {e}")
        await callback.message.answer(
            "❌ فشل التحويل إلى القناة.\n"
            "تأكد أن البوت مشرف في القناة لديه صلاحية الإرسال.",
        )
    await callback.answer()


@router.callback_query(PermissionFilter("can_reply"), F.data.startswith("quick_reply:"))
async def quick_reply_handler(callback: CallbackQuery, state: FSMContext) -> None:
    parts = callback.data.split(":")
    reply_id = int(parts[1])
    user_id = int(parts[2])
    user_name = ":".join(parts[3:])

    replies = await get_all_autoreplies()
    ar = next((r for r in replies if r.id == reply_id), None)
    if not ar:
        await callback.answer("❌ الرد السريع غير موجود.", show_alert=True)
        return

    try:
        await callback.bot.send_message(chat_id=user_id, text=ar.response)
        data = await state.get_data()
        rmid = data.get("reply_msg_id")
        if rmid:
            await mark_message_read(rmid)
            from handlers.messages import _release_message_lock
            await _release_message_lock(rmid)
        else:
            await mark_user_messages_read(user_id)
            notif_cid = data.get("notif_chat_id")
            notif_mid = data.get("notif_msg_id")
            if notif_cid and notif_mid:
                try:
                    await callback.bot.delete_message(chat_id=notif_cid, message_id=notif_mid)
                except Exception:
                    pass
        await save_reply_log(
            user_id=user_id,
            user_name=user_name,
            admin_id=callback.from_user.id,
            admin_name=callback.from_user.full_name or "مشرف",
            user_message_id=rmid or 0,
            user_message=None,
            user_message_type="text",
            admin_reply=ar.response,
            action_type="quick_reply",
            details=f"رد سريع: {ar.trigger}",
        )
        await callback.message.answer(f"✅ تم إرسال الرد السريع إلى {user_name}.", parse_mode=None)

        after_action = data.get("after_reply_action")
        await state.clear()
        if after_action == "next_unread":
            await show_next_unread(callback, state)
    except Exception:
        await callback.message.answer("❌ فشل الإرسال. قد يكون المستخدم أوقف البوت.")
    await callback.answer()


@router.callback_query(PermissionFilter("can_reply"), F.data.startswith("custom_reply:"))
async def custom_reply_handler(callback: CallbackQuery, state: FSMContext) -> None:
    _, user_id, user_name = callback.data.split(":", 2)
    user_id = int(user_id)
    data = await state.get_data()
    after_action = data.get("after_reply_action")
    rmid = data.get("reply_msg_id")
    await state.set_state(ReplyState.waiting_for_reply)
    await state.update_data(
        reply_user_id=user_id,
        reply_user_name=user_name,
        after_reply_action=after_action,
        reply_msg_id=rmid,
    )
    await callback.message.answer(
        f"✏️ أرسل ردك الآن للمستخدم {user_name}:",
        reply_markup=cancel_keyboard(),
        parse_mode=None,
    )
    await callback.answer()


@router.callback_query(AdminFilter(), F.data == "cancel_reply")
async def cancel_action(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    rmid = data.get("reply_msg_id")
    if rmid:
        from handlers.messages import _release_message_lock
        await _release_message_lock(rmid)
    _clear_broadcast_buffer(callback.from_user.id)
    await state.clear()
    kb = await admin_main_keyboard(callback.from_user.id)
    await callback.message.answer("✅ تم الإلغاء.", reply_markup=kb)
    await callback.answer()


@router.message(ReplyState.waiting_for_reply, PermissionFilter("can_reply"))
async def send_reply_to_user(message: Message, state: FSMContext) -> None:
    from database.crud import get_user_messages
    data = await state.get_data()
    reply_user_id = data["reply_user_id"]
    reply_user_name = data["reply_user_name"]

    # Handle special buttons
    if message.text == "رد مخصص":
        kb = await quick_reply_keyboard()
        await message.answer("✏️ اكتب ردك المخصص الآن:", reply_markup=cancel_keyboard())
        return

    if message.text in ("إلغاء", "رجوع", "/start") or (
        message.text and message.text.startswith(("الطلبات المرسلة", "نَافِذَةُ المَوَادَ", "الإدارة", "التواصل", "الإعدادات", "نَافِذَة الـ AI", "تحديث"))
    ):
        # Release lock and re-notify other admins
        data2 = await state.get_data()
        rmid = data2.get("reply_msg_id")
        if rmid:
            from handlers.messages import _release_message_lock
            await _release_message_lock(rmid)
        kb = await admin_main_keyboard(message.from_user.id)
        await message.answer("✅ تم إلغاء وضع الرد.", reply_markup=kb)
        await state.clear()
        return

    # Check if text matches a quick reply trigger
    reply_text = message.text
    if message.text:
        all_replies = await get_all_autoreplies()
        for ar in all_replies:
            if ar.trigger == (message.text or "").strip():
                reply_text = ar.response
                break

    try:
        if message.text:
            await message.bot.send_message(chat_id=reply_user_id, text=reply_text)
        elif message.photo:
            await message.bot.send_photo(
                chat_id=reply_user_id, photo=message.photo[-1].file_id,
                caption=message.caption or "",
            )
        elif message.video:
            await message.bot.send_video(
                chat_id=reply_user_id, video=message.video.file_id,
                caption=message.caption or "",
            )
        elif message.document:
            await message.bot.send_document(
                chat_id=reply_user_id, document=message.document.file_id,
                caption=message.caption or "",
            )
        elif message.voice:
            await message.bot.send_voice(chat_id=reply_user_id, voice=message.voice.file_id)
        elif message.audio:
            await message.bot.send_audio(chat_id=reply_user_id, audio=message.audio.file_id, caption=message.caption or "")
        elif message.animation:
            await message.bot.send_animation(chat_id=reply_user_id, animation=message.animation.file_id, caption=message.caption or "")
        elif message.video_note:
            await message.bot.send_video_note(chat_id=reply_user_id, video_note=message.video_note.file_id)
        elif message.sticker:
            await message.bot.send_sticker(chat_id=reply_user_id, sticker=message.sticker.file_id)
        else:
            await message.bot.send_message(chat_id=reply_user_id, text=reply_text or " ")

        # Mark message(s) read and release lock only after reply succeeds
        rmid = data.get("reply_msg_id")
        if rmid:
            await mark_message_read(rmid)
            from handlers.messages import _release_message_lock
            await _release_message_lock(rmid)
        else:
            await mark_user_messages_read(reply_user_id)
            notif_cid = data.get("notif_chat_id")
            notif_mid = data.get("notif_msg_id")
            if notif_cid and notif_mid:
                try:
                    await message.bot.delete_message(chat_id=notif_cid, message_id=notif_mid)
                except Exception:
                    pass

        # Save reply log
        user_msgs = await get_user_messages(reply_user_id)
        last_msg = user_msgs[0] if user_msgs else None
        user_q_text = (last_msg.content or last_msg.caption or "").strip() if last_msg else ""
        rlog = await save_reply_log(
            user_id=reply_user_id,
            user_name=reply_user_name,
            admin_id=message.from_user.id,
            admin_name=message.from_user.full_name or "مشرف",
            user_message_id=last_msg.id if last_msg else 0,
            user_message=user_q_text or None,
            user_message_type=last_msg.message_type if last_msg else "text",
            admin_reply=reply_text or message.caption or "رسالة وسائط",
            action_type="quick_reply" if message.text and reply_text != message.text else "reply",
            details=f"رد سريع: {(message.text or "").strip()}" if message.text and reply_text != message.text else None,
        )
        await message.answer(
            f"✅ تم إرسال ردك إلى {html_mod.escape(str(reply_user_name))} بنجاح.",
            reply_markup=await admin_main_keyboard(message.from_user.id),
        )
        if user_q_text and (reply_text or message.caption) and rlog and getattr(rlog, "id", None):
            clean_q = user_q_text.replace("[طلب AI]", "").split("سجل المحادثة:")[0].strip()
            if len(clean_q) >= 4:
                ai_save_kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="حفظ السؤال والرد في ذاكرة الـ AI",
                        callback_data=f"save_reply_ai:{rlog.id}",
                    )
                ]])
                await message.answer(
                    f"💡 <b>هل تريد تعليم الـ AI هذا الرد مستقبلاً؟</b>\n"
                    f"❓ <b>السؤال:</b> {html_mod.escape(clean_q[:150])}\n"
                    f"💬 <b>الجواب:</b> {html_mod.escape((reply_text or message.caption or '')[:150])}",
                    reply_markup=ai_save_kb,
                )
    except Exception as e:
        logger.error(f"Failed to send reply to user {reply_user_id}: {e}")
        await message.answer("❌ فشل إرسال الرد. قد يكون المستخدم أوقف البوت.", reply_markup=await admin_main_keyboard(message.from_user.id))
        rmid = data.get("reply_msg_id")
        if rmid:
            from handlers.messages import _release_message_lock
            await _release_message_lock(rmid)

    after_action = data.get("after_reply_action")
    await state.clear()
    if after_action == "next_unread":
        await show_next_unread(message, state)
    elif after_action:
        await message.answer("🔧 اختر من الأزرار:", reply_markup=admin_panel_keyboard())


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("save_reply_ai:"))
async def save_reply_to_ai_cb(callback: CallbackQuery) -> None:
    try:
        log_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("❌ رقم السجل غير صالح.", show_alert=True)
        return
    from database.crud import get_reply_log_by_id, add_qa
    rlog = await get_reply_log_by_id(log_id)
    if not rlog or not rlog.user_message or not rlog.admin_reply:
        await callback.answer("❌ لم يتم العثور على السؤال أو الجواب.", show_alert=True)
        return
    clean_q = rlog.user_message.replace("[طلب AI]", "").split("سجل المحادثة:")[0].strip()
    clean_a = rlog.admin_reply.strip()
    if not clean_q or not clean_a:
        await callback.answer("❌ النص فارغ.", show_alert=True)
        return
    qa = await add_qa(clean_q, clean_a)
    try:
        await callback.message.edit_text(
            f"✅ <b>تم حفظ السؤال والرد في ذاكرة الـ AI (رقم #{qa.id})!</b>\n\n"
            f"📌 <b>السؤال:</b> {html_mod.escape(clean_q[:200])}\n"
            f"💬 <b>الجواب:</b> {html_mod.escape(clean_a[:200])}"
        )
    except Exception:
        pass
    await callback.answer("✅ تم الحفظ في ذاكرة الـ AI بنجاح!", show_alert=True)


# ─── إدارة المشرفين مع صلاحيات ───

_VALID_ADMIN_RANKS = {"super_admin", "admin", "moderator"}
_ALLOWED_PERM_CALLBACK_ACTIONS = {"can_reply", "can_ban", "can_manage", "can_view_logs", "can_control_bot", "done"}


@router.message(SuperAdminFilter(), F.text == "/addadmin")
async def add_admin_start(message: Message, state: FSMContext) -> None:
    await state.set_state(AddAdminState.waiting_for_id)
    await message.answer(
        "👤 أرسل معرف المستخدم (User ID) الذي تريد إضافته كمشرف:",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddAdminState.waiting_for_id, SuperAdminFilter())
async def add_admin_confirm(message: Message, state: FSMContext) -> None:
    try:
        target_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("❌ معرف غير صالح. أرسل رقم صحيح.")
        return

    if target_id in settings.admin_ids:
        await message.answer("❌ هذا المستخدم مشرف أساسي في الإعدادات ولا يمكن تعديله من هنا.")
        await state.clear()
        return

    user = await get_user(target_id)
    if not user:
        await message.answer("❌ المستخدم غير موجود في قاعدة البيانات. يجب أن يستخدم البوت أولاً.")
        await state.clear()
        return

    if user.is_admin:
        await message.answer("ℹ️ هذا المستخدم مشرف بالفعل.")
        await state.clear()
        return

    await state.update_data(target_id=target_id, target_name=user.full_name)
    await state.set_state(AddAdminRank.waiting_for_rank)
    await message.answer(
        f"اختر رتبة المشرف لـ {html_mod.escape(user.full_name or str(target_id))}:",
        reply_markup=rank_keyboard(),
    )


@router.callback_query(SuperAdminFilter(), AddAdminRank.waiting_for_rank, F.data.startswith("rank:"))
async def select_rank(callback: CallbackQuery, state: FSMContext) -> None:
    rank = callback.data.split(":", 1)[1]
    if rank not in _VALID_ADMIN_RANKS:
        await callback.answer("❌ رتبة غير صالحة.", show_alert=True)
        return
    if rank == "super_admin" and callback.from_user.id not in settings.admin_ids:
        await callback.answer("⛔ منح رتبة سوبر أدمن محصور بالمالك الأساسي للبوت فقط.", show_alert=True)
        return

    data = await state.get_data()
    target_id = data.get("target_id")
    if not target_id:
        await callback.answer("❌ انتهت الجلسة. أعد المحاولة.", show_alert=True)
        await state.clear()
        return
    if target_id in settings.admin_ids:
        await callback.answer("⛔ لا يمكن تعديل صلاحيات المالك الأساسي.", show_alert=True)
        await state.clear()
        return

    existing_user = await get_user(target_id)
    if existing_user and existing_user.rank == "super_admin" and callback.from_user.id not in settings.admin_ids:
        await callback.answer("⛔ لا يمكن تعديل رتبة سوبر أدمن إلا من قبل المالك الأساسي.", show_alert=True)
        await state.clear()
        return

    await callback.answer()
    target_name = data.get("target_name", str(target_id))
    is_edit = bool(existing_user and existing_user.is_admin)

    rank_names = {"super_admin": "🚀 سوبر", "admin": "👑 مشرف", "moderator": "🔰 مراقب"}
    await set_admin(target_id, True, rank=rank)

    action_type = "edit_admin" if is_edit else "add_admin"
    action_details = f"تعديل صلاحيات {target_name} إلى {rank_names.get(rank, rank)}" if is_edit else f"إضافة {target_name} كـ {rank_names.get(rank, rank)}"
    asyncio.create_task(
        save_admin_action(
            admin_id=callback.from_user.id,
            admin_name=callback.from_user.full_name or "مشرف",
            action_type=action_type,
            details=action_details,
            target_id=target_id,
            target_name=target_name,
        )
    )

    safe_tname = html_mod.escape(str(target_name))
    msg = f"✅ تم تحديث صلاحيات {safe_tname} إلى {rank_names.get(rank, rank)}!" if is_edit else f"✅ تمت إضافة {safe_tname} كـ {rank_names.get(rank, rank)} بنجاح!"
    await state.clear()
    await callback.message.answer(msg, reply_markup=await admin_main_keyboard(callback.from_user.id))


@router.message(SuperAdminFilter(), F.text == "/removeadmin")
async def remove_admin_start(message: Message, state: FSMContext) -> None:
    await state.set_state(RemoveAdminState.waiting_for_id)
    await message.answer(
        "👤 أرسل معرف المستخدم (User ID) الذي تريد إزالته من المشرفين:",
        reply_markup=cancel_keyboard(),
    )


@router.message(RemoveAdminState.waiting_for_id, SuperAdminFilter())
async def remove_admin_confirm(message: Message, state: FSMContext) -> None:
    try:
        target_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("❌ معرف غير صالح. أرسل رقم صحيح.")
        return

    if target_id in settings.admin_ids:
        await message.answer("❌ هذا المستخدم مشرف أساسي ولا يمكن إزالته.")
        await state.clear()
        return

    existing = await get_user(target_id)
    if existing and existing.rank == "super_admin" and message.from_user.id not in settings.admin_ids:
        await message.answer("⛔ لا يمكن إزالة سوبر أدمن إلا من قبل المالك الأساسي.")
        await state.clear()
        return

    success = await set_admin(target_id, False)
    if success:
        user = await get_user(target_id)
        user_name = user.full_name if user else str(target_id)
        await save_admin_action(
            admin_id=message.from_user.id,
            admin_name=message.from_user.full_name or "مشرف",
            action_type="remove_admin",
            details=f"إزالة {user_name} من المشرفين",
            target_id=target_id,
            target_name=user_name,
        )
        await message.answer(f"✅ تمت إزالة المستخدم {html_mod.escape(user_name)} من المشرفين.")
    else:
        await message.answer("❌ المستخدم غير موجود.")
    await state.clear()


@router.callback_query(SuperAdminFilter(), F.data.startswith("perm:"))
async def toggle_permission(callback: CallbackQuery) -> None:
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[1].lstrip("-").isdigit():
        await callback.answer("❌ بيانات غير صالحة.", show_alert=True)
        return
    target_id = int(parts[1])
    action = parts[2]
    if action not in _ALLOWED_PERM_CALLBACK_ACTIONS:
        await callback.answer("❌ صلاحية غير مسموحة.", show_alert=True)
        return
    if target_id in settings.admin_ids:
        await callback.answer("⛔ لا يمكن تعديل صلاحيات المالك الأساسي.", show_alert=True)
        return

    user = await get_user(target_id)
    if not user or not user.is_admin:
        await callback.answer("❌ هذا المستخدم ليس مشرفاً.", show_alert=True)
        return
    if user.rank == "super_admin" and callback.from_user.id not in settings.admin_ids:
        await callback.answer("⛔ لا يمكن تعديل صلاحيات سوبر أدمن إلا من قبل المالك الأساسي.", show_alert=True)
        return
    if action == "can_control_bot" and callback.from_user.id not in settings.admin_ids:
        await callback.answer("⛔ منح صلاحية التحكم بالبوت محصور بالمالك الأساسي.", show_alert=True)
        return

    if action == "done":
        perms = await get_admin_permissions(target_id) or {}
        p = []
        if perms.get("can_reply"): p.append("💬 الرد")
        if perms.get("can_ban"): p.append("🚫 الحظر")
        if perms.get("can_manage"): p.append("⚙️ الإدارة")
        await callback.message.answer(
            f"✅ تم حفظ صلاحيات المستخدم {target_id}:\n" + ("\n".join(p) or "بدون صلاحيات"),
        )
        await callback.answer()
        return

    current = bool(getattr(user, action, False))
    new_val = not current
    await set_permission(target_id, action, new_val)
    status = "✅" if new_val else "❌"
    await callback.answer(f"تم تغيير الصلاحية: {status}", show_alert=True)

    # Refresh the keyboard
    await callback.message.edit_reply_markup(
        reply_markup=permission_keyboard(target_id),
    )


# ─── قائمة المشرفين (لجميع المشرفين) ───

@router.message(AdminFilter(), F.text == "/admins")
async def list_admins(message: Message) -> None:
    all_admins = await get_all_admins()
    admins_by_id = {a.user_id: a for a in all_admins}

    text = "👑 المشرفون الأساسيون:\n"
    missing_ids = [aid for aid in settings.admin_ids if aid not in admins_by_id]
    if missing_ids:
        fetched = await asyncio.gather(*(get_user(aid) for aid in missing_ids))
        for aid, u in zip(missing_ids, fetched):
            if u:
                admins_by_id[aid] = u

    for aid in settings.admin_ids:
        user = admins_by_id.get(aid)
        name = user.full_name if user else str(aid)
        text += f"• {name} ({aid})\n"

    text += "\n➕ المشرفون المضافون:\n"
    db_admins = [a for a in all_admins if a.user_id not in settings.admin_ids]
    if db_admins:
        rank_names = {"super_admin": "🚀 سوبر", "admin": "👑 مشرف", "moderator": "🔰 مراقب"}
        for a in db_admins:
            rank_str = rank_names.get(a.rank or "moderator", a.rank or "مراقب")
            p = []
            if getattr(a, "can_reply", False): p.append("💬 رد")
            if getattr(a, "can_ban", False): p.append("🚫 حظر")
            if getattr(a, "can_manage", False): p.append("⚙️ إدارة")
            perm_str = " | ".join(p) if p else "❌ بدون صلاحيات"
            text += f"• {a.full_name} - {a.user_id} ({rank_str})\n  {perm_str}\n"
    else:
        text += "• لا يوجد\n"
    await message.answer(text, parse_mode=None)


@router.message(PermissionFilter("can_ban"), F.text == "/users")
async def list_users(message: Message) -> None:
    await show_users_list(message)


async def show_users_list(target, search: str = "", limit: int = 40) -> None:
    from database.crud import get_all_users
    all_users = await get_all_users()
    if search:
        q_low = search.lower()
        users = [
            u for u in all_users
            if q_low in (u.full_name or "").lower()
            or str(u.user_id) == search
            or (u.username and q_low in u.username.lower())
        ]
    else:
        users = all_users
    if not users:
        await target.answer("📋 لا يوجد مستخدمون مطابقون.")
        return

    banned_total = sum(1 for u in all_users if u.is_banned)
    display_users = users if search else users[-limit:]
    lines = []
    for u in display_users:
        status = "🚫" if u.is_banned else "✅"
        role = "👑" if (u.user_id in settings.admin_ids or u.is_admin) else "👤"
        safe_name = html_mod.escape(u.full_name or "غير معروف")
        username_part = f" (@{html_mod.escape(u.username)})" if u.username else ""
        lines.append(f"{role} {safe_name}{username_part} — <code>{u.user_id}</code> {status}")

    if search:
        header = f"🔍 نتائج البحث ({len(users)}):\n\n"
    else:
        shown_note = f" (عرض آخر {len(display_users)})" if len(all_users) > len(display_users) else ""
        header = f"📋 المستخدمون: <b>{len(all_users)}</b> | المحظورون: <b>{banned_total}</b>{shown_note}\n\n"

    inline_kb = None
    if search and 1 <= len(users) <= 10:
        builder = InlineKeyboardBuilder()
        for u in users:
            if u.user_id in settings.admin_ids:
                continue
            short_name = (u.full_name or str(u.user_id))[:18]
            if u.is_banned:
                builder.button(text=f"إلغاء حظر {short_name}", callback_data=f"unban:{u.user_id}")
            else:
                builder.button(text=f"حظر {short_name}", callback_data=f"ban:{u.user_id}")
        builder.adjust(1)
        inline_kb = builder.as_markup()

    chunk = header
    for idx, line in enumerate(lines):
        if len(chunk) + len(line) + 1 > 3900:
            await target.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await target.answer(chunk, reply_markup=inline_kb)


# ─── رجوع للقائمة الرئيسية ───

@router.message(AdminFilter(), F.text == "رجوع")
async def back_to_main(message: Message, state: FSMContext) -> None:
    cur = await state.get_state()
    if cur == "BroadcastState:waiting_for_msg":
        _clear_broadcast_buffer(message.from_user.id)
        await state.clear()
        await message.answer("تم إلغاء الإرسال.", reply_markup=await admin_main_keyboard(message.from_user.id))
        return
    if cur and cur.startswith("EditContentState:"):
        from handlers.materials import MState, content_edit_kb, _BULK_LINK_BUFFERS
        old = _BULK_LINK_BUFFERS.pop(message.from_user.id, None)
        if old and old.get("task") and not old["task"].done():
            old["task"].cancel()
        await state.set_state(MState.edit_menu)
        await message.answer("تم العودة لقائمة تعديل المحتوى.", reply_markup=content_edit_kb())
        return
    if cur in ("MState:add_item_title", "MState:bulk_forward_items", "MState:add_folder", "MState:deleting", "MState:edit_menu", "MState:rename_folder", "MState:edit_folder_reply", "MState:reorder_fast", "MState:reorder_folders"):
        from handlers.materials import MState, render_admin, _BULK_FOLDER_BUFFERS
        old = _BULK_FOLDER_BUFFERS.pop(message.from_user.id, None)
        if old and old.get("task") and not old["task"].done():
            old["task"].cancel()
        data = await state.get_data()
        fid = data.get("parent_id") if cur == "MState:add_folder" else data.get("folder_id")
        await state.set_state(MState.browsing)
        await render_admin(message, fid)
        return
    if cur == "MState:warehouse_target":
        await state.clear()
        await message.answer("تم إلغاء الترحيل.", reply_markup=await admin_main_keyboard(message.from_user.id))
        return
    if cur and cur.startswith("MState"):
        from handlers.materials import handle_back
        await handle_back(message, state)
        return
    if cur == "ReviewState:browsing":
        await state.clear()
        await message.answer("🔧 القائمة الرئيسية:", reply_markup=await admin_main_keyboard(message.from_user.id))
        return
    if cur in ("BanUserState:waiting_for_id", "UnbanUserState:waiting_for_id", "UserSearchState:waiting_for_query"):
        await state.clear()
        await message.answer("📋 إدارة المستخدمين:", reply_markup=users_management_keyboard())
        return
    data = await state.get_data()
    if data.get("in_errors_view"):
        await state.clear()
        await message.answer("📋 اختر نوع السجلات:", reply_markup=logs_type_keyboard())
        return
    await state.clear()
    await message.answer("🔧 القائمة الرئيسية:", reply_markup=await admin_main_keyboard(message.from_user.id))


# ─── الردود السريعة ───

@router.message(PermissionFilter("can_manage"), F.text == "/addreply")
async def add_reply_trigger(message: Message, state: FSMContext) -> None:
    await state.set_state(AddReplyState.waiting_for_trigger)
    await message.answer(
        "✏️ أرسل الكلمة المفتاحية (الtrigger):\nمثال: السلام عليكم",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddReplyState.waiting_for_trigger, PermissionFilter("can_manage"))
async def add_reply_response(message: Message, state: FSMContext) -> None:
    await state.update_data(trigger=(message.text or "").strip())
    await state.set_state(AddReplyState.waiting_for_response)
    await message.answer(
        "✏️ أرسل الرد الذي تريده:\nمثال: وعليكم السلام ورحمة الله وبركاته",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddReplyState.waiting_for_response, PermissionFilter("can_manage"))
async def add_reply_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    ar = await add_autoreply(data["trigger"], (message.text or "").strip())
    await message.answer(
        f"✅ تمت إضافة الرد السريع!\n🔑 {ar.trigger}\n💬 {ar.response}",
        reply_markup=await admin_main_keyboard(message.from_user.id),
        parse_mode=None,
    )
    await state.clear()


@router.message(PermissionFilter("can_manage"), F.text == "/removereply")
async def remove_reply_start(message: Message, state: FSMContext) -> None:
    await state.set_state(RemoveReplyState.waiting_for_id)
    await message.answer(
        "✏️ أرسل رقم (ID) الرد السريع الذي تريد حذفه:\nلعرض الأرقام: /replies",
        reply_markup=cancel_keyboard(),
    )


@router.message(RemoveReplyState.waiting_for_id, PermissionFilter("can_manage"))
async def remove_reply_confirm(message: Message, state: FSMContext) -> None:
    try:
        reply_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("❌ رقم غير صالح.")
        return
    success = await remove_autoreply(reply_id)
    await message.answer(f"✅ تم الحذف." if success else "❌ غير موجود.")
    await state.clear()


@router.message(AdminFilter(), F.text == "/replies")
async def list_replies(message: Message) -> None:
    replies = await get_all_autoreplies()
    if not replies:
        await message.answer("❌ لا يوجد ردود سريعة.\n/addreply للإضافة")
        return
    text = "📋 الردود السريعة:\n\n"
    for ar in replies:
        text += f"• [{ar.id}] 🔑 {ar.trigger}\n  💬 {ar.response}\n\n"
    await message.answer(text, parse_mode=None)


@router.message(PermissionFilter("can_ban"), F.text == "/unbanall")
async def unban_all_handler(message: Message) -> None:
    count = await unban_all_users()
    await message.answer(f"✅ تم إلغاء حظر {count} مستخدمين.")


# ─── أزرار الكيبورد الرئيسي للمسؤول ───

@router.message(SuperAdminFilter(), F.text == "نَافِذَةُ المَوَادَ")
async def panel_button(message: Message, state: FSMContext) -> None:
    try:
        from handlers.materials import materials_entry
        await materials_entry(message, state)
    except Exception as e:
        import traceback
        logger.exception("panel_button error: %s", e)
        await message.answer(f"❌ خطأ: {e}\n\n{traceback.format_exc()[:500]}", parse_mode=None)


@router.message(SuperAdminFilter(), F.text == "إيقاف البوت")
async def stop_bot_prompt(message: Message) -> None:
    from database.crud import is_bot_active
    if not is_bot_active():
        toggle_btn = "▶️ تشغيل البوت"
        from database.crud import set_bot_active
        set_bot_active(True)
        await message.answer("✅ تم تشغيل البوت.", reply_markup=settings_keyboard(bot_active=True))
        return
    await message.answer("اختر نوع الإيقاف:", reply_markup=stop_choice_keyboard())


@router.message(SuperAdminFilter(), F.text == "تشغيل البوت")
async def start_bot_kb(message: Message) -> None:
    from database.crud import set_bot_active, is_bot_active
    if is_bot_active():
        await message.answer("اختر نوع الإيقاف:", reply_markup=stop_choice_keyboard())
        return
    set_bot_active(True)
    await message.answer("✅ تم تشغيل البوت.", reply_markup=settings_keyboard(bot_active=True))


@router.message(SuperAdminFilter(), F.text == "إيقاف صامت")
async def stop_bot_silent(message: Message) -> None:
    from database.crud import set_bot_active, set_bot_stop_notify
    set_bot_active(False)
    set_bot_stop_notify(False)
    await message.answer("⛔ تم إيقاف البوت.", reply_markup=settings_keyboard(bot_active=False))


@router.message(SuperAdminFilter(), F.text == "إيقاف مع إعلام")
async def stop_bot_with_notify(message: Message) -> None:
    from database.crud import set_bot_active, set_bot_stop_notify
    set_bot_active(False)
    set_bot_stop_notify(True)
    await message.answer(
        "⛔ تم إيقاف البوت مع إعلام.\nالمستخدمون سيرون الإعلام عند استخدام البوت.",
        reply_markup=settings_keyboard(bot_active=False),
    )


@router.message(AdminFilter(), F.text.startswith("الطلبات المرسلة"))
async def messages_queue_button(message: Message, state: FSMContext) -> None:
    try:
        await show_next_unread(message, state)
    except Exception as e:
        tb = traceback.format_exc()
        logger.exception("Error in messages_queue_button", extra={"skip_db_bridge": True})
        from database.crud import save_error, save_error_db
        save_error("messages_queue_button", tb[-1000:])
        await save_error_db("messages_queue_button", str(e)[:500], user_id=message.from_user.id, traceback=tb[:2000])
        try:
            from aiogram.enums import ParseMode
            await message.answer(
                f"⚠️ خطأ:\n<code>{html_mod.escape(tb[-1500:])}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=await admin_main_keyboard(message.from_user.id),
            )
        except Exception:
            await message.answer(f"⚠️ خطأ: {e}", parse_mode=None)


@router.message(SuperAdminFilter(), F.text == "المشرفين")
async def admins_button(message: Message) -> None:
    await list_admins(message)
    await message.answer("👥 إدارة المشرفين:", reply_markup=admins_management_keyboard())


@router.message(SuperAdminFilter(), F.text == "المستخدمين")
async def users_button(message: Message) -> None:
    try:
        await show_users_list(message)
    except Exception as e:
        logger.exception("users_button error")
        await message.answer(f"❌ حدث خطأ: {e}", parse_mode=None)
    await message.answer("📋 إدارة المستخدمين:", reply_markup=users_management_keyboard())


@router.message(AdminFilter(), F.text == "الردود السريعة")
async def replies_button(message: Message) -> None:
    await list_replies(message)
    if message.from_user.id in settings.admin_ids:
        await message.answer("🤖 الردود السريعة:", reply_markup=replies_management_keyboard())
    else:
        perms = await get_admin_permissions(message.from_user.id)
        if perms and perms.get("can_manage", False):
            await message.answer("🤖 الردود السريعة:", reply_markup=replies_management_keyboard())
        else:
            await message.answer("🔙 ارجع للخلف متى شئت.", reply_markup=await admin_main_keyboard(message.from_user.id))


@router.message(SuperAdminFilter(), F.text == "الإدارة")
async def admin_management_button(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("👥 اختر ما تريد:", reply_markup=admin_management_keyboard())


@router.message(AdminFilter(), F.text == "التواصل")
async def communication_button(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("💬 اختر ما تريد:", reply_markup=communication_keyboard())


# ─── إدارة قوالب الأخبار ───

@router.message(SuperAdminFilter(), F.text == "إضافة قالب")
async def add_news_template_start(message: Message, state: FSMContext) -> None:
    cur = await state.get_state()
    if cur == AddNewsTemplateState.waiting_name.state:
        name = (message.text or "").strip()
        ok = await add_template(name)
        if ok:
            await message.answer(f"✅ تم إضافة القالب: {name}", reply_markup=customize_news_keyboard())
        else:
            await message.answer("❌ هذا القالب موجود بالفعل.")
        await state.clear()
        return
    await state.set_state(AddNewsTemplateState.waiting_name)
    await message.answer("✏️ أرسل اسم القالب الجديد:", reply_markup=cancel_keyboard())


@router.message(AddNewsTemplateState.waiting_name, SuperAdminFilter())
async def add_news_template_save(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    ok = await add_template(name)
    if ok:
        await message.answer(f"✅ تم إضافة القالب: {name}", reply_markup=customize_news_keyboard())
    else:
        await message.answer("❌ هذا القالب موجود بالفعل.")
    await state.clear()


@router.message(SuperAdminFilter(), F.text == "حذف قالب")
async def remove_news_template_start(message: Message, state: FSMContext) -> None:
    cur = await state.get_state()
    if cur == RemoveNewsTemplateState.waiting_name.state:
        name = (message.text or "").strip()
        ok = await remove_template(name)
        if ok:
            await message.answer(f"✅ تم حذف القالب: {name}", reply_markup=customize_news_keyboard())
        else:
            await message.answer("❌ هذا القالب غير موجود.")
        await state.clear()
        return
    await state.set_state(RemoveNewsTemplateState.waiting_name)
    await message.answer("✏️ أرسل اسم القالب الذي تريد حذفه:", reply_markup=cancel_keyboard())


@router.message(RemoveNewsTemplateState.waiting_name, SuperAdminFilter())
async def remove_news_template_save(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    ok = await remove_template(name)
    if ok:
        await message.answer(f"✅ تم حذف القالب: {name}", reply_markup=customize_news_keyboard())
    else:
        await message.answer("❌ هذا القالب غير موجود.")
    await state.clear()


@router.message(SuperAdminFilter(), F.text == "عرض القوالب")
async def show_news_templates(message: Message) -> None:
    templates = await load_templates()
    text = "📋 قوالب الأخبار:\n\n"
    for i, t in enumerate(templates, 1):
        text += f"{i}. {t}\n"
    await message.answer(text, reply_markup=customize_news_keyboard())


# ─── الأخبار ───

@router.message(PermissionFilter("can_manage"), F.text == "الأخبار")
async def news_button(message: Message, state: FSMContext) -> None:
    from database.crud import get_news_channel_id
    ch = await get_news_channel_id()
    if not ch:
        await message.answer("❌ لم يتم تعيين قناة الأخبار.\nاذهب إلى 📡 القنوات والأخبار ← 📰 تخصيص الأخبار ← 📡 قناة الأخبار لتعيينها.")
        return
    await state.set_state(NewsState.waiting_template)
    await message.answer("📰 اختر قالب الخبر:", reply_markup=await news_keyboard())


@router.message(PermissionFilter("can_manage"), F.text == "خبر مباشر")
async def quick_news_start(message: Message, state: FSMContext) -> None:
    await message.answer("✏️ أرسل محتوى الخبر مباشرة:", reply_markup=cancel_keyboard())
    await state.set_state(QuickNewsState.waiting_content)


@router.message(QuickNewsState.waiting_content, PermissionFilter("can_manage"))
async def quick_news_send(message: Message, state: FSMContext) -> None:
    from database.crud import save_sent_news, get_news_channel_id
    text = (message.text or "").strip()
    if not text:
        await message.answer("❌ المحتوى لا يمكن أن يكون فارغًا.")
        return
    ch = await get_news_channel_id()
    if not ch:
        await message.answer("❌ لم يتم تعيين قناة الأخبار.")
        await state.clear()
        return
    try:
        sent = await message.bot.send_message(ch, f"📰 {text}", parse_mode=None)
        await save_sent_news(channel_message_id=sent.message_id, content=f"📰 {text}")
        await message.answer("✅ تم نشر الخبر في القناة.", reply_markup=await news_keyboard())
    except Exception as e:
        logging.exception("quick_news_send")
        await message.answer(f"❌ فشل النشر: {_safe_err_str(e, 150)}", parse_mode=None)
    await state.clear()


@router.message(NewsState.waiting_template, PermissionFilter("can_manage"))
async def news_template_chosen(message: Message, state: FSMContext) -> None:
    templates = await load_templates()
    if message.text not in templates:
        await message.answer("❌ هذا القالب غير موجود. اختر من القائمة:", reply_markup=await news_keyboard())
        return
    await state.set_state(NewsState.waiting_content)
    await state.update_data(news_template=message.text)
    await message.answer(
        "✏️ أرسل محتوى الخبر الآن:",
        reply_markup=cancel_keyboard(),
    )


@router.message(NewsState.waiting_content, PermissionFilter("can_manage"))
async def news_content_sent(message: Message, state: FSMContext) -> None:
    from aiogram.enums import ParseMode
    from database.crud import save_sent_news, get_news_channel_id
    data = await state.get_data()
    template = data.get("news_template", "")
    channel = await get_news_channel_id()
    if not channel:
        await message.answer("❌ لم يتم تعيين قناة الأخبار.")
        await state.clear()
        return
    content = message.text or message.caption or ""

    full_text = f"<b>{html_mod.escape(template)}</b>\n\n{html_mod.escape(content)}"

    try:
        channel_id = int(channel) if channel.lstrip("-").isdigit() else channel
        if message.text:
            sent = await message.bot.send_message(chat_id=channel_id, text=full_text, parse_mode=ParseMode.HTML)
        elif message.photo:
            sent = await message.bot.send_photo(
                chat_id=channel_id, photo=message.photo[-1].file_id,
                caption=full_text, parse_mode=ParseMode.HTML,
            )
        elif message.video:
            sent = await message.bot.send_video(
                chat_id=channel_id, video=message.video.file_id,
                caption=full_text, parse_mode=ParseMode.HTML,
            )
        elif message.document:
            sent = await message.bot.send_document(
                chat_id=channel_id, document=message.document.file_id,
                caption=full_text, parse_mode=ParseMode.HTML,
            )
        else:
            sent = await message.bot.send_message(chat_id=channel_id, text=full_text)
        await save_sent_news(channel_message_id=sent.message_id, template=template, content=content)
        await message.answer("✅ تم نشر الخبر في القناة!", reply_markup=await news_keyboard())
    except Exception as e:
        logger.error(f"Failed to send news to channel: {e}")
        await message.answer(
            "❌ فشل النشر. تأكد من:\n"
            "• صحة معرف القناة\n"
            "• أن البوت مشرف في القناة",
            reply_markup=await news_keyboard(),
        )
    await state.clear()


# ─── تخصيص قوالب الأخبار ───

@router.message(SuperAdminFilter(), F.text == "القنوات والأخبار")
async def channels_menu_admin(message: Message, state: FSMContext) -> None:
    from handlers.channels import channels_menu
    await channels_menu(message, state)


@router.message(SuperAdminFilter(), F.text == "آخر الأخبار")
async def delete_news_list(message: Message, state: FSMContext) -> None:
    from database.crud import get_recent_sent_news
    news_list = await get_recent_sent_news(limit=10)
    if not news_list:
        await message.answer("📋 لا توجد أخبار منشورة.", reply_markup=customize_news_keyboard())
        return
    kb = InlineKeyboardBuilder()
    for n in news_list:
        preview = (n.template or "") + ": " + (n.content or "")[:30]
        kb.button(text=preview, callback_data=f"delnews:{n.id}")
    kb.adjust(1)
    await message.answer("📋 آخر الأخبار المنشورة (اختر لحذف):", reply_markup=kb.as_markup())


@router.callback_query(SuperAdminFilter(), F.data.startswith("delnews:"))
async def delete_news_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    from database.crud import get_recent_sent_news, delete_sent_news
    news_id = int(callback.data.split(":")[1])
    news_list = await get_recent_sent_news(limit=10)
    news = next((n for n in news_list if n.id == news_id), None)
    if not news:
        await callback.answer("❌ الخبر غير موجود.", show_alert=True)
        return
    confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="تأكيد الحذف", callback_data=f"confirm_delnews:{news_id}"),
         InlineKeyboardButton(text="إلغاء", callback_data="cancel_delnews")]
    ])
    await callback.message.edit_text(
        f"🗑 هل أنت متأكد من حذف هذا الخبر من القناة؟\n\n{news.template or ''}: {news.content or ''}",
        reply_markup=confirm_kb,
    )
    await callback.answer()


@router.callback_query(SuperAdminFilter(), F.data.startswith("confirm_delnews:"))
async def delete_news_execute(callback: CallbackQuery, state: FSMContext) -> None:
    from database.crud import get_news_channel_id, get_recent_sent_news, delete_sent_news
    news_id = int(callback.data.split(":")[1])
    news_list = await get_recent_sent_news(limit=10)
    news = next((n for n in news_list if n.id == news_id), None)
    if not news:
        await callback.answer("❌ الخبر غير موجود.", show_alert=True)
        return
    channel = await get_news_channel_id()
    if not channel:
        await callback.answer("❌ لم يتم تعيين قناة الأخبار.", show_alert=True)
        return
    try:
        channel_id = int(channel) if channel.lstrip("-").isdigit() else channel
        await callback.bot.delete_message(chat_id=channel_id, message_id=news.channel_message_id)
        await delete_sent_news(news_id)
        await callback.message.edit_text("✅ تم حذف الخبر من القناة.")
    except Exception as e:
        logger.error(f"Failed to delete news message: {e}")
        await callback.message.edit_text("❌ فشل حذف الخبر. تأكد من صلاحيات البوت في القناة.")
    await callback.answer()


@router.callback_query(SuperAdminFilter(), F.data == "cancel_delnews")
async def delete_news_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("✅ تم الإلغاء.")
    await callback.answer()


# ─── إدارة قناة الأخبار ───

@router.message(SuperAdminFilter(), F.text == "قناة الأخبار")
async def news_channel_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.update_data(in_news_channel=True)
    await message.answer("📡 إدارة قناة الأخبار:", reply_markup=news_channel_keyboard())


@router.message(SuperAdminFilter(), F.text == "تعيين قناة الأخبار")
async def set_news_channel_start(message: Message, state: FSMContext) -> None:
    await state.set_state(NewsChannelState.waiting_channel)
    await message.answer(
        "✏️ أرسل معرف القناة (مثال: @channel أو -1001234567890):",
        reply_markup=cancel_keyboard(),
    )


@router.message(SuperAdminFilter(), F.text == "إزالة قناة الأخبار")
async def delete_news_channel(message: Message) -> None:
    from database.crud import delete_news_channel_id
    await delete_news_channel_id()
    await message.answer("✅ تم إزالة قناة الأخبار.", reply_markup=news_channel_keyboard())


@router.message(SuperAdminFilter(), F.text == "عرض قناة الأخبار")
async def view_news_channel(message: Message) -> None:
    from database.crud import get_news_channel_id
    ch = await get_news_channel_id()
    if ch:
        await message.answer(f"📡 قناة الأخبار الحالية:\n{ch}", reply_markup=news_channel_keyboard())
    else:
        await message.answer("❌ لم يتم تعيين قناة أخبار بعد.", reply_markup=news_channel_keyboard())


@router.message(NewsChannelState.waiting_channel, SuperAdminFilter())
async def set_news_channel_save(message: Message, state: FSMContext) -> None:
    from database.crud import set_news_channel_id
    text = (message.text or "").strip()
    match = re.search(r"(?:https?://)?t\.me/([a-zA-Z_]\w+)", text)
    channel_id = text
    if match:
        channel_id = f"@{match.group(1)}"
    try:
        await message.bot.get_chat(channel_id)
    except Exception:
        await message.answer("❌ لا يمكن الوصول للقناة. تأكد من إضافة البوت مشرفاً فيها.")
        return
    await set_news_channel_id(channel_id)
    await message.answer(f"✅ تم تعيين قناة الأخبار:\n{channel_id}", reply_markup=news_channel_keyboard())
    await state.clear()


@router.message(SuperAdminFilter(), F.text == "الإعدادات")
async def settings_button(message: Message) -> None:
    from database.crud import is_bot_active
    bot_active = is_bot_active()
    await message.answer("⚙️ الإعدادات", reply_markup=settings_keyboard(bot_active=bot_active))


@router.message(SuperAdminFilter(), F.text == "إعدادات البوت")
async def bot_controls_button(message: Message) -> None:
    from database.crud import is_bot_active
    bot_active = is_bot_active()
    await message.answer("⚙️ إعدادات البوت", reply_markup=bot_controls_keyboard(bot_active=bot_active))


@router.message(AdminFilter(), F.text == "تحديث")
async def refresh_button(message: Message) -> None:
    await message.answer("✅ تم التحديث", reply_markup=await admin_main_keyboard(message.from_user.id))


# ─── أزرار القوائم الفرعية (ReplyKeyboard) ───

@router.message(PermissionFilter("can_manage"), F.text == "إرسال رسالة")
async def sendmsg_from_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(SendMsgState.waiting_for_id)
    await message.answer(
        "📩 أرسل معرف المستخدم (User ID) أو اسم المستخدم (@username):",
        reply_markup=cancel_keyboard(),
    )





@router.message(PermissionFilter("can_view_logs"), F.text == "السجلات")
async def logs_prompt(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "📋 اختر نوع السجلات:",
        reply_markup=logs_type_keyboard(),
    )


@router.message(PermissionFilter("can_view_logs"), F.text == "سجلات المواد")
async def logs_materials_start(message: Message, state: FSMContext) -> None:
    await state.set_state(LogsState.waiting_for_id)
    await state.update_data(log_type="materials")
    await message.answer(
        "📋 أرسل معرف المشرف (ID) أو اسم المستخدم (@username):",
        reply_markup=cancel_keyboard(),
    )


@router.message(PermissionFilter("can_view_logs"), F.text == "سجلات الطلبات")
async def logs_messages_start(message: Message, state: FSMContext) -> None:
    await state.set_state(LogsState.waiting_for_id)
    await state.update_data(log_type="messages")
    await message.answer(
        "📋 أرسل معرف المشرف (ID) أو اسم المستخدم (@username):",
        reply_markup=cancel_keyboard(),
    )


@router.message(PermissionFilter("can_view_logs"), F.text == "سجلات المستخدمين")
async def logs_users(message: Message, state: FSMContext) -> None:
    await state.clear()
    from database.crud import get_all_user_messages, get_all_users

    msgs = await get_all_user_messages(limit=200)
    all_users = await get_all_users()
    users_map = {u.user_id: u for u in all_users}

    if not msgs:
        await message.answer("📋 لا توجد سجلات نشاط للمستخدمين بعد.", reply_markup=logs_type_keyboard())
        return

    # Keep only the latest activity per user (no duplicate names, and no AI chat logs)
    latest_by_user: dict[int, tuple] = {}
    for m in msgs:
        raw_content = (m.content or m.caption or f"[{m.message_type or 'text'}]").strip()
        if raw_content.startswith("[طلب AI]"):
            continue
        prev = latest_by_user.get(m.user_id)
        if prev is not None and prev[0] >= m.created_at:
            continue
        u = users_map.get(m.user_id)
        uname = u.full_name if u and u.full_name else "مستخدم"
        uhandle = f" (@{u.username})" if u and u.username else ""
        mtype = m.message_type or "text"
        badge = "📚 نشاط مواد" if mtype == "materials_action" else "✉️ رسالة تواصل"
        latest_by_user[m.user_id] = (
            m.created_at,
            f"👤 <b>{html_mod.escape(uname)}</b>{html_mod.escape(uhandle)} (🆔 <code>{m.user_id}</code>)\n"
            f"🏷 {badge}: {html_mod.escape(raw_content[:120])}\n"
            f"🕐 {m.created_at.strftime('%Y-%m-%d %H:%M')}"
        )

    if not latest_by_user:
        await message.answer("📋 لا توجد سجلات نشاط للمستخدمين بعد.", reply_markup=logs_type_keyboard())
        return

    events = sorted(latest_by_user.values(), key=lambda x: x[0], reverse=True)
    top_lines = [e[1] for e in events[:25]]

    header = f"📋 <b>سجلات نشاط المستخدمين (آخر {len(top_lines)} مستخدم):</b>\n\n"
    body = "\n──────────────\n".join(top_lines)
    full_text = header + body

    if len(full_text) <= 3900:
        await message.answer(full_text, reply_markup=logs_type_keyboard())
    else:
        chunk = header
        for item_str in top_lines:
            if len(chunk) + len(item_str) + 25 > 3900:
                await message.answer(chunk, reply_markup=logs_type_keyboard())
                chunk = ""
            chunk += (item_str + "\n──────────────\n")
        if chunk.strip():
            await message.answer(chunk, reply_markup=logs_type_keyboard())


@router.message(SuperAdminFilter(), F.text == "إعدادات AI")
async def ai_settings_panel(message: Message) -> None:
    active = is_ai_active()
    hidden = is_ai_hidden()
    status = "🟢 يعمل" if active else "🔴 متوقف"
    hidden_status = "مخفي 🙈" if hidden else "ظاهر 👁"
    await message.answer(
        f"🤖 إعدادات AI\nالحالة: {status}\nالزر: {hidden_status}",
        reply_markup=ai_settings_keyboard(),
    )


@router.message(SuperAdminFilter(), F.text.in_(["إيقاف AI", "تشغيل AI"]))
async def ai_toggle(message: Message) -> None:
    from database.crud import is_ai_active
    if is_ai_active():
        await message.answer("اختر نوع الإيقاف:", reply_markup=ai_stop_choice_keyboard())
    else:
        set_ai_active(True)
        await message.answer("🟢 تم تشغيل AI.", reply_markup=ai_settings_keyboard())


@router.message(SuperAdminFilter(), F.text == "إيقاف AI مع إعلام")
async def ai_stop_with_notify(message: Message) -> None:
    set_ai_active(False)
    await message.answer("🔴 تم إيقاف AI مع إعلام.", reply_markup=ai_settings_keyboard())


@router.message(SuperAdminFilter(), F.text == "إيقاف AI صامت")
async def ai_stop_silent(message: Message) -> None:
    from database.crud import set_ai_silent
    set_ai_silent()
    await message.answer("🔴 تم إيقاف AI بصمت.", reply_markup=ai_settings_keyboard())


@router.message(SuperAdminFilter(), F.text.in_(["إخفاء الزر", "إظهار الزر"]))
async def ai_toggle_visibility(message: Message) -> None:
    hidden = is_ai_hidden()
    if hidden:
        set_ai_hidden(False)
        await message.answer("👁 تم إظهار زر نَافِذَة الـ AI للمستخدمين.", reply_markup=ai_settings_keyboard())
    else:
        set_ai_hidden(True)
        await message.answer("🙈 تم إخفاء زر نَافِذَة الـ AI من المستخدمين.", reply_markup=ai_settings_keyboard())


@router.message(PermissionFilter("can_view_logs"), F.text.in_(["سجل الأخطاء", "تحديث الأخطاء"]))
async def errors_log_button(message: Message, state: FSMContext) -> None:
    from database.crud import get_errors_db
    errors = await get_errors_db(20)
    await state.update_data(in_errors_view=True)
    await _send_formatted_error_log(message, errors, title="سجل الأخطاء")


@router.message(PermissionFilter("can_view_logs"), F.text == "سجل AI")
async def ai_log_button(message: Message) -> None:
    from database.crud import get_ai_log
    from handlers.ai import safe_send
    log = await get_ai_log()
    await safe_send(message, f"📋 سجل AI (جميع السجلات):\n\n{log}")


@router.message(PermissionFilter("can_view_logs"), F.text.in_(["حذف الأخطاء", "🗑 حذف الأخطاء", "🗑 حذف السجلات"]))
async def clear_errors_button(message: Message) -> None:
    from database.crud import clear_errors, clear_errors_db
    clear_errors()
    await clear_errors_db()
    from keyboards.reply import errors_view_keyboard
    await message.answer("تم حذف جميع سجلات الأخطاء.", reply_markup=errors_view_keyboard())


@router.message(SuperAdminFilter(), F.text == "تنظيف قاعدة البيانات")
async def cleanup_db_prompt(message: Message) -> None:
    stats = await get_db_table_stats()
    total_bytes = stats["db_total_bytes"]
    total = _fmt_size(total_bytes)
    rows, sizes = stats["rows"], stats["sizes"]

    MAX_DB_BYTES = 1073741824  # 1 GB
    pct = total_bytes / MAX_DB_BYTES * 100
    bar_len = 10
    filled = int(pct / 100 * bar_len)
    bar = "█" * filled + "░" * (bar_len - filled)

    msg_parts = [
        f"📊 **حجم قاعدة البيانات: {total}**",
        f"⚡ السعة القصوى: **1.0 GB**",
        f"📈 الاستخدام: {pct:.1f}%",
        f"`{bar}`",
    ]

    if pct >= 90:
        msg_parts.append("⚠️ **تحذير: قاعدة البيانات أوشكت على الامتلاء! نظف فورًا.**")
    elif pct >= 75:
        msg_parts.append("⚡ تنبيه: اقتربت من الحد الأقصى، يُنصح بالتنظيف قريبًا.")

    msg_parts.append("")
    for label, key in [("الرسائل", "messages"), ("المرفقات", "attachments"), ("سجلات الردود", "reply_logs"), ("الإشعارات", "admin_notifications"), ("المستخدمين", "users")]:
        row_count = rows.get(key, 0)
        size = _fmt_size(sizes.get(key, 0))
        msg_parts.append(f"• {label}: {row_count} ({size})")

    msg_parts.append(f"\n🧹 سيتم حذف الرسائل وسجلات الردود الأقدم من 60 يومًا.\nهل تريد المتابعة؟")
    await message.answer("\n".join(msg_parts), reply_markup=confirm_cleanup_keyboard())


@router.callback_query(SuperAdminFilter(), F.data == "confirm_cleanup")
async def confirm_cleanup_cb(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.edit_text("🧹 جاري تنظيف قاعدة البيانات...")
    counts = await cleanup_old_data(days=60)
    stats = await get_db_table_stats()
    total = _fmt_size(stats["db_total_bytes"])
    rows = stats["rows"]
    sizes = stats["sizes"]
    detail = " | ".join(
        f"{k}: {rows[k]} ({_fmt_size(sizes[k])})" if sizes.get(k) else f"{k}: {rows[k]}"
        for k in ["messages", "attachments", "reply_logs", "users"]
    )
    await callback.message.edit_text(
        f"✅ تم التنظيف بنجاح!\n"
        f"• تم حذف: {counts.get('messages', 0)} رسالة, {counts.get('reply_logs', 0)} سجل\n"
        f"• الحجم الآن: {total}\n"
        f"• {detail}"
    )


@router.callback_query(SuperAdminFilter(), F.data == "cancel_cleanup")
async def cancel_cleanup_cb(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.edit_text("❌ تم إلغاء التنظيف.")


@router.message(SuperAdminFilter(), F.text == "تحديث البوت")
async def restart_bot_kb(message: Message) -> None:
    await message.answer("♻️ جاري إعادة تشغيل البوت...")
    import subprocess, sys, os
    try:
        subprocess.Popen(["systemctl", "--user", "restart", "botkey"])
    except Exception:
        pass
    os._exit(0)


@router.message(SuperAdminFilter(), F.text == "إضافة مشرف")
async def add_admin_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(AddAdminState.waiting_for_id)
    await message.answer(
        "👤 أرسل معرف المستخدم (User ID) الذي تريد إضافته كمشرف:",
        reply_markup=cancel_keyboard(),
    )


@router.message(SuperAdminFilter(), F.text == "إزالة مشرف")
async def remove_admin_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(RemoveAdminState.waiting_for_id)
    await message.answer(
        "👤 أرسل معرف المستخدم (User ID) الذي تريد إزالته من المشرفين:",
        reply_markup=cancel_keyboard(),
    )


@router.message(SuperAdminFilter(), F.text == "تعديل الصلاحيات")
async def edit_permissions_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(EditPermsState.waiting_for_id)
    await message.answer(
        "🔑 أرسل معرف المستخدم (User ID) الذي تريد تعديل صلاحياته:",
        reply_markup=cancel_keyboard(),
    )


@router.message(EditPermsState.waiting_for_id, SuperAdminFilter())
async def edit_permissions_show(message: Message, state: FSMContext) -> None:
    try:
        target_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("❌ معرف غير صالح. أرسل رقم صحيح.")
        return
    user = await get_user(target_id)
    if not user or not user.is_admin:
        await message.answer("❌ هذا المستخدم ليس مشرفاً.")
        await state.clear()
        return
    if target_id in settings.admin_ids:
        await message.answer("❌ لا يمكن تعديل صلاحيات المشرف الأساسي.")
        await state.clear()
        return
    if user.rank == "super_admin" and message.from_user.id not in settings.admin_ids:
        await message.answer("⛔ لا يمكن تعديل صلاحيات سوبر أدمن إلا من قبل المالك الأساسي.")
        await state.clear()
        return
    await state.set_state(AddAdminRank.waiting_for_rank)
    await state.update_data(target_id=target_id, target_name=user.full_name)
    await message.answer(
        f"🔑 اختر الرتبة الجديدة لـ {html_mod.escape(user.full_name or str(target_id))}:",
        reply_markup=rank_keyboard(),
    )


@router.message(AdminFilter(), F.text == "الإحصائيات")
async def stats_kb(message: Message) -> None:
    await show_stats(message)


@router.message(PermissionFilter("can_ban"), F.text == "المحظورين")
async def list_banned_users_kb(message: Message) -> None:
    from database.crud import get_all_users
    users = await get_all_users()
    banned = [u for u in users if u.is_banned]
    if not banned:
        await message.answer("لا يوجد مستخدمون محظورون حالياً.", reply_markup=users_management_keyboard())
        return
    lines = [f"🚫 <b>قائمة المحظورين ({len(banned)}):</b>\n"]
    builder = InlineKeyboardBuilder()
    for u in banned[:30]:
        safe_name = html_mod.escape(u.full_name or "بدون اسم")
        uname = f" (@{html_mod.escape(u.username)})" if u.username else ""
        lines.append(f"• {safe_name}{uname} — <code>{u.user_id}</code>")
        builder.button(text=f"إلغاء حظر {(u.full_name or str(u.user_id))[:18]}", callback_data=f"unban:{u.user_id}")
    if len(banned) > 30:
        lines.append(f"\n... ويوجد {len(banned) - 30} محظور إضافي (استخدم بحث عن مستخدم).")
    builder.adjust(1)
    await message.answer("\n".join(lines), reply_markup=builder.as_markup())


@router.message(PermissionFilter("can_ban"), F.text == "حظر مستخدم")
async def ban_user_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(BanUserState.waiting_for_id)
    await message.answer(
        "🔒 أرسل معرف المستخدم (User ID) أو اليوزر (@username) الذي تريد حظره:",
        reply_markup=cancel_keyboard(),
    )


@router.message(PermissionFilter("can_ban"), F.text == "إلغاء حظر")
async def unban_user_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(UnbanUserState.waiting_for_id)
    await message.answer(
        "🔓 أرسل معرف المستخدم (User ID) أو اليوزر (@username) الذي تريد إلغاء حظره:",
        reply_markup=cancel_keyboard(),
    )


@router.message(PermissionFilter("can_ban"), F.text == "إلغاء حظر الجميع")
async def unban_all_kb(message: Message) -> None:
    count = await unban_all_users()
    await message.answer(f"✅ تم إلغاء حظر {count} مستخدمين.", reply_markup=users_management_keyboard())


@router.message(PermissionFilter("can_ban"), F.text == "بحث عن مستخدم")
async def search_user_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(UserSearchState.waiting_for_query)
    await message.answer(
        "🔍 أرسل معرف المستخدم (ID) أو اسم المستخدم (@username) أو جزء من الاسم للبحث:",
        reply_markup=cancel_keyboard(),
    )


@router.message(UserSearchState.waiting_for_query, PermissionFilter("can_ban"))
async def search_user_show(message: Message, state: FSMContext) -> None:
    query = (message.text or "").strip()
    if query.startswith("@"):
        query = query[1:]
    await state.clear()
    await show_users_list(message, search=query)
    await message.answer("📋 إدارة المستخدمين:", reply_markup=users_management_keyboard())


@router.message(PermissionFilter("can_manage"), F.text == "إضافة رد")
async def add_reply_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(AddReplyState.waiting_for_trigger)
    await message.answer(
        "✏️ أرسل الكلمة المفتاحية (الtrigger):\nمثال: السلام عليكم",
        reply_markup=cancel_keyboard(),
    )


@router.message(PermissionFilter("can_manage"), F.text == "حذف رد")
async def remove_reply_kb(message: Message, state: FSMContext) -> None:
    await state.set_state(RemoveReplyState.waiting_for_id)
    await message.answer(
        "✏️ أرسل رقم (ID) الرد السريع الذي تريد حذفه:\nلعرض الأرقام: /replies",
        reply_markup=cancel_keyboard(),
    )


@router.message(AdminFilter(), F.text == "عرض الردود")
async def show_replies_kb(message: Message) -> None:
    await list_replies(message)


# ─── الإحصائيات ───

@router.message(AdminFilter(), F.text == "/stats")
async def stats_command(message: Message) -> None:
    await show_stats(message)


async def show_stats(message: Message) -> None:
    stats = await get_stats()
    text = (
        "📊 إحصائيات البوت\n\n"
        f"👤 عدد المستخدمين: {stats['users']}\n"
        f"👑 عدد المشرفين: {stats['admins']}\n"
        f"🚫 المحظورين: {stats['banned']}\n"
        f"💬 إجمالي الرسائل: {stats['messages']}\n"
        f"🤖 الردود السريعة: {stats['replies']}"
    )
    await message.answer(text)


# ─── تحديث لوحة التحكم ───

@router.callback_query(AdminFilter(), F.data == "panel:refresh")
async def refresh_panel(callback: CallbackQuery) -> None:
    await callback.message.edit_reply_markup(reply_markup=admin_panel_keyboard())
    await callback.answer("✅ تم التحديث")


@router.callback_query(SuperAdminFilter(), F.data == "panel:restart")
async def restart_bot_cb(callback: CallbackQuery) -> None:
    await callback.message.answer("♻️ جاري إعادة تشغيل البوت...")
    await callback.answer()
    import subprocess, sys
    subprocess.Popen(["systemctl", "--user", "restart", "botkey"])
    sys.exit(0)


@router.callback_query(AdminFilter(), F.data == "panel:stats")
async def panel_stats(callback: CallbackQuery) -> None:
    await show_stats(callback.message)
    await callback.answer()


# ─── أزرار اللوحات الفرعية ───

@router.callback_query(AdminFilter(), F.data == "panel:back")
async def panel_back(callback: CallbackQuery) -> None:
    await callback.message.answer("🔧 لوحة التحكم:", reply_markup=admin_panel_keyboard())
    await callback.answer()


@router.callback_query(SuperAdminFilter(), F.data == "addadmin:start")
async def addadmin_from_panel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddAdminState.waiting_for_id)
    await callback.message.answer(
        "👤 أرسل معرف المستخدم (User ID) الذي تريد إضافته كمشرف:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.callback_query(SuperAdminFilter(), F.data == "removeadmin:start")
async def removeadmin_from_panel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(RemoveAdminState.waiting_for_id)
    await callback.message.answer(
        "👤 أرسل معرف المستخدم (User ID) الذي تريد إزالته من المشرفين:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.callback_query(PermissionFilter("can_manage"), F.data == "addreply:start")
async def addreply_from_panel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddReplyState.waiting_for_trigger)
    await callback.message.answer(
        "✏️ أرسل الكلمة المفتاحية:\nمثال: السلام عليكم",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.callback_query(PermissionFilter("can_manage"), F.data == "removereply:start")
async def removereply_from_panel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(RemoveReplyState.waiting_for_id)
    await callback.message.answer(
        "✏️ أرسل رقم (ID) الرد السريع الذي تريد حذفه:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.callback_query(PermissionFilter("can_ban"), F.data == "unbanall:start")
async def unbanall_from_panel(callback: CallbackQuery) -> None:
    count = await unban_all_users()
    await callback.message.answer(f"✅ تم إلغاء حظر {count} مستخدمين.")
    await callback.answer()


@router.callback_query(PermissionFilter("can_ban"), F.data == "ban_user:start")
async def ban_user_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BanUserState.waiting_for_id)
    await callback.message.answer(
        "🔒 أرسل معرف المستخدم (User ID) الذي تريد حظره:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


async def _resolve_user_target(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("@"):
        uname = s[1:].lower()
        all_u = await get_all_users()
        for u in all_u:
            if u.username and u.username.lower() == uname:
                return u.user_id
        return None
    try:
        return int(s)
    except ValueError:
        return None


@router.message(BanUserState.waiting_for_id, PermissionFilter("can_ban"))
async def ban_user_confirm(message: Message, state: FSMContext) -> None:
    target_id = await _resolve_user_target(message.text or "")
    if target_id is None:
        await message.answer("❌ معرف أو @username غير صالح (أو اضغط رجوع للإلغاء).")
        return
    if target_id in settings.admin_ids:
        await state.clear()
        await message.answer("❌ لا يمكن حظر المالك الأساسي للبوت.", reply_markup=users_management_keyboard())
        return
    success = await ban_user(target_id)
    await state.clear()
    if success:
        user = await get_user(target_id)
        user_name = user.full_name if user else str(target_id)
        await save_admin_action(
            admin_id=message.from_user.id,
            admin_name=message.from_user.full_name or "مشرف",
            action_type="ban",
            details=f"حظر المستخدم {user_name}",
            target_id=target_id,
            target_name=user_name,
        )
        await message.answer(
            f"✅ تم حظر المستخدم {html_mod.escape(user_name)} (<code>{target_id}</code>).\nلن يرد عليه البوت نهائياً.",
            reply_markup=users_management_keyboard(),
        )
    else:
        await message.answer("❌ تعذر حظر المستخدم.", reply_markup=users_management_keyboard())


@router.callback_query(PermissionFilter("can_ban"), F.data == "unban_user:start")
async def unban_user_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(UnbanUserState.waiting_for_id)
    await callback.message.answer(
        "🔓 أرسل معرف المستخدم (User ID) أو اليوزر (@username) الذي تريد إلغاء حظره:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.message(UnbanUserState.waiting_for_id, PermissionFilter("can_ban"))
async def unban_user_confirm(message: Message, state: FSMContext) -> None:
    target_id = await _resolve_user_target(message.text or "")
    if target_id is None:
        await message.answer("❌ معرف أو @username غير صالح (أو اضغط رجوع للإلغاء).")
        return
    success = await unban_user(target_id)
    await state.clear()
    if success:
        user = await get_user(target_id)
        user_name = user.full_name if user else str(target_id)
        await save_admin_action(
            admin_id=message.from_user.id,
            admin_name=message.from_user.full_name or "مشرف",
            action_type="unban",
            details=f"إلغاء حظر المستخدم {user_name}",
            target_id=target_id,
            target_name=user_name,
        )
        await message.answer(
            f"✅ تم إلغاء حظر المستخدم {html_mod.escape(user_name)} (<code>{target_id}</code>).",
            reply_markup=users_management_keyboard(),
        )
    else:
        await message.answer("❌ المستخدم غير موجود.", reply_markup=users_management_keyboard())


# ─── إرسال رسالة مباشرة للمستخدم ───

@router.callback_query(PermissionFilter("can_manage"), F.data == "panel:sendmsg")
async def sendmsg_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SendMsgState.waiting_for_id)
    await callback.message.answer(
        "📩 أرسل معرف المستخدم (User ID) الذي تريد مراسلته:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.message(SendMsgState.waiting_for_id, PermissionFilter("can_manage"))
async def sendmsg_get_id(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    target_id = None
    target_name = None

    if text.startswith("@"):
        username = text[1:]
        all_users = await get_all_users()
        for u in all_users:
            if u.username and u.username.lower() == username.lower():
                target_id = u.user_id
                target_name = u.full_name
                break
    else:
        try:
            target_id = int(text)
        except ValueError:
            await message.answer("❌ معرف غير صالح. أرسل ID رقمي أو @username.")
            return
        user = await get_user(target_id)
        if user:
            target_name = user.full_name

    if not target_id:
        await message.answer("❌ المستخدم غير موجود في قاعدة البيانات.")
        await state.clear()
        return

    await state.update_data(target_id=target_id, target_name=target_name or str(target_id))
    await state.set_state(SendMsgState.waiting_for_msg)
    await message.answer(
        f"✏️ أرسل الرسالة التي تريد إرسالها إلى {html_mod.escape(str(target_name or target_id))}:\n"
        "(نص، صورة، فيديو، ملف...)",
        reply_markup=cancel_keyboard(),
    )


@router.message(SendMsgState.waiting_for_msg, PermissionFilter("can_manage"))
async def sendmsg_send(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    target_id = data["target_id"]
    target_name = data["target_name"]

    try:
        await message.copy_to(chat_id=target_id)
        await message.answer(f"✅ تم إرسال الرسالة إلى {html_mod.escape(str(target_name))} بنجاح.", reply_markup=await admin_main_keyboard(message.from_user.id))
    except Exception as e:
        logger.error(f"Failed to send message to {target_id}: {e}")
        await message.answer(f"❌ فشل الإرسال: {html_mod.escape(str(e))}", reply_markup=await admin_main_keyboard(message.from_user.id))

    await state.clear()


_BROADCAST_BUFFERS: dict[int, dict] = {}


def _clear_broadcast_buffer(user_id: int) -> None:
    buf = _BROADCAST_BUFFERS.pop(user_id, None)
    if buf and buf.get("task") and not buf["task"].done():
        buf["task"].cancel()


async def _send_broadcast_preview(bot, chat_id: int, user_id: int) -> None:
    buf = _BROADCAST_BUFFERS.get(user_id)
    if not buf or not buf.get("msg_ids"):
        return

    from_chat = buf["from_chat"]
    msg_ids = sorted(set(buf["msg_ids"]))
    buf["msg_ids"] = msg_ids

    # Remove previous confirmation prompt if user added more files/messages
    old_prompt_id = buf.get("prompt_msg_id")
    if old_prompt_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=old_prompt_id)
        except Exception:
            pass

    await bot.send_message(chat_id=chat_id, text="<b>معاينة حقيقية لما سيصل لكل المستخدمين:</b>")
    try:
        if len(msg_ids) == 1:
            await bot.copy_message(chat_id=chat_id, from_chat_id=from_chat, message_id=msg_ids[0])
        else:
            # Telegram copy_messages preserves albums (multiple photos/files) and exact captions/formatting
            for i in range(0, len(msg_ids), 100):
                await bot.copy_messages(chat_id=chat_id, from_chat_id=from_chat, message_ids=msg_ids[i:i + 100])
    except Exception as e:
        logger.warning("Broadcast real preview failed: %s", e)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"تأكيد الإرسال ({len(msg_ids)})", callback_data="broadcast:confirm"),
            InlineKeyboardButton(text="مسح القائمة", callback_data="broadcast:clear"),
        ],
        [InlineKeyboardButton(text="إلغاء", callback_data="broadcast:cancel")],
    ])
    prompt_msg = await bot.send_message(
        chat_id=chat_id,
        text=(
            f"جاهز للإرسال ({len(msg_ids)} رسالة/ملف).\n"
            "يمكنك إرسال صور أو ملفات إضافية الآن لتُضاف لنفس الإرسال، أو اضغط تأكيد الإرسال."
        ),
        reply_markup=kb,
    )
    buf["prompt_msg_id"] = prompt_msg.message_id


async def _run_broadcast_bg(bot, admin_chat_id: int, admin_id: int, from_chat: int, msg_ids: list[int]) -> None:
    from database.crud import get_all_users
    users = [u for u in await get_all_users() if not u.is_banned]
    sent = 0
    failed = 0
    status_msg = await bot.send_message(
        chat_id=admin_chat_id,
        text=f"جاري إرسال ({len(msg_ids)} رسالة/ملف) إلى {len(users)} مستخدم...",
    )
    for u in users:
        try:
            if len(msg_ids) == 1:
                await bot.copy_message(chat_id=u.user_id, from_chat_id=from_chat, message_id=msg_ids[0])
            else:
                for i in range(0, len(msg_ids), 100):
                    await bot.copy_messages(chat_id=u.user_id, from_chat_id=from_chat, message_ids=msg_ids[i:i + 100])
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.04)

    try:
        await status_msg.delete()
    except Exception:
        pass
    await bot.send_message(
        chat_id=admin_chat_id,
        text=f"تم الإرسال بنجاح.\nنجح: {sent}\nفشل: {failed}",
        reply_markup=await admin_main_keyboard(admin_id),
    )


@router.message(PermissionFilter("can_manage"), F.text == "إرسال للكل")
async def broadcast_start(message: Message, state: FSMContext) -> None:
    _clear_broadcast_buffer(message.from_user.id)
    await state.set_state(BroadcastState.waiting_for_msg)
    await message.answer(
        "أرسل الرسالة أو الصور أو الملفات التي تريد إرسالها لكل المستخدمين:\n"
        "- يمكنك إرسال نص، صورة، فيديو، ملف، أو عدة صور وملفات معاً (ألبوم أو رسائل متتالية).\n"
        "- ستظهر لك معاينة حقيقية مطابقة قبل التأكيد.",
        reply_markup=cancel_keyboard(),
    )


@router.message(BroadcastState.waiting_for_msg, PermissionFilter("can_manage"))
async def broadcast_preview(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id
    if message.text and (message.text or "").strip() in ("رجوع", "رجوع"):
        _clear_broadcast_buffer(uid)
        await state.clear()
        await message.answer("تم إلغاء الإرسال.", reply_markup=await admin_main_keyboard(uid))
        return

    buf = _BROADCAST_BUFFERS.get(uid)
    if buf is None:
        buf = {"from_chat": message.chat.id, "msg_ids": [], "task": None, "prompt_msg_id": None}
        _BROADCAST_BUFFERS[uid] = buf

    buf["from_chat"] = message.chat.id
    buf["msg_ids"].append(message.message_id)

    if buf["task"] and not buf["task"].done():
        buf["task"].cancel()

    # Wait briefly when receiving a Telegram media group (album) so all photos/files are batched into one preview
    delay = 0.85 if message.media_group_id else 0.15

    async def _delayed_preview() -> None:
        try:
            await asyncio.sleep(delay)
            await _send_broadcast_preview(message.bot, message.chat.id, uid)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Broadcast preview error: %s", exc)

    buf["task"] = asyncio.create_task(_delayed_preview())


@router.callback_query(PermissionFilter("can_manage"), F.data == "broadcast:clear")
async def broadcast_clear(callback: CallbackQuery) -> None:
    await callback.answer("تم مسح القائمة")
    _clear_broadcast_buffer(callback.from_user.id)
    try:
        await callback.message.edit_text("تم مسح القائمة. أرسل الرسائل أو الصور/الملفات الجديدة الآن:")
    except Exception:
        pass


@router.callback_query(PermissionFilter("can_manage"), F.data == "broadcast:confirm")
async def broadcast_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    # Answer callback immediately to prevent Telegram 'query is too old' timeout
    await callback.answer("جاري بدء الإرسال...")
    uid = callback.from_user.id
    buf = _BROADCAST_BUFFERS.pop(uid, None)
    if buf and buf.get("task") and not buf["task"].done():
        buf["task"].cancel()

    if not buf or not buf.get("msg_ids"):
        try:
            await callback.message.edit_text("لا توجد رسالة للإرسال.")
        except Exception:
            pass
        await state.clear()
        return

    from_chat = buf["from_chat"]
    msg_ids = sorted(set(buf["msg_ids"]))
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.clear()
    asyncio.create_task(_run_broadcast_bg(callback.bot, callback.message.chat.id, uid, from_chat, msg_ids))


@router.callback_query(PermissionFilter("can_manage"), F.data == "broadcast:cancel")
async def broadcast_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer("تم الإلغاء")
    _clear_broadcast_buffer(callback.from_user.id)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer("تم إلغاء الإرسال.", reply_markup=await admin_main_keyboard(callback.from_user.id))
    await state.clear()


# ─── عرض سجلات الردود ───

@router.message(LogsState.waiting_for_id, PermissionFilter("can_view_logs"))
async def logs_show(message: Message, state: FSMContext) -> None:
    from database.crud import get_reply_logs, get_all_users
    data = await state.get_data()
    log_type = data.get("log_type", "messages")

    materials_actions = {
        "add_folder": "➕ إضافة مجلد",
        "remove_folder": "➖ حذف مجلد",
        "add_content": "📄 إضافة محتوى",
        "remove_content": "🗑 حذف محتوى",
        "edit_content_title": "✏️ تعديل اسم محتوى",
        "add_link_content": "🔗 إضافة رابط",
        "remove_link_content": "➖ حذف رابط",
    }
    messages_actions = {
        "reply": "💬 رد",
        "quick_reply": "⚡ رد سريع",
        "ban": "🚫 حظر",
        "ignore": "⏭ تجاهل",
        "unban": "🔓 إلغاء حظر",
        "add_admin": "➕ إضافة مشرف",
        "remove_admin": "➖ إزالة مشرف",
    }

    text = (message.text or "").strip()
    admin_id = None

    if text.startswith("@"):
        username = text[1:]
        all_users = await get_all_users()
        for u in all_users:
            if u.username and u.username.lower() == username.lower():
                admin_id = u.user_id
                break
    else:
        try:
            admin_id = int(text)
        except ValueError:
            await message.answer("❌ معرف غير صالح. أرسل ID رقمي أو @username.")
            return

    if not admin_id:
        await message.answer("❌ المستخدم غير موجود.")
        await state.clear()
        return

    logs = await get_reply_logs(admin_id=admin_id, limit=50)
    if log_type == "materials":
        label_map = materials_actions
        title = "📦 سجل نَافِذَةُ المَوَادَ"
    else:
        label_map = messages_actions
        title = "💬 سجل الطلبات"

    filtered = [l for l in logs if l.action_type in label_map]
    if not filtered:
        await message.answer(f"📋 لا توجد سجلات {title} لهذا المشرف.", reply_markup=logs_type_keyboard())
        await state.clear()
        return

    admin_info = await get_user(admin_id)
    admin_name = html_mod.escape(admin_info.full_name if admin_info and admin_info.full_name else str(admin_id))
    out = f"📋 <b>{title} للمشرف {admin_name}:</b>\n\n"
    for log in filtered[:15]:
        action = label_map.get(log.action_type, log.action_type)
        out += f"{action} "
        if log.action_type in ("reply", "quick_reply"):
            uname = html_mod.escape(str(log.user_name or log.user_id))
            out += f"للمستخدم {uname} (🆔 <code>{log.user_id}</code>)\n"
            if log.user_message:
                out += f"👤 المستخدم: {html_mod.escape(log.user_message[:200])}\n"
            out += f"💬 الرد: {html_mod.escape((log.admin_reply or 'رسالة')[:200])}\n"
        else:
            out += f"{html_mod.escape(log.details or '')}\n"
        out += f"🕐 {log.replied_at.strftime('%Y-%m-%d %H:%M')}\n\n"
    if len(filtered) > 15:
        out += f"...و {len(filtered) - 15} سجل آخر"
    await message.answer(out[:4000], reply_markup=logs_type_keyboard())
    await state.clear()


# ─── مراجعة الطلبات المرسلة (Messages Queue) ───

async def show_next_unread(target, state: FSMContext) -> None:
    bot = target.bot if hasattr(target, "bot") else target.message.bot
    chat_id = target.message.chat.id if hasattr(target, "message") else target.chat.id

    admin_id = target.from_user.id if hasattr(target, 'from_user') and target.from_user else (target.message.from_user.id if hasattr(target, 'message') and target.message.from_user else None)
    if not admin_id:
        admin_id = (await state.get_data()).get("admin_id")

    from handlers.messages import _muted_admins

    messages = await get_unread_messages()
    if not messages:
        await state.set_state(ReviewState.browsing)
        muted = admin_id in _muted_admins if admin_id else False
        reply_kb = review_reply_keyboard(muted=muted, has_prev=False, has_next=False)
        await bot.send_message(chat_id=chat_id, text="✅ لا يوجد مرسلات.", reply_markup=reply_kb)
        return

    data = await state.get_data()
    current_idx = data.get("queue_index", 0)

    if current_idx >= len(messages):
        await state.set_state(ReviewState.browsing)
        muted = admin_id in _muted_admins if admin_id else False
        reply_kb = review_reply_keyboard(muted=muted, has_prev=False, has_next=False)
        await bot.send_message(chat_id=chat_id, text="✅ انتهت المراجعة!\nلا يوجد مرسلات جدد.", reply_markup=reply_kb)
        return

    msg = messages[current_idx]
    user = await get_user(msg.user_id)
    user_name = user.full_name if user else "غير معروف"
    username_part = f"@{user.username}" if user and user.username else "لا يوجد"

    text_content = msg.content or msg.caption or ""

    caption = (
        f"📩 الرسالة {current_idx + 1}/{len(messages)}\n"
        f"{'═' * 15}\n"
        f"👤 {user_name}\n"
        f"🆔 {msg.user_id}\n"
        f"🔗 {username_part}"
    )
    if text_content:
        caption += f"\n{'─' * 10}\n{text_content[:400]}"
    caption += f"\n{'═' * 15}"

    await state.update_data(queue_index=current_idx, queue_total=len(messages))
    await state.set_state(ReviewState.browsing)

    muted = admin_id in _muted_admins if admin_id else False
    inline_kb = message_review_keyboard(msg.id, msg.user_id)
    reply_kb = review_reply_keyboard(muted=muted, has_prev=current_idx > 0, has_next=current_idx < len(messages) - 1)

    mtype = msg.message_type
    fid = msg.file_id

    import html as _html
    caption_clean = re.sub(r"<[^>]+>", "", caption)

    try:
        if mtype == "photo" and fid:
            await bot.send_photo(chat_id=chat_id, photo=fid, caption=caption_clean, reply_markup=inline_kb)
        elif mtype == "video" and fid:
            await bot.send_video(chat_id=chat_id, video=fid, caption=caption_clean, reply_markup=inline_kb)
        elif mtype == "document" and fid:
            await bot.send_document(chat_id=chat_id, document=fid, caption=caption_clean, reply_markup=inline_kb)
        elif mtype == "audio" and fid:
            await bot.send_audio(chat_id=chat_id, audio=fid, caption=caption_clean, reply_markup=inline_kb)
        elif mtype == "voice" and fid:
            await bot.send_voice(chat_id=chat_id, voice=fid, caption=caption_clean, reply_markup=inline_kb)
        elif mtype == "sticker" and fid:
            await bot.send_sticker(chat_id=chat_id, sticker=fid)
            await bot.send_message(chat_id=chat_id, text=caption_clean, reply_markup=inline_kb)
        elif mtype == "animation" and fid:
            await bot.send_animation(chat_id=chat_id, animation=fid, caption=caption_clean, reply_markup=inline_kb)
        elif mtype == "video_note" and fid:
            await bot.send_video_note(chat_id=chat_id, video_note=fid)
            await bot.send_message(chat_id=chat_id, text=caption_clean, reply_markup=inline_kb)
        else:
            await bot.send_message(chat_id=chat_id, text=caption_clean, reply_markup=inline_kb)
    except Exception:
        import traceback as tb_mod
        tb_str = tb_mod.format_exc()
        from database.crud import save_error, save_error_db
        save_error("show_next_unread", tb_str[-1000:])
        await save_error_db("show_next_unread", "فشل عرض الرسالة", traceback=tb_str[:2000])
        await bot.send_message(chat_id=chat_id, text=caption_clean, reply_markup=None)
        from aiogram.enums import ParseMode
        await bot.send_message(chat_id=chat_id, text=f"⚠️ خطأ في الأزرار:\n<code>{html_mod.escape(tb_str[-1500:])}</code>", parse_mode=ParseMode.HTML)

    await bot.send_message(chat_id=chat_id, text=".", reply_markup=reply_kb)


@router.message(ReviewState.browsing, F.text == "السابق")
async def review_prev(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    current_idx = data.get("queue_index", 0)
    if current_idx > 0:
        current_idx -= 1
        await state.update_data(queue_index=current_idx)
    await show_next_unread(message, state)


@router.message(ReviewState.browsing, F.text == "التالي")
async def review_next(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    current_idx = data.get("queue_index", 0)
    current_idx += 1
    await state.update_data(queue_index=current_idx)
    await show_next_unread(message, state)


@router.message(ReviewState.browsing, F.text == "رجوع")
async def review_back(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🔝 القائمة الرئيسية", reply_markup=await admin_main_keyboard(message.from_user.id))


@router.message(ReviewState.browsing, F.text.in_(["إيقاف الإشعارات", "تشغيل الإشعارات"]))
async def review_mute(message: Message, state: FSMContext) -> None:
    admin_id = message.from_user.id
    from handlers.messages import _muted_admins
    if admin_id in _muted_admins:
        _muted_admins.discard(admin_id)
    else:
        _muted_admins.add(admin_id)
    await show_next_unread(message, state)


@router.callback_query(PermissionFilter("can_reply"), F.data.startswith("review_reply:"))
async def review_reply_cb(callback: CallbackQuery, state: FSMContext) -> None:
    from database.crud import get_admin_notifications, get_message_by_id, get_user
    from handlers.messages import _locked_messages
    parts = callback.data.split(":")
    if len(parts) < 2 or not parts[1].isdigit():
        await callback.answer("❌ بيانات الرسالة غير صالحة.", show_alert=True)
        return
    msg_id = int(parts[1])
    db_msg = await get_message_by_id(msg_id)
    if not db_msg:
        await callback.answer("❌ الرسالة غير موجودة.", show_alert=True)
        return
    user_id = db_msg.user_id
    user_info = await get_user(user_id)
    user_name = user_info.full_name if user_info else "غير معروف"

    existing_locker = _locked_messages.get(msg_id)
    if existing_locker and existing_locker != callback.from_user.id:
        await callback.answer("🔒 مشرف آخر يرد على هذه الرسالة حالياً.", show_alert=True)
        return

    _locked_messages[msg_id] = callback.from_user.id

    notifs = await get_admin_notifications(msg_id)
    for n in notifs:
        if n.admin_id != callback.from_user.id:
            try:
                await callback.bot.delete_message(chat_id=n.chat_id, message_id=n.notification_message_id)
            except Exception:
                pass

    await state.set_state(ReplyState.waiting_for_reply)
    await state.update_data(
        reply_msg_id=msg_id,
        reply_user_id=user_id,
        reply_user_name=user_name,
        after_reply_action="next_unread",
    )
    kb = await quick_reply_keyboard()
    await callback.message.answer(
        f"💬 اختر رداً سريعاً للمستخدم {user_name} أو اكتب رداً مخصصاً:",
        reply_markup=kb,
        parse_mode=None,
    )
    await callback.answer()


async def _publish_channel_target(callback: CallbackQuery, payload: str) -> str | int | None:
    """Return the single publish channel target, or prompt a choice when several exist.

    payload is the data needed later (mr:<msg_id> or notify:<user_id>). Returns
    None when the choice prompt was shown (or no channels) and the caller should stop.
    """
    from database.crud import get_all_publish_channels
    channels = await get_all_publish_channels()
    if not channels:
        await callback.answer(
            "❌ لا توجد قنوات نشر.\nأضفها من: الإعدادات → القنوات والأخبار → قنوات النشر.",
            show_alert=True,
        )
        return None
    if len(channels) == 1:
        ch_str = channels[0].chat_id
        return int(ch_str) if ch_str.lstrip("-").isdigit() else ch_str
    builder = InlineKeyboardBuilder()
    for ch in channels:
        label = ch.title or ch.chat_id
        builder.button(text=label, callback_data=f"pubpick:{payload}:{ch.id}")
    builder.adjust(1)
    await callback.message.answer("📣 اختر قناة النشر:", reply_markup=builder.as_markup())
    await callback.answer()
    return None


async def _publish_msg_to_channel(bot, channel_id, msg) -> None:
    """Send a stored Message into the publish channel with the anonymous header."""
    original_text = msg.content or msg.caption or ""
    if original_text:
        channel_text = f"💬 رسالة واردة عبر بوت القناة:\n\n{original_text}\n\n— شاكرين تواصلكم ومشاركتكم."
    else:
        channel_text = "💬 رسالة واردة عبر بوت القناة.\n— شاكرين تواصلكم ومشاركتكم."
    mtype = msg.message_type
    fid = msg.file_id
    if mtype == "photo" and fid:
        await bot.send_photo(chat_id=channel_id, photo=fid, caption=channel_text)
    elif mtype == "video" and fid:
        await bot.send_video(chat_id=channel_id, video=fid, caption=channel_text)
    elif mtype == "document" and fid:
        await bot.send_document(chat_id=channel_id, document=fid, caption=channel_text)
    elif mtype == "audio" and fid:
        await bot.send_audio(chat_id=channel_id, audio=fid, caption=channel_text)
    elif mtype == "voice" and fid:
        await bot.send_voice(chat_id=channel_id, voice=fid)
        if original_text:
            await bot.send_message(chat_id=channel_id, text=channel_text)
    elif mtype == "sticker" and fid:
        await bot.send_sticker(chat_id=channel_id, sticker=fid)
        if original_text:
            await bot.send_message(chat_id=channel_id, text=channel_text)
    elif mtype == "animation" and fid:
        await bot.send_animation(chat_id=channel_id, animation=fid, caption=channel_text)
    elif mtype == "video_note" and fid:
        await bot.send_video_note(chat_id=channel_id, video_note=fid)
        if original_text:
            await bot.send_message(chat_id=channel_id, text=channel_text)
    else:
        await bot.send_message(chat_id=channel_id, text=channel_text)


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("review_publish:"))
async def review_publish_cb(callback: CallbackQuery, state: FSMContext) -> None:
    parts = callback.data.split(":")
    msg_id = int(parts[1])
    from database.crud import get_message_by_id
    msg = await get_message_by_id(msg_id)
    if not msg:
        await callback.answer("❌ الرسالة غير موجودة.", show_alert=True)
        return
    channel_id = await _publish_channel_target(callback, f"mr:{msg_id}")
    if channel_id is None:
        return
    try:
        await _publish_msg_to_channel(callback.bot, channel_id, msg)
        await mark_message_read(msg_id)
        await callback.answer("✅ تم نشر الرسالة في القناة.", show_alert=True)
        await show_next_unread(callback.message, state)
    except Exception as e:
        logger.error("review_publish failed: %s", e)
        await callback.answer("❌ فشل النشر. تأكد من أن البوت مشرف في القناة.", show_alert=True)


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("pubpick:"))
async def pubpick_cb(callback: CallbackQuery, state: FSMContext) -> None:
    _, kind, ident, pc_id = callback.data.split(":", 3)
    from database.crud import get_publish_channel_by_id, get_message_by_id, get_user_messages
    pc = await get_publish_channel_by_id(int(pc_id))
    if not pc:
        await callback.answer("❌ قناة النشر غير موجودة.", show_alert=True)
        return
    ch_str = pc.chat_id
    channel_id = int(ch_str) if ch_str.lstrip("-").isdigit() else ch_str
    try:
        if kind == "mr":
            msg = await get_message_by_id(int(ident))
            if not msg:
                await callback.answer("❌ الرسالة غير موجودة.", show_alert=True)
                return
            await _publish_msg_to_channel(callback.bot, channel_id, msg)
            await mark_message_read(int(ident))
            await callback.answer("✅ تم نشر الرسالة في القناة.", show_alert=True)
            await show_next_unread(callback.message, state)
        else:
            msgs = await get_user_messages(int(ident))
            if not msgs:
                await callback.answer("❌ لا توجد رسائل لهذا المستخدم.", show_alert=True)
                return
            await _publish_msg_to_channel(callback.bot, channel_id, msgs[0])
            await mark_user_messages_read(int(ident))
            await save_admin_action(
                admin_id=callback.from_user.id,
                admin_name=callback.from_user.full_name or "مشرف",
                action_type="forward",
                details="تحويل رسالة مستخدم إلى القناة",
            )
            await callback.message.answer("✅ تم تحويل الرسالة إلى القناة بنجاح.")
    except Exception as e:
        logger.error("pubpick failed: %s", e)
        await callback.answer("❌ فشل النشر في القناة. تأكد من أن البوت مشرف فيها.", show_alert=True)
    await callback.answer()


@router.callback_query(PermissionFilter("can_reply"), F.data.startswith("review_delete:"))
async def review_delete_cb(callback: CallbackQuery, state: FSMContext) -> None:
    parts = callback.data.split(":")
    msg_id = int(parts[1])
    from handlers.messages import _release_message_lock
    await _release_message_lock(msg_id)
    await mark_message_read(msg_id)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer("✅ تم حذف الرسالة.", show_alert=True)
    await show_next_unread(callback.message, state)


_MAX_RESTORE_ZIP_BYTES = 25 * 1024 * 1024          # 25 MB compressed archive max
_MAX_RESTORE_UNCOMPRESSED_BYTES = 80 * 1024 * 1024 # 80 MB total extracted JSON max


@router.message(OwnerFilter(), F.text == "/backup")
async def backup_db_command(message: Message) -> None:
    import json as _json
    import os as _os
    import shutil as _shutil
    import tempfile as _tmp
    import zipfile as _zip
    import datetime as _dt
    from aiogram.types import FSInputFile
    from sqlalchemy import text as _text, select as _select
    from database.database import engine as shared_engine, Base as _Base
    import database.models as _models  # noqa: F401

    if not settings.DATABASE_URL.startswith("postgresql"):
        await message.answer("❌ هذا الأمر يعمل مع قاعدة بيانات Postgres فقط.")
        return
    status = await message.answer("⏳ جاري عمل نسخة احتياطية من قاعدة البيانات...")

    def _conv(v):
        if v is None:
            return None
        if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
            return v.isoformat()
        if isinstance(v, (int, float, str, bool)):
            return v
        if isinstance(v, (bytes, bytearray, memoryview)):
            return {"$bin": __import__("base64").b64encode(bytes(v)).decode()}
        return str(v)

    tmp_dir = _tmp.mkdtemp(prefix="botkey_backup_")
    try:
        _os.chmod(tmp_dir, 0o700)
        valid_tables = _Base.metadata.tables
        exported_tables: list[str] = []

        async with shared_engine.begin() as conn:
            db_tables = set((await conn.execute(_text(
                "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
            ))).scalars().all())
            for tname, tbl_obj in valid_tables.items():
                if tname not in db_tables:
                    continue
                cols = [c.name for c in tbl_obj.columns]
                rows = (await conn.execute(_select(tbl_obj))).all()
                payload = {"columns": cols, "rows": [[_conv(c) for c in r] for r in rows]}
                with open(_os.path.join(tmp_dir, f"{tname}.json"), "w", encoding="utf-8") as f:
                    _json.dump(payload, f, ensure_ascii=False)
                exported_tables.append(tname)

        stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M")
        zip_path = _os.path.join(tmp_dir, f"botkey_backup_{stamp}.zip")
        with _zip.ZipFile(zip_path, "w", _zip.ZIP_DEFLATED) as zf:
            for tname in exported_tables:
                zf.write(_os.path.join(tmp_dir, f"{tname}.json"), arcname=f"{tname}.json")
            zf.writestr("INFO.txt", f"نسخة احتياطية لنافذة بوت\nالتاريخ: {stamp}\nالجداول: {', '.join(exported_tables)}\n")
        try:
            await status.delete()
        except Exception:
            pass
        await message.answer_document(
            FSInputFile(zip_path, filename=f"botkey_backup_{stamp}.zip"),
            caption="📦 نسخة احتياطية كاملة من قاعدة البيانات.\nاحتفظ بها في مكان آمن.",
        )
    except Exception as e:
        logger.error("backup failed: %s", _safe_err_str(e, 400))
        safe_msg = html_mod.escape(_safe_err_str(e, 300))
        try:
            await status.edit_text(f"❌ فشل عمل النسخة الاحتياطية:\n<code>{safe_msg}</code>")
        except Exception:
            await message.answer(f"❌ فشل عمل النسخة الاحتياطية: {_safe_err_str(e, 180)}", parse_mode=None)
    finally:
        _shutil.rmtree(tmp_dir, ignore_errors=True)


@router.message(OwnerFilter(), F.text == "/restore")
async def restore_start_command(message: Message, state: FSMContext) -> None:
    if not settings.DATABASE_URL.startswith("postgresql"):
        await message.answer("❌ هذا الأمر يعمل مع قاعدة بيانات Postgres فقط.")
        return
    await state.set_state(RestoreState.waiting_zip)
    await message.answer(
        "📦 أرسل ملف النسخة الاحتياطية (zip) الذي حصلت عليه من /backup.\n"
        "⚠️ انتبه: سيتم استبدال البيانات الحالية ببيانات النسخة الاحتياطية.",
        reply_markup=cancel_keyboard(),
    )


@router.message(RestoreState.waiting_zip, OwnerFilter(), F.document)
async def restore_apply_document(message: Message, state: FSMContext) -> None:
    import json as _json
    import zipfile as _zip
    import io as _io
    import base64 as _b64
    import datetime as _dt
    from sqlalchemy import text as _text
    from sqlalchemy.dialects.postgresql import insert as _pg_insert
    from database.database import engine, Base as _Base
    import database.models as _models  # noqa: F401
    from services.ttl_cache import invalidate_cache
    from services.ai_context import clear_ai_context
    from database.crud import sync_core_settings_from_db
    from database.quiz_crud import sync_quiz_settings_from_db

    doc = message.document
    if not (doc.file_name or "").lower().endswith(".zip"):
        await message.answer("❌ أرسل ملف .zip فقط.")
        return
    if doc.file_size and doc.file_size > _MAX_RESTORE_ZIP_BYTES:
        await message.answer("❌ حجم ملف النسخة الاحتياطية كبير جداً (الحد الأقصى 25MB).")
        return

    status = await message.answer("⏳ جاري التحقق واسترجاع البيانات...")
    try:
        buf = await message.bot.download(doc)
        raw = buf.read(_MAX_RESTORE_ZIP_BYTES + 1)
        if len(raw) > _MAX_RESTORE_ZIP_BYTES:
            await status.edit_text("❌ حجم ملف النسخة الاحتياطية يتجاوز الحد المسموح.")
            await state.clear()
            return

        zf = _zip.ZipFile(_io.BytesIO(raw))
        total_uncompressed = 0
        for info in zf.infolist():
            if info.file_size < 0 or info.file_size > _MAX_RESTORE_UNCOMPRESSED_BYTES:
                await status.edit_text("❌ حجم أحد الملفات داخل الأرشيف يتجاوز الحد الآمن.")
                await state.clear()
                return
            total_uncompressed += info.file_size
            if total_uncompressed > _MAX_RESTORE_UNCOMPRESSED_BYTES:
                await status.edit_text("❌ الحجم الإجمالي للبيانات داخل الأرشيف يتجاوز الحد الآمن.")
                await state.clear()
                return

        valid_tables = _Base.metadata.tables
        candidate_tables: list[str] = []
        for n in zf.namelist():
            if not n.endswith(".json") or n == "manifest.json" or "/" in n or "\\" in n:
                continue
            tname = n[:-5]
            if tname in valid_tables:
                candidate_tables.append(tname)

        if not candidate_tables:
            await status.edit_text("❌ الملف لا يحتوي على جداول صالحة ومعتمدة.")
            await state.clear()
            return

        async with engine.begin() as conn:
            _order = {t.name: i for i, t in enumerate(_Base.metadata.sorted_tables)}
            candidate_tables.sort(key=lambda t: _order.get(t, len(_order)))

            # Pre-validate all JSON schemas before truncating anything
            parsed_tables: list[tuple[str, list[str], list[list]]] = []
            for tname in candidate_tables:
                tbl_obj = valid_tables[tname]
                allowed_cols = set(tbl_obj.columns.keys())
                payload = _json.loads(zf.read(f"{tname}.json").decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError(f"تنسيق غير صالح في {tname}.json")
                cols = payload.get("columns", [])
                rows = payload.get("rows", [])
                if not isinstance(cols, list) or not all(isinstance(c, str) and c in allowed_cols for c in cols):
                    raise ValueError(f"أعمدة غير معتمدة في جدول {tname}")
                if not isinstance(rows, list):
                    raise ValueError(f"صفوف غير صالحة في جدول {tname}")
                parsed_tables.append((tname, cols, rows))

            for tname in reversed(candidate_tables):
                tbl_obj = valid_tables[tname]
                await conn.execute(_text(f'TRUNCATE TABLE "{tbl_obj.name}" CASCADE'))

            for tname, cols, rows in parsed_tables:
                if not rows:
                    continue
                tbl_obj = valid_tables[tname]
                types = {}
                for r in (await conn.execute(_text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=:t"
                ), {"t": tname})).all():
                    types[r[0]] = r[1]

                def _py(v, ctype):
                    if v is None:
                        return None
                    if isinstance(v, dict) and "$bin" in v:
                        return _b64.b64decode(v["$bin"])
                    if "timestamp" in ctype and isinstance(v, str):
                        return _dt.datetime.fromisoformat(v)
                    if ctype.startswith("time ") and isinstance(v, str):
                        return _dt.time.fromisoformat(v)
                    if ctype == "date" and isinstance(v, str):
                        return _dt.date.fromisoformat(v[:10])
                    if ctype in ("json", "jsonb") and isinstance(v, str):
                        try:
                            return _json.loads(v)
                        except Exception:
                            return v
                    return v

                params = []
                for row in rows:
                    if not isinstance(row, list) or len(row) != len(cols):
                        raise ValueError(f"عدد القيم لا يطابق عدد الأعمدة في {tname}")
                    params.append([_py(c, types.get(cols[i], "")) for i, c in enumerate(row)])

                # Topological order for self-referencing tables (e.g. folders.parent_id, quiz_folders.parent_id)
                self_fk = "parent_id" if ("parent_id" in cols and "id" in cols) else None
                if self_fk:
                    pk_idx = cols.index("id")
                    fk_idx = cols.index(self_fk)
                    done = set()
                    ordered = []
                    remaining = list(params)
                    while remaining:
                        progressed = False
                        for p in list(remaining):
                            fk = p[fk_idx]
                            if fk is None or fk in done:
                                ordered.append(p)
                                done.add(p[pk_idx])
                                remaining.remove(p)
                                progressed = True
                        if not progressed:
                            ordered.extend(remaining)
                            break
                    params = ordered

                dict_rows = [{cols[i]: p[i] for i in range(len(cols))} for p in params]
                stmt = _pg_insert(tbl_obj).on_conflict_do_nothing()
                for i in range(0, len(dict_rows), 500):
                    await conn.execute(stmt, dict_rows[i:i + 500])

                if "id" in tbl_obj.columns:
                    await conn.execute(
                        _text(
                            f'SELECT setval(pg_get_serial_sequence(:tname, \'id\'), '
                            f'COALESCE((SELECT max("id") FROM "{tbl_obj.name}"), 1))'
                        ),
                        {"tname": tbl_obj.name},
                    )

        clear_ai_context()
        invalidate_cache()
        await sync_core_settings_from_db()
        await sync_quiz_settings_from_db()
        try:
            await status.delete()
        except Exception:
            pass
        await message.answer("✅ تم استرجاع البيانات بنجاح!", reply_markup=await admin_main_keyboard(message.from_user.id))
    except Exception as e:
        logger.error("restore failed: %s", _safe_err_str(e, 400))
        safe_msg = html_mod.escape(_safe_err_str(e, 300))
        try:
            await status.edit_text(f"❌ فشل الاسترجاع:\n<code>{safe_msg}</code>")
        except Exception:
            await message.answer(f"❌ فشل الاسترجاع: {_safe_err_str(e, 180)}", parse_mode=None)
    await state.clear()


@router.message(OwnerFilter(), F.text == "/resetdata")
async def reset_data_command(message: Message) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⚠️ تأكيد حذف كافة البيانات", callback_data="resetdata:confirm"),
            InlineKeyboardButton(text="إلغاء", callback_data="resetdata:cancel"),
        ]
    ])
    await message.answer(
        "⚠️ <b>تحذير خطير:</b>\n"
        "سيؤدي هذا الإجراء إلى حذف جميع المستخدمين (عدا المالك الأساسي)، وجميع الرسائل، والمرفقات، والردود السريعة، والسجلات بشكل نهائي لا يمكن التراجع عنه.\n\n"
        "هل أنت متأكد من المتابعة؟",
        reply_markup=kb,
    )


@router.callback_query(OwnerFilter(), F.data == "resetdata:cancel")
async def reset_data_cancel_cb(callback: CallbackQuery) -> None:
    await callback.answer("تم الإلغاء")
    await callback.message.edit_text("✅ تم إلغاء عملية حذف البيانات.")


@router.callback_query(OwnerFilter(), F.data == "resetdata:confirm")
async def reset_data_confirm_cb(callback: CallbackQuery) -> None:
    from database.crud import reset_all_data
    await callback.answer("جاري الحذف...")
    await callback.message.edit_text("♻️ جاري حذف جميع البيانات...")
    counts = await reset_all_data()
    await callback.message.edit_text(
        "✅ تم حذف جميع البيانات بنجاح!\n\n"
        f"• الرسائل: {counts['messages']}\n"
        f"• المرفقات: {counts['attachments']}\n"
        f"• الردود السريعة: {counts['replies']}\n"
        f"• السجلات: {counts['logs']}\n"
        f"• المستخدمين المحذوفين: {counts['users_deleted']}\n"
        f"• المشرفين الأساسيين المحتفظ بهم: {counts['users_kept']}"
    )
