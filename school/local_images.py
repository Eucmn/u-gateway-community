"""Read local school media only. No downloads or remote image imports."""

import os
import re
from pathlib import Path


MAX_BYTES = 8 * 1024 * 1024
IMAGE_MIME = {'.jpg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.gif': 'image/gif'}
_NAME = re.compile(r'(?:t_)?[0-9a-f]{32}\.(?:jpg|png|webp|gif)')
_SCHOOL = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}')


def serve_file(school, name, root=None):
    """Resolve a single file under the requested school's own media folder."""
    school, name = str(school or ''), str(name or '')
    if not _SCHOOL.fullmatch(school) or not _NAME.fullmatch(name):
        return None
    data = Path(os.environ.get('HUYOU_DATA_DIR', Path(__file__).resolve().parents[1] / 'data'))
    base = Path(root or data / 'school' / 'media' / 'local').resolve()
    path = base / school / name
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > MAX_BYTES:
            return None
    except (OSError, RuntimeError):
        return None
    return path, IMAGE_MIME[path.suffix]


def _file(pic, root=None):
    if not isinstance(pic, dict):
        return None
    parts = str(pic.get('local') or '').replace('\\', '/').split('/')
    if len(parts) != 2:
        return None
    return serve_file(*parts, root=root)


def read_local(pic, root=None):
    info = _file(pic, root)
    if info:
        try:
            return info[0].read_bytes()
        except OSError:
            return None
    return None


def mime_of(pic):
    info = _file(pic)
    return info[1] if info else 'image/jpeg'


def dimensions(pic):
    info = _file(pic)
    if info:
        from PIL import Image
        try:
            with Image.open(info[0]) as image:
                return image.size
        except (OSError, ValueError):
            pass
    return 0, 0
