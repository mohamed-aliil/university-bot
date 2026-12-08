import html as html_mod
import logging
from aiogram import Router, F
from aiogram.types import Message
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from keyboards.reply import main_keyboard, moderator_keyboard, super_admin_keyboard, admin_panel_keyboard
from database.crud import get_or_create_user, is_admin_user, get_admin_permissions, get_stats
from filters.admin import AdminFilter, UserModeAdminFilter, is_in_user_mode, set_user_mode
from config import settings

logger = logging.getLogger(__name__)
router = Router()


async def _admin_kb(user_id: int = 0):
    stats = await get_stats()
    if user_id in settings.admin_ids:
        return super_admin_keyboard(unread_count=stats["unread"])
    if user_id:
        perms = await get_admin_permissions(user_id)
        if perms:
            rank = perms.get("rank", "moderator")
            if rank == "super_admin":
                return super_admin_keyboard(unread_count=stats["unread"])
            if rank == "admin":
                return super_admin_keyboard(unread_count=stats["unread"], show_admins=False)
            return moderator_keyboard(unread_count=stats["unread"])
    return main_keyboard(user_id)


@router.message(AdminFilter(), F.text == "مستخدم")
async def switch_to_user_mode(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id
    set_user_mode(uid, True)
    await message.answer(
        "تم التبديل إلى وضع المستخدم.",
        reply_markup=main_keyboard(uid),
    )


@router.message(UserModeAdminFilter(), F.text == "مشرف")
async def switch_to_admin_mode(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id
    set_user_mode(uid, False)
    await message.answer(
        "تم التبديل إلى وضع المشرف.",
        reply_markup=await _admin_kb(uid),
    )


@router.message(CommandStart())
async def start_handler(message: Message, state: FSMContext) -> None:
    try:
        await state.clear()
        user = message.from_user
        await get_or_create_user(
            user_id=user.id,
            full_name=user.full_name or "بدون اسم",
            username=user.username,
        )

        if not is_in_user_mode(user.id):
            is_super = user.id in settings.admin_ids

            if is_super:
                welcome_text = (
                    f"أهلاً بك {html_mod.escape(user.full_name or '')} 🙋‍♂️\n\n"
                    "🔧 لوحة التحكم الخاصة بك:"
                )
                await message.answer(welcome_text, reply_markup=await _admin_kb(user.id))
                return

            is_admin_db = await is_admin_user(user.id)
            if is_admin_db:
                await message.answer(
                    f"أهلاً بك {html_mod.escape(user.full_name or '')} 🙋‍♂️\n\n"
                    "أنت مشرف في البوت.\n"
                    "استخدم الأزرار أدناه للتحكم.",
                    reply_markup=await _admin_kb(user.id),
                )
                return

        await message.answer(
            f"مرحباً {html_mod.escape(user.first_name or '')} في نَــافِـذَة | بوت.\n"
            "يمكنكم إرسال الاستفسارات عن طريق نَافِذَةُ التَّوَاصُلِ، أو الحصول على المواد الدراسية عن طريق نَافِذَةُ المَوَادِّ.\n"
            "\n"
            "تابع قناتنا الرسمية لتبقى على اطلاع بكل ما هو مهم:\n"
            "https://t.me/NafidhaView",
            reply_markup=main_keyboard(user.id),
        )
    except Exception as e:
        logger.exception("Error in start_handler: %s", e)
        await message.answer("⚠️ عذراً، حدث خطأ. يرجى المحاولة لاحقاً.", reply_markup=main_keyboard(message.from_user.id))
