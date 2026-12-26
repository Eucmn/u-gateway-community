"""Download QQ channel post images into Huyou-managed local media.

The channel database (and the channel CLI) only gives us expiring Tencent
image URLs.  Those URLs are never stored as the post's image reference: every
image that survives validation is copied under
``data/school/media/channel/<school>/`` and served by Huyou itself.
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import hashlib
import io
import json
import os
import re
import secrets
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image

MAX_IMAGES = 9
MAX_BYTES = 8 * 1024 * 1024
MAX_SIDE = 20000
MAX_PIXELS = 80 * 1000 * 1000
TIMEOUT = 12
ROOT = Path(os.environ.get("HUYOU_CHANNEL_MEDIA_ROOT") or (_data_home() + '/school/media/channel'))
ALLOWED_HOSTS = (".qpic.cn", ".qq.com", ".gtimg.cn")
IMAGE_SUFFIXES = ("jpg", "png", "webp", "gif")
IMAGE_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
}
PIL_EXT = {"JPEG": "jpg", "MPO": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
_NAME_RE = re.compile(r"^(?:t_)?[0-9a-f]{32}\.(?:jpg|png|webp|gif)$")
_SCHOOL_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_IMAGE_KEYS = {
    "images", "image_list", "imagelist", "pic_list", "piclist", "pics",
    "media", "media_list", "medialist", "attachments", "attachment",
    "picfeed", "pic_feed",
}
_URL_KEYS = {
    "url", "origin_image_url", "image_url", "pic_url", "src", "thumb",
    "thumbnail", "tp", "bp", "rp", "cover", "cover_url", "image", "pic",
}
_SKIP_KEYS = {
    "author", "author_info", "author_avatar", "avatar", "avatar_url",
    "sender", "user", "user_info", "member", "profile",
}
_DESCEND_KEYS = {
    "paragraphs", "elems", "elements", "blocks", "rich_text", "richtext", "nodes",
}


def media_root(root=None):
    return Path(root or os.environ.get("HUYOU_CHANNEL_MEDIA_ROOT") or ROOT)


def _safe_school(school):
    value = _SCHOOL_RE.sub("_", str(school or "")).strip("._-")
    return value[:80] or "unknown"


def clean_url(url):
    value = str(url or "").strip()
    if value.startswith("http://"):
        value = "https://" + value[7:]
    if not value:
        return ""
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    if parsed.username or parsed.password or port not in (None, 443):
        return ""
    host = parsed.hostname.lower()
    if not any(host == suffix[1:] or host.endswith(suffix) for suffix in ALLOWED_HOSTS):
        return ""
    return urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))


def _as_pic(value):
    if isinstance(value, str):
        url = clean_url(value)
        return {"url": url} if url else None
    if not isinstance(value, dict):
        return None
    if str(value.get("type") or "").lower() in {"video", "audio", "file"}:
        return None
    raw = ""
    for key in ("url", "origin_image_url", "image_url", "pic_url", "src"):
        if value.get(key):
            raw = value[key]
            break
    if not raw:
        for key in ("rp", "bp", "tp", "thumb", "thumbnail", "cover", "cover_url"):
            if value.get(key):
                raw = value[key]
                break
    url = clean_url(raw)
    if not url:
        return None
    pic = {"url": url}
    for key in ("width", "height", "w", "h"):
        try:
            number = int(value[key]) if key in value else 0
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            pic["width" if key in ("width", "w") else "height"] = number
    return pic


def _collect(value, out, seen, depth=0):
    if len(out) >= MAX_IMAGES or depth > 8:
        return
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in "[{":
            try:
                _collect(json.loads(text), out, seen, depth + 1)
                return
            except (TypeError, ValueError):
                pass
        pic = _as_pic(value)
        if pic and pic["url"] not in seen:
            seen.add(pic["url"])
            out.append(pic)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            if len(out) >= MAX_IMAGES:
                return
            if isinstance(item, dict):
                direct = _as_pic(item)
                if direct:
                    if direct["url"] not in seen:
                        seen.add(direct["url"])
                        out.append(direct)
                    continue
            _collect(item, out, seen, depth + 1)
        return
    if not isinstance(value, dict):
        return
    for key, child in value.items():
        if len(out) >= MAX_IMAGES:
            return
        lower = str(key).lower()
        if lower in _SKIP_KEYS:
            continue
        if lower in _IMAGE_KEYS:
            _collect(child, out, seen, depth + 1)
            continue
        if lower in ("content", "content_raw", "content_snippet", "feed", "sourcefeed",
                     "detail", "feed_detail") or lower in _DESCEND_KEYS:
            _collect(child, out, seen, depth + 1)
            continue
        if lower in _URL_KEYS:
            if isinstance(child, str):
                pic = _as_pic(child)
                if pic and pic["url"] not in seen:
                    seen.add(pic["url"])
                    out.append(pic)
            elif isinstance(child, (dict, list, tuple)):
                _collect(child, out, seen, depth + 1)


def extract_images(value):
    """Return at most 9 image dicts from a channel DB row or CLI feed row.

    Supports the known ``images`` / ``pics`` / ``media`` lists and the nested
    ``picFeed.pics`` shape.  Only media containers are inspected, so author
    avatars are never mistaken for post images.
    """
    out = []
    _collect(value, out, set())
    return out[:MAX_IMAGES]


def normalize_images(value):
    if isinstance(value, dict) and "images" in value:
        value = value.get("images")
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    seen = set()
    for item in value:
        pic = _as_pic(item)
        if pic and pic["url"] not in seen:
            seen.add(pic["url"])
            out.append(pic)
        if len(out) >= MAX_IMAGES:
            break
    return out


def _download_bytes(url):
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://pd.qq.com/"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        final = clean_url(response.geturl())
        if not final:
            raise ValueError("图片地址跳转到非白名单域名")
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("图片超过 8MB")
    return raw


def _inspect(raw):
    image = Image.open(io.BytesIO(raw))
    image.load()
    width, height = image.size
    if width <= 0 or height <= 0 or width > MAX_SIDE or height > MAX_SIDE:
        raise ValueError("图片尺寸无效")
    if width * height > MAX_PIXELS:
        raise ValueError("图片像素过大")
    ext = PIL_EXT.get(str(image.format or "").upper())
    if not ext:
        raise ValueError("图片格式不支持")
    return ext, width, height, image


def _thumbnail(image, path):
    try:
        image.seek(0)
    except Exception:
        pass
    thumb = image.convert("RGB")
    thumb.thumbnail((480, 480), Image.LANCZOS)
    tmp = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
    try:
        thumb.save(tmp, "JPEG", quality=84, optimize=True)
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _existing(folder, base):
    for ext in IMAGE_SUFFIXES:
        path = folder / (base + "." + ext)
        if path.is_file():
            try:
                raw = path.read_bytes()
                if len(raw) <= MAX_BYTES:
                    ext2, width, height, image = _inspect(raw)
                    return path, ext2, width, height, image, raw
            except Exception:
                try:
                    path.unlink()
                except OSError:
                    pass
    return None


def store_images(school, feed_id, images, root=None, downloader=None):
    """Persist up to 9 images; per-image failures are skipped.

    Returns ``(saved, dropped)``.  ``saved`` entries contain a same-origin
    ``url``/``thumbnail`` plus a relative ``local`` path used by the posting
    uploader.  No Tencent URL is ever persisted as the image reference.
    """
    if isinstance(images, dict):
        raw_pics = extract_images(images)
    elif isinstance(images, (list, tuple)):
        raw_pics = list(images)
    else:
        raw_pics = []
    pics = normalize_images(raw_pics)
    folder = media_root(root) / _safe_school(school)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o750)
    except OSError:
        return [], len(raw_pics)
    download = downloader or _download_bytes
    saved = []
    dropped = max(0, len(raw_pics) - len(pics))
    for pic in pics[:MAX_IMAGES]:
        url = clean_url(pic.get("url"))
        if not url:
            dropped += 1
            continue
        base = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
        existing = _existing(folder, base)
        try:
            if existing:
                path, ext, width, height, image, raw = existing
            else:
                raw = download(url)
                if not raw or len(raw) > MAX_BYTES:
                    raise ValueError("图片为空或超过 8MB")
                ext, width, height, image = _inspect(raw)
                path = folder / (base + "." + ext)
                tmp = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
                try:
                    tmp.write_bytes(raw)
                    os.chmod(tmp, 0o640)
                    os.replace(tmp, path)
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
            thumb_name = "t_" + base + ".jpg"
            thumb_path = folder / thumb_name
            if not thumb_path.is_file():
                try:
                    _thumbnail(image, thumb_path)
                except Exception:
                    thumb_path = None
            entry = {
                "url": "/channel-image/" + path.name,
                "thumbnail": "/channel-image/" + (thumb_path.name if thumb_path else path.name),
                "width": width,
                "height": height,
                "mime": IMAGE_MIME.get(ext, "image/jpeg"),
                "local": _safe_school(school) + "/" + path.name,
            }
            if entry not in saved:
                saved.append(entry)
        except Exception:
            dropped += 1
    return saved, dropped


def _local_path(pic, root=None):
    if not isinstance(pic, dict):
        return None
    local = str(pic.get("local") or "").strip().replace("\\", "/")
    if not local or local.startswith("/") or ".." in Path(local).parts:
        return None
    base = media_root(root).resolve()
    path = (base / local).resolve()
    try:
        path.relative_to(base)
    except ValueError:
        return None
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        return None
    return path


def read_local(pic, root=None):
    path = _local_path(pic, root=root)
    if not path:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def mime_of(pic):
    if isinstance(pic, dict):
        mime = str(pic.get("mime") or "").lower()
        if mime in IMAGE_MIME.values():
            return mime
    path = _local_path(pic) if isinstance(pic, dict) else None
    if path:
        return IMAGE_MIME.get(path.suffix.lower().lstrip("."), "image/jpeg")
    return "image/jpeg"


def dimensions(pic):
    if isinstance(pic, dict):
        try:
            width = int(pic.get("width") or 0)
            height = int(pic.get("height") or 0)
            if width > 0 and height > 0:
                return width, height
        except (TypeError, ValueError):
            pass
        path = _local_path(pic)
        if path:
            try:
                with Image.open(path) as image:
                    return image.width, image.height
            except Exception:
                pass
    return 0, 0


def serve_file(school, name, root=None):
    """Resolve a ``/channel-image/<name>`` request without allowing traversal."""
    if not _NAME_RE.fullmatch(str(name or "")):
        return None
    folder = media_root(root) / _safe_school(school)
    path = folder / name
    if not path.is_file():
        return None
    ext = path.suffix.lower().lstrip(".")
    return path, IMAGE_MIME.get(ext, "application/octet-stream")
