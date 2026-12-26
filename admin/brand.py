"""整站小图标：单校后台是普通狐狸，总后台是戴皇冠的狐狸。

两张图标必须在小尺寸（16px 标签页）下也能一眼区分：
总后台用无底色 + 戴在头上的金冠，单校用米白底 + 纯狐狸头，不要皇冠。
改图标只改这里，然后重新生成 index.html / platform.html 的 <link rel="icon">。
"""
from urllib.parse import quote

SCHOOL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#fff8ec"/>'
    '<path d="M12 25 L18 8 L28 21 Z" fill="#e8792f"/>'
    '<path d="M52 25 L46 8 L36 21 Z" fill="#e8792f"/>'
    '<ellipse cx="32" cy="37" rx="19" ry="17" fill="#f2913d"/>'
    '<path d="M32 41 L20 48 Q32 61 44 48 Z" fill="#fff6ea"/>'
    '<circle cx="24" cy="34" r="2.6" fill="#3a2a1c"/>'
    '<circle cx="40" cy="34" r="2.6" fill="#3a2a1c"/>'
    '<circle cx="32" cy="45" r="2.6" fill="#3a2a1c"/>'
    '</svg>'
)

PLATFORM_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<path d="M17 27 L22 18 L27 24 L32 14 L37 24 L42 18 L47 27 Z" fill="#f2b53c" stroke="#c98a1c" stroke-width="2" stroke-linejoin="round"/>'
    '<rect x="17" y="27" width="30" height="4" rx="2" fill="#e0a22c"/>'
    '<path d="M15 40 L21 28 L29 39 Z" fill="#e8792f"/>'
    '<path d="M49 40 L43 28 L35 39 Z" fill="#e8792f"/>'
    '<ellipse cx="32" cy="43" rx="16" ry="14" fill="#f2913d"/>'
    '<path d="M32 46 L21 55 Q32 63 43 55 Z" fill="#fff6ea"/>'
    '<circle cx="25.5" cy="41" r="2.4" fill="#3a2a1c"/>'
    '<circle cx="38.5" cy="41" r="2.4" fill="#3a2a1c"/>'
    '<circle cx="32" cy="49" r="2.4" fill="#3a2a1c"/>'
    '</svg>'
)


GOLD_U = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><text x="32" y="33" text-anchor="middle" dominant-baseline="central" font-family="Arial,Helvetica,sans-serif" font-size="54" font-weight="800" fill="#D4AF37">U</text></svg>')


def _link(svg):
    # data URI 本身就是图标地址：内容不同，浏览器就不会复用旧缓存。
    return '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%s">' % quote(svg, safe="")


FAVICON = _link(SCHOOL_SVG)
FAVICON_SCHOOL = FAVICON
FAVICON_PLATFORM = _link(GOLD_U)
