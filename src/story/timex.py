"""Resolve time expressions (zh/en) to the moment they refer to.

StoryArc v1 filed every event under the time it was *said*. "明天九点开组会" said on Tuesday is a
Wednesday 09:00 event; this module finds such expressions and resolves them against the utterance
time. Rule-based on purpose: it runs on the write path, where no LLM call is allowed.

``find(text, ref)`` returns every expression it can resolve, earliest position first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional

_CN = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_NUM = r"(?:\d{1,4}|[零〇一二两三四五六七八九十]{1,4})"
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "末": 5}
_EN_WEEKDAY = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
_DAY_WORD = {"大前天": -3, "前天": -2, "昨天": -1, "昨晚": -1, "昨日": -1, "今天": 0, "今日": 0, "今早": 0, "今晚": 0,
             "明天": 1, "明日": 1, "明早": 1, "明晚": 1, "后天": 2, "大后天": 3,
             "yesterday": -1, "today": 0, "tonight": 0, "tomorrow": 1}
_PERIOD = {"凌晨": (0, False), "早上": (8, False), "早晨": (8, False), "上午": (10, False), "中午": (12, True),
           "下午": (15, True), "傍晚": (18, True), "晚上": (20, True), "今晚": (20, True), "明晚": (20, True),
           "昨晚": (20, True), "今早": (8, False), "明早": (8, False), "半夜": (0, False), "夜里": (23, True),
           "morning": (9, False), "afternoon": (15, True), "evening": (19, True), "tonight": (20, True), "noon": (12, True)}


@dataclass
class TimeRef:
    start: datetime
    end: Optional[datetime]
    granularity: str          # minute | hour | day | week | month | year
    text: str                 # the expression as written
    pos: int

    @property
    def is_point(self) -> bool:
        return self.granularity in ("minute", "hour")


def cn_int(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        return (_CN.get(a, 1) if a else 1) * 10 + (_CN.get(b, 0) if b else 0)
    n = 0
    for ch in s:
        n = n * 10 + _CN[ch]
    return n


_DAYS = "|".join(sorted(_DAY_WORD, key=len, reverse=True))
_PERIODS = "|".join(sorted(_PERIOD, key=len, reverse=True))
_CLOCK = (rf"(?P<h>{_NUM})\s*(?:点|點|时|:|：)\s*(?:(?P<half>半)|(?P<quarter>[一三])刻|(?P<m>{_NUM})\s*分?)?"
          rf"|(?P<eh>\d{{1,2}})\s*(?::(?P<em>\d{{2}}))?\s*(?P<ampm>am|pm|a\.m\.|p\.m\.)")

_P_FULLDATE = re.compile(rf"(?:(?P<y>(?:19|20)\d{{2}})\s*[年/\-.]\s*)?(?P<mo>{_NUM})\s*[月/\-.]\s*(?P<d>{_NUM})\s*[日号]?")
_P_ISO = re.compile(r"(?P<y>(?:19|20)\d{2})-(?P<mo>\d{1,2})-(?P<d>\d{1,2})")
_P_DAY = re.compile(rf"(?P<day>{_DAYS})", re.I)
_P_WEEKDAY = re.compile(r"(?P<rel>上上|下下|上|下|这|本)?\s*(?:个)?\s*(?:周|星期|礼拜)\s*(?P<wd>[一二三四五六日天末])")
_P_EN_WEEKDAY = re.compile(r"\b(?:(?P<rel>next|last|this)\s+)?(?P<wd>monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)
_P_WEEK = re.compile(r"(?P<rel>上上|下下|上|下|这|本)\s*(?:个)?\s*(?:周|星期|礼拜)(?![一二三四五六日天末])|\b(?P<enrel>next|last|this)\s+week\b", re.I)
_P_MONTH = re.compile(r"(?P<rel>上|下|这|本)\s*个?\s*月(?!\s*\d)|\b(?P<enrel>next|last|this)\s+month\b", re.I)
_P_YEAR = re.compile(r"(?P<w>前年|去年|今年|明年|后年)|\b(?P<enrel>next|last|this)\s+year\b", re.I)
_P_DELTA = re.compile(rf"(?P<n>{_NUM}|半)\s*(?:个)?\s*(?P<u>分钟|小时|钟头|天|日|周|星期|礼拜|个月|月|年)\s*(?P<dir>之?后|以后|之?前|以前|后|前)"
                      r"|\bin\s+(?P<en_n>\d+)\s+(?P<en_u>minute|hour|day|week|month)s?\b|\b(?P<ago_n>\d+)\s+(?P<ago_u>minute|hour|day|week|month)s?\s+ago\b", re.I)
_P_CLOCK = re.compile(rf"(?P<period>{_PERIODS})?\s*(?:{_CLOCK})", re.I)
_P_PERIOD = re.compile(rf"(?P<period>{_PERIODS})", re.I)


def _clock(m: re.Match, period: Optional[str]) -> Optional[tuple]:
    """(hour, minute) from a clock match, applying 上午/下午/pm."""
    if m.group("eh"):
        h, mi = int(m.group("eh")), int(m.group("em") or 0)
        if m.group("ampm").lower().startswith("p") and h < 12:
            h += 12
        return (h, mi) if h < 24 and mi < 60 else None
    h = cn_int(m.group("h"))
    mi = 30 if m.group("half") else (15 if m.group("quarter") == "一" else 45 if m.group("quarter") else
                                     cn_int(m.group("m")) if m.group("m") else 0)
    if period and _PERIOD[period.lower()][1] and h < 12:
        h += 12
    if period and period in ("凌晨", "半夜") and h == 12:
        h = 0
    return (h, mi) if h < 24 and mi < 60 else None


def _week_start(ref: datetime, rel: str) -> datetime:
    shift = {"上上": -2, "上": -1, "last": -1, "这": 0, "本": 0, "this": 0, "": 0, "下": 1, "next": 1, "下下": 2}[rel]
    day = ref.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday()) + timedelta(weeks=shift)


def _add_months(d: datetime, n: int) -> datetime:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return d.replace(year=y, month=m + 1, day=1)


def find(text: str, ref: datetime) -> List[TimeRef]:
    day0 = ref.replace(hour=0, minute=0, second=0, microsecond=0)
    out: List[TimeRef] = []
    taken: List[tuple] = []

    def free(a: int, b: int) -> bool:
        return all(b <= x or a >= y for x, y in taken)

    def attach_clock(base: datetime, a: int, b: int, day_word: str = ""):
        """A day expression optionally followed by a time of day ("明天 早上 九点半")."""
        m = _P_CLOCK.match(text, b) or _P_CLOCK.match(text, _skip(text, b))
        period_hint = day_word if day_word in _PERIOD else None
        if m and m.start() - b <= 5:
            hm = _clock(m, m.group("period") or period_hint)
            if hm:
                return base.replace(hour=hm[0], minute=hm[1]), None, "minute" if hm[1] else "hour", m.end()
        p = _P_PERIOD.match(text, _skip(text, b))
        if p or period_hint:
            word = (p.group("period") if p else period_hint).lower()
            return base.replace(hour=_PERIOD[word][0]), None, "hour", p.end() if p else b
        return base, base + timedelta(days=1), "day", b

    def add(start, end, gran, a, b):
        if free(a, b):
            taken.append((a, b))
            out.append(TimeRef(start, end, gran, text[a:b], a))

    for m in _P_ISO.finditer(text):
        try:
            base = datetime(int(m["y"]), int(m["mo"]), int(m["d"]), tzinfo=ref.tzinfo)
        except ValueError:
            continue
        s, e, g, b = attach_clock(base, m.start(), m.end())
        add(s, e, g, m.start(), b)
    for m in _P_FULLDATE.finditer(text):
        if not free(m.start(), m.end()) or not ("月" in m.group(0) or m["y"]):
            continue                                   # bare "3/4" or "1.5" is not a date
        try:
            mo, d = cn_int(m["mo"]), cn_int(m["d"])
            y = int(m["y"]) if m["y"] else ref.year
            base = datetime(y, mo, d, tzinfo=ref.tzinfo)
        except (ValueError, KeyError):
            continue
        if not m["y"] and base < day0 - timedelta(days=180):
            base = base.replace(year=y + 1)            # "1月3日" said in December means next January
        s, e, g, b = attach_clock(base, m.start(), m.end())
        add(s, e, g, m.start(), b)
    for m in _P_DAY.finditer(text):
        word = m["day"].lower()
        s, e, g, b = attach_clock(day0 + timedelta(days=_DAY_WORD[word]), m.start(), m.end(), m["day"])
        add(s, e, g, m.start(), b)
    for m in _P_WEEKDAY.finditer(text):
        rel = m["rel"] or ""
        base = _week_start(ref, rel) + timedelta(days=_WEEKDAY[m["wd"]])
        if not rel and base < day0:                     # bare "周五" after this week's Friday means the coming one
            base += timedelta(weeks=1)
        if m["wd"] == "末":
            add(base, base + timedelta(days=2), "day", m.start(), m.end())
            continue
        s, e, g, b = attach_clock(base, m.start(), m.end())
        add(s, e, g, m.start(), b)
    for m in _P_EN_WEEKDAY.finditer(text):
        rel = (m["rel"] or "").lower()
        base = _week_start(ref, rel) + timedelta(days=_EN_WEEKDAY[m["wd"].lower()])
        if not rel and base < day0:
            base += timedelta(weeks=1)
        s, e, g, b = attach_clock(base, m.start(), m.end())
        add(s, e, g, m.start(), b)
    for m in _P_DELTA.finditer(text):
        if m["en_n"] or m["ago_n"]:
            n = float(m["en_n"] or m["ago_n"])
            unit = (m["en_u"] or m["ago_u"]).lower()
            sign = 1 if m["en_n"] else -1
        else:
            n = 0.5 if m["n"] == "半" else float(cn_int(m["n"]))
            unit = {"分钟": "minute", "小时": "hour", "钟头": "hour", "天": "day", "日": "day", "周": "week", "星期": "week",
                    "礼拜": "week", "个月": "month", "月": "month", "年": "year"}[m["u"]]
            sign = 1 if "后" in m["dir"] else -1
        if unit in ("minute", "hour"):
            add(ref + sign * timedelta(**{unit + "s": n}), None, "minute", m.start(), m.end())
        elif unit in ("day", "week"):
            base = day0 + sign * timedelta(days=n * (7 if unit == "week" else 1))
            s, e, g, b = attach_clock(base, m.start(), m.end())
            add(s, e, g, m.start(), b)
        elif unit == "month":
            base = _add_months(day0, int(sign * n))
            base = base.replace(day=min(ref.day, 28))
            add(base, base + timedelta(days=1), "day", m.start(), m.end())
        else:
            add(day0.replace(year=ref.year + int(sign * n)), None, "year", m.start(), m.end())
    for m in _P_WEEK.finditer(text):
        s = _week_start(ref, (m["rel"] or m["enrel"] or "").lower())
        add(s, s + timedelta(weeks=1), "week", m.start(), m.end())
    for m in _P_MONTH.finditer(text):
        rel = (m["rel"] or m["enrel"] or "").lower()
        s = _add_months(day0, {"上": -1, "last": -1, "下": 1, "next": 1}.get(rel, 0))
        add(s, _add_months(s, 1), "month", m.start(), m.end())
    for m in _P_YEAR.finditer(text):
        w = (m["w"] or m["enrel"]).lower()
        y = ref.year + {"前年": -2, "去年": -1, "last": -1, "今年": 0, "this": 0, "明年": 1, "next": 1, "后年": 2}[w]
        add(datetime(y, 1, 1, tzinfo=ref.tzinfo), datetime(y + 1, 1, 1, tzinfo=ref.tzinfo), "year", m.start(), m.end())
    for m in _P_CLOCK.finditer(text):                  # a clock time with no day: today
        if not free(m.start(), m.end()):
            continue
        # "详细一点" / "三点想法" are not times. A bare "N点" counts only with 上午/下午…, minutes, 半/刻,
        # a colon, am/pm, or when written with digits ("9点").
        g = m.group(0)
        if not (m["period"] or m["eh"] or m["half"] or m["quarter"] or m["m"] or ":" in g or "：" in g
                or (m["h"] and m["h"].isdigit() and "点" in g)):
            continue
        hm = _clock(m, m["period"])
        if not hm:
            continue
        s = day0.replace(hour=hm[0], minute=hm[1])
        add(s, None, "minute" if hm[1] else "hour", m.start(), m.end())
    out.sort(key=lambda r: r.pos)
    return out


def _skip(text: str, i: int) -> int:
    """Skip the filler between a day and its time of day: spaces, 的, commas, English "at"."""
    while i < len(text) and text[i] in " 　的,，":
        i += 1
    if text[i:i + 3].lower() == "at ":
        i += 3
    return i
