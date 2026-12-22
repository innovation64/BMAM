"""Time expressions resolve to when the thing happens, not when it was said."""
from datetime import datetime

import pytest

from src.story.timex import cn_int, find

REF = datetime(2026, 9, 30, 21, 15)      # a Wednesday evening


@pytest.mark.parametrize("text,start,gran", [
    ("明天早上九点我要开组会", datetime(2026, 10, 1, 9, 0), "hour"),
    ("明天九点半开会", datetime(2026, 10, 1, 9, 30), "minute"),
    ("后天下午三点去深圳", datetime(2026, 10, 2, 15, 0), "hour"),
    ("今晚十点交稿", datetime(2026, 9, 30, 22, 0), "hour"),
    ("昨天把实验跑完了", datetime(2026, 9, 29), "day"),
    ("周五要交初稿", datetime(2026, 10, 2), "day"),
    ("下周一上午十点答辩", datetime(2026, 10, 5, 10, 0), "hour"),
    ("上周三去了香港", datetime(2026, 9, 23), "day"),
    ("10月9日13:00 截止", datetime(2026, 10, 9, 13, 0), "hour"),
    ("2026年10月1日 00:07 我和导师有个线上组会", datetime(2026, 10, 1, 0, 7), "minute"),
    ("deadline 是 2026-10-09", datetime(2026, 10, 9), "day"),
    ("三天后出结果", datetime(2026, 10, 3), "day"),
    ("两小时后提醒我", datetime(2026, 9, 30, 23, 15), "minute"),
    ("下个月去东京", datetime(2026, 10, 1), "month"),
    ("去年发的论文", datetime(2025, 1, 1), "year"),
    ("1月3日回家", datetime(2027, 1, 3), "day"),                 # said in September: the coming January
    ("meeting tomorrow at 3pm", datetime(2026, 10, 1, 15, 0), "hour"),
    ("next Monday we ship", datetime(2026, 10, 5), "day"),
    ("下午三点一刻", datetime(2026, 9, 30, 15, 15), "minute"),
])
def test_resolves(text, start, gran):
    refs = find(text, REF)
    assert refs, text
    assert (refs[0].start, refs[0].granularity) == (start, gran), (text, refs[0])


@pytest.mark.parametrize("text", ["你好呀", "一加一等于几", "这个方法比那个快 3.5 倍", "版本 1.5 和 2/3 的人", "我有三点想法要说吗"])
def test_no_false_dates(text):
    assert [r for r in find(text, REF) if r.granularity in ("day", "week", "month", "year")] == []


@pytest.mark.parametrize("text", ["请你尽可能说详细一点", "我有三点想法", "快一点", "再早一点就好了"])
def test_bare_cn_clock_is_not_a_time(text):
    assert find(text, REF) == []


@pytest.mark.parametrize("text,hm", [("9点开会", (9, 0)), ("下午三点见", (15, 0)), ("三点半出发", (3, 30)), ("15:30 出发", (15, 30))])
def test_real_clock_times(text, hm):
    r = find(text, REF)[0]
    assert (r.start.hour, r.start.minute) == hm


def test_ranges_and_multiple():
    refs = find("上周在调模型，下周开始写论文", REF)
    assert [(r.text, r.start, r.end) for r in refs] == [
        ("上周", datetime(2026, 9, 21), datetime(2026, 9, 28)), ("下周", datetime(2026, 10, 5), datetime(2026, 10, 12))]


def test_cn_int():
    assert [cn_int(x) for x in ["九", "十", "十二", "二十", "二十三", "两", "30"]] == [9, 10, 12, 20, 23, 2, 30]
