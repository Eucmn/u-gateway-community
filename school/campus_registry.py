"""Verified campus ownership and 本部/主校区 wording rules."""
import re

_TERM = re.compile(r'本部|主校区|分校区')
_CAMPUS = re.compile(r'([一-鿿]{1,12}校区)')

# Only schools verified to have at least two current campuses.


VERIFIED = {}

# Verified campus name -> owning school id. Only verified, current campuses.
CAMPUS_OWNERS = {}

_GENERIC = {
    '本校区', '该校区', '学校校区', '校园校区', '其他校区', '各校区',
    '两个校区', '多个校区', '三个校区', '分校区', '主校区', '新校区', '老校区',
}


def _school_id(circle):
    try:
        import registry
        with registry.connect() as reg:
            row = reg.execute(
                'SELECT s.id FROM schools s JOIN tenants t ON t.school=s.id '
                'WHERE t.circle=? OR s.id=? LIMIT 1',
                (str(circle), str(circle))).fetchone()
        return str(row[0]) if row else ''
    except Exception:
        return ''


def campuses(circle):
    return VERIFIED.get(_school_id(circle), ())


def reason(circle, text):
    if not _TERM.search(str(text or '')):
        return ''
    if len(campuses(circle)) >= 2:
        return ''
    return '校区表述：未核实该校有多个校区，不发“本部/主校区/分校区”描述'


def location_reason(circle, text):
    sid = _school_id(circle)
    for match in _CAMPUS.finditer(str(text or '')):
        raw = match.group(1)
        owner = None
        known = ''
        for name, owner_sid in CAMPUS_OWNERS.items():
            if name in raw:
                owner = owner_sid
                known = name
                break
        if owner is None:
            if raw in _GENERIC:
                continue
            return '校区归属未核实：提到具体校区“%s”，需核实所属学校后再发布' % raw
        if owner != sid:
            return '校区归属不符：“%s”属于其他学校，不能在当前圈子发布' % known
    return ''
