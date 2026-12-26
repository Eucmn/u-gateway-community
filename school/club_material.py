"""Deterministic campus-club restrictions for transferable material only."""
import json
import re
import unicodedata

REASON = "通用素材含社团推荐或具体校内组织，已屏蔽"
_CAMPUS = r"(?:社团|学生社|学生协会|学生组织|俱乐部|协会)"
_RECOMMEND = re.compile(
    rf"(?:宝藏|安利|推荐|值得(?:一?加|加入)|加入|入|加|选|报|参加|进)(?:[^，。！？!?\n]{{0,9}}){_CAMPUS}"
    rf"|{_CAMPUS}[^，。！？!?\n]{{0,9}}(?:推荐|安利|招新|纳新|面试|报名|加入)"
    rf"|(?:哪个|哪些|什么|哪家)(?:[^，。！？!?\n]{{0,5}}){_CAMPUS}"
)
_NAMED = re.compile(
    r"(?:攀岩|羽毛球|乒乓球|篮球|网球|排球|足球|桌游|摄影|动漫|汉服|街舞|吉他|轮滑|跆拳道|"
    r"游泳|登山|骑行|辩论|戏剧|话剧|书法|文学|绘画|配音|桌球|机器人|模型|电竞|英语|"
    r"青年志愿者|志愿者|心理健康|红十字|创业|计算机|天文|魔术|音乐|广播|跑步|滑板|瑜伽|健身|科幻|国风)"
    r"\s*(?:社团|社(?!会|交|区)|协会|俱乐部|校队)"
    r"|(?:校|院|学校|学院|大学生)(?:学生会|青协|团委|科协|艺术团|辩论队|志愿服务队|广播站|青年志愿者协会)"
    r"|(?:校内|我校|本校|学校|某校)[^，。！？!?\n]{0,12}(?:协会|社团|学生会|俱乐部|社(?!会|交|区))"
)


def applies(value, circle):
    source = value.get("source_type")
    origin = str(value.get("source_circle_id") or "")
    return source == "package" or (source == "huyou" and bool(origin) and origin != str(circle))


def matches(text):
    text = unicodedata.normalize("NFKC", str(text or ""))
    return bool(_RECOMMEND.search(text) or _NAMED.search(text))


def reason(value, circle, text=None):
    if applies(value, circle) and matches(value.get("content") if text is None else text):
        return REASON
    return ""


def lookup(con, circle, source):
    if not source:
        return {}
    row = con.execute("SELECT value FROM hot_sources WHERE circle=? AND id=?", (circle, source)).fetchone()
    if row:
        try:
            value=json.loads(row[0])
            return value if isinstance(value,dict) else {}
        except (ValueError,TypeError):
            pass
    return {}


def cancel(con, circle, job, raw, data, original, now):
    """Withdraw only unreleased queue rows whose full snapshot still matches."""
    changed = con.execute(
        """UPDATE posting_queue
        SET state='cancelled',value=json_set(value,'$.cancel_reason',?,'$.send_detail',?,
            '$.cancelled_at',?,'$.displaced',1,'$.refill',?)
        WHERE circle=? AND id=? AND state IN ('scheduled','pending_review') AND value=?""",
        (REASON, REASON, now, int(bool(data.get("auto_schedule") and data.get("planned_slot"))),
         circle, job, raw)).rowcount
    if not changed:
        return False
    import material_store
    blocked = bool(reason(original, circle))
    con.execute("""UPDATE material_catalog SET state=?,job=NULL,scheduled=NULL,reason=?
                   WHERE circle=? AND job=? AND state IN ('drafted','pending')""",
                ("deleted" if blocked else "pending", REASON if blocked else "", circle, job))
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='manual_material_schedule'").fetchone():
        con.execute("DELETE FROM manual_material_schedule WHERE circle=? AND queue_id=? AND state='assigned'",
                    (circle,job))
    material_store.drop_fingerprint(con, job)
    con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,'posting',?,?)",
                (circle,now,json.dumps({"action":"发帖未完成","job":job,"result":"cancelled",
                "kind":str(data.get("kind") or ""),"content":str(data.get("content") or ""),
                "source":str(data.get("material_source") or ""),"reason":REASON},ensure_ascii=False)))
    return True
