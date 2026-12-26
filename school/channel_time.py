"""Resolve relative dates in local-channel posts to an absolute Beijing deadline.

The original post timestamp is the anchor. A post that only makes sense at its
original moment must not be treated as a timeless material after import.
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
       "七": 7, "八": 8, "九": 9, "十": 10}
_WEEK = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_DEADLINE = re.compile(
    r"报名|截止|截至|截止到|开考|考试|面试|笔试|复试|集合|开始|结束|"
    r"活动|比赛|讲座|宣讲|开会|班会|体测|交表|提交|领取|发放|签到|入场"
)
_START_SENSITIVE = re.compile(
    r"考|考试|开考|面试|笔试|复试|集合|开始|活动|比赛|讲座|宣讲|开会|班会|体测|签到|入场"
)
_EXAM = re.compile(r"考(?:试|研|四六级|四级|六级|英语|数学|期末|驾照|证)")
_NOW = re.compile(r"现在|马上|今晚|今天|急")
_REL_DAY = re.compile(r"今天|今日|明天|明日|昨天|昨日|昨晚|前天|后天|大后天")
_WEEKDAY = re.compile(r"(?:(这|本|下|下个|上)\s*)?(?:周|星期|礼拜)([一二三四五六日天])")
_MONTH_DAY = re.compile(r"(?:(20\d{2})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_CLOCK = re.compile(r"(上午|早上|中午|下午|晚上|夜里)?\s*(\d{1,2})\s*(?:点|时)(?:\s*(\d{1,2})\s*分)?")
_END_OF_MONTH = re.compile(r"月底|月末|下个月底|下月末")
_NEXT_MONTH = re.compile(r"下个?月")
_WEEKEND = re.compile(r"这周末|本周末|这个周末|周末")


def _at(day, hour=23, minute=59, second=59):
    return int(dt.datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=TZ).timestamp())


def _base(publish_ts=0, publish_time=""):
    stamp = int(publish_ts or 0)
    if stamp > 0:
        return dt.datetime.fromtimestamp(stamp, TZ)
    text = str(publish_time or "").strip()
    if text:
        try:
            return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(TZ)
        except ValueError:
            pass
    return None


def _cn_int(text):
    text = str(text or "")
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if text.startswith("十") and len(text) == 2:
        return 10 + _CN.get(text[1], 0)
    if text.endswith("十") and len(text) == 2:
        return _CN.get(text[0], 0) * 10
    if len(text) == 2 and text[0] in _CN and text[1] in _CN:
        return _CN[text[0]] * 10 + _CN[text[1]]
    return _CN.get(text, 0)


def _weekday_target(base, qualifier, weekday):
    wanted = _WEEK.get(weekday, -1)
    if wanted < 0:
        return None
    monday = base.date() - dt.timedelta(days=base.weekday())
    if qualifier in ("下", "下个"):
        monday += dt.timedelta(days=7)
    elif qualifier == "上":
        monday -= dt.timedelta(days=7)
    return monday + dt.timedelta(days=wanted)


def _target_day(text, base):
    """Return (date, basis, confidence, stale)."""
    if "昨晚" in text or "昨天" in text or "昨日" in text or "前天" in text:
        shift = -1 if ("昨晚" in text or "昨天" in text or "昨日" in text) else -2
        return base.date() + dt.timedelta(days=shift), "原文相对日期", "high", True
    for word, shift in (("大后天", 3), ("后天", 2), ("明天", 1), ("明日", 1),
                        ("今天", 0), ("今日", 0), ("今晚", 0)):
        if word in text:
            return base.date() + dt.timedelta(days=shift), "原文相对日期", "high", False
    match = _WEEKDAY.search(text)
    if match:
        target = _weekday_target(base, match.group(1) or "", match.group(2))
        if target:
            # 没有“这/下/上”时，按原帖时间理解最近一次未来该星期。
            if not match.group(1) and target < base.date():
                target += dt.timedelta(days=7)
            stale = target < base.date()
            return target, "原文星期", "high", stale
    if _WEEKEND.search(text):
        target = base.date() - dt.timedelta(days=base.weekday()) + dt.timedelta(days=6)
        if target < base.date():
            target += dt.timedelta(days=7)
        return target, "原文周末", "medium", False
    if re.search(r"下周|下星期|下礼拜", text):
        monday = base.date() - dt.timedelta(days=base.weekday()) + dt.timedelta(days=7)
        return monday + dt.timedelta(days=6), "原文下周", "medium", False
    if re.search(r"这周|本周|这个星期|这星期", text):
        sunday = base.date() - dt.timedelta(days=base.weekday()) + dt.timedelta(days=6)
        return sunday, "原文本周", "medium", sunday < base.date()
    match = _MONTH_DAY.search(text)
    if match:
        year = int(match.group(1)) if match.group(1) else base.year
        month = int(match.group(2))
        day = int(match.group(3))
        try:
            target = dt.date(year, month, day)
        except ValueError:
            return None, "", "low", False
        if not match.group(1) and target < base.date() - dt.timedelta(days=30):
            try:
                target = dt.date(year + 1, month, day)
            except ValueError:
                pass
        return target, "原文月日", "medium" if not match.group(1) else "high", target < base.date()
    if _END_OF_MONTH.search(text):
        if "下" in text:
            year = base.year + (1 if base.month == 12 else 0)
            month = 1 if base.month == 12 else base.month + 1
        else:
            year, month = base.year, base.month
        if month == 12:
            return dt.date(year, 12, 31), "原文月底", "medium", False
        return dt.date(year, month + 1, 1) - dt.timedelta(days=1), "原文月底", "medium", False
    if _NEXT_MONTH.search(text):
        year = base.year + (1 if base.month == 12 else 0)
        month = 1 if base.month == 12 else base.month + 1
        return dt.date(year, month, 1), "原文下月", "low", False
    return None, "", "high", False


def _clock(text):
    match = _CLOCK.search(text)
    if not match:
        return None
    hour = _cn_int(match.group(2))
    minute = _cn_int(match.group(3)) if match.group(3) else 0
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None
    period = match.group(1) or ""
    if period in ("下午", "晚上", "夜里") and hour < 12:
        hour += 12
    if period == "中午" and hour < 11:
        hour += 12
    return hour, minute


def resolve(text, publish_ts=0, publish_time="", now=None):
    """Return a deadline record for a channel post.

    valid_until is an epoch second. 0 means no reliable deadline was found.
    needs_review is True when an event-like post lacks a verifiable cutoff.
    """
    text = str(text or "")
    base = _base(publish_ts, publish_time)
    if base is None:
        return {"valid_until": 0, "valid_until_text": "", "confidence": "low",
                "needs_review": bool(_DEADLINE.search(text)),
                "expired": False, "stale": False,
                "basis": "缺少原帖时间，无法解析相对日期"}
    current = int(now if now is not None else dt.datetime.now(TZ).timestamp())
    day, basis, confidence, stale = _target_day(text, base)
    clock = _clock(text)
    has_deadline = bool(_DEADLINE.search(text) or _EXAM.search(text) or _NOW.search(text))
    if day is None and _NOW.search(text):
        day, basis, confidence, stale = base.date(), "原文当天", "high", False
    if day is None:
        return {"valid_until": 0, "valid_until_text": "", "confidence": confidence,
                "needs_review": has_deadline,
                "expired": False, "stale": False,
                "basis": "未发现可解析日期" if not has_deadline else "有时效语境但未发现可核实截止日期"}
    if clock and has_deadline:
        valid_until = int(dt.datetime(day.year, day.month, day.day,
                                      clock[0], clock[1], 0, tzinfo=TZ).timestamp())
        basis = basis + " + 原文时刻"
    else:
        valid_until = _at(day)
    # “今天/明天”这类相对日期本身已足以判定过期；事件类缺少具体时刻的，
    # 仍保留到当天结束，但在预览中标记人工复核。
    needs_review = bool(has_deadline and clock is None and stale is False and
                        (_START_SENSITIVE.search(text) or confidence != "high"))
    if stale:
        needs_review = False
    expired = bool(valid_until and current >= valid_until)
    return {
        "valid_until": valid_until,
        "valid_until_text": dt.datetime.fromtimestamp(valid_until, TZ).isoformat(timespec="seconds") if valid_until else "",
        "confidence": confidence,
        "needs_review": needs_review,
        "expired": expired,
        "stale": stale,
        "basis": basis,
    }