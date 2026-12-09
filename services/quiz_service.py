import json
import random
import re
from typing import Any

# Telegram Bot API Poll limits
TG_MAX_QUESTION_LEN = 300
TG_MAX_OPTION_LEN = 100
TG_MAX_EXPLANATION_LEN = 200
TG_MIN_OPTIONS = 2
TG_MAX_OPTIONS = 10


_CODE_MARKER = "\n\n__QUIZ_CODE_JSON__:"

_FENCE_IN_Q_RE = re.compile(r"```([a-zA-Z0-9_+#.-]*)\s*\n(.*?)```", re.DOTALL)

_LANG_DISPLAY = {
    "c": "C",
    "cpp": "C++",
    "c++": "C++",
    "cxx": "C++",
    "py": "Python",
    "python": "Python",
    "java": "Java",
    "js": "JavaScript",
    "javascript": "JavaScript",
    "ts": "TypeScript",
    "typescript": "TypeScript",
    "cs": "C#",
    "csharp": "C#",
    "sql": "SQL",
    "html": "HTML",
    "css": "CSS",
    "php": "PHP",
    "bash": "Bash",
    "sh": "Shell",
    "asm": "Assembly",
    "assembly": "Assembly",
    "go": "Go",
    "rust": "Rust",
    "dart": "Dart",
    "kotlin": "Kotlin",
    "swift": "Swift",
    "json": "JSON",
}

_LANG_CLASS = {
    "c++": "cpp",
    "cxx": "cpp",
    "py": "python",
    "js": "javascript",
    "ts": "typescript",
    "c#": "csharp",
    "cs": "csharp",
    "sh": "bash",
    "assembly": "asm",
}


def detect_code_language(code: str, hint: str | None = None) -> tuple[str, str]:
    """Return (telegram_lang_class, display_name) from hint or automatic heuristics."""
    raw = (hint or "").strip().lower()
    if raw:
        cls = _LANG_CLASS.get(raw, re.sub(r"[^a-z0-9_+-]", "", raw) or "text")
        disp = _LANG_DISPLAY.get(raw) or _LANG_DISPLAY.get(cls) or raw.upper()
        return cls, disp

    c = code or ""
    low = c.lower()
    if "#include" in c and ("iostream" in c or "std::" in c or "cout" in c or "cin" in c):
        return "cpp", "C++"
    if "#include" in c or "printf(" in c or "scanf(" in c:
        return "c", "C"
    if "public static void main" in c or "system.out.print" in low:
        return "java", "Java"
    if "console.log(" in c or "const " in c and "=>" in c:
        return "javascript", "JavaScript"
    if re.search(r"^\s*(def |import |from .+ import |elif |print\()", c, re.MULTILINE):
        return "python", "Python"
    if re.search(r"\b(select|insert into|update .+ set|create table|drop table)\b", low):
        return "sql", "SQL"
    if "<html" in low or "<div" in low or "<!doctype" in low:
        return "html", "HTML"
    if "<?php" in low:
        return "php", "PHP"
    if "using system;" in low or "console.writeline" in low:
        return "csharp", "C#"
    if re.search(r"\b(mov|eax|ebx|jmp|cmp|push|pop)\b", low):
        return "asm", "Assembly"
    return "text", "Code"


def encode_question_storage(q_text: str, code: str | None = None, lang: str | None = None) -> str:
    """Pack optional code block & language inside question_text with zero DB schema changes."""
    if not code or not code.strip():
        return q_text.strip()
    payload = json.dumps({"code": code.strip(), "lang": (lang or "").strip()}, ensure_ascii=False)
    return f"{q_text.strip()}{_CODE_MARKER}{payload}"


def decode_question_storage(stored_text: str) -> tuple[str, str | None, str | None]:
    """Unpack (question_text, code, lang) from stored question_text."""
    if not stored_text or _CODE_MARKER not in stored_text:
        return (stored_text or "").strip(), None, None
    q_part, meta_part = stored_text.split(_CODE_MARKER, 1)
    try:
        meta = json.loads(meta_part)
        code = (meta.get("code") or "").strip() or None
        lang = (meta.get("lang") or "").strip() or None
        return q_part.strip(), code, lang
    except Exception:
        return q_part.strip(), None, None


def format_code_block_html(code: str, lang: str | None, index: int, total: int) -> str:
    """Build a Telegram HTML syntax-highlighted dark code block message."""
    import html as html_mod
    cls, disp = detect_code_language(code, lang)
    safe_code = html_mod.escape(code[:3500])
    return (
        f"<b>كود السؤال [{index}/{total}] — اللغة: {html_mod.escape(disp)}</b>\n"
        f'<pre><code class="language-{html_mod.escape(cls)}">{safe_code}</code></pre>'
    )


def _strip_code_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text, count=1)
        text = re.sub(r"\s*```$", "", text, count=1)
    return text.strip()


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    """Truncate string so both Python len() and Telegram UTF-16 entity length stay <= limit."""
    text = text.strip()
    if len(text) <= limit and _utf16_len(text) <= limit:
        return text, False
    out = text[: max(1, limit - 1)]
    while out and _utf16_len(out) > max(1, limit - 1):
        out = out[:-1]
    return out.rstrip() + "…", True


def parse_quiz_json(raw_text: str) -> tuple[list[dict], list[str], str | None]:
    """
    Parse and validate JSON for one or more Telegram Quiz Polls.
    Returns: (parsed_quizzes, warnings, error_message)
    """
    cleaned = _strip_code_fences(raw_text)
    if not cleaned:
        return [], [], "النص فارغ. أرسل ملف JSON أو الصق الكود."

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        return [], [], f"خطأ في صيغة JSON عند السطر {e.lineno}، العمود {e.colno}:\n{e.msg}"

    raw_quizzes: list[Any]
    if isinstance(data, dict):
        if isinstance(data.get("quizzes"), list):
            raw_quizzes = data["quizzes"]
        else:
            raw_quizzes = [data]
    elif isinstance(data, list):
        # Could be a list of quizzes OR directly a list of questions
        if data and isinstance(data[0], dict) and ("questions" in data[0]):
            raw_quizzes = data
        else:
            raw_quizzes = [{"title": "كويز جديد", "questions": data}]
    else:
        return [], [], "صيغة JSON غير مدعومة. يجب أن يكون كائناً `{...}` أو مصفوفة `[...]`."

    if not raw_quizzes:
        return [], [], "الملف لا يحتوي على أي كويزات."

    parsed_quizzes: list[dict] = []
    warnings: list[str] = []

    for qz_idx, qz in enumerate(raw_quizzes, 1):
        if not isinstance(qz, dict):
            return [], [], f"الكويز رقم {qz_idx} ليس كائناً صالحاً."

        title = str(qz.get("title") or qz.get("name") or f"كويز {qz_idx}").strip()
        if not title:
            title = f"كويز {qz_idx}"

        raw_questions = qz.get("questions")
        if not isinstance(raw_questions, list) or not raw_questions:
            return [], [], f"الكويز «{title}» لا يحتوي على قائمة أسئلة (`questions`)."

        parsed_qs: list[dict] = []
        for idx, item in enumerate(raw_questions, 1):
            if not isinstance(item, dict):
                return [], [], f"السؤال رقم {idx} في «{title}» غير صالح."

            q_text = str(item.get("q") or item.get("question") or item.get("text") or "").strip()
            code_raw = item.get("code") or item.get("snippet") or ""
            code_str = str(code_raw).strip() if code_raw else ""
            lang_raw = item.get("lang") or item.get("language") or ""
            lang_str = str(lang_raw).strip() if lang_raw else ""

            # Also extract fenced ```lang ... ``` blocks embedded inside q_text automatically
            if not code_str and "```" in q_text:
                m_code = _FENCE_IN_Q_RE.search(q_text)
                if m_code:
                    if not lang_str:
                        lang_str = m_code.group(1).strip()
                    code_str = m_code.group(2).strip()
                    q_text = _FENCE_IN_Q_RE.sub("", q_text, count=1).strip()
                    if not q_text:
                        q_text = "ما هو ناتج الكود أعلاه؟"

            if not q_text:
                return [], [], f"السؤال رقم {idx} في «{title}» فارغ (مطلوب حقل `q` أو `question`)."

            # Leave room for numbering & branding inside Telegram's 300-char limit
            q_text, q_cut = _truncate(q_text, 250)
            if q_cut:
                warnings.append(f"السؤال {idx} في «{title}» كان طويلاً وتم اختصاره ليتناسب مع حد تليجرام (300 حرف).")

            raw_opts = item.get("options") or item.get("choices")
            if not isinstance(raw_opts, list) or len(raw_opts) < TG_MIN_OPTIONS:
                return [], [], f"السؤال رقم {idx} في «{title}» يجب أن يحتوي على خيارين على الأقل."

            if len(raw_opts) > TG_MAX_OPTIONS:
                raw_opts = raw_opts[:TG_MAX_OPTIONS]
                warnings.append(f"السؤال {idx} في «{title}» يحتوي على أكثر من 10 خيارات، تم أخذ أول 10 فقط.")

            options: list[str] = []
            for o_idx, opt in enumerate(raw_opts, 1):
                opt_str = str(opt).strip()
                if not opt_str:
                    return [], [], f"الخيار {o_idx} في السؤال {idx} من «{title}» فارغ."
                opt_str, o_cut = _truncate(opt_str, TG_MAX_OPTION_LEN)
                if o_cut:
                    warnings.append(f"خيار في السؤال {idx} من «{title}» تجاوز 100 حرف وتم اختصاره.")
                options.append(opt_str)

            raw_ans = item.get("answer")
            if raw_ans is None:
                raw_ans = item.get("correct_option_id")
            if raw_ans is None:
                raw_ans = item.get("correct")
            if raw_ans is None:
                raw_ans = item.get("correct_index")

            if raw_ans is None:
                return [], [], f"السؤال رقم {idx} في «{title}» لا يحتوي على الإجابة الصحيحة (`answer`)."

            if isinstance(raw_ans, int) and not isinstance(raw_ans, bool):
                ans_idx = raw_ans
            elif isinstance(raw_ans, str):
                raw_ans_s = raw_ans.strip()
                if raw_ans_s.isdigit():
                    ans_idx = int(raw_ans_s)
                else:
                    # Match against option text
                    matched = next((i for i, o in enumerate(options) if o.lower() == raw_ans_s.lower()), None)
                    if matched is None:
                        return [], [], f"قيمة `answer` في السؤال {idx} من «{title}» غير مطابقة لأي خيار."
                    ans_idx = matched
            else:
                return [], [], f"قيمة `answer` في السؤال {idx} من «{title}» يجب أن تكون رقماً يبدأ من 0."

            if ans_idx < 0 or ans_idx >= len(options):
                return [], [], (
                    f"رقم الإجابة `answer` ({ans_idx}) في السؤال {idx} من «{title}» "
                    f"خارج النطاق (يجب أن يكون بين 0 و {len(options) - 1})."
                )

            exp_raw = item.get("explanation") or item.get("explain") or item.get("reason") or ""
            explanation = str(exp_raw).strip() if exp_raw else ""
            if explanation:
                explanation, e_cut = _truncate(explanation, TG_MAX_EXPLANATION_LEN)
                if e_cut:
                    warnings.append(f"شرح السؤال {idx} في «{title}» تجاوز 200 حرف وتم اختصاره.")

            parsed_qs.append({
                "q": encode_question_storage(q_text, code_str or None, lang_str or None),
                "q_display": q_text,
                "code": code_str or None,
                "lang": lang_str or None,
                "options": options,
                "answer": ans_idx,
                "explanation": explanation or None,
            })

        parsed_quizzes.append({
            "title": title,
            "questions": parsed_qs,
        })

    return parsed_quizzes, warnings, None


def format_poll_question(
    question_text: str,
    index: int,
    total: int,
    branding: str | None = None,
) -> str:
    """Build a Telegram Quiz Poll question guaranteed to fit within 300 chars."""
    prefix = f"[{index}/{total}] "
    suffix = f"\n\n{branding.strip()}" if branding and branding.strip() else ""
    max_body = TG_MAX_QUESTION_LEN - len(prefix) - len(suffix)
    if max_body < 20:
        # Fallback if branding itself is unusually long
        suffix = ""
        max_body = TG_MAX_QUESTION_LEN - len(prefix)
    body, _ = _truncate(question_text, max_body)
    return f"{prefix}{body}{suffix}"


def format_poll_explanation(
    explanation: str | None,
    branding: str | None = None,
) -> str | None:
    """Build a Telegram Quiz Poll explanation guaranteed to fit within 200 chars."""
    base = (explanation or "").strip()
    tag = (branding or "").strip()
    if not base and not tag:
        return None
    if not tag:
        res, _ = _truncate(base, TG_MAX_EXPLANATION_LEN)
        return res
    if not base:
        res, _ = _truncate(tag, TG_MAX_EXPLANATION_LEN)
        return res
    suffix = f"\n{tag}"
    max_body = TG_MAX_EXPLANATION_LEN - len(suffix)
    if max_body < 20:
        res, _ = _truncate(base, TG_MAX_EXPLANATION_LEN)
        return res
    body, _ = _truncate(base, max_body)
    return f"{body}{suffix}"


def prepare_quiz_questions(db_questions: list, shuffle: bool = False) -> list[dict]:
    """Convert ORM QuizQuestion list to runnable dicts, optionally shuffling questions & options."""
    items: list[dict] = []
    for qq in db_questions:
        try:
            opts = json.loads(qq.options_json)
        except Exception:
            continue
        if not isinstance(opts, list) or len(opts) < 2:
            continue
        ans = int(qq.correct_option_id)
        if ans < 0 or ans >= len(opts):
            ans = 0
        q_clean, code_str, lang_str = decode_question_storage(qq.question_text)
        items.append({
            "q": q_clean,
            "code": code_str,
            "lang": lang_str,
            "options": list(opts),
            "answer": ans,
            "explanation": qq.explanation or None,
        })

    if shuffle:
        random.shuffle(items)
        for item in items:
            indexed = list(enumerate(item["options"]))
            random.shuffle(indexed)
            new_opts = []
            new_ans = 0
            for new_i, (old_i, opt_text) in enumerate(indexed):
                new_opts.append(opt_text)
                if old_i == item["answer"]:
                    new_ans = new_i
            item["options"] = new_opts
            item["answer"] = new_ans

    return items


def get_ready_prompt() -> str:
    """Return a ready-to-copy prompt for external AI models to generate Telegram Quiz Poll JSON."""
    return (
        "حول المحتوى/الشيت التالي إلى كويز جاهز للاستيراد في بوت تليجرام (Telegram Quiz Poll) بصيغة JSON فقط بدون أي كلام إضافي خارج كود JSON.\n\n"
        "الشروط الإلزامية:\n"
        "1. كل سؤال (q) يجب أن يكون واضحاً ومختصراً (أقل من 240 حرف).\n"
        "2. كل سؤال له 4 خيارات (options)، وطول كل خيار أقل من 95 حرف.\n"
        "3. حقل answer هو رقم الإجابة الصحيحة ويبدأ العد من 0 (0 للخيار الأول، 1 للثاني، 2 للثالث، 3 للرابع).\n"
        "4. حقل explanation يحتوي على تصحيح/شرح مختصر يظهر للطالب عند الإجابة (أقل من 190 حرف).\n"
        "5. إذا كان السؤال يحتوي على كود برمجي (بأي لغة مثل C, C++, Python, Java, SQL, JS, HTML...)، ضع الكود في حقل code وحدد اسم اللغة في حقل lang، واترك نص السؤال في q.\n"
        "6. التزم بنفس اللغة الأصلية للمحتوى (عربي أو إنجليزي).\n\n"
        "الصيغة المطلوبة بالضبط:\n"
        "```json\n"
        "{\n"
        '  "title": "اسم الكويز هنا",\n'
        '  "questions": [\n'
        "    {\n"
        '      "q": "نص السؤال العادي هنا؟",\n'
        '      "options": ["الخيار الأول", "الخيار الثاني", "الخيار الثالث", "الخيار الرابع"],\n'
        '      "answer": 1,\n'
        '      "explanation": "التصحيح والشرح المختصر هنا."\n'
        "    },\n"
        "    {\n"
        '      "q": "ما هو ناتج الكود أعلاه؟",\n'
        '      "lang": "c",\n'
        '      "code": "#include <stdio.h>\\nint main() {\\n    printf(\\"%d\\", 5 / 2);\\n    return 0;\\n}",\n'
        '      "options": ["2.5", "2", "3", "خطأ"],\n'
        '      "answer": 1,\n'
        '      "explanation": "القسمة بين عددين صحيحين في C تحذف الجزء العشري."\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n"
        "(يمكنك أيضاً إرجاع مصفوفة من عدة كويزات بنفس الشكل لو كان الملف يحتوي على أكثر من فصل)."
    )
