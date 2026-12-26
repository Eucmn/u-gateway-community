"""Allocate stable, globally unique two-letter school material codes."""
import hashlib
import re
import time

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _valid(code):
    return bool(re.fullmatch(r"[A-Z]{2}", str(code or "")))


def _hash_candidates(school):
    digest = hashlib.sha256(str(school).encode("utf-8")).digest()
    start = (digest[0] * 26 + digest[1]) % (26 * 26)
    for offset in range(26 * 26):
        position = (start + offset) % (26 * 26)
        yield ALPHABET[position // 26] + ALPHABET[position % 26]


def _name_candidate(name):
    letters = re.findall(r"[A-Za-z]", str(name or ""))
    return (letters[0] + letters[1]).upper() if len(letters) >= 2 else ""


def ensure(con, school, circle=None, name="", preferred=""):
    """Return the school's code, allocating one if needed.

    Existing codes are never changed. A preferred/pinyin-initial code is used
    first; otherwise a deterministic two-letter code derived from school id is
    selected and collision-checked against the full registry.
    """
    school = str(school or "")
    if not school:
        raise ValueError("学校编号无效")
    circle = str(circle) if circle else None
    con.execute(
        "CREATE TABLE IF NOT EXISTS school_material_codes("
        "school TEXT PRIMARY KEY,circle TEXT UNIQUE,code TEXT NOT NULL UNIQUE,created INTEGER NOT NULL)")
    row = con.execute(
        "SELECT code,circle FROM school_material_codes WHERE school=?", (school,)).fetchone()
    if row:
        code, saved_circle = row[0], row[1]
        if circle and not saved_circle:
            conflict = con.execute(
                "SELECT school FROM school_material_codes WHERE circle=? AND school<>?",
                (circle, school)).fetchone()
            if not conflict:
                con.execute(
                    "UPDATE school_material_codes SET circle=? WHERE school=?", (circle, school))
        return str(code)
    if circle:
        row = con.execute(
            "SELECT code FROM school_material_codes WHERE circle=?", (circle,)).fetchone()
        if row:
            return str(row[0])
    used = {str(row[0]) for row in con.execute("SELECT code FROM school_material_codes")}
    candidates = []
    if _valid(preferred):
        candidates.append(str(preferred).upper())
    named = _name_candidate(name)
    if named:
        candidates.append(named)
    candidates.extend(_hash_candidates(school))
    for code in candidates:
        if code not in used:
            con.execute(
                "INSERT INTO school_material_codes(school,circle,code,created) VALUES(?,?,?,?)",
                (school, circle, code, int(time.time())))
            return code
    raise ValueError("无法分配学校素材编号")
