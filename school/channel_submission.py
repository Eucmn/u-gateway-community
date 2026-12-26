"""Read-only bridge for the channel submission importer.

Only the local channel service calls this through tenant_gateway; no Huyou
platform data is written and every feed is checked against the worker's circle.
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json
import os
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit


def _rows(con, sql, args):
    try:
        return con.execute(sql, args).fetchall()
    except Exception:
        return []


def _admin_ids(con, circle):
    found = set()
    for scope, raw in _rows(con, "SELECT scope,value FROM settings WHERE circle=?", (circle,)):
        if scope not in ("qa", "avatar_batch_plan", "identity_switch_plan",
                         "nickname_batch_plan"):
            continue
        try:
            value = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        for key in ("actor", "admin"):
            ident = str(value.get(key) or "").strip()
            if ident.isdigit():
                found.add(ident)
    return found


def _fill_ids(con, circle, admin):
    found = set()
    queries = (
        ("SELECT identity FROM personas WHERE circle=?", 1),
        ("SELECT identity FROM long_term_personas WHERE circle=?", 1),
        ("SELECT identity FROM posting_boosters WHERE circle=?", 1),
        ("SELECT identity FROM actor_genders WHERE circle=?", 1),
        ("SELECT actor FROM anonymous_rotation WHERE circle=?", 1),
        ("SELECT actor FROM posting_queue WHERE circle=?", 1),
    )
    for sql, _ in queries:
        for row in _rows(con, sql, (circle,)):
            ident = str(row[0] or "").strip()
            if ident.isdigit():
                found.add(ident)
    return found - admin


def _image_url(value):
    raw = str(value or "").strip()
    if raw.startswith("http://"):
        raw = "https://" + raw[7:]
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or port not in (None, 443)
            or not parsed.hostname.lower().endswith(".cdn.sohucs.com")):
        return ""
    return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))


def _images(feed):
    result = []
    seen = set()
    for pic in (feed.get("picFeed") or {}).get("pics", [])[:9]:
        url = _image_url(pic.get("rp") or pic.get("bp") or pic.get("tp"))
        if not url or url in seen:
            continue
        seen.add(url)
        result.append({"url": url})
    return result


def listing(con, circle, limit=500):
    """Return recent posts plus the local fill/admin identity sets."""
    circle = str(circle or "").strip()
    if not circle:
        raise ValueError("缺少狐友圈子")
    try:
        limit = max(1, min(1000, int(limit)))
    except (TypeError, ValueError):
        limit = 500
    admin = _admin_ids(con, circle)
    fill = _fill_ids(con, circle, admin)
    posts = []
    for ident, raw, seen in _rows(
            con, "SELECT id,value,seen FROM circle_posts WHERE circle=? "
                 "ORDER BY seen DESC LIMIT ?", (circle, limit * 2)):
        try:
            value = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        content = str(value.get("content") or "").strip()
        if not content:
            continue
        author = str(value.get("author") or "").strip()
        posts.append({
            "id": str(value.get("id") or ident),
            "content": content[:6000],
            "author": author,
            "author_name": str(value.get("author_name") or ""),
            "board": str(value.get("board") or ""),
            "url": str(value.get("url") or ""),
            "has_images": bool(value.get("has_images") or value.get("images")),
            "images": value.get("images") if isinstance(value.get("images"), list) else [],
            "published_at": int(value.get("published_at") or 0),
            "collected": int(value.get("collected") or seen or 0),
        })
    posts.sort(key=lambda item: (item["published_at"] or item["collected"], item["id"]),
               reverse=True)
    posts = posts[:limit]
    return {"circle": circle, "posts": posts,
            "fill_ids": sorted(fill), "admin_ids": sorted(admin)}


def images(session, circle, feed_ids):
    if not getattr(session, "authorized", False):
        raise ValueError("狐友管理员账号尚未授权")
    result = []
    for raw in list(feed_ids or [])[:9]:
        feed_id = str(raw or "").strip()
        if not re.fullmatch(r"\d{6,32}", feed_id):
            result.append({"feed_id": feed_id, "images": [], "error": "无效帖子编号"})
            continue
        try:
            response = session.core("/v7/feeds/show", {"feed_id": feed_id})
            if response.get("status") != 100000:
                result.append({"feed_id": feed_id, "images": [], "error": "帖子不可用"})
                continue
            feed = ((response.get("data") or {}).get("sourceFeed") or {})
            owner = str(((feed.get("circle") or {}).get("circleId"))
                        or feed.get("circleId") or "").strip()
            if owner != str(circle):
                result.append({"feed_id": feed_id, "images": [], "error": "帖子不属于当前圈子"})
                continue
            result.append({"feed_id": feed_id, "images": _images(feed),
                           "content": str(feed.get("content") or "")[:6000]})
        except Exception as error:
            result.append({"feed_id": feed_id, "images": [],
                           "error": type(error).__name__})
    return {"items": result}


def huyou_billing(circle):
    """Read the circle's Huyou service/billing state from the local registry."""
    circle = str(circle or "").strip()
    if not circle:
        raise ValueError("缺少狐友圈子")
    path = os.environ.get("HUYOU_REGISTRY", (_data_home() + '/registry/registry.sqlite3'))
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        try:
            svc = con.execute(
                "SELECT expires FROM service_access WHERE circle=?", (circle,)).fetchone()
            paidrow = con.execute(
                "SELECT paid,plan FROM circle_billing WHERE school=?", (circle,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error as error:
        raise ValueError("狐友付费状态暂时无法读取") from error
    return {
        "paid": bool(paidrow and paidrow[0]),
        "expires": int(svc[0] or 0) if svc else 0,
        "plan": str(paidrow[1] or "") if paidrow else "",
    }


def bot_config(con, circle):
    """Return the QQ bot saved in this circle's notification settings.

    Local bridge only: the channel service uses it as a read-only fallback when
    its own bot credential file has not been filled.
    """
    circle = str(circle or "").strip()
    if not circle:
        raise ValueError("缺少狐友圈子")
    for row in _rows(con, "SELECT value FROM settings WHERE circle=? AND scope='notify'",
                     (circle,)):
        try:
            value = json.loads(row[0] or "{}")
        except (TypeError, ValueError):
            continue
        channels = value.get("channels") if isinstance(value, dict) else None
        for item in channels or []:
            if not isinstance(item, dict) or str(item.get("type") or "") != "qq":
                continue
            appid = str(item.get("appid") or "").strip()
            secret = str(item.get("secret") or "").strip()
            if appid and secret:
                return {"configured": True, "appid": appid, "secret": secret,
                        "group": str(item.get("group") or "").strip()}
    return {"configured": False, "appid": "", "secret": "", "group": ""}
