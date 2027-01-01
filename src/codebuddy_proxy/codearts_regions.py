"""Per-account CodeArts station definitions (mainland / international)."""
from __future__ import annotations

import hashlib

from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

MAINLAND = 'mainland'
INTERNATIONAL = 'international'

STATIONS = {
    MAINLAND: {
        'id': MAINLAND,
        'snap': 'https://snap-access.cn-north-4.myhuaweicloud.com',
        'portal': 'https://codearts.huaweicloud.com/portal',
        'locale': 'zh-cn',
        'login': None,
    },
    INTERNATIONAL: {
        'id': INTERNATIONAL,
        'snap': 'https://snap-access.ap-southeast-1.myhuaweicloud.com',
        'portal': 'https://codearts.ap-southeast-1.huaweicloud.com/portal',
        'locale': 'en-us',
        'login': 'https://auth.huaweicloud.com/authui/login?site=intl',
    },
}

TOKEN_URL = 'https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens'
IDENTITY_URL = 'https://sts.cn-north-4.myhuaweicloud.com/v5/caller-identity'

DESKTOP_STATION_TYPES = {
    'hc': MAINLAND,
    'mainland': MAINLAND,
    'china': MAINLAND,
    'cn': MAINLAND,
    'domestic': MAINLAND,
    'international': INTERNATIONAL,
}


def normalize_station(value):
    """Exact station contract value; anything else fails closed."""
    if not isinstance(value, str) or value not in STATIONS:
        raise AccountManagerError('CodeArts 站点参数无效', status_code=400)
    return value


def station_or_default(value):
    if value is None:
        return MAINLAND
    return normalize_station(value)


def station_of_record(record):
    """Station of a stored account/profile/credential record (legacy missing = mainland)."""
    if not isinstance(record, dict):
        raise AccountManagerError('CodeArts 账号站点数据无效', status_code=409)
    value = record.get('station')
    if value is None:
        return MAINLAND
    if not isinstance(value, str) or value not in STATIONS:
        raise AccountManagerError('CodeArts 账号站点数据无效', status_code=409)
    return value


def station_of_desktop_session(session):
    """Station carried by the current encrypted desktop session; fail closed if unknown."""
    if not isinstance(session, dict):
        raise AccountManagerError('CodeArts 登录态缺少站点信息', status_code=409)
    found = []
    if 'stationType' in session and session.get('stationType') not in (None, ''):
        raw = session['stationType']
        if not isinstance(raw, str):
            raise AccountManagerError('CodeArts 登录态站点信息无效', status_code=409)
        station = DESKTOP_STATION_TYPES.get(raw.strip().lower())
        if station is None:
            raise AccountManagerError('CodeArts 登录态站点不受支持', status_code=409)
        found.append(station)
    if 'station' in session and session.get('station') not in (None, ''):
        raw = session['station']
        if not isinstance(raw, str) or raw not in STATIONS:
            raise AccountManagerError('CodeArts 登录态站点信息无效', status_code=409)
        found.append(raw)
    if len(set(found)) > 1:
        raise AccountManagerError('CodeArts 登录态站点信息冲突', status_code=409)
    return found[0] if found else MAINLAND


def host(station):
    return STATIONS[normalize_station(station)]['snap']


def config(station):
    return STATIONS[normalize_station(station)]


def identity_for(station, domain, user):
    """Stable account identity; mainland keeps the legacy hash, international is namespaced."""
    station = normalize_station(station)
    base = domain.strip() + '\0' + user.strip()
    if station == MAINLAND:
        return hashlib.sha256(base.encode()).hexdigest()
    return hashlib.sha256((station + '\0' + base).encode()).hexdigest()


def login_url(station, port, challenge, ticket_id, plugin_name, plugin_version):
    from urllib.parse import quote, urlencode
    station_cfg = config(station)
    query = {
        'theme': '2', 'locale': station_cfg['locale'], 'uri_scheme': 'codearts-agent',
        'client_id': 'codearts-agent', 'port': str(port), 'code_challenge': challenge,
        'code_challenge_method': 'SHA-256', 'ticket_id': ticket_id,
        'plugin-name': plugin_name, 'plugin-version': plugin_version,
    }
    authorize = station_cfg['portal'] + '/authorize?' + urlencode(query)
    login = station_cfg['login']
    if not login:
        return authorize
    return login + '&locale=' + station_cfg['locale'] + '&service=' + quote(authorize, safe='')
