import logging
import re
import asyncio
import html as html_mod
from aiogram import Router, F
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from database.crud import (
    add_folder, remove_folder, get_folders, get_folder,
    add_content_item, remove_content_item, get_content_items, get_content_item,
    add_content_link, get_content_links, remove_content_link,
    update_content_item_title, rename_folder, get_all_materials,
    reorder_content_items, reorder_content_links, reorder_folders,
    is_materials_active,
    save_admin_action,
    is_admin_user,
    update_folder_reply,
)
from filters import AdminFilter, OwnerFilter, SuperAdminFilter, PermissionFilter
from filters.admin import is_in_user_mode
from config import settings
from keyboards.reply import main_keyboard, communication_keyboard

logger = logging.getLogger(__name__)
router = Router()

_BG_TASKS: set = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)

LINK_REGEX = re.compile(r"(?:https?://)?t\.me/(?:c/)?([a-zA-Z_]\w+|\d+)/(?:\d+/)?(\d+)")

def content_edit_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="تغيير الاسم"), KeyboardButton(text="إضافة رابط")],
            [KeyboardButton(text="ترتيب الروابط"), KeyboardButton(text="حذف رابط")],
            [KeyboardButton(text="حذف المحتوى"), KeyboardButton(text="رجوع")],
        ],
        resize_keyboard=True,
    )


class MState(StatesGroup):
    browsing = State()
    add_folder = State()
    add_item_title = State()
    bulk_forward_items = State()
    deleting = State()
    edit_menu = State()
    rename_folder = State()
    edit_folder_reply = State()
    reorder_fast = State()
    reorder_folders = State()
    warehouse_target = State()


class EditContentState(StatesGroup):
    edit_title = State()
    add_link = State()
    add_link_extra = State()
    delete_link = State()
    reorder_links = State()


def build_kb(folders: list, items: list) -> ReplyKeyboardMarkup:
    kb = []
    row = []
    for f in folders:
        row.append(KeyboardButton(text=f.name))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    row = []
    for i in items:
        label = i.title or "محتوى"
        row.append(KeyboardButton(text=label))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([KeyboardButton(text="إضافة مجلد"), KeyboardButton(text="إضافة محتوى")])
    kb.append([KeyboardButton(text="حذف"), KeyboardButton(text="رجوع")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def student_kb(folders: list, items: list) -> ReplyKeyboardMarkup:
    kb = []
    row = []
    for f in folders:
        row.append(KeyboardButton(text=f.name))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    row = []
    for i in items:
        label = i.title or "محتوى"
        row.append(KeyboardButton(text=label))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([KeyboardButton(text="رجوع")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


async def render_admin(message: Message, folder_id: int = None) -> None:
    folders, items, f = await _tree_view(folder_id)
    if folder_id:
        name = f.name if f else "?"
        custom_reply = getattr(f, "reply_text", None) if f else None
        msg = f"📍 {name}\n"
        if custom_reply:
            msg += f"\n📝 الرد المخصص:\n{custom_reply}\n"
        if items:
            msg += "📄 المحتوى:\n" + "\n".join(f"  • {i.title or 'بدون عنوان'}" for i in items)
        inline_rows = [
            [InlineKeyboardButton(text="تعديل الاسم", callback_data=f"rename_folder:{folder_id}"),
             InlineKeyboardButton(text="تعديل الرد", callback_data=f"edit_folder_reply:{folder_id}")],
        ]
        reorder_row = []
        if len(folders) >= 2:
            reorder_row.append(InlineKeyboardButton(text="ترتيب المجلدات", callback_data=f"reorder_folders:{folder_id}"))
        if len(items) >= 2:
            reorder_row.append(InlineKeyboardButton(text="ترتيب الشيتات", callback_data=f"reorder_items:{folder_id}"))
        if reorder_row:
            inline_rows.append(reorder_row)
        rename_kb = InlineKeyboardMarkup(inline_keyboard=inline_rows)
        await message.answer(msg, reply_markup=rename_kb, parse_mode=None)
        await message.answer("─" * 5, reply_markup=build_kb(folders, items), parse_mode=None)
    else:
        if len(folders) >= 2:
            root_inline = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="ترتيب المجلدات", callback_data="reorder_folders:root")
            ]])
            await message.answer("📚 المواد:", reply_markup=root_inline)
            await message.answer("─" * 5, reply_markup=build_kb(folders, []), parse_mode=None)
        else:
            await message.answer("📚 المواد:", reply_markup=build_kb(folders, []))


@router.message(SuperAdminFilter(), F.text == "إعدادات المواد")
async def materials_settings(message: Message) -> None:
    from keyboards.reply import materials_settings_keyboard
    await message.answer("📚 إعدادات المواد:", reply_markup=materials_settings_keyboard())


@router.message(SuperAdminFilter(), F.text.in_(["تشغيل المواد", "إيقاف المواد"]))
async def toggle_materials(message: Message) -> None:
    from database.crud import set_materials_active
    from keyboards.reply import materials_settings_keyboard
    new_state = "تشغيل المواد" in message.text
    set_materials_active(new_state)
    await message.answer("✅ تم تشغيل نظام المواد" if new_state else "✅ تم إيقاف نظام المواد", reply_markup=materials_settings_keyboard())


@router.message(PermissionFilter("can_manage"), F.text == "نَافِذَةُ المَوَادَ")
async def materials_entry(message: Message, state: FSMContext) -> None:
    await state.set_state(MState.browsing)
    await state.update_data(folder_id=None)
    await render_admin(message)


@router.message(MState.browsing, PermissionFilter("can_manage"), F.text == "إضافة مجلد")
async def add_folder_prompt(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.update_data(parent_id=data.get("folder_id"))
    await state.set_state(MState.add_folder)
    await message.answer("✏️ أرسل اسم المجلد الجديد:")


@router.message(MState.add_folder, PermissionFilter("can_manage"))
async def add_folder_done(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("❌ الاسم فارغ.")
        return
    data = await state.get_data()
    pid = data.get("parent_id")
    await add_folder(name=name, parent_id=pid)
    await save_admin_action(message.from_user.id, message.from_user.full_name or "", "add_folder", f"📂 {name}")
    await message.answer(f"✅ تم إضافة المجلد: {name}")
    await state.set_state(MState.browsing)
    await render_admin(message, data.get("parent_id"))


@router.message(MState.browsing, PermissionFilter("can_manage"), F.text == "إضافة محتوى")
async def add_item_prompt(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    if not fid:
        await message.answer("❌ ادخل مجلد أولاً.")
        return
    old = _BULK_FOLDER_BUFFERS.pop(message.from_user.id, None)
    if old and old.get("task") and not old["task"].done():
        old["task"].cancel()
    await state.set_state(MState.add_item_title)
    await message.answer(
        "أرسل اسم المحتوى الجديد، أو حوّل (Forward) الشيتات/الملفات من أي قناة خاصة أو عامة هنا دفعة واحدة وسيتم حفظها بالترتيب تلقائياً (أو اضغط رجوع):",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True),
    )


@router.message(MState.add_item_title, PermissionFilter("can_manage"), F.text.in_(["رجوع", "🔙 رجوع"]))
async def add_item_cancel(message: Message, state: FSMContext) -> None:
    old = _BULK_FOLDER_BUFFERS.pop(message.from_user.id, None)
    if old and old.get("task") and not old["task"].done():
        old["task"].cancel()
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(MState.browsing)
    await render_admin(message, fid)


@router.message(MState.add_item_title, PermissionFilter("can_manage"))
async def add_item_title_save(message: Message, state: FSMContext) -> None:
    fo = getattr(message, "forward_origin", None)
    is_forwarded_or_media = bool(
        fo is not None
        or getattr(message, "forward_from_chat", None)
        or message.document
        or message.photo
        or message.video
        or message.audio
        or message.voice
        or message.animation
        or message.poll
    )
    if is_forwarded_or_media:
        await bulk_forward_receive(message, state)
        return

    title = (message.text or "").strip()
    if not title:
        await message.answer("❌ الاسم فارغ.")
        return
    data = await state.get_data()
    ci = await add_content_item(folder_id=data["folder_id"], title=title)
    await save_admin_action(message.from_user.id, message.from_user.full_name or "", "add_content", f"📄 {title}")
    await state.update_data(edit_item_id=ci.id, edit_item_title=title)
    await state.set_state(MState.edit_menu)
    header = f"📄 {title}\n{'═' * 15}\nلا توجد روابط.\n"
    await message.answer(header, reply_markup=content_edit_kb())


_BULK_FOLDER_BUFFERS: dict[int, dict] = {}
_BULK_LINK_BUFFERS: dict[int, dict] = {}


def _auto_title_from_message(message: Message, fallback_idx: int) -> str:
    """Derive a clean Arabic/English item title from a forwarded file or post."""
    if message.document and message.document.file_name:
        raw = message.document.file_name.strip()
        raw = re.sub(r"\.(pdf|docx?|pptx?|xlsx?|zip|rar|txt|mp4|mp3)$", "", raw, flags=re.IGNORECASE)
        raw = raw.replace("_", " ").strip()
        if raw:
            return raw[:80]
    cap = (message.caption or message.text or "").strip()
    if cap:
        first_line = cap.splitlines()[0].strip()
        if first_line:
            return first_line[:80]
    return f"شيت {fallback_idx}"


def _sort_key_for_message(message: Message) -> tuple[int, int]:
    """Order forwarded messages by original channel message_id first, then chat message_id."""
    fo = getattr(message, "forward_origin", None)
    f_mid = getattr(fo, "message_id", None) or getattr(message, "forward_from_message_id", None)
    return (int(f_mid) if f_mid else 10**12, int(message.message_id))


@router.message(MState.browsing, PermissionFilter("can_manage"), F.text == "تحويل شيتات")
async def bulk_forward_start(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    if not fid:
        await message.answer("ادخل مجلداً أولاً ثم اضغط تحويل شيتات.")
        return
    old = _BULK_FOLDER_BUFFERS.pop(message.from_user.id, None)
    if old and old.get("task") and not old["task"].done():
        old["task"].cancel()
    await state.set_state(MState.bulk_forward_items)
    await message.answer(
        "حوّل (Forward) الشيتات أو الملفات من أي قناة خاصة أو عامة هنا دفعة واحدة (أو ارفعها مباشرة من جهازك).\n"
        "- تأكد أن البوت مشرف في القناة الخاصة.\n"
        "- سيتم إنشاء محتوى لكل ملف باسمه تلقائياً وبنفس الترتيب الدقيق.\n"
        "- عند الانتهاء اضغط رجوع.",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True),
    )


@router.message(MState.bulk_forward_items, PermissionFilter("can_manage"), F.text.in_(["رجوع", "🔙 رجوع"]))
async def bulk_forward_done(message: Message, state: FSMContext) -> None:
    old = _BULK_FOLDER_BUFFERS.pop(message.from_user.id, None)
    if old and old.get("task") and not old["task"].done():
        old["task"].cancel()
    fid = (await state.get_data()).get("folder_id")
    await state.set_state(MState.browsing)
    await render_admin(message, fid)


@router.message(MState.bulk_forward_items, PermissionFilter("can_manage"))
async def bulk_forward_receive(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id
    fid = (await state.get_data()).get("folder_id")
    if not fid:
        await state.set_state(MState.browsing)
        await render_admin(message, None)
        return

    entry = _BULK_FOLDER_BUFFERS.get(uid)
    if entry is None:
        entry = {"folder_id": fid, "messages": [], "task": None, "last_msg": message}
        _BULK_FOLDER_BUFFERS[uid] = entry

    entry["messages"].append(message)
    entry["last_msg"] = message

    if entry["task"] and not entry["task"].done():
        entry["task"].cancel()

    async def _flush_bulk_folder() -> None:
        try:
            await asyncio.sleep(1.2)
            cur = _BULK_FOLDER_BUFFERS.pop(uid, None)
            if not cur or not cur["messages"]:
                return
            ordered = sorted(cur["messages"], key=_sort_key_for_message)
            folder_id = cur["folder_id"]
            saved_titles = []
            for idx, m in enumerate(ordered, 1):
                title = _auto_title_from_message(m, idx)
                ci = await add_content_item(folder_id=folder_id, title=title)
                ok = await _extract_and_save_forwarded_message(m, ci.id)
                if ok:
                    saved_titles.append(title)
                else:
                    await remove_content_item(ci.id)
            if saved_titles:
                await save_admin_action(
                    uid,
                    cur["last_msg"].from_user.full_name or "",
                    "add_content",
                    f"تحويل {len(saved_titles)} شيت",
                )
                lines = "\n".join(f"{i}. {t}" for i, t in enumerate(saved_titles[:25], 1))
                extra = f"\n… و {len(saved_titles) - 25} أخرى" if len(saved_titles) > 25 else ""
                await cur["last_msg"].answer(
                    f"تم حفظ {len(saved_titles)} شيت بالترتيب:\n{lines}{extra}\n\n"
                    "يمكنك تحويل المزيد الآن أو الضغط على رجوع.",
                    parse_mode=None,
                )
            else:
                await cur["last_msg"].answer("لم يتم العثور على ملفات أو منشورات صالحة. حوّل الملفات من القناة أو اضغط رجوع.")
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Bulk folder forward error: %s", exc)

    entry["task"] = asyncio.create_task(_flush_bulk_folder())


# ─── Delete by name ───

@router.message(MState.browsing, PermissionFilter("can_manage"), F.text == "حذف")
async def delete_prompt(message: Message, state: FSMContext) -> None:
    fid = (await state.get_data()).get("folder_id")
    folders, items, _ = await _tree_view(fid)
    if not folders and not items:
        await message.answer("❌ لا يوجد شيء لحذفه هنا.")
        return
    await state.set_state(MState.deleting)
    msg = "🔻 أرسل اسم المجلد أو المحتوى الذي تريد حذفه:\n\n"
    if folders:
        msg += "📂 المجلدات:\n" + "\n".join(f"  • {f.name}" for f in folders) + "\n\n"
    if items:
        msg += "📄 المحتوى:\n" + "\n".join(f"  • {i.title or 'بدون عنوان'}" for i in items)
    await message.answer(msg)


@router.message(MState.deleting, PermissionFilter("can_manage"))
async def delete_by_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        return
    fid = (await state.get_data()).get("folder_id")
    folders, items, _ = await _tree_view(fid)
    folder_match = [f for f in folders if f.name == name]
    item_match = [i for i in items if (i.title or "محتوى") == name]
    if not folder_match and not item_match:
        await message.answer("❌ لا يوجد مجلد أو محتوى بهذا الاسم.")
        await state.set_state(MState.browsing)
        await render_admin(message, fid)
        return
    for f in folder_match:
        await remove_folder(f.id)
        await save_admin_action(message.from_user.id, message.from_user.full_name or "", "remove_folder", f"📂 {f.name}")
        await message.answer(f"✅ تم حذف المجلد: {f.name}")
    for i in item_match:
        await remove_content_item(i.id)
        await save_admin_action(message.from_user.id, message.from_user.full_name or "", "remove_content", f"📄 {i.title or 'بدون عنوان'}")
        await message.answer(f"✅ تم حذف المحتوى: {i.title or 'بدون عنوان'}")
    await state.set_state(MState.browsing)
    await render_admin(message, fid)




@router.message(MState.browsing, PermissionFilter("can_manage"))
async def admin_navigate(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("لإضافة ملفات أو شيتات محوّلة، اضغط أولاً على «إضافة محتوى» داخل المجلد.")
        return
    pid = (await state.get_data()).get("folder_id")
    folders, items, _ = await _tree_view(pid)
    folder_match = [f for f in folders if f.name == text]
    item_match = [i for i in items if (i.title or "محتوى") == text]
    if folder_match:
        fid = folder_match[0].id
        await state.update_data(folder_id=fid)
        await render_admin(message, fid)
    elif item_match:
        item = item_match[0]
        links = await get_content_links(item.id)
        header = f"📄 {item.title or 'بدون عنوان'}\n{'═' * 15}\n"
        if links:
            for idx, lnk in enumerate(links, 1):
                header += f"{idx}. {lnk.link}\n"
        else:
            header += "لا توجد روابط.\n"
        await state.update_data(edit_item_id=item.id, edit_item_title=item.title, folder_id=pid)
        await state.set_state(MState.edit_menu)
        await message.answer(header, reply_markup=content_edit_kb())
    elif text == "رجوع":
        await handle_back(message, state)
    else:
        user_obj = message.from_user
        if user_obj.id in settings.admin_ids or await is_admin_user(user_obj.id):
            admin_buttons = ("الطلبات المرسلة", "الإدارة", "التواصل", "الإعدادات",
                            "نَافِذَة الـ AI", "تحديث", "نَافِذَةُ الكُوِيزَات")
            if any(text.startswith(b) for b in admin_buttons):
                await state.clear()
                if text == "نَافِذَة الـ AI":
                    from handlers.ai import ai_user_start
                    await ai_user_start(message, state)
                elif text.startswith("الطلبات المرسلة"):
                    from handlers.admin import show_next_unread
                    try:
                        await show_next_unread(message, state)
                    except Exception as e:
                        await message.answer(f"⚠️ خطأ: {e}", parse_mode=None)
                else:
                    from handlers.admin import admin_main_keyboard
                    await message.answer("🔝", reply_markup=await admin_main_keyboard(user_obj.id))


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("rename_folder:"))
async def rename_folder_cb(callback: CallbackQuery, state: FSMContext) -> None:
    folder_id = int(callback.data.split(":")[1])
    f = await get_folder(folder_id)
    if not f:
        await callback.answer("❌ المجلد غير موجود.")
        return
    await state.update_data(rename_folder_id=folder_id)
    await state.set_state(MState.rename_folder)
    await callback.message.answer(f"✏️ تغيير اسم المجلد: {f.name}\nأرسل الاسم الجديد:", reply_markup=cancel_inline_kb())
    await callback.answer()


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("edit_folder_reply:"))
async def edit_folder_reply_cb(callback: CallbackQuery, state: FSMContext) -> None:
    folder_id = int(callback.data.split(":")[1])
    f = await get_folder(folder_id)
    if not f:
        await callback.answer("❌ المجلد غير موجود.")
        return
    cur = getattr(f, "reply_text", None)
    await state.update_data(edit_reply_folder_id=folder_id)
    await state.set_state(MState.edit_folder_reply)
    hint = f"📝 الرد الحالي:\n{cur}\n\n" if cur else ""
    await callback.message.answer(
        f"✏️ الرد الذي سيظهر عند فتح مجلد «{f.name}»:\n\n{hint}"
        "أرسل الرد الجديد (نص فقط).\nأو أرسل «مسح» لحذف الرد، أو «🔙 رجوع» للإلغاء.",
        reply_markup=cancel_inline_kb(),
    )
    await callback.answer()


@router.message(MState.edit_folder_reply, PermissionFilter("can_manage"))
async def edit_folder_reply_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    folder_id = data.get("edit_reply_folder_id")
    if not folder_id:
        await state.set_state(MState.browsing)
        await render_admin(message)
        return
    text = (message.text or "").strip()
    if text == "رجوع":
        await state.set_state(MState.browsing)
        await render_admin(message, folder_id)
        return
    if text == "مسح":
        text = ""
    ok = await update_folder_reply(folder_id, text)
    if ok:
        await save_admin_action(message.from_user.id, message.from_user.full_name or "",
                                "edit_folder_reply", f"📝 مجلد #{folder_id}")
        if text:
            await message.answer(f"✅ تم حفظ الرد:\n\n{text}")
        else:
            await message.answer("✅ تم حذف الرد.")
    else:
        await message.answer("❌ المجلد غير موجود.")
    await state.set_state(MState.browsing)
    await render_admin(message, folder_id)


@router.message(MState.rename_folder, PermissionFilter("can_manage"))
async def rename_folder_save(message: Message, state: FSMContext) -> None:
    new_name = (message.text or "").strip()
    if not new_name:
        await message.answer("❌ الاسم فارغ.")
        return
    data = await state.get_data()
    folder_id = data.get("rename_folder_id")
    if not folder_id:
        await state.set_state(MState.browsing)
        await render_admin(message)
        return
    ok = await rename_folder(folder_id, new_name)
    if ok:
        await save_admin_action(message.from_user.id, message.from_user.full_name or "", "rename_folder", f"✏️ مجلد #{folder_id} ← {new_name}")
        await message.answer(f"✅ تم تغيير الاسم إلى: {new_name}")
    else:
        await message.answer("❌ المجلد غير موجود.")
    await state.set_state(MState.browsing)
    await render_admin(message, folder_id)


# ─── Reorder sheets inside a folder (by numbers) ───

@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("reorder_items:"))
async def reorder_items_open_cb(callback: CallbackQuery, state: FSMContext) -> None:
    folder_id = int(callback.data.split(":", 1)[1])
    _, items, f = await _tree_view(folder_id)
    if len(items) < 2:
        await callback.answer("يوجد أقل من شيتين لترتيبهما في هذا المجلد.", show_alert=True)
        return
    listing = "\n".join(f"{i}. {it.title or 'بدون عنوان'}" for i, it in enumerate(items, 1))
    await state.update_data(reorder_folder_id=folder_id, folder_id=folder_id)
    await state.set_state(MState.reorder_fast)
    await callback.message.answer(
        f"ترتيب الشيتات داخل «{f.name if f else ''}»:\n\n"
        f"{listing}\n\n"
        "طريقة الترتيب:\n"
        "اكتب أرقام الشيتات بالترتيب الجديد الذي تريده مفصولة بمسافة في رسالة واحدة.\n"
        "مثال: إذا أردت الثالث أولاً ثم الأول ثم الثاني اكتب:\n"
        "3 1 2\n\n"
        "(أو اضغط رجوع للإلغاء)",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True),
        parse_mode=None,
    )
    await callback.answer()


@router.message(MState.reorder_fast, PermissionFilter("can_manage"))
async def reorder_items_fast_save(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    data = await state.get_data()
    folder_id = data.get("reorder_folder_id") or data.get("folder_id")
    if not folder_id:
        await state.set_state(MState.browsing)
        await render_admin(message, None)
        return
    if text in ("رجوع", "🔙 رجوع"):
        await state.set_state(MState.browsing)
        await render_admin(message, folder_id)
        return

    _, items, _ = await _tree_view(folder_id)
    n = len(items)
    tokens = [t for t in re.split(r"[\s,،]+", text) if t]
    try:
        nums = [int(t) for t in tokens]
    except ValueError:
        await message.answer(f"أرسل أرقاماً فقط بين 1 و {n} مفصولة بمسافة (مثال: 2 1 3).")
        return

    if not nums or any(x < 1 or x > n for x in nums) or len(set(nums)) != len(nums):
        await message.answer(f"تأكد أن الأرقام صحيحة وغير مكررة بين 1 و {n}.")
        return

    # Append any omitted items at the end in their previous relative order
    for x in range(1, n + 1):
        if x not in nums:
            nums.append(x)

    ordered_ids = [items[x - 1].id for x in nums]
    await reorder_content_items(folder_id, ordered_ids)
    _spawn(save_admin_action(message.from_user.id, message.from_user.full_name or "", "reorder_content", f"ترتيب شيتات مجلد #{folder_id}"))
    await message.answer("تم حفظ الترتيب الجديد بنجاح.")
    await state.set_state(MState.browsing)
    await render_admin(message, folder_id)


# ─── Reorder folders at any level (root semesters/subjects or inside any parent folder) ───

@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("reorder_folders:"))
async def reorder_folders_open_cb(callback: CallbackQuery, state: FSMContext) -> None:
    raw_pid = callback.data.split(":", 1)[1]
    parent_id = None if raw_pid == "root" else int(raw_pid)
    folders, _, pf = await _tree_view(parent_id)
    if len(folders) < 2:
        await callback.answer("يوجد أقل من مجلدين للترتيب هنا.", show_alert=True)
        return
    listing = "\n".join(f"{i}. {f.name}" for i, f in enumerate(folders, 1))
    scope_name = f"«{pf.name}»" if pf else "القائمة الرئيسية للمواد"
    await state.update_data(reorder_parent_id=parent_id, folder_id=parent_id)
    await state.set_state(MState.reorder_folders)
    await callback.message.answer(
        f"ترتيب المجلدات داخل {scope_name}:\n\n"
        f"{listing}\n\n"
        "طريقة الترتيب:\n"
        "اكتب أرقام المجلدات بالترتيب الجديد الذي تريده مفصولة بمسافة في رسالة واحدة.\n"
        "مثال: إذا أردت الثالث أولاً ثم الأول ثم الثاني اكتب:\n"
        "3 1 2\n\n"
        "(أو اضغط رجوع للإلغاء)",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True),
        parse_mode=None,
    )
    await callback.answer()


@router.message(MState.reorder_folders, PermissionFilter("can_manage"))
async def reorder_folders_fast_save(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    data = await state.get_data()
    parent_id = data.get("reorder_parent_id")
    if text in ("رجوع", "🔙 رجوع"):
        await state.set_state(MState.browsing)
        await render_admin(message, parent_id)
        return

    folders, _, _ = await _tree_view(parent_id)
    n = len(folders)
    tokens = [t for t in re.split(r"[\s,،]+", text) if t]
    try:
        nums = [int(t) for t in tokens]
    except ValueError:
        await message.answer(f"أرسل أرقاماً فقط بين 1 و {n} مفصولة بمسافة (مثال: 2 1 3).")
        return

    if not nums or any(x < 1 or x > n for x in nums) or len(set(nums)) != len(nums):
        await message.answer(f"تأكد أن الأرقام صحيحة وغير مكررة بين 1 و {n}.")
        return

    for x in range(1, n + 1):
        if x not in nums:
            nums.append(x)

    ordered_ids = [folders[x - 1].id for x in nums]
    await reorder_folders(parent_id, ordered_ids)
    scope_lbl = f"مجلد #{parent_id}" if parent_id else "المجلدات الرئيسية"
    _spawn(save_admin_action(message.from_user.id, message.from_user.full_name or "", "reorder_folders", f"ترتيب {scope_lbl}"))
    await message.answer("تم حفظ ترتيب المجلدات الجديد بنجاح.")
    await state.set_state(MState.browsing)
    await render_admin(message, parent_id)


@router.callback_query(PermissionFilter("can_manage"), F.data.startswith("confirm_delete_item:"))
async def confirm_delete_item_cb(callback: CallbackQuery, state: FSMContext) -> None:
    item_id = int(callback.data.split(":")[1])
    item = await get_content_item(item_id)
    if not item:
        await callback.answer("❌ المحتوى غير موجود.", show_alert=True)
        return
    await remove_content_item(item_id)
    data = await state.get_data()
    await save_admin_action(callback.from_user.id, callback.from_user.full_name or "", "remove_content", f"🗑 محتوى #{item_id} ({item.title or 'بدون عنوان'})")
    await callback.message.edit_text(f"✅ تم حذف «{item.title or 'بدون عنوان'}».")
    await state.set_state(MState.browsing)
    await render_admin(callback.message, data.get("folder_id"))
    await callback.answer()


async def _forward_with_log(message: Message, item_id: int, text: str) -> None:
    # Send sheets FIRST for instant delivery, then log activity in the background
    await forward_item(message.from_user.id, item_id, message.bot)
    try:
        from database.crud import save_or_replace_user_message
        u = message.from_user
        await save_or_replace_user_message(
            user_id=u.id,
            content=f"📄 تحميل: {text}",
            full_name=u.full_name or "بدون اسم",
            username=u.username,
        )
    except Exception as exc:
        logger.warning("Failed to log user materials action: %s", exc)


def _resolve_chat_id(ch: str) -> int | str:
    ch = (ch or "").strip()
    if ch.startswith("chat:") and ch[5:].lstrip("-").isdigit():
        return int(ch[5:])
    if ch.startswith("-100") and ch[4:].isdigit():
        return int(ch)
    if ch.startswith("-") and ch[1:].isdigit():
        return int(ch)
    if ch.isdigit():
        return int(f"-100{ch}")
    return ch if ch.startswith("@") else f"@{ch}"


async def _copy_or_forward(bot, user_id: int, fid: int | str, mid: int) -> tuple[bool, bool]:
    """Return (sent_ok, deleted_in_channel).
    Always uses copy_message first (hides source channel/group completely).
    Never falls back to forward_message for the private warehouse group so its name stays 100% hidden."""
    try:
        await bot.copy_message(chat_id=user_id, from_chat_id=fid, message_id=int(mid))
        return True, False
    except Exception as copy_exc:
        from services.warehouse import is_warehouse_chat
        if await is_warehouse_chat(fid):
            err_s = str(copy_exc).lower()
            is_deleted = any(
                k in err_s
                for k in ("message to copy not found", "message_id_invalid", "message not found")
            )
            logger.warning(
                "Warehouse copy_message failed (hidden group, msg_id=%s) for user %s: %s",
                mid, user_id, copy_exc,
            )
            return False, is_deleted
        try:
            await bot.forward_message(chat_id=user_id, from_chat_id=fid, message_id=int(mid))
            return True, False
        except Exception as fwd_exc:
            err_s = f"{copy_exc} {fwd_exc}".lower()
            is_deleted = any(
                k in err_s
                for k in ("message to copy not found", "message to forward not found", "message_id_invalid", "message not found")
            )
            is_user_blocked = any(
                k in err_s
                for k in ("bot was blocked", "user is deactivated", "forbidden: bot can't initiate")
            )
            log_fn = logger.warning if is_user_blocked else logger.error
            log_fn(
                "copy_message & forward_message failed (channel=%s, msg_id=%s) for user %s (deleted=%s): copy=%s | fwd=%s",
                fid, mid, user_id, is_deleted, copy_exc, fwd_exc,
            )
            return False, is_deleted


def _extract_link_target(link) -> tuple[int | str | None, int | None]:
    if link.channel_username and link.channel_message_id:
        return _resolve_chat_id(link.channel_username), int(link.channel_message_id)
    m = LINK_REGEX.search(link.link or "")
    if m:
        return _resolve_chat_id(m.group(1)), int(m.group(2))
    return None, None


async def forward_item(user_id: int, item_id: int, bot) -> None:
    # Read directly from the in-memory cached materials tree (0 DB round-trips!)
    mats = await get_all_materials()
    item = next((x for x in mats["items"] if x.id == item_id), None)
    if not item:
        await bot.send_message(chat_id=user_id, text="❌ المحتوى غير موجود.")
        return
    links = sorted(
        (lnk for lnk in mats["links"] if lnk.content_item_id == item_id),
        key=lambda l: (getattr(l, "order_index", 0) or 0, l.id),
    )
    if not links:
        await bot.send_message(chat_id=user_id, text="❌ لا توجد روابط لهذا المحتوى.")
        return

    deleted_links_count = 0
    sent_count = 0

    async def forward_one(link):
        nonlocal deleted_links_count, sent_count
        was_deleted = False
        try:
            ch = link.channel_username
            mid = link.channel_message_id
            if ch and mid:
                fid = _resolve_chat_id(ch)
                ok, is_del = await _copy_or_forward(bot, user_id, fid, int(mid))
                if ok:
                    sent_count += 1
                    return
                if is_del:
                    was_deleted = True
            m = LINK_REGEX.search(link.link or "")
            if m:
                ch2, mid2 = m.group(1), int(m.group(2))
                fid2 = _resolve_chat_id(ch2)
                ok2, is_del2 = await _copy_or_forward(bot, user_id, fid2, mid2)
                if ok2:
                    sent_count += 1
                    return
                if is_del2:
                    was_deleted = True
        except Exception as exc:
            logger.warning("forward_one link failed (%s) for user %s: %s", link.link, user_id, exc)
        if was_deleted:
            deleted_links_count += 1
            try:
                await remove_content_link(link.id)
            except Exception:
                pass
            return
        if link.link and link.link.startswith("http"):
            await bot.send_message(chat_id=user_id, text=f"🔗 {link.link}", disable_web_page_preview=False, parse_mode=None)
            sent_count += 1

    # Fast batching: group consecutive strictly-ascending message IDs from the same channel
    # into a single Telegram copy_messages API call (up to 100 files in ~200ms!)
    i = 0
    n = len(links)
    while i < n:
        fid0, mid0 = _extract_link_target(links[i])
        if fid0 is not None and mid0 is not None:
            batch_links = [links[i]]
            batch_mids = [mid0]
            j = i + 1
            while j < n and len(batch_mids) < 100:
                fid_j, mid_j = _extract_link_target(links[j])
                if fid_j == fid0 and mid_j is not None and mid_j > batch_mids[-1]:
                    batch_links.append(links[j])
                    batch_mids.append(mid_j)
                    j += 1
                else:
                    break
            if len(batch_mids) >= 2:
                try:
                    await bot.copy_messages(chat_id=user_id, from_chat_id=fid0, message_ids=batch_mids)
                    sent_count += len(batch_mids)
                    i = j
                    continue
                except Exception:
                    # Fallback to per-item copy/forward so individual deleted links are cleaned up
                    pass
        await forward_one(links[i])
        i += 1

    if deleted_links_count > 0 and sent_count == 0:
        try:
            await remove_content_item(item_id)
        except Exception:
            pass
        await bot.send_message(chat_id=user_id, text="⚠️ عذراً، هذا الشيت تم حذفه من القناة.")
    logger.info("Forwarded %d links for content item %s to user %s in order", sent_count, item_id, user_id)


# ─── Edit content (ReplyKeyboard with inline cancel) ───

def cancel_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="إلغاء", callback_data="edit:cancel")]])


async def _extract_and_save_forwarded_message(message: Message, item_id: int) -> bool:
    """Save any forwarded or directly sent message (Poll, Quiz, PDF, photo, video, audio, voice, text, etc.) as a content link."""
    try:
        fo = getattr(message, "forward_origin", None)
        f_chat = getattr(fo, "chat", None) or getattr(message, "forward_from_chat", None)
        f_mid = getattr(fo, "message_id", None) or getattr(message, "forward_from_message_id", None)

        ch_store = None
        mid_store = None
        url_store = None

        has_media_or_fwd = bool(
            (f_chat and f_mid)
            or fo is not None
            or message.poll
            or message.document
            or message.photo
            or message.video
            or message.audio
            or message.voice
            or message.animation
            or message.sticker
        )
        if not has_media_or_fwd:
            return False

        # Auto-publish directly into the configured Warehouse Forum Supergroup (e.g. شيتات نافذى)
        # under the subject's Topic with a clean folder/item header, and store the real t.me/c/... link!
        try:
            from services.warehouse import publish_message_to_warehouse
            published = await publish_message_to_warehouse(message.bot, message, item_id)
            if published:
                url_store, ch_store, mid_store = published
        except Exception as pub_err:
            logger.warning("Warehouse auto-publish fallback: %s", pub_err)

        if not ch_store or not mid_store:
            if f_chat and f_mid:
                uname = getattr(f_chat, "username", None)
                raw_cid = str(f_chat.id)
                if uname:
                    url_store = f"https://t.me/{uname}/{f_mid}"
                    ch_store = f"@{uname}"
                else:
                    short_id = raw_cid[4:] if raw_cid.startswith("-100") else raw_cid.lstrip("-")
                    url_store = f"https://t.me/c/{short_id}/{f_mid}"
                    ch_store = raw_cid
                mid_store = int(f_mid)
            else:
                # Fallback if no warehouse is configured yet
                ch_store = f"chat:{message.chat.id}"
                mid_store = int(message.message_id)
                kind = "استبيان" if message.poll else ("ملف" if message.document else "منشور")
                url_store = f"📌 {kind} محوّل (#{message.message_id})"

        if not ch_store or not mid_store:
            return False

        await add_content_link(item_id, url_store, str(ch_store), int(mid_store))
        await save_admin_action(
            message.from_user.id,
            message.from_user.full_name or "",
            "add_link_content",
            f"🔗 محتوى #{item_id}: {url_store[:80]}",
        )
        # Index directly in background from captured message (0 chat forwards, 0 deletes, instant!)
        try:
            from handlers.ai import index_single_sheet_message, snapshot_sheet_message_meta
            snap = snapshot_sheet_message_meta(message)
            if snap:
                _spawn(index_single_sheet_message(message.bot, None, "مادة", "شيت", item_id=item_id, meta=snap))
        except Exception as idx_err:
            logger.warning("Auto-index forwarded message failed: %s", idx_err)
        return True
    except Exception as e:
        logger.exception("_extract_and_save_forwarded_message failed: %s", e)
        return False


@router.message(MState.edit_menu, PermissionFilter("can_manage"))
async def edit_menu_handler(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    item_id = data.get("edit_item_id")
    if not item_id:
        await state.set_state(MState.browsing)
        await render_admin(message, data.get("folder_id"))
        return
    text = (message.text or message.caption or "").strip()

    if text == "تغيير الاسم":
        await state.set_state(EditContentState.edit_title)
        await message.answer("✏️ أرسل الاسم الجديد:", reply_markup=cancel_inline_kb())

    elif text == "إضافة رابط":
        await state.set_state(EditContentState.add_link)
        await message.answer(
            "🔗 أرسل رابط المنشور (أو قم بتحويل المنشور / الاستبيان / الملف مباشرة من القناة إلى هنا):",
            reply_markup=cancel_inline_kb(),
        )

    elif text == "ترتيب الروابط":
        links = await get_content_links(item_id)
        if len(links) < 2:
            await message.answer("يوجد أقل من رابطين للترتيب.", reply_markup=content_edit_kb())
            return
        listing = "\n".join(f"{idx}. {lnk.link}" for idx, lnk in enumerate(links, 1))
        await state.set_state(EditContentState.reorder_links)
        await message.answer(
            f"ترتيب الروابط/الشيتات:\n\n"
            f"{listing}\n\n"
            "طريقة الترتيب:\n"
            "اكتب أرقام الروابط بالترتيب الجديد الذي تريده مفصولة بمسافة في رسالة واحدة.\n"
            "مثال: إذا أردت الرابع أولاً ثم الأول ثم الثاني ثم الثالث اكتب:\n"
            "4 1 2 3\n\n"
            "(أو اضغط رجوع للإلغاء)",
            reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True),
            parse_mode=None,
        )

    elif text == "حذف رابط":
        links = await get_content_links(item_id)
        if not links:
            await message.answer("❌ لا توجد روابط للحذف.", reply_markup=content_edit_kb())
            return
        t = "📋 الروابط:\n"
        for idx, lnk in enumerate(links, 1):
            t += f"{idx}. {lnk.link}\n"
        t += "\nأرسل رقم الرابط لحذفه:"
        await state.set_state(EditContentState.delete_link)
        await message.answer(t, reply_markup=cancel_inline_kb())

    elif text == "حذف المحتوى":
        item = await get_content_item(item_id)
        name = item.title if item else "المحتوى"
        confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="نعم، احذف", callback_data=f"confirm_delete_item:{item_id}"),
             InlineKeyboardButton(text="إلغاء", callback_data="edit:cancel")]
        ])
        await message.answer(f"🗑 هل أنت متأكد من حذف «{name}»؟", reply_markup=confirm_kb)

    elif text == "رجوع":
        await state.set_state(MState.browsing)
        await render_admin(message, data.get("folder_id"))

    else:
        # Support direct forwarding (Polls, files, posts) or pasting links right inside edit_menu (including batch forwards!)
        if text and LINK_REGEX.search(text):
            urls = [u.strip() for u in text.split("\n") if u.strip()]
            results = await asyncio.gather(*(_add_one_link(message, item_id, url) for url in urls))
            added = sum(1 for ok in results if ok)
            if added:
                links = await get_content_links(item_id)
                t = f"✅ تمت إضافة {added} رابط.\n" + "\n".join(f"{idx}. {lnk.link}" for idx, lnk in enumerate(links, 1))
                await message.answer(t, reply_markup=content_edit_kb())
                return
        if await _extract_and_save_forwarded_message(message, item_id):
            links = await get_content_links(item_id)
            t = "✅ تم حفظ المنشور/الاستبيان المحوّل بنجاح!\n" + "\n".join(f"{idx}. {lnk.link}" for idx, lnk in enumerate(links, 1))
            await message.answer(t, reply_markup=content_edit_kb())
            return
        await message.answer("❌ اختر من الأزرار أو حوّل المنشور/الاستبيان مباشرة.", reply_markup=content_edit_kb())


@router.callback_query(PermissionFilter("can_manage"), F.data == "edit:cancel")
async def edit_cancel_cb(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    item_id = data.get("edit_item_id")
    if not item_id:
        await state.set_state(MState.browsing)
        await render_admin(callback.message, data.get("folder_id"))
    else:
        await state.set_state(MState.edit_menu)
        await callback.message.answer("🔙 تم الإلغاء.", reply_markup=content_edit_kb())
    await callback.answer()


@router.message(EditContentState.edit_title, PermissionFilter("can_manage"))
async def edit_title_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    item_id = data.get("edit_item_id")
    new_title = (message.text or "").strip()
    if new_title in ("رجوع", "🔙 رجوع"):
        await state.set_state(MState.edit_menu)
        await message.answer("🔙 تم الإلغاء.", reply_markup=content_edit_kb())
        return
    await update_content_item_title(item_id, new_title)
    await save_admin_action(message.from_user.id, message.from_user.full_name or "", "edit_content_title", f"✏️ محتوى #{item_id} ← {new_title}")
    await state.update_data(edit_item_title=new_title)
    links = await get_content_links(item_id)
    t = f"✅ تم تحديث الاسم.\n📄 {new_title}\n{'═' * 15}\n"
    for idx, lnk in enumerate(links, 1):
        t += f"{idx}. {lnk.link}\n"
    await state.set_state(MState.edit_menu)
    await message.answer(t, reply_markup=content_edit_kb())


@router.message(EditContentState.add_link, PermissionFilter("can_manage"))
async def edit_addlink_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    item_id = data.get("edit_item_id")
    uid = message.from_user.id
    text = (message.text or message.caption or "").strip()
    if text in ("رجوع", "🔙 رجوع"):
        old = _BULK_LINK_BUFFERS.pop(uid, None)
        if old and old.get("task") and not old["task"].done():
            old["task"].cancel()
        await state.set_state(MState.edit_menu)
        await message.answer("تم العودة لقائمة تعديل المحتوى.", reply_markup=content_edit_kb())
        return

    # 1) If URLs were pasted explicitly, process them immediately in order
    if text and LINK_REGEX.search(text):
        urls = [u.strip() for u in text.split("\n") if u.strip()]
        added = 0
        failed = 0
        for url in urls:
            if await _add_one_link(message, item_id, url):
                added += 1
            else:
                failed += 1
        t = f"تمت إضافة {added} رابط بالترتيب" + ("." if not failed else f"، فشل {failed} رابط غير صالح.")
        if added:
            links = await get_content_links(item_id)
            t += "\n" + "\n".join(f"{idx}. {lnk.link}" for idx, lnk in enumerate(links, 1))
        await message.answer(t + "\n\nيمكنك إضافة المزيد أو الضغط على رجوع.", parse_mode=None)
        return

    # 2) Otherwise buffer forwarded/uploaded files so bulk forwards stay in exact order
    entry = _BULK_LINK_BUFFERS.get(uid)
    if entry is None:
        entry = {"item_id": item_id, "messages": [], "task": None, "last_msg": message}
        _BULK_LINK_BUFFERS[uid] = entry

    entry["messages"].append(message)
    entry["last_msg"] = message

    if entry["task"] and not entry["task"].done():
        entry["task"].cancel()

    async def _flush_bulk_links() -> None:
        try:
            await asyncio.sleep(1.1)
            cur = _BULK_LINK_BUFFERS.pop(uid, None)
            if not cur or not cur["messages"]:
                return
            ordered = sorted(cur["messages"], key=_sort_key_for_message)
            saved = 0
            for m in ordered:
                if await _extract_and_save_forwarded_message(m, cur["item_id"]):
                    saved += 1
            if saved:
                links = await get_content_links(cur["item_id"])
                t = f"تم حفظ {saved} ملف/منشور بالترتيب (الإجمالي: {len(links)}).\nيمكنك تحويل المزيد الآن أو الضغط على رجوع."
                await cur["last_msg"].answer(t, parse_mode=None)
            else:
                await cur["last_msg"].answer("تعذر حفظ الرسالة. أرسل رابطاً أو حوّل ملفاً من القناة، أو اضغط رجوع.")
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Bulk link forward error: %s", exc)

    entry["task"] = asyncio.create_task(_flush_bulk_links())


async def _add_one_link(message: Message, item_id: int, url: str) -> bool:
    """Verify (forward) a t.me post and save it as a link — called in parallel."""
    try:
        match = LINK_REGEX.search(url)
        if not match:
            return False
        ch, msg_id = match.group(1), int(match.group(2))
        chat_id = _resolve_chat_id(ch)
        await add_content_link(item_id, url, str(chat_id), msg_id)
        await save_admin_action(message.from_user.id, message.from_user.full_name or "",
                                "add_link_content", f"🔗 محتوى #{item_id}: {url[:80]}")
        try:
            fwd = await message.bot.forward_message(
                chat_id=message.chat.id,
                from_chat_id=chat_id,
                message_id=msg_id,
                disable_notification=True,
            )
            from handlers.ai import index_single_sheet_message, snapshot_sheet_message_meta
            snap = snapshot_sheet_message_meta(fwd)
            try:
                await fwd.delete()
            except Exception:
                pass
            if snap:
                _spawn(index_single_sheet_message(message.bot, None, "مادة", "شيت", item_id=item_id, meta=snap))
        except Exception:
            pass
        return True
    except Exception as e:
        logger.exception("add_one_link failed for %s: %s", url[:60], e)
        return False


@router.message(EditContentState.delete_link, PermissionFilter("can_manage"))
async def edit_dellink_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    item_id = data.get("edit_item_id")
    text = (message.text or "").strip()
    if text == "رجوع":
        await state.set_state(MState.edit_menu)
        await message.answer("🔙 تم الإلغاء.", reply_markup=content_edit_kb())
        return
    links = await get_content_links(item_id)
    try:
        idx = int((message.text or "").strip()) - 1
        if idx < 0 or idx >= len(links):
            raise ValueError
    except ValueError:
        await message.answer("❌ رقم غير صالح.")
        return
    await remove_content_link(links[idx].id)
    await save_admin_action(message.from_user.id, message.from_user.full_name or "", "remove_link_content", f"➖ محتوى #{item_id}: {links[idx].link[:80]}")
    links = await get_content_links(item_id)
    t = "✅ تم حذف الرابط.\n"
    for idx, lnk in enumerate(links, 1):
        t += f"{idx}. {lnk.link}\n"
    await state.set_state(MState.edit_menu)
    await message.answer(t, reply_markup=content_edit_kb())


@router.message(EditContentState.reorder_links, PermissionFilter("can_manage"))
async def edit_reorder_links_save(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    item_id = data.get("edit_item_id")
    text = (message.text or "").strip()
    if not item_id:
        await state.set_state(MState.browsing)
        await render_admin(message, data.get("folder_id"))
        return
    if text in ("رجوع", "🔙 رجوع"):
        await state.set_state(MState.edit_menu)
        await message.answer("تم العودة لقائمة تعديل المحتوى.", reply_markup=content_edit_kb())
        return

    links = await get_content_links(item_id)
    n = len(links)
    tokens = [t for t in re.split(r"[\s,،]+", text) if t]
    try:
        nums = [int(t) for t in tokens]
    except ValueError:
        await message.answer(f"أرسل أرقاماً فقط بين 1 و {n} مفصولة بمسافة (مثال: 2 1 3).")
        return

    if not nums or any(x < 1 or x > n for x in nums) or len(set(nums)) != len(nums):
        await message.answer(f"تأكد أن الأرقام صحيحة وغير مكررة بين 1 و {n}.")
        return

    for x in range(1, n + 1):
        if x not in nums:
            nums.append(x)

    ordered_ids = [links[x - 1].id for x in nums]
    await reorder_content_links(item_id, ordered_ids)
    _spawn(save_admin_action(
        message.from_user.id,
        message.from_user.full_name or "",
        "reorder_links",
        f"ترتيب روابط محتوى #{item_id}",
    ))
    new_links = await get_content_links(item_id)
    t = "تم حفظ الترتيب الجديد للروابط بنجاح:\n\n" + "\n".join(
        f"{idx}. {lnk.link}" for idx, lnk in enumerate(new_links, 1)
    )
    await state.set_state(MState.edit_menu)
    await message.answer(t, reply_markup=content_edit_kb(), parse_mode=None)


# ─── Owner-only: Export & migrate Materials tree to Forum Supergroup Warehouse ───

@router.message(OwnerFilter(), F.text == "/warehouse")
async def warehouse_export_start(message: Message, state: FSMContext) -> None:
    from services.warehouse import is_warehouse_running
    if is_warehouse_running():
        await message.answer("⏳ عملية الترحيل إلى المستودع تعمل بالفعل في الخلفية حالياً، انتظر اكتمالها.")
        return
    await state.set_state(MState.warehouse_target)
    await message.answer(
        "📦 <b>ترحيل شجرة الشيتات إلى مجموعة المستودع (Topics)</b>\n\n"
        "أرسل لي الآن رابط أي رسالة من مجموعة «شيتات نافذى» (مثل <code>https://t.me/c/5659738038/1</code>)\n"
        "أو أرسل رقم معرف المجموعة (مثل <code>-100...</code>).\n\n"
        "⚠️ تأكد أن البوت مشرف في المجموعة ولديه صلاحية <b>إدارة المواضيع (Manage Topics)</b>.\n"
        "(اضغط رجوع للإلغاء)",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="رجوع")]], resize_keyboard=True),
    )


@router.message(MState.warehouse_target, OwnerFilter())
async def warehouse_export_receive_target(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if text in ("رجوع", "🔙 رجوع"):
        await state.clear()
        from handlers.admin import admin_main_keyboard
        await message.answer("تم الإلغاء.", reply_markup=await admin_main_keyboard(message.from_user.id))
        return

    chat_id: int | None = None
    m_c = re.search(r"t\.me/c/(\d+)", text)
    if m_c:
        chat_id = int(f"-100{m_c.group(1)}")
    elif text.startswith("-100") and text[4:].isdigit():
        chat_id = int(text)
    elif text.lstrip("-").isdigit():
        raw_num = text.lstrip("-")
        chat_id = int(f"-100{raw_num}")
    else:
        fo = getattr(message, "forward_origin", None)
        f_chat = getattr(fo, "chat", None) or getattr(message, "forward_from_chat", None)
        if f_chat and getattr(f_chat, "id", None):
            chat_id = int(f_chat.id)

    if chat_id is None:
        await message.answer("❌ لم أتمكن من استخراج معرف المجموعة. انسخ رابط أي رسالة من المجموعة وأرسله هنا (مثل https://t.me/c/...).")
        return

    try:
        chat = await message.bot.get_chat(chat_id)
    except Exception:
        await message.answer("❌ لا يمكنني الوصول إلى هذه المجموعة. تأكد أن البوت مشرف فيها وأن المعرف صحيح.")
        return

    if not getattr(chat, "is_forum", False):
        await message.answer("❌ نظام المواضيع (Topics) غير مفعّل في هذه المجموعة. فعّل Topics من إعدادات المجموعة أولاً.")
        return

    from services.warehouse import _build_export_plan
    mats = await get_all_materials()
    plan = _build_export_plan(mats)
    total_topics = len(plan)
    total_links = sum(len(entry["links"]) for entries in plan.values() for entry in entries)
    if total_topics == 0:
        await message.answer("❌ لا توجد شيتات لترحيلها حالياً.")
        await state.clear()
        return

    await state.update_data(warehouse_chat_id=chat.id, warehouse_title=chat.title or str(chat.id))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ نسخ وتحديث روابط البوت للمستودع", callback_data=f"wh_go:{chat.id}:1")],
        [InlineKeyboardButton(text="📋 نسخ فقط (بدون تغيير الروابط الحالية)", callback_data=f"wh_go:{chat.id}:0")],
        [InlineKeyboardButton(text="🔗 ربط كمستودع رفع تلقائي فقط (بدون ترحيل)", callback_data=f"wh_bind:{chat.id}")],
        [InlineKeyboardButton(text="إلغاء", callback_data="wh_cancel")],
    ])
    est_min = max(1, round((total_links * 3.2) / 60))
    await message.answer(
        f"📦 <b>معاينة الترحيل إلى المستودع:</b>\n\n"
        f"• المجموعة: <b>{html_mod.escape(chat.title or str(chat.id))}</b> (<code>{chat.id}</code>)\n"
        f"• عدد المواضيع (المواد) التي ستُنشأ: <b>{total_topics}</b>\n"
        f"• إجمالي الشيتات/الملفات: <b>{total_links}</b>\n"
        f"• الوقت التقريبي بالخلفية: ~<b>{est_min} دقيقة</b> (لمراعاة حدود تليجرام بدون حظر)\n\n"
        "سيتم فصل «النصفي» و«النهائي» بعناوين واضحة داخل موضوع كل مادة، وأي ملف يتعذر نسخه سيبقى على رابطه القديم بأمان.\n"
        "اختر طريقة التنفيذ:",
        reply_markup=kb,
    )


@router.callback_query(OwnerFilter(), F.data == "wh_cancel")
async def warehouse_export_cancel_cb(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text("✅ تم إلغاء الترحيل.")
    await callback.answer()


@router.callback_query(OwnerFilter(), F.data.startswith("wh_bind:"))
async def warehouse_bind_only_cb(callback: CallbackQuery, state: FSMContext) -> None:
    from services.warehouse import set_warehouse_chat
    parts = callback.data.split(":")
    if len(parts) != 2:
        await callback.answer()
        return
    wh_chat_id = int(parts[1])
    await set_warehouse_chat(wh_chat_id)
    await state.clear()
    await callback.answer("تم ربط المستودع بنجاح!")
    await callback.message.edit_text(
        "✅ تم ربط المجموعة كمستودع تلقائي للبوت بنجاح!\n\n"
        "الآن أي شيت أو ملف ترسله أو تحوّله للبوت داخل «إدارة المواد» سيتم نشره تلقائياً في موضوع المادة المناسب مع كتابة اسم المادة والقسم والمحتوى، وحفظ رابطه الفعلي مباشرة."
    )


@router.callback_query(OwnerFilter(), F.data.startswith("wh_go:"))
async def warehouse_export_go_cb(callback: CallbackQuery, state: FSMContext) -> None:
    from services.warehouse import is_warehouse_running, export_materials_to_warehouse
    if is_warehouse_running():
        await callback.answer("عملية الترحيل تعمل بالفعل!", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    wh_chat_id = int(parts[1])
    update_links = parts[2] == "1"
    await state.clear()
    await callback.answer("بدأ الترحيل في الخلفية!")
    status_msg = await callback.message.edit_text(
        "⏳ بدأ إنشاء المواضيع وترحيل الشيتات إلى المستودع في الخلفية...\n"
        "يمكنك استخدام البوت بشكل طبيعي وسأحدّث لك التقدم هنا تلقائياً."
    )
    _spawn(
        export_materials_to_warehouse(
            bot=callback.bot,
            warehouse_chat_id=wh_chat_id,
            status_chat_id=status_msg.chat.id,
            status_msg_id=status_msg.message_id,
            update_db_links=update_links,
        )
    )


# ─── Back ───

async def handle_back(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    fid = data.get("folder_id")
    await state.set_state(MState.browsing)
    if fid:
        data_all = await get_all_materials()
        f = next((x for x in data_all["folders"] if x.id == fid), None)
        pid = f.parent_id if f else None
        await state.update_data(folder_id=pid)
        await render_admin(message, pid)
    else:
        from handlers.admin import admin_main_keyboard as main_kb
        await state.clear()
        await message.answer("🔝 القائمة الرئيسية", reply_markup=await main_kb(message.from_user.id))


async def _tree_view(folder_id: int | None) -> tuple[list, list, object | None]:
    """One bulk fetch (cached): returns (folders, items, folder) for nav."""
    from database.crud import get_all_materials
    data = await get_all_materials()
    folders = sorted(
        (f for f in data["folders"] if f.parent_id == folder_id),
        key=lambda x: (getattr(x, "order_index", 0) or 0, x.id),
    )
    items = (
        sorted(
            (i for i in data["items"] if i.folder_id == folder_id),
            key=lambda x: (getattr(x, "order_index", 0) or 0, x.id),
        )
        if folder_id is not None
        else []
    )
    f = next((x for x in data["folders"] if x.id == folder_id), None) if folder_id is not None else None
    return folders, items, f


# ─── Student ───

class SState(StatesGroup):
    browsing = State()


@router.message(F.text == "نَافِذَةُ المَوَادَ")
async def student_browse(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not is_in_user_mode(user.id) and (user.id in settings.admin_ids or await is_admin_user(user.id)):
        from handlers.admin import admin_main_keyboard
        await state.clear()
        await message.answer("القائمة الرئيسية", reply_markup=await admin_main_keyboard(user.id))
        return
    if not is_materials_active():
        await message.answer("❌ ميزة المواد متوقفة.")
        return
    folders, _, _ = await _tree_view(None)
    if not folders:
        await message.answer("❌ لا توجد مواد بعد.")
        return
    await state.set_state(SState.browsing)
    await state.update_data(folder_id=None)
    await message.answer("نَافِذَةُ المَوَادَ:", reply_markup=student_kb(folders, []))


@router.message(SState.browsing, F.text == "رجوع")
async def student_back(message: Message, state: FSMContext) -> None:
    try:
        data = await state.get_data()
        fid = data.get("folder_id")
        if fid:
            data_all = await get_all_materials()
            f = next((x for x in data_all["folders"] if x.id == fid), None)
            pid = f.parent_id if f else None
            await state.update_data(folder_id=pid)
            if pid:
                subs, items, pf = await _tree_view(pid)
                custom_reply = getattr(pf, "reply_text", None) if pf else None
                await message.answer(custom_reply if custom_reply else f"📍 {pf.name}",
                                     reply_markup=student_kb(subs, items))
                return
            folders, _, _ = await _tree_view(None)
            await message.answer("نَافِذَةُ المَوَادَ:", reply_markup=student_kb(folders, []))
            return
        await state.clear()
        user_obj = message.from_user
        if not is_in_user_mode(user_obj.id) and (user_obj.id in settings.admin_ids or await is_admin_user(user_obj.id)):
            from handlers.admin import admin_main_keyboard
            await message.answer("🔝 القائمة الرئيسية", reply_markup=await admin_main_keyboard(user_obj.id))
        else:
            await message.answer("🔝 القائمة الرئيسية", reply_markup=main_keyboard(user_obj.id))
    except Exception as e:
        logger.exception("student_back error: %s", e)
        await state.clear()
        user_obj = message.from_user
        if not is_in_user_mode(user_obj.id) and (user_obj.id in settings.admin_ids or await is_admin_user(user_obj.id)):
            from handlers.admin import admin_main_keyboard
            await message.answer("🔝 القائمة الرئيسية", reply_markup=await admin_main_keyboard(user_obj.id))
        else:
            await message.answer("🔝 القائمة الرئيسية", reply_markup=main_keyboard(user_obj.id))


@router.message(SState.browsing)
async def student_navigate(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        return

    if text in ("/start",):
        await state.clear()
        from handlers.start import _admin_kb
        from database.crud import get_or_create_user
        user = message.from_user
        await get_or_create_user(
            user_id=user.id,
            full_name=user.full_name or "بدون اسم",
            username=user.username,
        )
        is_super = user.id in settings.admin_ids
        if not is_in_user_mode(user.id) and (is_super or await is_admin_user(user.id)):
            await message.answer("مرحباً.", reply_markup=await _admin_kb(user.id))
        else:
            from keyboards.reply import main_keyboard
            await message.answer("مرحباً.", reply_markup=main_keyboard(user.id))
        return

    data = await state.get_data()
    pid = data.get("folder_id")
    folders, items, _ = await _tree_view(pid)

    folder_match = [f for f in folders if f.name == text]
    item_match = [i for i in items if (i.title or "محتوى") == text]
    if folder_match:
        fid = folder_match[0].id
        await state.update_data(folder_id=fid)
        subs, content, f = await _tree_view(fid)
        custom_reply = getattr(f, "reply_text", None) if f else None
        display = custom_reply if custom_reply else f"📍 {f.name}"
        try:
            from database.crud import save_or_replace_user_message
            u = message.from_user
            _spawn(save_or_replace_user_message(
                user_id=u.id,
                content=f"📁 تصفح مجلد: {f.name}",
                full_name=u.full_name or "بدون اسم",
                username=u.username,
            ))
        except Exception:
            pass
        await message.answer(display, reply_markup=student_kb(subs, content))
    elif item_match:
        _spawn(_forward_with_log(message, item_match[0].id, text))
    else:
        user_obj = message.from_user
        if not is_in_user_mode(user_obj.id) and (user_obj.id in settings.admin_ids or await is_admin_user(user_obj.id)):
            await state.clear()
            from handlers.admin import admin_main_keyboard
            await message.answer("القائمة الرئيسية", reply_markup=await admin_main_keyboard(user_obj.id))
            return
        from keyboards.reply import main_keyboard
        from handlers.messages import ContactState
        if text in ("نَافِذَة التَّوَاصُل", "نَافِذَةُ المَوَادَ", "نَافِذَةُ الكُوِيزَات", "التواصل", "الإعدادات", "الطلبات المرسلة", "نَافِذَة الـ AI"):
            await state.clear()
            if text == "نَافِذَةُ الكُوِيزَات":
                from handlers.quiz import quiz_student_entry
                await quiz_student_entry(message, state)
                return
            if text == "نَافِذَة التَّوَاصُل":
                from handlers.messages import contact_prompt
                await contact_prompt(message, state)
                return
            if text == "نَافِذَةُ المَوَادَ":
                from database.crud import is_materials_active
                if not is_materials_active():
                    await message.answer("المواد غير متاحة حاليًا.", reply_markup=main_keyboard())
                    return
                top_folders = await get_folders(None)
                await state.set_state(SState.browsing)
                await state.update_data(folder_id=None)
                await message.answer("نَافِذَةُ المَوَادَ:", reply_markup=student_kb(top_folders, []))
                return
            if text == "نَافِذَة الـ AI":
                from handlers.ai import ai_user_start
                await ai_user_start(message, state)
                return
            if not is_in_user_mode(message.from_user.id) and (await is_admin_user(message.from_user.id) or message.from_user.id in settings.admin_ids):
                from handlers.admin import settings_button, admin_main_keyboard
                await message.answer("القائمة الرئيسية", reply_markup=await admin_main_keyboard(message.from_user.id))
            else:
                await message.answer("القائمة الرئيسية", reply_markup=main_keyboard(message.from_user.id))
            return
        await message.answer(
            f"⚠️ '{text}' غير موجود. تم تحديث القائمة:",
            reply_markup=student_kb(folders, items),
        )
