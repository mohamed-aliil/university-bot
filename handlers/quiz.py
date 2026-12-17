import asyncio
import html as html_mod
import io
import logging
import time
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputPollOption,
    KeyboardButton,
    Message,
    PollAnswer,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import settings
from database.crud import (
    get_admin_permissions,
    get_all_publish_channels,
    get_news_channel_id,
    is_admin_user,
    save_admin_action,
)
from database.quiz_crud import (
    add_quiz_folder,
    create_quiz_with_questions,
    get_quiz_allow_student_config,
    get_quiz_branding_enabled,
    get_quiz_branding_place,
    get_quiz_branding_text,
    get_quiz_default_shuffle,
    get_quiz_default_timer,
    get_quiz_delivery_mode,
    get_quiz_folder,
    get_quiz_folders,
    get_quiz_max_questions,
    get_quiz_protect_content,
    get_quiz_with_questions,
    get_quizzes_in_folder,
    is_quiz_active,
    is_quiz_hidden,
    remove_quiz,
    remove_quiz_folder,
    rename_quiz,
    rename_quiz_folder,
    set_quiz_active,
    set_quiz_allow_student_config,
    set_quiz_branding_enabled,
    set_quiz_branding_place,
    set_quiz_branding_text,
    set_quiz_default_shuffle,
    set_quiz_default_timer,
    set_quiz_delivery_mode,
    set_quiz_hidden,
    set_quiz_max_questions,
    set_quiz_protect_content,
    toggle_quiz_branding,
)
from filters import AdminFilter, SuperAdminFilter, PermissionFilter
from filters.admin import is_in_user_mode
from keyboards.reply import main_keyboard, settings_keyboard
from services.quiz_service import (
    format_code_block_html,
    format_poll_explanation,
    format_poll_question,
    get_ready_prompt,
    parse_quiz_json,
    prepare_quiz_questions,
)

logger = logging.getLogger(__name__)
router = Router()

# ─── Runtime state for active sequential & batch quiz sessions ───
_ACTIVE_SESSIONS: dict[int, dict[str, Any]] = {}
_BATCH_TASKS: dict[int, asyncio.Task] = {}
_POLL_TO_USER: dict[str, int] = {}
_USER_PREFS: dict[int, dict[str, Any]] = {}
_JSON_BUFFERS: dict[int, dict[str, Any]] = {}
_BOT_USERNAME_CACHE: str | None = None

_TIMER_CYCLE = [0, 15, 30, 45, 60, 90]
_MAX_Q_CYCLE = [0, 5, 10, 15, 20]
_BRAND_PLACE_CYCLE = ["question", "explanation", "both"]
_BRAND_PLACE_LABELS = {
    "question": "داخل السؤال",
    "explanation": "داخل الشرح",
    "both": "السؤال والشرح",
}
_BACK_TEXTS = ("رجوع", "رجوع")


async def _get_bot_username(bot: Bot) -> str:
    global _BOT_USERNAME_CACHE
    if _BOT_USERNAME_CACHE is None:
        try:
            me = await bot.get_me()
            _BOT_USERNAME_CACHE = me.username or ""
        except Exception:
            _BOT_USERNAME_CACHE = ""
    return _BOT_USERNAME_CACHE


def _fmt_timer(sec: int) -> str:
    return "بدون وقت" if not sec else f"{sec} ثانية"


def _fmt_max_q(n: int) -> str:
    return "الكل" if not n else f"{n} سؤال"


def _back_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True)


def _cleanup_session(user_id: int) -> bool:
    """Cancel any active sequential session or background batch task. Returns True if anything was active."""
    had_active = False
    btask = _BATCH_TASKS.pop(user_id, None)
    if btask and not btask.done():
        btask.cancel()
        had_active = True
    sess = _ACTIVE_SESSIONS.pop(user_id, None)
    if sess:
        had_active = True
        task = sess.get("timeout_task")
        if task and not task.done():
            task.cancel()
        pid = sess.get("current_poll_id")
        if pid:
            _POLL_TO_USER.pop(pid, None)
    return had_active


async def _safe_send_html_msg(bot: Bot, chat_id: int | str, html_text: str, protect_content: bool = False):
    for _ in range(3):
        try:
            return await bot.send_message(
                chat_id=chat_id,
                text=html_text,
                parse_mode="HTML",
                protect_content=protect_content,
            )
        except TelegramRetryAfter as flood_exc:
            await asyncio.sleep(float(flood_exc.retry_after) + 0.5)
        except TelegramForbiddenError:
            raise


async def _safe_send_poll(
    bot: Bot,
    *,
    chat_id: int | str,
    question: str,
    options: list[str],
    correct_option_id: int,
    explanation: str | None = None,
    is_anonymous: bool = False,
    open_period: int | None = None,
    protect_content: bool = False,
):
    """Send a Telegram quiz poll with plain-text parse mode on question, options, and explanation
    (safe for C/C++ `<include>`, `<stdio.h>`, HTML tags, math `<`/`>`), plus automatic FloodWait retry."""
    clean_options = [InputPollOption(text=str(opt), text_parse_mode=None) for opt in options]
    cur_exp = explanation
    cur_timer = open_period
    for attempt in range(4):
        try:
            return await bot.send_poll(
                chat_id=chat_id,
                question=question,
                question_parse_mode=None,
                options=clean_options,
                type="quiz",
                correct_option_id=correct_option_id,
                explanation=cur_exp,
                explanation_parse_mode=None,
                is_anonymous=is_anonymous,
                open_period=cur_timer,
                protect_content=protect_content,
            )
        except TelegramRetryAfter as flood_exc:
            await asyncio.sleep(float(flood_exc.retry_after) + 0.5)
            continue
        except TelegramForbiddenError:
            raise
        except Exception as poll_exc:
            if cur_exp is not None or cur_timer is not None:
                logger.error(
                    "send_poll retrying without explanation/timer (chat=%s): %s",
                    chat_id,
                    poll_exc,
                )
                cur_exp = None
                cur_timer = None
                continue
            raise


# ─── FSM States ───

class QuizSettingsState(StatesGroup):
    menu = State()
    status_menu = State()
    protection_menu = State()
    exam_menu = State()
    editing_branding = State()
    editing_max_q = State()
    editing_timer = State()


class QuizAdminState(StatesGroup):
    browsing = State()
    add_folder = State()
    waiting_title = State()
    waiting_json = State()
    deleting = State()
    rename_folder = State()
    rename_quiz = State()
    publish_custom_channel = State()


class QuizStudentState(StatesGroup):
    browsing = State()


# ─── Keyboards (no emojis) ───

def build_quiz_settings_root_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="التشغيل والظهور"), KeyboardButton(text="الحماية والتوقيع")],
            [KeyboardButton(text="إعدادات الاختبار")],
            [KeyboardButton(text="رجوع")],
        ],
        resize_keyboard=True,
    )


def build_quiz_status_kb() -> ReplyKeyboardMarkup:
    active = is_quiz_active()
    hidden = is_quiz_hidden()
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="إيقاف الكويزات" if active else "تشغيل الكويزات"),
                KeyboardButton(text="إظهار زر الكويزات" if hidden else "إخفاء زر الكويزات"),
            ],
            [KeyboardButton(text="رجوع")],
        ],
        resize_keyboard=True,
    )


async def build_quiz_protection_kb() -> ReplyKeyboardMarkup:
    protect = await get_quiz_protect_content()
    branding = await get_quiz_branding_enabled()
    bplace = await get_quiz_branding_place()
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="منع التوجيه: مفعل" if protect else "منع التوجيه: معطل"),
                KeyboardButton(text="توقيع البوت: مفعل" if branding else "توقيع البوت: معطل"),
            ],
            [
                KeyboardButton(text=f"مكان التوقيع: {_BRAND_PLACE_LABELS.get(bplace, bplace)}"),
                KeyboardButton(text="تعديل نص التوقيع"),
            ],
            [KeyboardButton(text="رجوع")],
        ],
        resize_keyboard=True,
    )


async def build_quiz_exam_kb() -> ReplyKeyboardMarkup:
    mode = await get_quiz_delivery_mode()
    timer = await get_quiz_default_timer()
    shuffle = await get_quiz_default_shuffle()
    student_cfg = await get_quiz_allow_student_config()
    max_q = await get_quiz_max_questions()
    mode_btn = "العرض: سؤال ورا سؤال" if mode == "sequential" else "العرض: دفعة واحدة"
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=mode_btn),
                KeyboardButton(text=f"المؤقت الافتراضي: {_fmt_timer(timer)}"),
            ],
            [
                KeyboardButton(text="الخلط الافتراضي: مفعل" if shuffle else "الخلط الافتراضي: معطل"),
                KeyboardButton(text=f"حد الأسئلة: {_fmt_max_q(max_q)}"),
            ],
            [
                KeyboardButton(text="تحكم الطالب: مفعل" if student_cfg else "تحكم الطالب: مقفل"),
                KeyboardButton(text="رجوع"),
            ],
        ],
        resize_keyboard=True,
    )


def _quiz_admin_kb(folders: list, quizzes: list) -> ReplyKeyboardMarkup:
    kb: list[list[KeyboardButton]] = []
    row: list[KeyboardButton] = []
    for f in folders:
        row.append(KeyboardButton(text=f.name))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)

    row = []
    for q in quizzes:
        row.append(KeyboardButton(text=q.title))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)

    kb.append([KeyboardButton(text="إضافة مجلد"), KeyboardButton(text="إضافة كويز")])
    kb.append([KeyboardButton(text="حذف"), KeyboardButton(text="رجوع")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def _quiz_student_kb(folders: list, quizzes: list) -> ReplyKeyboardMarkup:
    kb: list[list[KeyboardButton]] = []
    row: list[KeyboardButton] = []
    for f in folders:
        row.append(KeyboardButton(text=f.name))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)

    row = []
    for q in quizzes:
        row.append(KeyboardButton(text=q.title))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)

    kb.append([KeyboardButton(text="رجوع")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


async def _return_main_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id
    if not is_in_user_mode(uid) and (uid in settings.admin_ids or await is_admin_user(uid)):
        from handlers.admin import admin_main_keyboard
        await message.answer("القائمة الرئيسية", reply_markup=await admin_main_keyboard(uid))
    else:
        await message.answer("القائمة الرئيسية", reply_markup=main_keyboard(uid))


async def _render_admin_folder(message: Message, folder_id: int | None) -> None:
    folders = await get_quiz_folders(folder_id)
    quizzes = await get_quizzes_in_folder(folder_id) if folder_id else []
    if folder_id:
        f = await get_quiz_folder(folder_id)
        name = f.name if f else "?"
        lines = [f"المجلد: {name}"]
        if quizzes:
            lines.append("\nالكويزات:")
            for q in quizzes:
                tag = "مع توقيع" if q.use_branding else "بدون توقيع"
                lines.append(f"  - {q.title} ({len(q.questions)} سؤال | {tag})")
        rename_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="تعديل اسم المجلد", callback_data=f"qfolder_ren:{folder_id}")]
        ])
        await message.answer("\n".join(lines), reply_markup=rename_kb, parse_mode=None)
        await message.answer("─" * 5, reply_markup=_quiz_admin_kb(folders, quizzes), parse_mode=None)
    else:
        await message.answer("نافذة الكويزات (إدارة):", reply_markup=_quiz_admin_kb(folders, []))


async def _render_student_folder(message: Message, folder_id: int | None) -> None:
    folders = await get_quiz_folders(folder_id)
    quizzes = await get_quizzes_in_folder(folder_id) if folder_id else []
    if folder_id:
        f = await get_quiz_folder(folder_id)
        title = f.name if f else "الكويزات"
        if not folders and not quizzes:
            title += "\n\nلا توجد كويزات في هذا المجلد حالياً."
        await message.answer(title, reply_markup=_quiz_student_kb(folders, quizzes), parse_mode=None)
    else:
        msg = "نَافِذَةُ الكُوِيزَات:\nاختر المجلد أو المادة:"
        if not folders:
            msg = "نَافِذَةُ الكُوِيزَات:\nلا توجد كويزات مضافة حالياً."
        await message.answer(msg, reply_markup=_quiz_student_kb(folders, []), parse_mode=None)


# ═══════════════════════════════════════════════════════════════
# 1. QUIZ SETTINGS (إعدادات الكويزات)
# ═══════════════════════════════════════════════════════════════

async def _settings_status_text(bot: Bot) -> str:
    uname = await _get_bot_username(bot)
    active = "يعمل" if is_quiz_active() else "متوقف"
    hidden = "مخفي عن الطلبة" if is_quiz_hidden() else "ظاهر للطلبة"
    mode = await get_quiz_delivery_mode()
    mode_lbl = "سؤال ورا سؤال (مع نتيجة)" if mode == "sequential" else "كل الأسئلة دفعة واحدة"
    protect = "مفعل (لا يمكن إعادة التوجيه)" if await get_quiz_protect_content() else "معطل"
    branding_on = "مفعل" if await get_quiz_branding_enabled() else "معطل"
    branding_txt = await get_quiz_branding_text(uname)
    bplace = _BRAND_PLACE_LABELS.get(await get_quiz_branding_place(), "داخل السؤال")
    timer = _fmt_timer(await get_quiz_default_timer())
    shuffle = "مفعل" if await get_quiz_default_shuffle() else "معطل"
    max_q = _fmt_max_q(await get_quiz_max_questions())
    student_cfg = "مسموح (يختار الخلط والمؤقت)" if await get_quiz_allow_student_config() else "مقفل على إعدادات الأدمن"
    return (
        "<b>إعدادات الكويزات (تحكم الأدمن):</b>\n\n"
        f"- الحالة: <b>{active}</b>\n"
        f"- زر القائمة: <b>{hidden}</b>\n"
        f"- وضع العرض: <b>{mode_lbl}</b>\n"
        f"- منع إعادة التوجيه: <b>{protect}</b>\n"
        f"- توقيع/هاشتاق البوت: <b>{branding_on}</b> ({bplace})\n"
        f"- نص التوقيع: <code>{html_mod.escape(branding_txt)}</code>\n"
        f"- المؤقت الافتراضي: <b>{timer}</b>\n"
        f"- الخلط العشوائي الافتراضي: <b>{shuffle}</b>\n"
        f"- حد الأسئلة بالمحاولة: <b>{max_q}</b>\n"
        f"- تحكم الطالب بالإعدادات: <b>{student_cfg}</b>"
    )


async def _can_manage_quizzes(user_id: int) -> bool:
    if is_in_user_mode(user_id):
        return False
    if user_id in settings.admin_ids:
        return True
    perms = await get_admin_permissions(user_id)
    return bool(perms and perms.get("is_admin") and perms.get("can_manage"))


@router.message(SuperAdminFilter(), F.text.in_(["إعدادات الكويزات", "📝 إعدادات الكويزات"]))
async def quiz_settings_entry(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.menu)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=build_quiz_settings_root_kb(),
    )


@router.message(QuizSettingsState.menu, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
async def quiz_settings_back(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("الإعدادات:", reply_markup=settings_keyboard())


@router.message(QuizSettingsState.menu, SuperAdminFilter(), F.text == "التشغيل والظهور")
async def quiz_settings_open_status(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.status_menu)
    await message.answer("التشغيل والظهور:", reply_markup=build_quiz_status_kb())


@router.message(QuizSettingsState.menu, SuperAdminFilter(), F.text == "الحماية والتوقيع")
async def quiz_settings_open_protection(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.protection_menu)
    await message.answer("الحماية والتوقيع:", reply_markup=await build_quiz_protection_kb())


@router.message(QuizSettingsState.menu, SuperAdminFilter(), F.text == "إعدادات الاختبار")
async def quiz_settings_open_exam(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.exam_menu)
    await message.answer("إعدادات الاختبار:", reply_markup=await build_quiz_exam_kb())


@router.message(QuizSettingsState.status_menu, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
@router.message(QuizSettingsState.protection_menu, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
@router.message(QuizSettingsState.exam_menu, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
async def quiz_settings_sub_back(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.menu)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=build_quiz_settings_root_kb(),
    )


@router.message(QuizSettingsState.status_menu, SuperAdminFilter(), F.text.in_(["تشغيل الكويزات", "إيقاف الكويزات"]))
async def quiz_settings_toggle_active(message: Message) -> None:
    await set_quiz_active(message.text == "تشغيل الكويزات")
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=build_quiz_status_kb(),
    )


@router.message(QuizSettingsState.status_menu, SuperAdminFilter(), F.text.in_(["إظهار زر الكويزات", "إخفاء زر الكويزات"]))
async def quiz_settings_toggle_hidden(message: Message) -> None:
    await set_quiz_hidden(message.text == "إخفاء زر الكويزات")
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=build_quiz_status_kb(),
    )


@router.message(QuizSettingsState.protection_menu, SuperAdminFilter(), F.text.startswith("منع التوجيه:"))
async def quiz_settings_toggle_protect(message: Message) -> None:
    cur = await get_quiz_protect_content()
    await set_quiz_protect_content(not cur)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_protection_kb(),
    )


@router.message(QuizSettingsState.protection_menu, SuperAdminFilter(), F.text.startswith("توقيع البوت:"))
async def quiz_settings_toggle_branding(message: Message) -> None:
    cur = await get_quiz_branding_enabled()
    await set_quiz_branding_enabled(not cur)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_protection_kb(),
    )


@router.message(QuizSettingsState.protection_menu, SuperAdminFilter(), F.text.startswith("مكان التوقيع:"))
async def quiz_settings_cycle_branding_place(message: Message) -> None:
    cur = await get_quiz_branding_place()
    idx = _BRAND_PLACE_CYCLE.index(cur) if cur in _BRAND_PLACE_CYCLE else 0
    await set_quiz_branding_place(_BRAND_PLACE_CYCLE[(idx + 1) % len(_BRAND_PLACE_CYCLE)])
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_protection_kb(),
    )


@router.message(QuizSettingsState.exam_menu, SuperAdminFilter(), F.text.startswith("المؤقت الافتراضي:"))
async def quiz_settings_edit_timer_prompt(message: Message, state: FSMContext) -> None:
    cur = await get_quiz_default_timer()
    await state.set_state(QuizSettingsState.editing_timer)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="بدون وقت")], [KeyboardButton(text="رجوع")]],
        resize_keyboard=True,
    )
    await message.answer(
        f"أرسل مدة المؤقت لكل سؤال بالثواني (أي رقم بين 5 و 600، مثل 20 أو 45 أو 120)، أو اضغط <b>بدون وقت</b>.\n\n"
        f"الحالي: <b>{_fmt_timer(cur)}</b>",
        reply_markup=kb,
    )


@router.message(QuizSettingsState.editing_timer, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
async def quiz_settings_edit_timer_cancel(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.exam_menu)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.editing_timer, SuperAdminFilter())
async def quiz_settings_edit_timer_save(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if txt in ("بدون وقت", "0"):
        val = 0
    elif txt.isdigit() and 5 <= int(txt) <= 600:
        val = int(txt)
    else:
        await message.answer("أرسل رقماً بين 5 و 600 ثانية (حد تليجرام الرسمي)، أو اضغط «بدون وقت»، أو «رجوع».")
        return
    await set_quiz_default_timer(val)
    _USER_PREFS.clear()
    await state.set_state(QuizSettingsState.exam_menu)
    await message.answer(
        f"تم ضبط المؤقت الافتراضي على: <b>{_fmt_timer(val)}</b>\n\n" + await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.exam_menu, SuperAdminFilter(), F.text.startswith("العرض:"))
async def quiz_settings_toggle_mode(message: Message) -> None:
    cur = await get_quiz_delivery_mode()
    await set_quiz_delivery_mode("batch" if cur == "sequential" else "sequential")
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.exam_menu, SuperAdminFilter(), F.text.startswith("الخلط الافتراضي:"))
async def quiz_settings_toggle_default_shuffle(message: Message) -> None:
    cur = await get_quiz_default_shuffle()
    await set_quiz_default_shuffle(not cur)
    _USER_PREFS.clear()
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.exam_menu, SuperAdminFilter(), F.text.startswith("حد الأسئلة:"))
async def quiz_settings_edit_max_q_prompt(message: Message, state: FSMContext) -> None:
    cur = await get_quiz_max_questions()
    await state.set_state(QuizSettingsState.editing_max_q)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="الكل")], [KeyboardButton(text="رجوع")]],
        resize_keyboard=True,
    )
    await message.answer(
        f"أرسل الحد الأقصى لعدد الأسئلة في كل محاولة (أي رقم مثل 10 أو 25)، أو اضغط <b>الكل</b> لعرض جميع الأسئلة.\n\n"
        f"الحالي: <b>{_fmt_max_q(cur)}</b>",
        reply_markup=kb,
    )


@router.message(QuizSettingsState.editing_max_q, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
async def quiz_settings_edit_max_q_cancel(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.exam_menu)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.editing_max_q, SuperAdminFilter())
async def quiz_settings_edit_max_q_save(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if txt == "الكل" or txt == "0":
        val = 0
    elif txt.isdigit() and int(txt) > 0:
        val = int(txt)
    else:
        await message.answer("أرسل رقماً صحيحاً (مثل 10 أو 25)، أو اضغط «الكل»، أو «رجوع».")
        return
    await set_quiz_max_questions(val)
    await state.set_state(QuizSettingsState.exam_menu)
    await message.answer(
        f"تم ضبط حد الأسئلة على: <b>{_fmt_max_q(val)}</b>\n\n" + await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.exam_menu, SuperAdminFilter(), F.text.startswith("تحكم الطالب:"))
async def quiz_settings_toggle_student_cfg(message: Message) -> None:
    cur = await get_quiz_allow_student_config()
    await set_quiz_allow_student_config(not cur)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_exam_kb(),
    )


@router.message(QuizSettingsState.protection_menu, SuperAdminFilter(), F.text == "تعديل نص التوقيع")
async def quiz_settings_edit_branding_prompt(message: Message, state: FSMContext) -> None:
    uname = await _get_bot_username(message.bot)
    cur = await get_quiz_branding_text(uname)
    await state.set_state(QuizSettingsState.editing_branding)
    await message.answer(
        f"أرسل نص التوقيع/الهاشتاق الجديد الذي سيُضاف داخل الأسئلة:\n\n"
        f"الحالي: <code>{html_mod.escape(cur)}</code>\n"
        f"مثال: <code>#نافذة | @{uname or 'YourBot'}</code>\n\n"
        "(أو اضغط رجوع للإلغاء)",
        reply_markup=_back_kb(),
    )


@router.message(QuizSettingsState.editing_branding, SuperAdminFilter(), F.text.in_(_BACK_TEXTS))
async def quiz_settings_edit_branding_cancel(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizSettingsState.protection_menu)
    await message.answer(
        await _settings_status_text(message.bot),
        reply_markup=await build_quiz_protection_kb(),
    )


@router.message(QuizSettingsState.editing_branding, SuperAdminFilter())
async def quiz_settings_edit_branding_save(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if not txt or len(txt) > 80:
        await message.answer("النص يجب أن يكون بين 1 و 80 حرفاً.")
        return
    await set_quiz_branding_text(txt)
    await state.set_state(QuizSettingsState.protection_menu)
    await message.answer(
        "تم تحديث نص التوقيع.\n\n" + await _settings_status_text(message.bot),
        reply_markup=await build_quiz_protection_kb(),
    )


# ═══════════════════════════════════════════════════════════════
# 2. ADMIN QUIZ TREE & JSON IMPORT (with merged prompt button)
# ═══════════════════════════════════════════════════════════════

@router.message(PermissionFilter("can_manage"), F.text.in_(["نَافِذَةُ الكُوِيزَات", "📝 نَافِذَةُ الكُوِيزَات"]))
async def quiz_admin_entry(message: Message, state: FSMContext) -> None:
    await state.set_state(QuizAdminState.browsing)
    await state.update_data(folder_id=None)
    await _render_admin_folder(message, None)


@router.callback_query(F.data == "quiz_show_prompt")
async def quiz_show_prompt_callback(callback: CallbackQuery) -> None:
    if not await _can_manage_quizzes(callback.from_user.id):
        await callback.answer("غير مصرح.", show_alert=True)
        return
    prompt_text = get_ready_prompt()
    await callback.message.answer(
        "انسخ البرومبت التالي وأعطه لأي نموذج AI مع ملف الشيت:\n\n"
        f"<code>{html_mod.escape(prompt_text)}</code>"
    )
    await callback.answer()


@router.message(QuizAdminState.browsing, PermissionFilter("can_manage"), F.text == "إضافة مجلد")
async def quiz_admin_add_folder_prompt(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.update_data(parent_id=data.get("folder_id"))
    await state.set_state(QuizAdminState.add_folder)
    await message.answer("أرسل اسم مجلد الكويزات الجديد:", reply_markup=_back_kb())


@router.message(QuizAdminState.add_folder, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_admin_add_folder_cancel(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    pid = data.get("parent_id")
    await state.set_state(QuizAdminState.browsing)
    await state.update_data(folder_id=pid)
    await _render_admin_folder(message, pid)


@router.message(QuizAdminState.add_folder, PermissionFilter("can_manage"))
async def quiz_admin_add_folder_save(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("أرسل اسماً صالحاً للمجلد.")
        return
    data = await state.get_data()
    pid = data.get("parent_id")
    await add_quiz_folder(name=name, parent_id=pid)
    await save_admin_action(message.from_user.id, message.from_user.full_name or "", "add_quiz_folder", f"مجلد كويز: {name}")
    await message.answer(f"تم إضافة المجلد: {name}", parse_mode=None)
    await state.set_state(QuizAdminState.browsing)
    await state.update_data(folder_id=pid)
    await _render_admin_folder(message, pid)


@router.message(QuizAdminState.browsing, PermissionFilter("can_manage"), F.text == "إضافة كويز")
async def quiz_admin_import_prompt(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    if not fid:
        await message.answer("ادخل مجلداً أولاً (أو أنشئ مجلداً للمادة) ثم أضف الكويز داخله.")
        return
    await state.update_data(custom_quiz_title=None)
    await state.set_state(QuizAdminState.waiting_title)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="تخطي")], [KeyboardButton(text="رجوع")]],
        resize_keyboard=True,
    )
    await message.answer(
        "أرسل عنوان الكويز الجديد، أو اضغط <b>تخطي</b> لاستخدام العنوان (title) الموجود داخل ملف الـ JSON:",
        reply_markup=kb,
    )


@router.message(QuizAdminState.waiting_title, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_admin_title_cancel(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


@router.message(QuizAdminState.waiting_title, PermissionFilter("can_manage"))
async def quiz_admin_title_receive(message: Message, state: FSMContext) -> None:
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("أرسل عنواناً صالحاً أو اضغط تخطي.")
        return
    custom_title = None if txt == "تخطي" else txt
    await state.update_data(custom_quiz_title=custom_title)
    await state.set_state(QuizAdminState.waiting_json)
    prompt_text = get_ready_prompt()
    title_note = (
        f"العنوان المختار: <b>{html_mod.escape(custom_title)}</b>\n\n"
        if custom_title
        else "سيتم استخدام العنوان (title) الموجود داخل ملف الـ JSON.\n\n"
    )
    await message.answer(
        "<b>إضافة كويز عبر JSON</b>\n\n"
        f"{title_note}"
        "<b>طريقة الاستخدام:</b>\n"
        "1. انسخ البرومبت الموجود بالأسفل.\n"
        "2. أعطه لأي نموذج AI خارجي (مثل ChatGPT أو Gemini أو Claude) مع ملف الشيت أو المحاضرة.\n"
        "3. انسخ كود الـ JSON الناتج والصقه هنا مباشرة، أو أرسله كملف <code>.json</code>.\n"
        "4. سيعرض لك البوت معاينة قبل الحفظ مع خيار إضافة توقيع البوت أو بدون.",
        reply_markup=_back_kb(),
    )
    await message.answer(
        "<b>البرومبت الجاهز (اضغط للنسخ):</b>\n\n"
        f"<code>{html_mod.escape(prompt_text)}</code>"
    )


@router.message(QuizAdminState.waiting_json, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_admin_import_cancel(message: Message, state: FSMContext) -> None:
    buf = _JSON_BUFFERS.pop(message.from_user.id, None)
    if buf and buf.get("task") and not buf["task"].done():
        buf["task"].cancel()
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


async def _process_quiz_json_payload(message: Message, state: FSMContext, raw_text: str) -> None:
    parsed_quizzes, warnings, err = parse_quiz_json(raw_text)
    if err:
        await message.answer(
            f"<b>خطأ في ملف JSON:</b>\n{html_mod.escape(err)}\n\n"
            "أصلح الخطأ وأرسله مجدداً (أو أرسله كملف <code>.json</code>، أو اضغط رجوع)."
        )
        return

    data = await state.get_data()
    custom_title = data.get("custom_quiz_title")
    if custom_title:
        if len(parsed_quizzes) == 1:
            parsed_quizzes[0]["title"] = custom_title
        else:
            for idx, qz in enumerate(parsed_quizzes, 1):
                qz["title"] = f"{custom_title} ({idx})"

    total_qs = sum(len(qz["questions"]) for qz in parsed_quizzes)
    await state.update_data(pending_quizzes=parsed_quizzes)

    uname = await _get_bot_username(message.bot)
    branding_txt = await get_quiz_branding_text(uname)

    preview_lines = [
        "<b>معاينة قبل الحفظ:</b>\n",
        f"- عدد الكويزات: <b>{len(parsed_quizzes)}</b>",
        f"- إجمالي الأسئلة: <b>{total_qs}</b>",
    ]
    for i, qz in enumerate(parsed_quizzes[:5], 1):
        preview_lines.append(f"  {i}. {html_mod.escape(qz['title'])} ({len(qz['questions'])} سؤال)")
    if len(parsed_quizzes) > 5:
        preview_lines.append(f"  … و {len(parsed_quizzes) - 5} كويزات أخرى.")

    first_q = parsed_quizzes[0]["questions"][0]
    first_q_txt = first_q.get("q_display") or first_q["q"]
    code_qs = sum(1 for qz in parsed_quizzes for qq in qz["questions"] if qq.get("code"))
    if code_qs:
        preview_lines.append(f"- أسئلة تحتوي على كود برمجي: <b>{code_qs}</b>")
    preview_lines.append("\n<b>عينة (السؤال الأول):</b>")
    preview_lines.append(html_mod.escape(first_q_txt))
    if first_q.get("code"):
        preview_lines.append(format_code_block_html(first_q["code"], first_q.get("lang"), 1, len(parsed_quizzes[0]["questions"])))
    for idx, opt in enumerate(first_q["options"]):
        mark = "[صحيح]" if idx == first_q["answer"] else "-"
        preview_lines.append(f"  {mark} {html_mod.escape(opt)}")
    if first_q.get("explanation"):
        preview_lines.append(f"الشرح: {html_mod.escape(first_q['explanation'])}")

    preview_lines.append(f"\nنص التوقيع عند التفعيل: <code>{html_mod.escape(branding_txt)}</code>")

    if warnings:
        preview_lines.append(f"\n<b>تنبيهات ({len(warnings)}):</b>")
        for w in warnings[:4]:
            preview_lines.append(f"  - {html_mod.escape(w)}")
        if len(warnings) > 4:
            preview_lines.append(f"  - … و {len(warnings) - 4} تنبيهات أخرى.")

    builder = InlineKeyboardBuilder()
    builder.button(text="حفظ مع توقيع/هاشتاق البوت", callback_data="quiz_save:brand")
    builder.button(text="حفظ بدون توقيع", callback_data="quiz_save:plain")
    builder.button(text="إلغاء", callback_data="quiz_save:cancel")
    builder.adjust(1)

    await message.answer("\n".join(preview_lines), reply_markup=builder.as_markup())


@router.message(QuizAdminState.waiting_json, PermissionFilter("can_manage"))
async def quiz_admin_import_receive(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id

    if message.document:
        old = _JSON_BUFFERS.pop(uid, None)
        if old and old.get("task") and not old["task"].done():
            old["task"].cancel()
        doc = message.document
        if doc.file_size and doc.file_size > 2 * 1024 * 1024:
            await message.answer("حجم الملف كبير جداً (الحد الأقصى 2MB).")
            return
        buf = io.BytesIO()
        try:
            await message.bot.download(doc, destination=buf)
            raw_text = buf.getvalue().decode("utf-8-sig", errors="replace")
        except Exception as e:
            logger.exception("Failed to download JSON document: %s", e)
            await message.answer("تعذر قراءة الملف. تأكد أنه ملف نصي/JSON صالح.")
            return
        await _process_quiz_json_payload(message, state, raw_text)
        return

    if not message.text:
        await message.answer("أرسل ملف .json أو نص JSON مباشرة.")
        return

    if uid not in _JSON_BUFFERS:
        _, _, quick_err = parse_quiz_json(message.text)
        if quick_err is None:
            await _process_quiz_json_payload(message, state, message.text)
            return

    entry = _JSON_BUFFERS.get(uid)
    if entry is None:
        entry = {"chunks": [], "task": None, "last_msg": message, "state": state}
        _JSON_BUFFERS[uid] = entry

    entry["chunks"].append(message.text)
    entry["last_msg"] = message
    entry["state"] = state

    if entry["task"] and not entry["task"].done():
        entry["task"].cancel()

    combined_now = "".join(entry["chunks"])
    _, _, comb_err = parse_quiz_json(combined_now)
    if comb_err is None:
        _JSON_BUFFERS.pop(uid, None)
        await _process_quiz_json_payload(message, state, combined_now)
        return

    async def _flush_buffer() -> None:
        try:
            await asyncio.sleep(1.5)
            cur = _JSON_BUFFERS.pop(uid, None)
            if not cur:
                return
            combined = "".join(cur["chunks"])
            await _process_quiz_json_payload(cur["last_msg"], cur["state"], combined)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Quiz JSON buffer flush error: %s", exc)

    entry["task"] = asyncio.create_task(_flush_buffer())


@router.callback_query(F.data.startswith("quiz_save:"))
async def quiz_admin_save_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _can_manage_quizzes(callback.from_user.id):
        await callback.answer("غير مصرح.", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    data = await state.get_data()
    fid = data.get("folder_id")
    pending = data.get("pending_quizzes")

    if action == "cancel":
        await state.update_data(pending_quizzes=None)
        await state.set_state(QuizAdminState.browsing)
        await callback.message.edit_text("تم إلغاء الاستيراد.")
        await _render_admin_folder(callback.message, fid)
        await callback.answer()
        return

    if not pending or not fid:
        await callback.answer("انتهت جلسة المعاينة، أرسل الملف مجدداً.", show_alert=True)
        return

    # Answer callback immediately so button never lags
    await callback.answer("جاري الحفظ...")

    use_branding = (action == "brand")
    saved_names = []
    total_qs = 0
    for qz in pending:
        await create_quiz_with_questions(
            folder_id=fid,
            title=qz["title"],
            questions=qz["questions"],
            use_branding=use_branding,
            created_by=callback.from_user.id,
        )
        saved_names.append(qz["title"])
        total_qs += len(qz["questions"])

    asyncio.create_task(
        save_admin_action(
            callback.from_user.id,
            callback.from_user.full_name or "",
            "add_quiz",
            f"كويز: {', '.join(saved_names)} ({total_qs} سؤال)",
        )
    )
    await state.update_data(pending_quizzes=None)
    await state.set_state(QuizAdminState.browsing)

    brand_label = "مع توقيع/هاشتاق البوت" if use_branding else "بدون توقيع"
    await callback.message.edit_text(
        f"<b>تم حفظ {len(saved_names)} كويز ({total_qs} سؤال) بنجاح.</b>\n"
        f"التوقيع: {brand_label}",
    )
    await _render_admin_folder(callback.message, fid)


# ─── Delete folder or quiz ───

@router.message(QuizAdminState.browsing, PermissionFilter("can_manage"), F.text == "حذف")
async def quiz_admin_delete_prompt(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    folders = await get_quiz_folders(fid)
    quizzes = await get_quizzes_in_folder(fid) if fid else []
    if not folders and not quizzes:
        await message.answer("لا يوجد شيء لحذفه هنا.")
        return

    kb = []
    for f in folders:
        kb.append([KeyboardButton(text=f"حذف مجلد: {f.name}")])
    for q in quizzes:
        kb.append([KeyboardButton(text=f"حذف كويز: {q.title}")])
    kb.append([KeyboardButton(text="رجوع")])

    await state.set_state(QuizAdminState.deleting)
    await message.answer(
        "اختر المجلد أو الكويز الذي تريد حذفه:",
        reply_markup=ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True),
    )


@router.message(QuizAdminState.deleting, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_admin_delete_cancel(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


@router.message(QuizAdminState.deleting, PermissionFilter("can_manage"))
async def quiz_admin_delete_execute(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    fid = (await state.get_data()).get("folder_id")
    if text.startswith("حذف مجلد: "):
        target = text[len("حذف مجلد: "):].strip()
        folders = await get_quiz_folders(fid)
        match = next((f for f in folders if f.name == target), None)
        if match:
            await remove_quiz_folder(match.id)
            await save_admin_action(message.from_user.id, message.from_user.full_name or "", "del_quiz_folder", f"حذف مجلد: {target}")
            await message.answer(f"تم حذف المجلد: {target}", parse_mode=None)
        else:
            await message.answer("المجلد غير موجود.")
    elif text.startswith("حذف كويز: "):
        target = text[len("حذف كويز: "):].strip()
        quizzes = await get_quizzes_in_folder(fid) if fid else []
        match = next((q for q in quizzes if q.title == target), None)
        if match:
            await remove_quiz(match.id)
            await save_admin_action(message.from_user.id, message.from_user.full_name or "", "del_quiz", f"حذف كويز: {target}")
            await message.answer(f"تم حذف الكويز: {target}", parse_mode=None)
        else:
            await message.answer("الكويز غير موجود.")
    else:
        await message.answer("اختر من الأزرار أو اضغط رجوع.")
        return

    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


# ─── Rename folder / quiz ───

@router.callback_query(F.data.startswith("qfolder_ren:"))
async def quiz_folder_rename_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _can_manage_quizzes(callback.from_user.id):
        await callback.answer("غير مصرح.", show_alert=True)
        return
    fid = int(callback.data.split(":", 1)[1])
    await state.update_data(renaming_folder_id=fid)
    await state.set_state(QuizAdminState.rename_folder)
    await callback.message.answer("أرسل الاسم الجديد للمجلد:", reply_markup=_back_kb())
    await callback.answer()


@router.message(QuizAdminState.rename_folder, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_folder_rename_cancel(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


@router.message(QuizAdminState.rename_folder, PermissionFilter("can_manage"))
async def quiz_folder_rename_save(message: Message, state: FSMContext) -> None:
    new_name = (message.text or "").strip()
    data = await state.get_data()
    rfid = data.get("renaming_folder_id")
    if new_name and rfid:
        await rename_quiz_folder(rfid, new_name)
        await message.answer(f"تم تغيير اسم المجلد إلى: {new_name}", parse_mode=None)
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, data.get("folder_id"))


# ─── Admin browsing & back ───

@router.message(QuizAdminState.browsing, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_admin_back(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    if fid:
        f = await get_quiz_folder(fid)
        pid = f.parent_id if f else None
        await state.update_data(folder_id=pid)
        await _render_admin_folder(message, pid)
        return
    await _return_main_menu(message, state)


async def _send_admin_quiz_card(target_msg: Message, quiz_id: int, edit: bool = False) -> None:
    quiz = await get_quiz_with_questions(quiz_id)
    if not quiz:
        if edit:
            await target_msg.edit_text("الكويز غير موجود.")
        else:
            await target_msg.answer("الكويز غير موجود.")
        return

    brand_txt = "مع توقيع/هاشتاق البوت" if quiz.use_branding else "بدون توقيع"

    text = (
        f"<b>{html_mod.escape(quiz.title)}</b>\n"
        f"{'─' * 16}\n"
        f"- عدد الأسئلة: <b>{len(quiz.questions)}</b>\n"
        f"- التوقيع داخل السؤال: {brand_txt}"
    )
    builder = InlineKeyboardBuilder()
    builder.button(text="تجربة الكويز", callback_data=f"qadm:try:{quiz.id}")
    builder.button(text="نشر في القناة", callback_data=f"qadm:pub:{quiz.id}")
    builder.button(text="تبديل التوقيع (مع/بدون)", callback_data=f"qadm:brand:{quiz.id}")
    builder.button(text="تغيير الاسم", callback_data=f"qadm:ren:{quiz.id}")
    builder.button(text="حذف الكويز", callback_data=f"qadm:del:{quiz.id}")
    builder.adjust(2, 1, 2)

    if edit:
        await target_msg.edit_text(text, reply_markup=builder.as_markup())
    else:
        await target_msg.answer(text, reply_markup=builder.as_markup())


@router.message(QuizAdminState.browsing, PermissionFilter("can_manage"))
async def quiz_admin_navigate(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    fid = (await state.get_data()).get("folder_id")

    if text == "/start":
        await _return_main_menu(message, state)
        return

    folders = await get_quiz_folders(fid)
    quizzes = await get_quizzes_in_folder(fid) if fid else []

    f_match = next((f for f in folders if f.name == text), None)
    if f_match:
        await state.update_data(folder_id=f_match.id)
        await _render_admin_folder(message, f_match.id)
        return

    q_match = next((q for q in quizzes if q.title == text), None)
    if q_match:
        await _send_admin_quiz_card(message, q_match.id)
        return

    await message.answer("خيار غير معروف، اختر من الأزرار:", reply_markup=_quiz_admin_kb(folders, quizzes))


# ─── Admin Quiz Card Callbacks ───

@router.callback_query(F.data.startswith("qadm:"))
async def quiz_admin_card_action(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _can_manage_quizzes(callback.from_user.id):
        await callback.answer("غير مصرح.", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1]
    quiz_id = int(parts[2])

    if action == "brand":
        new_state = await toggle_quiz_branding(quiz_id)
        await _send_admin_quiz_card(callback.message, quiz_id, edit=True)
        await callback.answer("تم التبديل إلى: " + ("مع توقيع" if new_state else "بدون توقيع"))
        return

    if action == "try":
        await callback.answer()
        await _show_student_quiz_card(callback.message, quiz_id, callback.from_user.id)
        return

    if action == "ren":
        await state.update_data(renaming_quiz_id=quiz_id)
        await state.set_state(QuizAdminState.rename_quiz)
        await callback.message.answer("أرسل الاسم الجديد للكويز:", reply_markup=_back_kb())
        await callback.answer()
        return

    if action == "del":
        await remove_quiz(quiz_id)
        await callback.message.edit_text("تم حذف الكويز بنجاح.")
        fid = (await state.get_data()).get("folder_id")
        if fid is not None:
            await _render_admin_folder(callback.message, fid)
        await callback.answer("تم الحذف")
        return

    if action == "pub":
        channels = await get_all_publish_channels()
        news_ch = await get_news_channel_id()
        builder = InlineKeyboardBuilder()
        seen = set()
        if news_ch:
            seen.add(str(news_ch))
            builder.button(text=f"قناة الأخبار ({news_ch})", callback_data=f"qpub:{quiz_id}:{news_ch}")
        for ch in channels:
            cid = str(ch.chat_id)
            if cid in seen:
                continue
            seen.add(cid)
            label = ch.title or cid
            builder.button(text=label, callback_data=f"qpub:{quiz_id}:{cid}")
        builder.button(text="إدخال معرف قناة يدوياً", callback_data=f"qpub_custom:{quiz_id}")
        builder.button(text="إلغاء", callback_data="qpub_cancel")
        builder.adjust(1)
        await callback.message.answer("اختر القناة التي تريد نشر الكويز فيها:", reply_markup=builder.as_markup())
        await callback.answer()
        return


@router.message(QuizAdminState.rename_quiz, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_rename_cancel(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


@router.message(QuizAdminState.rename_quiz, PermissionFilter("can_manage"))
async def quiz_rename_save(message: Message, state: FSMContext) -> None:
    new_title = (message.text or "").strip()
    data = await state.get_data()
    qid = data.get("renaming_quiz_id")
    if new_title and qid:
        await rename_quiz(qid, new_title)
        await message.answer(f"تم تغيير اسم الكويز إلى: {new_title}", parse_mode=None)
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, data.get("folder_id"))


# ─── Publish Quiz to Channel ───

async def _publish_quiz_to_channel(bot: Bot, quiz_id: int, target_chat: str | int) -> tuple[bool, str]:
    quiz = await get_quiz_with_questions(quiz_id)
    if not quiz or not quiz.questions:
        return False, "الكويز غير موجود أو فارغ."

    global_brand = await get_quiz_branding_enabled()
    uname = await _get_bot_username(bot)
    branding = await get_quiz_branding_text(uname) if (quiz.use_branding and global_brand) else None
    bplace = await get_quiz_branding_place()
    q_brand = branding if bplace in ("question", "both") else None
    e_brand = branding if bplace in ("explanation", "both") else None
    protect = await get_quiz_protect_content()
    questions = prepare_quiz_questions(quiz.questions, shuffle=False)

    chat_target: int | str = target_chat
    if isinstance(chat_target, str):
        s = chat_target.strip()
        if s.lstrip("-").isdigit():
            chat_target = int(s)
        elif not s.startswith("@"):
            chat_target = f"@{s}"

    try:
        header = f"<b>{html_mod.escape(quiz.title)}</b>\nعدد الأسئلة: {len(questions)}"
        if branding:
            header += f"\n\n{html_mod.escape(branding)}"
        await bot.send_message(chat_id=chat_target, text=header, protect_content=protect)

        sent_count = 0
        for idx, q in enumerate(questions):
            try:
                if q.get("code"):
                    await _safe_send_html_msg(
                        bot,
                        chat_target,
                        format_code_block_html(q["code"], q.get("lang"), idx + 1, len(questions)),
                        protect_content=protect,
                    )
                    await asyncio.sleep(0.25)
                await _safe_send_poll(
                    bot,
                    chat_id=chat_target,
                    question=format_poll_question(q["q"], idx + 1, len(questions), q_brand),
                    options=q["options"],
                    correct_option_id=q["answer"],
                    explanation=format_poll_explanation(q["explanation"], e_brand),
                    is_anonymous=True,
                    protect_content=protect,
                )
                sent_count += 1
                await asyncio.sleep(0.65 if idx < 18 else 1.1)
            except TelegramForbiddenError:
                raise
            except Exception as q_exc:
                logger.exception("Channel publish skipped question %d of quiz %s: %s", idx + 1, quiz_id, q_exc)
                continue
        return True, f"تم نشر {sent_count} من أصل {len(questions)} سؤال في القناة بنجاح."
    except Exception as e:
        logger.exception("Failed publishing quiz %s to %s: %s", quiz_id, target_chat, e)
        return False, f"فشل النشر في القناة:\n{e}"


@router.callback_query(PermissionFilter("can_manage"), F.data == "qpub_cancel")
async def quiz_pub_cancel(callback: CallbackQuery) -> None:
    await callback.message.edit_text("تم إلغاء النشر.")
    await callback.answer()


@router.callback_query(F.data.startswith("qpub:"))
async def quiz_pub_execute(callback: CallbackQuery) -> None:
    if not await _can_manage_quizzes(callback.from_user.id):
        await callback.answer("غير مصرح.", show_alert=True)
        return
    _, qid_str, channel_id = callback.data.split(":", 2)
    await callback.message.edit_text("جاري نشر الكويز في القناة في الخلفية...")
    await callback.answer()

    async def _bg_pub() -> None:
        _, msg = await _publish_quiz_to_channel(callback.bot, int(qid_str), channel_id)
        try:
            await callback.message.edit_text(html_mod.escape(msg))
        except Exception:
            await callback.bot.send_message(callback.from_user.id, html_mod.escape(msg))

    asyncio.create_task(_bg_pub())


@router.callback_query(F.data.startswith("qpub_custom:"))
async def quiz_pub_custom_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _can_manage_quizzes(callback.from_user.id):
        await callback.answer("غير مصرح.", show_alert=True)
        return
    qid = int(callback.data.split(":", 1)[1])
    await state.update_data(pub_quiz_id=qid)
    await state.set_state(QuizAdminState.publish_custom_channel)
    await callback.message.answer(
        "أرسل معرف القناة (مثل <code>@channel_name</code> أو رقم الـ ID مثل <code>-100...</code>):\n"
        "(تأكد أن البوت مشرف في القناة)",
        reply_markup=_back_kb(),
    )
    await callback.answer()


@router.message(QuizAdminState.publish_custom_channel, PermissionFilter("can_manage"), F.text.in_(_BACK_TEXTS))
async def quiz_pub_custom_cancel(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, fid)


@router.message(QuizAdminState.publish_custom_channel, PermissionFilter("can_manage"))
async def quiz_pub_custom_send(message: Message, state: FSMContext) -> None:
    target = (message.text or "").strip()
    data = await state.get_data()
    qid = data.get("pub_quiz_id")
    if not target or not qid:
        await message.answer("أرسل معرف قناة صالح.")
        return
    status_msg = await message.answer("جاري نشر الكويز في القناة في الخلفية...")
    await state.set_state(QuizAdminState.browsing)
    await _render_admin_folder(message, data.get("folder_id"))

    async def _bg_custom_pub() -> None:
        _, msg = await _publish_quiz_to_channel(message.bot, qid, target)
        try:
            await status_msg.edit_text(html_mod.escape(msg))
        except Exception:
            await message.answer(html_mod.escape(msg))

    asyncio.create_task(_bg_custom_pub())


# ═══════════════════════════════════════════════════════════════
# 3. STUDENT QUIZ BROWSING & POLL RUNNER
# ═══════════════════════════════════════════════════════════════

@router.message(F.text == "نَافِذَةُ الكُوِيزَات")
async def quiz_student_entry(message: Message, state: FSMContext) -> None:
    if not is_quiz_active():
        await message.answer("نافذة الكويزات غير متاحة حالياً.", reply_markup=main_keyboard())
        return
    await state.set_state(QuizStudentState.browsing)
    await state.update_data(folder_id=None)
    await _render_student_folder(message, None)


@router.message(F.text == "تخطي السؤال")
async def quiz_student_skip_btn(message: Message) -> None:
    user_id = message.from_user.id
    sess = _ACTIVE_SESSIONS.get(user_id)
    if not sess:
        await message.answer("لا يوجد اختبار نشط حالياً.")
        return
    lock: asyncio.Lock = sess["lock"]
    async with lock:
        task = sess.get("timeout_task")
        if task and not task.done():
            task.cancel()
        sess["timeout_task"] = None
        pid = sess.get("current_poll_id")
        if pid:
            _POLL_TO_USER.pop(pid, None)
        sess["current_poll_id"] = None
        sess["skipped"] += 1
        sess["index"] += 1
    await _send_next_poll(message.bot, user_id)


@router.message(F.text == "إيقاف الاختبار")
async def quiz_student_stop_btn(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id
    sess = _ACTIVE_SESSIONS.get(user_id)
    if sess:
        done = sess["index"]
        score = sess["score"]
        _cleanup_session(user_id)
        await message.answer(f"تم إيقاف الاختبار. أجبت على {done} سؤال (صحيح: {score}).")
    elif _cleanup_session(user_id):
        await message.answer("تم إيقاف إرسال أسئلة الاختبار.")
    else:
        await message.answer("لا يوجد اختبار نشط حالياً.")

    data = await state.get_data()
    fid = data.get("folder_id")
    if not is_in_user_mode(user_id) and (user_id in settings.admin_ids or await is_admin_user(user_id)):
        await state.set_state(QuizAdminState.browsing)
        await _render_admin_folder(message, fid)
    else:
        await state.set_state(QuizStudentState.browsing)
        await _render_student_folder(message, fid)


@router.message(QuizStudentState.browsing, F.text.in_(_BACK_TEXTS))
async def quiz_student_back(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    if fid:
        f = await get_quiz_folder(fid)
        pid = f.parent_id if f else None
        await state.update_data(folder_id=pid)
        await _render_student_folder(message, pid)
        return
    await _return_main_menu(message, state)


async def _get_user_run_prefs(user_id: int) -> dict[str, Any]:
    if user_id not in _USER_PREFS:
        default_t = await get_quiz_default_timer()
        default_shuf = await get_quiz_default_shuffle()
        _USER_PREFS[user_id] = {"shuffle": default_shuf, "timer": default_t}
    return _USER_PREFS[user_id]


async def _show_student_quiz_card(target_msg: Message, quiz_id: int, user_id: int, edit: bool = False) -> None:
    quiz = await get_quiz_with_questions(quiz_id)
    if not quiz or not quiz.questions:
        txt = "هذا الكويز غير متاح حالياً."
        if edit:
            await target_msg.edit_text(txt)
        else:
            await target_msg.answer(txt)
        return

    allow_cfg = await get_quiz_allow_student_config()
    mode = await get_quiz_delivery_mode()
    max_q = await get_quiz_max_questions()
    total_avail = len(quiz.questions)
    effective_total = min(total_avail, max_q) if max_q > 0 else total_avail

    if allow_cfg:
        prefs = await _get_user_run_prefs(user_id)
        shuffle = prefs["shuffle"]
        timer = prefs["timer"]
    else:
        shuffle = await get_quiz_default_shuffle()
        timer = await get_quiz_default_timer()

    shuffle_label = "عشوائي (الأسئلة + الخيارات)" if shuffle else "بالترتيب"
    timer_label = _fmt_timer(timer)
    mode_hint = (
        "اضغط ابدأ الكويز وسينزل كل سؤال تلقائياً بعد إجابتك مع التصحيح والنتيجة النهائية."
        if mode == "sequential"
        else "اضغط ابدأ الكويز وستنزل لك جميع الأسئلة مباشرة لتتدرب عليها."
    )
    count_str = f"{effective_total} (من أصل {total_avail})" if max_q > 0 and max_q < total_avail else str(total_avail)

    text = (
        f"<b>{html_mod.escape(quiz.title)}</b>\n"
        f"{'─' * 16}\n"
        f"عدد الأسئلة: <b>{count_str}</b>\n\n"
        f"- الترتيب: <b>{shuffle_label}</b>\n"
        f"- المؤقت لكل سؤال: <b>{timer_label}</b>\n\n"
        f"{mode_hint}"
    )
    builder = InlineKeyboardBuilder()
    if allow_cfg:
        builder.button(text="تبديل الترتيب", callback_data=f"qrun:shuf:{quiz_id}")
        if mode == "sequential":
            builder.button(text=f"المؤقت: {timer_label}", callback_data=f"qrun:timer:{quiz_id}")
        builder.button(text="ابدأ الكويز الآن", callback_data=f"qrun:start:{quiz_id}")
        builder.adjust(2, 1) if mode == "sequential" else builder.adjust(1)
    else:
        builder.button(text="ابدأ الكويز الآن", callback_data=f"qrun:start:{quiz_id}")
        builder.adjust(1)

    if edit:
        await target_msg.edit_text(text, reply_markup=builder.as_markup())
    else:
        await target_msg.answer(text, reply_markup=builder.as_markup())


@router.message(QuizStudentState.browsing)
async def quiz_student_navigate(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if text == "/start":
        await _return_main_menu(message, state)
        return

    if text in ("نَافِذَة التَّوَاصُل", "نَافِذَةُ المَوَادَ", "نَافِذَة الـ AI"):
        await state.clear()
        if text == "نَافِذَة الـ AI":
            from handlers.ai import ai_user_start
            await ai_user_start(message, state)
            return
        if text == "نَافِذَةُ المَوَادَ":
            from handlers.materials import student_entry
            await student_entry(message, state)
            return
        from handlers.messages import contact_prompt
        await contact_prompt(message, state)
        return

    fid = (await state.get_data()).get("folder_id")
    folders = await get_quiz_folders(fid)
    quizzes = await get_quizzes_in_folder(fid) if fid else []

    f_match = next((f for f in folders if f.name == text), None)
    if f_match:
        await state.update_data(folder_id=f_match.id)
        await _render_student_folder(message, f_match.id)
        return

    q_match = next((q for q in quizzes if q.title == text), None)
    if q_match:
        await _show_student_quiz_card(message, q_match.id, message.from_user.id)
        return

    await message.answer("اختر من الأزرار أدناه:", reply_markup=_quiz_student_kb(folders, quizzes))


# ─── Sequential / Batch Poll Runner ───

async def _send_next_poll(bot: Bot, user_id: int) -> None:
    sess = _ACTIVE_SESSIONS.get(user_id)
    if not sess:
        return

    lock: asyncio.Lock = sess["lock"]
    async with lock:
        if user_id not in _ACTIVE_SESSIONS:
            return
        idx = sess["index"]
        questions = sess["questions"]
        total = len(questions)

        if idx >= total:
            pass
        else:
            q = questions[idx]
            timer = sess["timer"]
            q_brand = sess["q_brand"]
            e_brand = sess["e_brand"]
            protect = sess["protect"]

            sent = None
            try:
                if q.get("code"):
                    await _safe_send_html_msg(
                        bot,
                        sess["chat_id"],
                        format_code_block_html(q["code"], q.get("lang"), idx + 1, total),
                        protect_content=protect,
                    )
                    await asyncio.sleep(0.15)
                exp_formatted = format_poll_explanation(q["explanation"], e_brand)
                sent = await _safe_send_poll(
                    bot,
                    chat_id=sess["chat_id"],
                    question=format_poll_question(q["q"], idx + 1, total, q_brand),
                    options=q["options"],
                    correct_option_id=q["answer"],
                    explanation=exp_formatted,
                    is_anonymous=False,
                    open_period=timer if timer >= 5 else None,
                    protect_content=protect,
                )
            except Exception as e:
                logger.exception("Error sending quiz poll q %d for user %s: %s", idx + 1, user_id, e)
                # Skip corrupted question instead of aborting the whole quiz
                sess["skipped"] += 1
                sess["index"] += 1
                sent = None

            if sent is not None:
                poll_id = sent.poll.id
                sess["current_poll_id"] = poll_id
                sess["expected_answer"] = q["answer"]
                _POLL_TO_USER[poll_id] = user_id

                if timer >= 5:
                    async def _on_timeout(expected_pid: str) -> None:
                        try:
                            await asyncio.sleep(timer + 1.5)
                            cur = _ACTIVE_SESSIONS.get(user_id)
                            if not cur:
                                return
                            async with cur["lock"]:
                                if cur.get("current_poll_id") != expected_pid:
                                    return
                                _POLL_TO_USER.pop(expected_pid, None)
                                cur["current_poll_id"] = None
                                cur["skipped"] += 1
                                cur["index"] += 1
                            await bot.send_message(cur["chat_id"], "انتهى وقت السؤال، ننتقل للسؤال التالي...")
                            await asyncio.sleep(0.4)
                            await _send_next_poll(bot, user_id)
                        except asyncio.CancelledError:
                            return
                        except Exception as exc:
                            logger.exception("Quiz timeout handler error: %s", exc)

                    sess["timeout_task"] = asyncio.create_task(_on_timeout(poll_id))
                return

    # Reached end of quiz OR skipped a failed question -> recurse/finish outside lock
    cur_after = _ACTIVE_SESSIONS.get(user_id)
    if not cur_after:
        return
    if cur_after["index"] >= len(cur_after["questions"]):
        await _finish_quiz_session(bot, user_id)
    else:
        await _send_next_poll(bot, user_id)


async def _finish_quiz_session(bot: Bot, user_id: int) -> None:
    sess = _ACTIVE_SESSIONS.get(user_id)
    if not sess:
        return

    quiz_id = sess["quiz_id"]
    title = sess["title"]
    score = sess["score"]
    total = len(sess["questions"])
    skipped = sess["skipped"]
    duration = max(1, int(time.monotonic() - sess["started_at"]))
    chat_id = sess["chat_id"]

    _cleanup_session(user_id)

    pct = round((score / total) * 100) if total else 0
    if pct >= 90:
        rating = "ممتاز جداً"
    elif pct >= 75:
        rating = "جيد جداً"
    elif pct >= 50:
        rating = "جيد، واصل المراجعة"
    else:
        rating = "لا بأس، حاول مرة أخرى"

    mins, secs = divmod(duration, 60)
    time_str = f"{mins}د {secs}ث" if mins else f"{secs} ثانية"
    skipped_line = f"\nأسئلة انتهى وقتها: <b>{skipped}</b>" if skipped else ""

    text = (
        f"<b>انتهى الكويز</b>\n"
        f"{html_mod.escape(title)}\n"
        f"{'─' * 16}\n"
        f"التقييم: <b>{rating}</b>\n\n"
        f"النتيجة: <b>{score} / {total}</b> ({pct}%)\n"
        f"المدة: <b>{time_str}</b>"
        f"{skipped_line}"
    )

    builder = InlineKeyboardBuilder()
    builder.button(text="إعادة الكويز", callback_data=f"qrun:start:{quiz_id}")
    builder.button(text="إعادة عشوائي", callback_data=f"qrun:start_shuf:{quiz_id}")
    builder.adjust(2)

    await bot.send_message(chat_id, text, reply_markup=builder.as_markup())
    # Restore folder keyboard at the bottom after quiz ends
    folder_id = sess.get("folder_id")
    folders = await get_quiz_folders(folder_id)
    quizzes = await get_quizzes_in_folder(folder_id) if folder_id else []
    is_adm = not is_in_user_mode(user_id) and (user_id in settings.admin_ids or await is_admin_user(user_id))
    back_kb = _quiz_admin_kb(folders, quizzes) if is_adm else _quiz_student_kb(folders, quizzes)
    await bot.send_message(chat_id, "يمكنك اختيار كويز آخر أو الضغط على رجوع:", reply_markup=back_kb)


async def _start_quiz_session(
    bot: Bot,
    chat_id: int,
    user_id: int,
    quiz_id: int,
    force_shuffle: bool | None = None,
) -> None:
    quiz = await get_quiz_with_questions(quiz_id)
    if not quiz or not quiz.questions:
        await bot.send_message(chat_id, "هذا الكويز غير متاح حالياً.")
        return

    allow_cfg = await get_quiz_allow_student_config()
    if allow_cfg:
        prefs = await _get_user_run_prefs(user_id)
        shuffle = prefs["shuffle"] if force_shuffle is None else force_shuffle
        timer = prefs["timer"]
    else:
        shuffle = await get_quiz_default_shuffle() if force_shuffle is None else force_shuffle
        timer = await get_quiz_default_timer()

    max_q = await get_quiz_max_questions()
    questions = prepare_quiz_questions(quiz.questions, shuffle=shuffle)
    if max_q > 0 and len(questions) > max_q:
        questions = questions[:max_q]
    if not questions:
        await bot.send_message(chat_id, "لا توجد أسئلة صالحة في هذا الكويز.")
        return

    global_brand = await get_quiz_branding_enabled()
    uname = await _get_bot_username(bot)
    branding = await get_quiz_branding_text(uname) if (quiz.use_branding and global_brand) else None
    bplace = await get_quiz_branding_place()
    q_brand = branding if bplace in ("question", "both") else None
    e_brand = branding if bplace in ("explanation", "both") else None
    protect = await get_quiz_protect_content()
    mode = await get_quiz_delivery_mode()

    _cleanup_session(user_id)

    if mode == "batch":
        stop_batch_kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="إيقاف الاختبار")]],
            resize_keyboard=True,
        )
        await bot.send_message(
            chat_id,
            f"<b>{html_mod.escape(quiz.title)}</b> ({len(questions)} سؤال)\n"
            "جاري إرسال جميع الأسئلة الآن (يمكنك الضغط على إيقاف الاختبار بالأسفل لإيقاف الإرسال والرجوع):",
            reply_markup=stop_batch_kb,
        )

        async def _deliver_batch() -> None:
            sent_ok = 0
            try:
                for idx, q in enumerate(questions):
                    try:
                        if q.get("code"):
                            await _safe_send_html_msg(
                                bot,
                                chat_id,
                                format_code_block_html(q["code"], q.get("lang"), idx + 1, len(questions)),
                                protect_content=protect,
                            )
                            await asyncio.sleep(0.2)
                        await _safe_send_poll(
                            bot,
                            chat_id=chat_id,
                            question=format_poll_question(q["q"], idx + 1, len(questions), q_brand),
                            options=q["options"],
                            correct_option_id=q["answer"],
                            explanation=format_poll_explanation(q["explanation"], e_brand),
                            is_anonymous=False,
                            protect_content=protect,
                        )
                        sent_ok += 1
                        await asyncio.sleep(0.45 if idx < 18 else 0.85)
                    except asyncio.CancelledError:
                        raise
                    except TelegramForbiddenError:
                        return
                    except Exception as e:
                        logger.exception(
                            "Batch quiz send_poll error on q %d/%d (quiz=%s, user=%s): %s",
                            idx + 1, len(questions), quiz.id, user_id, e,
                        )
                        continue
                builder = InlineKeyboardBuilder()
                builder.button(text="إعادة الكويز", callback_data=f"qrun:start:{quiz.id}")
                builder.button(text="إعادة عشوائي", callback_data=f"qrun:start_shuf:{quiz.id}")
                builder.adjust(2)
                await bot.send_message(
                    chat_id,
                    f"تم إرسال جميع أسئلة الكويز ({sent_ok}/{len(questions)}). بالتوفيق.",
                    reply_markup=builder.as_markup(),
                )
            except asyncio.CancelledError:
                return
            finally:
                if _BATCH_TASKS.get(user_id) is asyncio.current_task():
                    _BATCH_TASKS.pop(user_id, None)

        _BATCH_TASKS[user_id] = asyncio.create_task(_deliver_batch())
        return

    _ACTIVE_SESSIONS[user_id] = {
        "quiz_id": quiz.id,
        "folder_id": quiz.folder_id,
        "title": quiz.title,
        "chat_id": chat_id,
        "questions": questions,
        "index": 0,
        "score": 0,
        "skipped": 0,
        "timer": timer,
        "q_brand": q_brand,
        "e_brand": e_brand,
        "protect": protect,
        "started_at": time.monotonic(),
        "current_poll_id": None,
        "expected_answer": None,
        "timeout_task": None,
        "lock": asyncio.Lock(),
    }

    stop_reply_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="تخطي السؤال"), KeyboardButton(text="إيقاف الاختبار")]],
        resize_keyboard=True,
    )
    await bot.send_message(
        chat_id,
        f"بدأ الكويز: <b>{html_mod.escape(quiz.title)}</b> ({len(questions)} سؤال)\n"
        "أجب على كل سؤال ليظهر لك التصحيح وينتقل تلقائياً للتالي، أو اضغط «إيقاف الاختبار» بالأسفل للخروج في أي وقت:",
        reply_markup=stop_reply_kb,
    )
    await _send_next_poll(bot, user_id)


@router.callback_query(F.data.startswith("qrun:"))
async def quiz_run_callback(callback: CallbackQuery) -> None:
    parts = callback.data.split(":")
    action = parts[1]
    user_id = callback.from_user.id

    if action == "stop":
        if user_id in _ACTIVE_SESSIONS:
            sess = _ACTIVE_SESSIONS[user_id]
            done = sess["index"]
            score = sess["score"]
            _cleanup_session(user_id)
            await callback.message.edit_text(f"تم إنهاء الكويز. أجبت على {done} سؤال (صحيح: {score}).")
        else:
            await callback.message.edit_text("لا يوجد كويز نشط حالياً.")
        await callback.answer()
        return

    quiz_id = int(parts[2])
    prefs = await _get_user_run_prefs(user_id)

    if action == "shuf":
        prefs["shuffle"] = not prefs["shuffle"]
        await _show_student_quiz_card(callback.message, quiz_id, user_id, edit=True)
        await callback.answer()
        return

    if action == "timer":
        cur = prefs["timer"]
        idx = _TIMER_CYCLE.index(cur) if cur in _TIMER_CYCLE else 0
        prefs["timer"] = _TIMER_CYCLE[(idx + 1) % len(_TIMER_CYCLE)]
        await _show_student_quiz_card(callback.message, quiz_id, user_id, edit=True)
        await callback.answer()
        return

    if action == "start":
        await callback.answer("بالتوفيق")
        await _start_quiz_session(callback.bot, callback.message.chat.id, user_id, quiz_id)
        return

    if action == "start_shuf":
        await callback.answer("بالتوفيق")
        await _start_quiz_session(callback.bot, callback.message.chat.id, user_id, quiz_id, force_shuffle=True)
        return


@router.poll_answer()
async def quiz_poll_answer_handler(poll_answer: PollAnswer, bot: Bot) -> None:
    poll_id = poll_answer.poll_id
    pa_uid = poll_answer.user.id if poll_answer.user else None
    logger.info(
        "Quiz poll_answer received: poll_id=%s user=%s options=%s",
        poll_id,
        pa_uid,
        poll_answer.option_ids,
    )
    user_id = _POLL_TO_USER.get(poll_id) or pa_uid
    if user_id is None:
        return

    sess = _ACTIVE_SESSIONS.get(user_id)
    if not sess:
        _POLL_TO_USER.pop(poll_id, None)
        return

    # Acquire session lock so we never race ahead of _send_next_poll registering current_poll_id
    async with sess["lock"]:
        _POLL_TO_USER.pop(poll_id, None)
        if sess.get("current_poll_id") != poll_id:
            return

        task = sess.get("timeout_task")
        if task and not task.done():
            task.cancel()
        sess["timeout_task"] = None
        sess["current_poll_id"] = None

        chosen = poll_answer.option_ids[0] if poll_answer.option_ids else -1
        if chosen == sess.get("expected_answer"):
            sess["score"] += 1

        sess["index"] += 1

    await asyncio.sleep(0.55)
    await _send_next_poll(bot, user_id)
