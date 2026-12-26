"""Explicit text-only intake into the current school's local material library."""

import json
import re
import secrets
import time

import material_store
import subject_policy


MAX_ITEMS = 50
MAX_CHARS = 2000
MAX_BYTES = 16000
_INVALID = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]')


def _validate(body):
    if body.get('kind', 'anonymous') != 'anonymous':
        raise ValueError('仅支持匿名素材')
    if set(body) - {'action', 'kind', 'content', 'contents', 'url', 'images'} or body.get('url') or body.get('images'):
        raise ValueError('仅支持手动导入文本')
    if ('content' in body) == ('contents' in body):
        raise ValueError('请选择单条或批量文本导入')
    values = [body['content']] if 'content' in body else body['contents']
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_ITEMS:
        raise ValueError(f'每次请导入 1 至 {MAX_ITEMS} 条素材')
    texts = []
    for pos, raw in enumerate(values, 1):
        if not isinstance(raw, str) or _INVALID.search(raw):
            raise ValueError(f'第 {pos} 条含无效字符')
        text = raw.strip().lstrip('\ufeff').strip()
        if not 1 <= len(text) <= MAX_CHARS or not material_store.normalize(text):
            raise ValueError(f'第 {pos} 条请输入 1 至 {MAX_CHARS} 字有效正文')
        text = subject_policy.strip_today_title(text)
        if not text or not material_store.normalize(text):
            raise ValueError(f'第 {pos} 条缺少正文')
        texts.append(text)
    if len(json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) >= MAX_BYTES:
        raise ValueError('单次导入过大，请拆分为小于 16000 字节的批次')
    return texts


def _blocked(text):
    return any(check(text) for check in (
        subject_policy.calendar_reason, subject_policy.ritual_reason,
        subject_policy.solicit_reason, subject_policy.freshman_reason,
        subject_policy.program_reason, subject_policy.referral_reason,
        subject_policy.public_opinion_reason,
    ))


def manual(con, circle, body):
    """Validate the whole batch, then write under the caller's transaction.

    No session, model key, remote URL, scheduling, or publication is needed.
    The circle comes exclusively from the authenticated server context.
    """
    if not circle or not str(circle).strip():
        raise ValueError('请先绑定本校圈子')
    texts = _validate(body)
    now = int(time.time())
    results = []
    if not con.in_transaction:
        con.execute('BEGIN IMMEDIATE')
    con.execute('SAVEPOINT import_texts')
    try:
        material_store.schema(con)
        for text in texts:
            if _blocked(text):
                results.append('skipped')
                continue
            ident = 'manual-' + secrets.token_hex(12)
            value = {
                'id': ident, 'content': text, 'images': [], 'url': '',
                'source_type': 'manual', 'source_circle_id': str(circle),
                'source_anonymous': True, 'suggested_kind': 'anonymous',
                'preferred_kind': 'anonymous', 'collected': now,
                'usable': True, 'classification_reason': '管理员手动导入',
            }
            state = material_store.add(con, circle, ident, value, now=now)
            results.append(state if state in ('added', 'duplicate') else 'skipped')
        counts = {key: results.count(key) for key in ('added', 'duplicate', 'skipped')}
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            summary = json.dumps({'action': '手动导入素材', **counts}, ensure_ascii=False)
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                        (circle, 'configuration', now, summary))
    except Exception:
        con.execute('ROLLBACK TO import_texts')
        raise
    finally:
        con.execute('RELEASE import_texts')
    return {**counts, 'results': results, 'result': results[0] if len(results) == 1 else 'batch'}
