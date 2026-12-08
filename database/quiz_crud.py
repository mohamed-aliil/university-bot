import json
from pathlib import Path
from sqlalchemy import select, delete, func
from sqlalchemy.orm import selectinload

from .database import async_session
from .models import QuizFolder, Quiz, QuizQuestion, QuizAttempt
from .crud import get_bot_setting, set_bot_setting

QUIZ_HIDDEN_FILE = Path(__file__).parent.parent / "data" / ".quiz_hidden"
QUIZ_ACTIVE_FILE = Path(__file__).parent.parent / "data" / ".quiz_inactive"

DEFAULT_BRANDING_TEXT = "#نافذة"


# ─── Sync helpers for fast keyboard rendering ───

def is_quiz_hidden() -> bool:
    return QUIZ_HIDDEN_FILE.exists()


def set_quiz_hidden_local(hidden: bool) -> None:
    QUIZ_HIDDEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if hidden:
        QUIZ_HIDDEN_FILE.touch()
    else:
        QUIZ_HIDDEN_FILE.unlink(missing_ok=True)


def is_quiz_active() -> bool:
    return not QUIZ_ACTIVE_FILE.exists()


def set_quiz_active_local(active: bool) -> None:
    QUIZ_ACTIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if active:
        QUIZ_ACTIVE_FILE.unlink(missing_ok=True)
    else:
        QUIZ_ACTIVE_FILE.touch()


# ─── Persisted Quiz Settings (DB + local sync) ───

async def sync_quiz_settings_from_db() -> None:
    """Sync quiz active/hidden flags from DB on startup (survives Render redeploys)."""
    active_val = await get_bot_setting("quiz_active")
    if active_val is not None:
        set_quiz_active_local(active_val != "0")
    hidden_val = await get_bot_setting("quiz_hidden")
    if hidden_val is not None:
        set_quiz_hidden_local(hidden_val == "1")


async def set_quiz_active(active: bool) -> None:
    set_quiz_active_local(active)
    await set_bot_setting("quiz_active", "1" if active else "0")


async def set_quiz_hidden(hidden: bool) -> None:
    set_quiz_hidden_local(hidden)
    await set_bot_setting("quiz_hidden", "1" if hidden else "0")


async def get_quiz_protect_content() -> bool:
    val = await get_bot_setting("quiz_protect_content")
    if val is None:
        return True  # Protected by default to prevent stealing/forwarding
    return val == "1"


async def set_quiz_protect_content(enabled: bool) -> None:
    await set_bot_setting("quiz_protect_content", "1" if enabled else "0")


async def get_quiz_branding_enabled() -> bool:
    val = await get_bot_setting("quiz_branding_enabled")
    if val is None:
        return True  # Branding enabled by default
    return val == "1"


async def set_quiz_branding_enabled(enabled: bool) -> None:
    await set_bot_setting("quiz_branding_enabled", "1" if enabled else "0")


async def get_quiz_branding_text(bot_username: str | None = None) -> str:
    val = await get_bot_setting("quiz_branding_text")
    if val and val.strip():
        return val.strip()
    if bot_username:
        uname = bot_username.lstrip("@")
        return f"{DEFAULT_BRANDING_TEXT} | @{uname}"
    return DEFAULT_BRANDING_TEXT


async def set_quiz_branding_text(text: str) -> None:
    await set_bot_setting("quiz_branding_text", text.strip())


async def get_quiz_default_timer() -> int:
    """Default open_period in seconds (0 = no timer)."""
    val = await get_bot_setting("quiz_default_timer")
    try:
        return int(val) if val is not None else 0
    except ValueError:
        return 0


async def set_quiz_default_timer(seconds: int) -> None:
    await set_bot_setting("quiz_default_timer", str(max(0, seconds)))


async def get_quiz_delivery_mode() -> str:
    """'sequential' (one-by-one with score) or 'batch' (all questions at once)."""
    val = await get_bot_setting("quiz_delivery_mode")
    return val if val in ("sequential", "batch") else "sequential"


async def set_quiz_delivery_mode(mode: str) -> None:
    await set_bot_setting("quiz_delivery_mode", mode if mode in ("sequential", "batch") else "sequential")


async def get_quiz_branding_place() -> str:
    """'question', 'explanation', or 'both'."""
    val = await get_bot_setting("quiz_branding_place")
    return val if val in ("question", "explanation", "both") else "question"


async def set_quiz_branding_place(place: str) -> None:
    await set_bot_setting("quiz_branding_place", place if place in ("question", "explanation", "both") else "question")


async def get_quiz_default_shuffle() -> bool:
    val = await get_bot_setting("quiz_default_shuffle")
    return val == "1"


async def set_quiz_default_shuffle(enabled: bool) -> None:
    await set_bot_setting("quiz_default_shuffle", "1" if enabled else "0")


async def get_quiz_allow_student_config() -> bool:
    val = await get_bot_setting("quiz_allow_student_config")
    return True if val is None else (val == "1")


async def set_quiz_allow_student_config(allowed: bool) -> None:
    await set_bot_setting("quiz_allow_student_config", "1" if allowed else "0")


async def get_quiz_max_questions() -> int:
    """0 = all questions; otherwise cap per attempt."""
    val = await get_bot_setting("quiz_max_questions")
    try:
        return max(0, int(val)) if val is not None else 0
    except ValueError:
        return 0


async def set_quiz_max_questions(count: int) -> None:
    await set_bot_setting("quiz_max_questions", str(max(0, count)))


# ─── Folders CRUD ───

async def add_quiz_folder(name: str, parent_id: int | None = None) -> QuizFolder:
    async with async_session() as session:
        folder = QuizFolder(name=name.strip(), parent_id=parent_id)
        session.add(folder)
        await session.commit()
        await session.refresh(folder)
        return folder


async def get_quiz_folders(parent_id: int | None = None) -> list[QuizFolder]:
    async with async_session() as session:
        if parent_id is None:
            stmt = select(QuizFolder).where(QuizFolder.parent_id.is_(None)).order_by(QuizFolder.id)
        else:
            stmt = select(QuizFolder).where(QuizFolder.parent_id == parent_id).order_by(QuizFolder.id)
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def get_quiz_folder(folder_id: int) -> QuizFolder | None:
    async with async_session() as session:
        result = await session.execute(select(QuizFolder).where(QuizFolder.id == folder_id))
        return result.scalar_one_or_none()


async def rename_quiz_folder(folder_id: int, new_name: str) -> bool:
    async with async_session() as session:
        result = await session.execute(select(QuizFolder).where(QuizFolder.id == folder_id))
        folder = result.scalar_one_or_none()
        if not folder:
            return False
        folder.name = new_name.strip()
        await session.commit()
        return True


async def remove_quiz_folder(folder_id: int) -> bool:
    async with async_session() as session:
        # Delete child folders recursively for SQLite compatibility
        async def _delete_recursive(fid: int) -> None:
            children = await session.execute(select(QuizFolder.id).where(QuizFolder.parent_id == fid))
            for (cid,) in children.all():
                await _delete_recursive(cid)
            await session.execute(delete(Quiz).where(Quiz.folder_id == fid))
            await session.execute(delete(QuizFolder).where(QuizFolder.id == fid))

        exists = await session.execute(select(QuizFolder.id).where(QuizFolder.id == folder_id))
        if not exists.scalar_one_or_none():
            return False
        await _delete_recursive(folder_id)
        await session.commit()
        return True


# ─── Quizzes & Questions CRUD ───

async def create_quiz_with_questions(
    folder_id: int,
    title: str,
    questions: list[dict],
    use_branding: bool = True,
    created_by: int | None = None,
) -> Quiz:
    async with async_session() as session:
        quiz = Quiz(
            folder_id=folder_id,
            title=title.strip(),
            use_branding=use_branding,
            created_by=created_by,
        )
        session.add(quiz)
        await session.flush()

        for idx, q in enumerate(questions):
            qq = QuizQuestion(
                quiz_id=quiz.id,
                order_index=idx,
                question_text=q["q"],
                options_json=json.dumps(q["options"], ensure_ascii=False),
                correct_option_id=int(q["answer"]),
                explanation=q.get("explanation") or None,
            )
            session.add(qq)

        await session.commit()
        await session.refresh(quiz)
        return quiz


async def get_quizzes_in_folder(folder_id: int) -> list[Quiz]:
    async with async_session() as session:
        stmt = (
            select(Quiz)
            .where(Quiz.folder_id == folder_id)
            .options(selectinload(Quiz.questions))
            .order_by(Quiz.id)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def get_quiz_with_questions(quiz_id: int) -> Quiz | None:
    async with async_session() as session:
        stmt = (
            select(Quiz)
            .where(Quiz.id == quiz_id)
            .options(selectinload(Quiz.questions))
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def rename_quiz(quiz_id: int, new_title: str) -> bool:
    async with async_session() as session:
        result = await session.execute(select(Quiz).where(Quiz.id == quiz_id))
        quiz = result.scalar_one_or_none()
        if not quiz:
            return False
        quiz.title = new_title.strip()
        await session.commit()
        return True


async def toggle_quiz_branding(quiz_id: int) -> bool | None:
    async with async_session() as session:
        result = await session.execute(select(Quiz).where(Quiz.id == quiz_id))
        quiz = result.scalar_one_or_none()
        if not quiz:
            return None
        quiz.use_branding = not bool(quiz.use_branding)
        await session.commit()
        return quiz.use_branding


async def remove_quiz(quiz_id: int) -> bool:
    async with async_session() as session:
        result = await session.execute(select(Quiz).where(Quiz.id == quiz_id))
        quiz = result.scalar_one_or_none()
        if not quiz:
            return False
        await session.delete(quiz)
        await session.commit()
        return True


# ─── Attempts & Stats ───

async def save_quiz_attempt(
    quiz_id: int,
    user_id: int,
    score: int,
    total: int,
    duration_sec: int,
) -> QuizAttempt:
    async with async_session() as session:
        attempt = QuizAttempt(
            quiz_id=quiz_id,
            user_id=user_id,
            score=score,
            total=total,
            duration_sec=duration_sec,
        )
        session.add(attempt)
        await session.commit()
        await session.refresh(attempt)
        return attempt


async def get_user_best_attempt(quiz_id: int, user_id: int) -> QuizAttempt | None:
    async with async_session() as session:
        stmt = (
            select(QuizAttempt)
            .where(QuizAttempt.quiz_id == quiz_id, QuizAttempt.user_id == user_id)
            .order_by(QuizAttempt.score.desc(), QuizAttempt.duration_sec.asc())
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def get_quiz_stats(quiz_id: int) -> dict:
    async with async_session() as session:
        total_attempts = (
            await session.execute(
                select(func.count(QuizAttempt.id)).where(QuizAttempt.quiz_id == quiz_id)
            )
        ).scalar() or 0
        avg_score = (
            await session.execute(
                select(func.avg(QuizAttempt.score)).where(QuizAttempt.quiz_id == quiz_id)
            )
        ).scalar()
        return {
            "attempts": total_attempts,
            "avg_score": round(float(avg_score), 1) if avg_score is not None else None,
        }
