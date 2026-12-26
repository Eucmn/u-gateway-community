"""Compatibility adapter for direct network access. No proxy or IP ledger."""
import re


def safe_error(error):
    text=re.sub(r"(?i)\b(?:https?|socks5h?)://[^\s<>\"']+", "[地址已隐藏]", str(error))
    text=re.sub(r"(?i)\b(password|passwd|pwd|token|secret|signature|authorization)\s*[:=]\s*[^\s,;]+",
                r"\1=[已隐藏]",text)
    return ' '.join(text.split())[:300]


def send_admin_reply_via_proxy(con, circle, send_fn, *, school='', ref='', detail=None):
    """Keep the existing callback contract. Never replay an uncertain request."""
    try:
        result = send_fn(None)
    except Exception:
        return {'status': 'unconfirmed', 'desc': '回复结果待确认，未重复提交'}
    if not isinstance(result, dict):
        return {'status': 'unconfirmed', 'desc': '回复结果待确认，未重复提交'}
    return result
