"""School-scoped ordering for automatic material selection."""

from random import SystemRandom
import json


DEFAULT_ORDER = ("history", "regular", "original")
WEIGHTS = (50, 30, 20)
SOURCE_TYPES = {"local_history": "history", "local_original": "original", "local_channel": "channel"}


def validate_order(order):
    if not isinstance(order, (list, tuple)) or len(order) != len(DEFAULT_ORDER):
        raise ValueError("请为三类素材各选择一个名次")
    if any(not isinstance(key, str) for key in order) or set(order) != set(DEFAULT_ORDER):
        raise ValueError("三类素材的名次不能重复")
    return tuple(order)


def get_order(con, circle):
    row = con.execute(
        "SELECT value FROM settings WHERE circle=? AND scope='material_priority'", (circle,)
    ).fetchone()
    if row:
        try:
            return validate_order(json.loads(row[0]))
        except (ValueError, TypeError):
            pass
    return DEFAULT_ORDER


def save_order(con, circle, order):
    order = validate_order(order)
    con.execute(
        "INSERT INTO settings(circle,scope,value) VALUES(?,'material_priority',?) "
        "ON CONFLICT(circle,scope) DO UPDATE SET value=excluded.value",
        (circle, json.dumps(order)),
    )
    return order


def category(value):
    return SOURCE_TYPES.get(value.get("source_type"), "regular")


def local_source_allowed(value, circle):
    kind = category(value)
    if kind == "regular":
        return False
    return (
        str(value.get("source_circle_id")) == str(circle)
        and value.get("material_review_approved") is True
    )

DEFAULT_PERCENTAGES = {"regular":100,"history":0,"original":0}


def validate_percentages(value):
    if not isinstance(value,dict) or set(value)!=set(DEFAULT_PERCENTAGES) or any(type(n) is not int or not 0<=n<=100 for n in value.values()) or value["original"]!=0 or sum(value.values())!=100:
        raise ValueError("采集和旧帖的比例合计须为 100%，创作固定为 0%")
    return value


def get_percentages(con,circle):
    row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='material_percentages'",(circle,)).fetchone()
    if row:
        try:return validate_percentages(json.loads(row[0]))
        except (ValueError,TypeError):pass
    return DEFAULT_PERCENTAGES.copy()


def save_percentages(con,circle,value):
    value=validate_percentages(value)
    con.execute("INSERT INTO settings(circle,scope,value) VALUES(?,'material_percentages',?) ON CONFLICT(circle,scope) DO UPDATE SET value=excluded.value",(circle,json.dumps(value)))
    return value
