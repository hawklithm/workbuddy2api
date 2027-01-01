"""Trae business errors shared by direct, routed and streamed requests."""
import re


def terminal_kind(code, message):
    """Only explicit denials and malformed calls stop the current request."""
    # 1. 普通 4011 不等同于明确拒绝。
    if str(code) == '4011' and isinstance(message, str) and re.search(r'\baccess_rejected\s*\[U002\]', message or '', re.I):
        return 'access_rejected'
    if str(code) == '4027':
        return 'bad_request'
    return None


def status_for(error, transport):
    # 1. 保留鉴权失败，再按业务错误分类。
    if transport == 401:
        return 401
    kind = terminal_kind(error.get('code'), error.get('message'))
    if kind:
        return 403 if kind == 'access_rejected' else 400
    if str(error.get('code')) in ('1001', '20101', '12153'):
        return 401
    if transport == 403:
        return 403
    if error.get('type') == 'rate_limit_error' or transport == 429:
        return 429
    return 502
