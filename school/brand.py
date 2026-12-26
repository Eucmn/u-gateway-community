"""单校管理页图标。"""
from urllib.parse import quote

SCHOOL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><path d="M18 13 V36 a14 14 0 0 0 28 0 V13" fill="none" stroke="#111111" stroke-width="9" stroke-linecap="round"/></svg>'
)

NAME = "运营管理"


def _link(svg):
    # data URI 本身就是图标地址：内容不同，浏览器就不会复用旧缓存。
    return '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%s">' % quote(svg, safe="")


FAVICON = _link(SCHOOL_SVG)
FAVICON_SCHOOL = FAVICON
