import asyncio
import html as html_mod
import json
import logging
import re
from collections import OrderedDict
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter

from database.crud import (
    get_all_materials,
    get_bot_setting,
    set_bot_setting,
    update_content_link_target,
)

logger = logging.getLogger(__name__)

_LINK_RE = re.compile(r"(?:https?://)?t\.me/(?:c/)?([a-zA-Z_]\w+|\d+)/(?:\d+/)?(\d+)")

# Subfolder names that represent exam/content subdivisions INSIDE a subject topic
_SUBSECTION_KEYWORDS = (
    "نصفي",
    "النصفي",
    "ميد",
    "نهائي",
    "النهائي",
    "فاينل",
    "فاينال",
    "عملي",
    "العملي",
    "نظري",
    "النظري",
    "معمل",
    "المعمل",
    "شيتات",
    "الشيتات",
    "ملخصات",
    "الملخصات",
    "امتحانات",
    "الامتحانات",
    "اسئلة",
    "أسئلة",
    "الأسئلة",
    "تمارين",
    "التمارين",
    "محاضرات",
    "المحاضرات",
    "مراجع",
    "كتب",
    "الكتب",
    "سلايدات",
    "كويزات",
    "مراجعة",
)

_WAREHOUSE_RUNNING: bool = False
_WH_SETTING_KEY = "warehouse_config"
_WH_CONFIG_CACHE: dict[str, Any] | None = None
_LAST_HEADER_BY_THREAD: dict[tuple[int, int], tuple[str, str]] = {}


def is_warehouse_running() -> bool:
    return _WAREHOUSE_RUNNING


async def is_warehouse_chat(chat_id: int | str) -> bool:
    """Return True if `chat_id` matches the configured private warehouse supergroup."""
    cfg = await get_warehouse_config()
    wh = cfg.get("chat_id")
    if wh is None:
        return False
    try:
        return int(chat_id) == int(wh)
    except (TypeError, ValueError):
        return str(chat_id).strip() == str(wh)


async def get_warehouse_config() -> dict[str, Any]:
    global _WH_CONFIG_CACHE
    if _WH_CONFIG_CACHE is not None:
        return _WH_CONFIG_CACHE
    raw = await get_bot_setting(_WH_SETTING_KEY)
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                _WH_CONFIG_CACHE = {
                    "chat_id": int(parsed["chat_id"]) if parsed.get("chat_id") is not None else None,
                    "topics": {str(k): int(v) for k, v in (parsed.get("topics") or {}).items()},
                }
                return _WH_CONFIG_CACHE
        except Exception:
            pass
    _WH_CONFIG_CACHE = {"chat_id": None, "topics": {}}
    return _WH_CONFIG_CACHE


async def save_warehouse_config(cfg: dict[str, Any]) -> None:
    global _WH_CONFIG_CACHE
    clean = {
        "chat_id": int(cfg["chat_id"]) if cfg.get("chat_id") is not None else None,
        "topics": {str(k): int(v) for k, v in (cfg.get("topics") or {}).items()},
    }
    _WH_CONFIG_CACHE = clean
    await set_bot_setting(_WH_SETTING_KEY, json.dumps(clean, ensure_ascii=False))


async def set_warehouse_chat(chat_id: int) -> dict[str, Any]:
    cfg = await get_warehouse_config()
    if cfg.get("chat_id") != int(chat_id):
        cfg = {"chat_id": int(chat_id), "topics": {}}
    await save_warehouse_config(cfg)
    return cfg


def _split_folder_names(names: list[str]) -> tuple[str, str]:
    if not names:
        return "مواد عامة", ""
    sub_idx = len(names)
    while sub_idx > 1 and _is_subsection_name(names[sub_idx - 1]):
        sub_idx -= 1
    topic_name = names[sub_idx - 1][:120]
    subsection = " — ".join(names[sub_idx:])
    return topic_name, subsection


async def resolve_item_warehouse_path(item_id: int) -> tuple[str, str, str]:
    """Return (topic_name, subsection, item_title) for a ContentItem from cached materials tree."""
    mats = await get_all_materials()
    item = next((i for i in mats["items"] if i.id == item_id), None)
    if not item:
        return "مواد عامة", "", "محتوى"
    folders_by_id = {f.id: f for f in mats["folders"]}
    chain = []
    cur = item.folder_id
    depth = 0
    while cur is not None and depth < 12:
        fo = folders_by_id.get(cur)
        if not fo:
            break
        chain.append(fo)
        cur = fo.parent_id
        depth += 1
    chain.reverse()
    names = [f.name.strip() for f in chain if f.name and f.name.strip()]
    topic_name, subsection = _split_folder_names(names)
    return topic_name, subsection, (item.title or "محتوى").strip()


async def _ensure_topic_id(bot: Bot, cfg: dict[str, Any], topic_name: str) -> int:
    wh_chat_id = int(cfg["chat_id"])
    existing = cfg.get("topics", {}).get(topic_name)
    if existing:
        return int(existing)
    topic = await _call_with_flood_retry(
        lambda tn=topic_name: bot.create_forum_topic(chat_id=wh_chat_id, name=tn)
    )
    tid = int(topic.message_thread_id)
    cfg.setdefault("topics", {})[topic_name] = tid
    await save_warehouse_config(cfg)
    await asyncio.sleep(0.5)
    return tid


async def publish_message_to_warehouse(
    bot: Bot,
    message,
    item_id: int,
) -> tuple[str, str, int] | None:
    """Copy a directly sent/forwarded sheet into the configured Warehouse Forum Supergroup,
    creating/reusing the subject Topic and posting a clean header with subject/subsection/item name.
    Returns (t_me_url, wh_chat_id_str, new_message_id) or None if warehouse is not configured."""
    cfg = await get_warehouse_config()
    wh_chat_id = cfg.get("chat_id")
    if not wh_chat_id:
        return None

    # If the admin forwarded a message that is ALREADY from this exact warehouse group, keep its original link
    fo = getattr(message, "forward_origin", None)
    f_chat = getattr(fo, "chat", None) or getattr(message, "forward_from_chat", None)
    if f_chat and getattr(f_chat, "id", None) == int(wh_chat_id):
        return None

    wh_chat_id = int(wh_chat_id)
    wh_str = str(wh_chat_id)
    short_cid = wh_str[4:] if wh_str.startswith("-100") else wh_str.lstrip("-")

    topic_name, subsection, item_title = await resolve_item_warehouse_path(item_id)
    thread_id = await _ensure_topic_id(bot, cfg, topic_name)

    async def _send_to_thread(tid: int) -> int | None:
        header_key = (subsection, item_title)
        if _LAST_HEADER_BY_THREAD.get((wh_chat_id, tid)) != header_key:
            header_text = (
                f"📂 <b>{html_mod.escape(topic_name)}</b>"
                + (f" | {html_mod.escape(subsection)}" if subsection else "")
                + f"\n📄 <b>{html_mod.escape(item_title)}</b>"
            )
            await _call_with_flood_retry(
                lambda h=header_text, t=tid: bot.send_message(
                    chat_id=wh_chat_id,
                    message_thread_id=t,
                    text=h,
                )
            )
            _LAST_HEADER_BY_THREAD[(wh_chat_id, tid)] = header_key
            await asyncio.sleep(0.35)

        try:
            copied = await _call_with_flood_retry(
                lambda t=tid: bot.copy_message(
                    chat_id=wh_chat_id,
                    message_thread_id=t,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
            )
            return getattr(copied, "message_id", None)
        except Exception:
            fwd = await _call_with_flood_retry(
                lambda t=tid: bot.forward_message(
                    chat_id=wh_chat_id,
                    message_thread_id=t,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
            )
            return getattr(fwd, "message_id", None)

    try:
        new_mid = await _send_to_thread(thread_id)
    except Exception as exc:
        # If the topic was deleted manually in Telegram, recreate it once and retry
        if "thread" in str(exc).lower() or "topic" in str(exc).lower():
            cfg.get("topics", {}).pop(topic_name, None)
            thread_id = await _ensure_topic_id(bot, cfg, topic_name)
            new_mid = await _send_to_thread(thread_id)
        else:
            logger.warning("Auto-publish to warehouse failed for item %s: %s", item_id, exc)
            return None

    if not new_mid:
        return None
    new_url = f"https://t.me/c/{short_cid}/{thread_id}/{int(new_mid)}"
    return new_url, wh_str, int(new_mid)


def _is_subsection_name(name: str) -> bool:
    n = (name or "").strip().lower()
    if not n:
        return False
    return any(kw in n for kw in _SUBSECTION_KEYWORDS)


def _resolve_src_chat_id(ch: str) -> int | str:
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


def _extract_src_target(link) -> tuple[int | str | None, int | None]:
    if link.channel_username and link.channel_message_id:
        return _resolve_src_chat_id(link.channel_username), int(link.channel_message_id)
    m = _LINK_RE.search(link.link or "")
    if m:
        return _resolve_src_chat_id(m.group(1)), int(m.group(2))
    return None, None


def _build_export_plan(mats: dict) -> OrderedDict[str, list[dict[str, Any]]]:
    """Group all ContentItems by Subject Topic name while preserving exact folder & item order.

    If a folder path is e.g. ['الفصل الثالث', 'هندسة برمجيات', 'النصفي'],
    the Topic is 'هندسة برمجيات' and the subsection banner is 'النصفي'.
    """
    folders_by_id = {f.id: f for f in mats["folders"]}
    links_by_item: dict[int, list] = {}
    for lnk in mats["links"]:
        links_by_item.setdefault(lnk.content_item_id, []).append(lnk)
    for item_id, lst in links_by_item.items():
        lst.sort(key=lambda l: (getattr(l, "order_index", 0) or 0, l.id))

    def _folder_chain(fid: int | None) -> list:
        chain = []
        cur = fid
        depth = 0
        while cur is not None and depth < 12:
            fo = folders_by_id.get(cur)
            if not fo:
                break
            chain.append(fo)
            cur = fo.parent_id
            depth += 1
        chain.reverse()
        return chain

    # Sort items by folder hierarchy (respecting custom folder order_index) then custom item order_index & id
    def _item_sort_key(it):
        chain = _folder_chain(it.folder_id)
        f_key = tuple((getattr(f, "order_index", 0) or 0, f.id) for f in chain)
        return (f_key, getattr(it, "order_index", 0) or 0, it.id)

    sorted_items = sorted(mats["items"], key=_item_sort_key)

    topics: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for it in sorted_items:
        item_links = links_by_item.get(it.id, [])
        if not item_links:
            continue
        chain = _folder_chain(it.folder_id)
        names = [f.name.strip() for f in chain if f.name and f.name.strip()]
        if not names:
            topic_name = "مواد عامة"
            subsection_parts: list[str] = []
        else:
            # Walk backwards from leaf folder to find the subject folder above any subsection (النصفي / النهائي / ...)
            sub_idx = len(names)
            while sub_idx > 1 and _is_subsection_name(names[sub_idx - 1]):
                sub_idx -= 1
            topic_name = names[sub_idx - 1]
            subsection_parts = names[sub_idx:]

        # Telegram Forum Topic names must be 1..128 chars
        topic_name = topic_name[:120]
        topics.setdefault(topic_name, []).append({
            "item": it,
            "full_path": " / ".join(names),
            "subsection": " — ".join(subsection_parts),
            "title": (it.title or "محتوى").strip(),
            "links": item_links,
        })

    return topics


async def _call_with_flood_retry(coro_factory):
    for attempt in range(5):
        try:
            return await coro_factory()
        except TelegramRetryAfter as exc:
            wait = float(exc.retry_after) + 1.0
            logger.warning("Warehouse export FloodWait: sleeping %.1fs", wait)
            await asyncio.sleep(wait)
    return await coro_factory()


async def export_materials_to_warehouse(
    bot: Bot,
    warehouse_chat_id: int,
    status_chat_id: int,
    status_msg_id: int,
    update_db_links: bool = True,
) -> None:
    """Create one Forum Topic per subject in `warehouse_chat_id`, post clear Midterm/Final
    section banners, copy all files in exact order, and safely migrate DB links on verified copy."""
    global _WAREHOUSE_RUNNING
    _WAREHOUSE_RUNNING = True
    try:
        mats = await get_all_materials()
        plan = _build_export_plan(mats)
        if not plan:
            await bot.edit_message_text(
                chat_id=status_chat_id,
                message_id=status_msg_id,
                text="❌ لا توجد شيتات أو روابط في شجرة المواد لترحيلها.",
            )
            return

        wh_str = str(warehouse_chat_id)
        short_cid = wh_str[4:] if wh_str.startswith("-100") else wh_str.lstrip("-")
        cfg = await set_warehouse_chat(warehouse_chat_id)

        total_topics = len(plan)
        total_links = sum(len(entry["links"]) for entries in plan.values() for entry in entries)

        topics_created = 0
        links_copied = 0
        links_updated = 0
        links_skipped = 0
        links_failed = 0

        for t_idx, (topic_name, entries) in enumerate(plan.items(), 1):
            # Skip creating a topic if ALL links inside this subject already point to this warehouse
            pending_any = any(
                str(lnk.channel_username or "") != wh_str
                for entry in entries
                for lnk in entry["links"]
            )
            if not pending_any:
                links_skipped += sum(len(entry["links"]) for entry in entries)
                continue

            had_topic = topic_name in cfg.get("topics", {})
            thread_id = await _ensure_topic_id(bot, cfg, topic_name)
            if not had_topic:
                topics_created += 1

            last_subsection = None
            for entry in entries:
                entry_links = entry["links"]
                if all(str(l.channel_username or "") == wh_str for l in entry_links):
                    links_skipped += len(entry_links)
                    continue

                subsection = entry["subsection"]
                title = entry["title"]

                # Post a clear section divider banner (especially separating النصفي vs النهائي!)
                if subsection and subsection != last_subsection:
                    sec_banner = (
                        f"══════════════════\n"
                        f"📌 <b>{html_mod.escape(topic_name)} — {html_mod.escape(subsection)}</b>\n"
                        f"══════════════════"
                    )
                    await _call_with_flood_retry(
                        lambda b=sec_banner, tid=thread_id: bot.send_message(
                            chat_id=warehouse_chat_id,
                            message_thread_id=tid,
                            text=b,
                        )
                    )
                    last_subsection = subsection
                    await asyncio.sleep(0.45)

                item_header = (
                    f"📂 <b>{html_mod.escape(topic_name)}</b>"
                    + (f" | {html_mod.escape(subsection)}" if subsection else "")
                    + f"\n📄 <b>{html_mod.escape(title)}</b> ({len(entry_links)} ملف)"
                )
                await _call_with_flood_retry(
                    lambda h=item_header, tid=thread_id: bot.send_message(
                        chat_id=warehouse_chat_id,
                        message_thread_id=tid,
                        text=h,
                    )
                )
                await asyncio.sleep(0.45)

                for lnk in entry_links:
                    if str(lnk.channel_username or "") == wh_str:
                        links_skipped += 1
                        continue
                    src_chat, src_mid = _extract_src_target(lnk)
                    if src_chat is None or src_mid is None:
                        links_failed += 1
                        continue

                    new_mid: int | None = None
                    try:
                        copied = await _call_with_flood_retry(
                            lambda sc=src_chat, sm=src_mid, tid=thread_id: bot.copy_message(
                                chat_id=warehouse_chat_id,
                                message_thread_id=tid,
                                from_chat_id=sc,
                                message_id=sm,
                            )
                        )
                        new_mid = getattr(copied, "message_id", None)
                    except Exception:
                        try:
                            fwd = await _call_with_flood_retry(
                                lambda sc=src_chat, sm=src_mid, tid=thread_id: bot.forward_message(
                                    chat_id=warehouse_chat_id,
                                    message_thread_id=tid,
                                    from_chat_id=sc,
                                    message_id=sm,
                                )
                            )
                            new_mid = getattr(fwd, "message_id", None)
                        except Exception as exc:
                            logger.warning(
                                "Warehouse copy failed for link %s (%s/%s): %s",
                                lnk.id, src_chat, src_mid, exc,
                            )
                            links_failed += 1
                            await asyncio.sleep(0.4)
                            continue

                    if new_mid:
                        links_copied += 1
                        if update_db_links:
                            new_url = f"https://t.me/c/{short_cid}/{thread_id}/{new_mid}"
                            ok_upd = await update_content_link_target(lnk.id, new_url, wh_str, int(new_mid))
                            if ok_upd:
                                links_updated += 1
                    else:
                        links_failed += 1

                    # Gentle pacing to stay well inside Telegram group rate limits (20 msg/min in groups!)
                    await asyncio.sleep(3.1)

            # Update progress message after each subject topic
            if t_idx % 2 == 0 or t_idx == total_topics:
                try:
                    await bot.edit_message_text(
                        chat_id=status_chat_id,
                        message_id=status_msg_id,
                        text=(
                            f"⏳ جاري ترحيل الشيتات إلى المستودع... ({t_idx}/{total_topics} مادة)\n\n"
                            f"• المواضيع (Topics) المنشأة: {topics_created}\n"
                            f"• الشيتات المنسوخة: {links_copied} / {total_links}\n"
                            f"• الروابط المحدّثة في البوت: {links_updated}\n"
                            f"• تم تخطيها (موجودة مسبقاً): {links_skipped}\n"
                            f"• تعذر نسخها (بقيت على رابطها القديم): {links_failed}"
                        ),
                        parse_mode=None,
                    )
                except Exception:
                    pass

        summary = (
            "✅ اكتمل ترحيل الشيتات إلى المستودع بنجاح!\n\n"
            f"• عدد المواضيع (Topics) المنشأة: {topics_created}\n"
            f"• إجمالي الملفات المنسوخة بالترتيب: {links_copied}\n"
            f"• الروابط التي تم تحديثها لتسحب من المجموعة الجديدة: {links_updated}\n"
            f"• روابط تم تخطيها (موجودة مسبقاً): {links_skipped}\n"
            f"• روابط تعذر نسخها (بقيت على مصدرها القديم بأمان): {links_failed}"
        )
        try:
            await bot.edit_message_text(
                chat_id=status_chat_id,
                message_id=status_msg_id,
                text=summary,
                parse_mode=None,
            )
        except Exception:
            await bot.send_message(status_chat_id, summary, parse_mode=None)
    except Exception as exc:
        logger.exception("Warehouse export crashed: %s", exc)
        try:
            await bot.send_message(
                status_chat_id,
                f"⚠️ توقف الترحيل بسبب خطأ:\n{str(exc)[:250]}\n\n(يمكنك إعادة تشغيل /warehouse لإكمال ما تبقى بدون تكرار).",
                parse_mode=None,
            )
        except Exception:
            pass
    finally:
        _WAREHOUSE_RUNNING = False
