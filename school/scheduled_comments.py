"""Read and verify the original top-level comments selected for a scheduled post."""
import filler_pause as fp
import hashlib

MAX_SELECTED = 19


def _signature(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def account_limit(session, con, circle):
    if fp.PAUSED:return 0
    """可用填充账号数减 1（发帖账号本身）。"""
    try:
        from anonymous_identity import users
        from actor_preferences import comment_mutes
        rows = users(session, circle)
        ids = {str(row.get('userId')) for row in rows if row.get('userId')}
        ids -= comment_mutes(con, circle)
        return max(0, len(ids) - 1)
    except Exception:
        return MAX_SELECTED


def preview(session, con, circle, material, now):
    import comments
    import subject_policy

    row = con.execute("""
        SELECT source FROM material_catalog WHERE circle=? AND id=? AND state='pending'
    """, (circle, material)).fetchone()
    if row is None:
        raise ValueError('素材不存在或当前不可排期')
    source = str(row[0])
    if not source.isascii() or not source.isdecimal():
        return []
    result = []
    # 只展开一级主评论；replies 留在原始树里，由发布链路自动跟进，不进入勾选列表。
    for item in comments._feed_comments(session, source, pages=2):
        cid = str(item.get('commentId') or '')
        content = str(item.get('content') or '').strip()
        if not cid or not content or '评论已删除' in content:
            continue
        reason = comments._screen(content) or subject_policy.publish_reason(con, circle, {'content': content}, now)
        if not reason and comments._is_ad(content):
            reason = '疑似广告'
        if not reason and not comments._text_ok(content):
            import re
            core = re.sub(r'\[[^\]]{1,10}\]', '', content).strip()
            if '@' in content or 'http' in content.lower():
                reason = '含 @ 提及或链接'
            elif not core:
                reason = '仅有表情，缺少正文'
            elif len(core) < 4:
                reason = '去掉表情后不足 4 字'
            elif len(content) > 120:
                reason = '评论超过 120 字'
            else:
                reason = '缺少可识别的正文'
        result.append({'id': cid, 'content': content, 'reason': reason,
                       'can_override': True, 'version': _signature(content)})
    return result


def selection(session, con, circle, material, requested, now):
    limit = account_limit(session, con, circle)
    if not isinstance(requested, list) or len(requested) > limit:
        raise ValueError('最多选择 %d 条主评论' % limit)
    if not requested:
        return {}
    available = {item['id']: item for item in preview(session, con, circle, material, now)}
    result = {}
    for choice in requested:
        if not isinstance(choice, dict):
            raise ValueError('评论选择无效')
        cid = str(choice.get('id') or '')
        item = available.get(cid)
        if not item or item['version'] != choice.get('version'):
            raise ValueError('关联评论已变化，请重新选择')
        result[cid] = item['version']
    return result


def filter_source(src, selected, con, circle, now):
    """Keep selected top-level comments and retain their reply trees for automatic follow-up."""
    filtered = []
    for item in src:
        cid = str(item.get('commentId') or '')
        text = str(item.get('content') or '').strip()
        if selected.get(cid) != _signature(text):
            continue
        filtered.append(dict(item, manual_selected=True))
    return filtered
