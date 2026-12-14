"""Common syntax restrictions for time-limited, read-only searches."""

import re

import regex


def pattern(value: str) -> regex.Pattern:
    # Don't allow huge counted expansions, recursion or backreferences. Apply
    # a separate match deadline, even for short patterns and individual rows.
    if not 1 <= len(value) <= 100 or re.search(r"[{}]|\(\?|\(\*|\\[0-9gL]", value):
        raise ValueError("正则限 100 字，不支持花括号、扩展分组或反向引用。")
    try:
        return regex.compile(value, regex.I)
    except (regex.error, OverflowError):
        raise ValueError("正则表达式无效。") from None
