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


def _strip_code_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text, count=1)
        text = re.sub(r"\s*```$", "", text, count=1)
    return text.strip()


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    text = text.strip()
    if len(text) <= limit:
        return text, False
    return text[: max(1, limit - 1)].rstrip() + "…", True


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
                "q": q_text,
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
        items.append({
            "q": qq.question_text,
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
        "الشروط الإلزامية (لأنها قيود Telegram Poll):\n"
        "1. كل سؤال (q) يجب أن يكون واضحاً ومختصراً (أقل من 240 حرف).\n"
        "2. كل سؤال له 4 خيارات (options)، وطول كل خيار أقل من 95 حرف.\n"
        "3. حقل answer هو رقم الإجابة الصحيحة ويبدأ العد من 0 (يعني 0 للخيار الأول، 1 للثاني، 2 للثالث، 3 للرابع).\n"
        "4. حقل explanation يحتوي على تصحيح/شرح مختصر يظهر للطالب عند الإجابة (أقل من 190 حرف).\n"
        "5. التزم بنفس اللغة الأصلية للمحتوى (عربي أو إنجليزي).\n\n"
        "الصيغة المطلوبة بالضبط:\n"
        "```json\n"
        "{\n"
        '  "title": "اسم الكويز هنا",\n'
        '  "questions": [\n'
        "    {\n"
        '      "q": "نص السؤال هنا؟",\n'
        '      "options": ["الخيار الأول", "الخيار الثاني", "الخيار الثالث", "الخيار الرابع"],\n'
        '      "answer": 1,\n'
        '      "explanation": "التصحيح والشرح المختصر هنا."\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n"
        "(يمكنك أيضاً إرجاع مصفوفة من عدة كويزات بنفس الشكل لو كان الملف يحتوي على أكثر من فصل)."
    )
