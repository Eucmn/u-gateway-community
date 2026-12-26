"""整站小图标：单校后台是普通狐狸，总后台是戴皇冠的狐狸。

两张图标必须在小尺寸（16px 标签页）下也能一眼区分：
总后台用深色底 + 大金冠，单校用米白底 + 纯狐狸头，不要皇冠。
改图标只改这里，然后重新生成 index.html / platform.html 的 <link rel="icon">。
"""
from urllib.parse import quote

SCHOOL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><path d="M18 13 V36 a14 14 0 0 0 28 0 V13" fill="none" stroke="#111111" stroke-width="9" stroke-linecap="round"/></svg>'
)

PLATFORM_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><path d="M18 13 V36 a14 14 0 0 0 28 0 V13" fill="none" stroke="#111111" stroke-width="9" stroke-linecap="round"/></svg>'
)

NAME = "运营管理"


def _link(svg):
    # data URI 本身就是图标地址：内容不同，浏览器就不会复用旧缓存。
    return '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%s">' % quote(svg, safe="")


FAVICON = _link(SCHOOL_SVG)
FAVICON_SCHOOL = FAVICON
FAVICON_PLATFORM = _link(PLATFORM_SVG)
