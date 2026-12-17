import re
from typing import Tuple

_MAX_CONTACT_TEXT_LEN = 4096
_MAX_URLS_PER_MESSAGE = 8

_DANGEROUS_PATTERNS = [
    (re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]"), "تم رفض الرسالة لاحتوائها على محارف تحكم غير صالحة."),
    (re.compile(r"\b(?:javascript|vbscript|data\s*:\s*text/html)\s*:", re.IGNORECASE), "تم رفض الرسالة لاحتوائها على رابط غير آمن."),
    (re.compile(r"(?:https?://)?t\.me/(?:\+|joinchat/)[A-Za-z0-9_-]{10,}", re.IGNORECASE), "تم رفض الرسالة لأنها تحتوي على روابط دعوة دعائية."),
]

_URL_COUNT_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def contains_spam(text: str) -> Tuple[bool, str | None]:
    if not text:
        return False, None

    if len(text) > _MAX_CONTACT_TEXT_LEN:
        return True, "تم رفض الرسالة لأن طول النص يتجاوز الحد المسموح."

    for pattern, reason in _DANGEROUS_PATTERNS:
        if pattern.search(text):
            return True, reason

    if len(_URL_COUNT_RE.findall(text)) > _MAX_URLS_PER_MESSAGE:
        return True, "تم رفض الرسالة لاحتوائها على عدد كبير من الروابط."

    return False, None
