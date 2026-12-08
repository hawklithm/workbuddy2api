"""TDID's observed XXTEA plus Base64 primitive; not a complete SDK."""

import base64
import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path
import re
import struct
import zlib
from collections.abc import Callable, MutableMapping
from fractions import Fraction

_MASK = 0xffffffff
_DELTA = 0x9e3779b9
_BASE36 = '0123456789abcdefghijklmnopqrstuvwxyz'


def observed_v2_success_envelope(device_token: str, sign_key: str, start_ts: int,
                                 end_ts: int, local_flag: int, is_downgrade: bool,
                                 gateway: str) -> dict:
    """Build the observed internal V2 success object from caller-supplied values."""
    if not all(isinstance(v, str) for v in (device_token, sign_key, gateway)):
        raise ValueError('device_token, sign_key and gateway must be strings')
    if not all(type(v) is int for v in (start_ts, end_ts, local_flag)) or type(is_downgrade) is not bool:
        raise ValueError('invalid V2 metadata types')
    return {'ret': 0, 'res': {'ret': 0, 'err': '', 'deviceToken': device_token,
            'signKey': sign_key, 'startTs': start_ts, 'endTs': end_ts, 'localFlag': local_flag,
            'isDowngrade': is_downgrade, 'gw': gateway}, 'err': ''}


def observed_ticket_success_envelope(ticket: str, expire: int, tdid: str, taid_ticket: str) -> dict:
    """Build the ticket result shape observed from synthetic SDK arguments."""
    if not all(isinstance(v, str) for v in (ticket, tdid, taid_ticket)) or type(expire) is not int:
        raise ValueError('unsupported ticket metadata types')
    return {'ret': 0, 'res': {'ret': 0, 'err': '', 'ticket': ticket, 'expire': expire,
                              'tdid': tdid, 'taidTicket': taid_ticket}, 'err': ''}


def observed_v2_callback_subset(raw: dict, seq: str) -> dict:
    """Convert only the V2 result shapes verified with synthetic inputs."""
    if not isinstance(raw, dict) or type(raw.get('ret')) is not int or not isinstance(seq, str):
        raise ValueError('unsupported V2 result shape')
    if raw['ret'] != 0:
        if not isinstance(raw.get('err'), str):
            raise ValueError('unsupported V2 error shape')
        return {'ret': raw['ret'], 'deviceToken': '', 'seq': seq, 'err': raw['err']}
    inner = raw.get('res')
    if inner is not None and not isinstance(inner, dict):
        raise ValueError('unsupported V2 inner result')
    token = (inner or {}).get('deviceToken', '')
    if not isinstance(token, str):
        raise ValueError('unsupported device token type')
    return {'ret': 0, 'deviceToken': token, 'seq': seq, 'err': ''}


def murmur2_ascii(text: str, seed: int = 0) -> int:
    """MurmurHash2 over ASCII, with the SDK seed (zero by default)."""
    if type(seed) is not int or not 0 <= seed <= _MASK:
        raise ValueError('invalid MurmurHash2 seed')
    try:
        data = text.encode('ascii')
    except (AttributeError, UnicodeEncodeError):
        raise ValueError('only ASCII hash inputs have been characterized') from None
    multiplier = 0x5bd1e995
    length = len(data)
    result = length ^ seed
    offset = 0
    remaining = length
    while remaining >= 4:
        word = int.from_bytes(data[offset:offset + 4], 'little')
        word = (word * multiplier) & _MASK
        word ^= word >> 24
        word = (word * multiplier) & _MASK
        result = ((result * multiplier) & _MASK) ^ word
        offset += 4
        remaining -= 4
    if remaining >= 3:
        result ^= data[offset + 2] << 16
    if remaining >= 2:
        result ^= data[offset + 1] << 8
    if remaining >= 1:
        result = ((result ^ data[offset]) * multiplier) & _MASK
    result ^= result >> 13
    result = (result * multiplier) & _MASK
    return (result ^ (result >> 15)) & _MASK


def murmur2_js_units(text: str) -> int:
    """Experimental hash path using JavaScript UTF-16 code-unit packing."""
    if not isinstance(text, str):
        raise ValueError('hash input must be a string')
    encoded = text.encode('utf-16le', errors='surrogatepass')
    units = [encoded[i] | encoded[i + 1] << 8 for i in range(0, len(encoded), 2)]
    remaining = len(units)
    result = remaining
    multiplier = 0x5bd1e995
    offset = 0
    while remaining >= 4:
        word = sum(units[offset + j] << (8 * j) for j in range(4)) & _MASK
        word = (word * multiplier) & _MASK
        word ^= word >> 24
        word = (word * multiplier) & _MASK
        result = ((result * multiplier) & _MASK) ^ word
        offset += 4
        remaining -= 4
    if remaining:
        word = units[offset]
        if remaining >= 2:
            word += units[offset + 1] << 8
        if remaining >= 3:
            word ^= units[offset + 2] << 16
        word &= _MASK
        result = ((result ^ word) * multiplier) & _MASK
    result ^= result >> 13
    result = (result * multiplier) & _MASK
    return (result ^ (result >> 15)) & _MASK


def observed_uuid_storage_key(channel: str) -> str:
    if not isinstance(channel, str) or not channel:
        raise ValueError('channel must be a nonempty string')
    return format(murmur2_js_units('saas_' + channel + '_'), 'x') + 'f1fe7b11'


def generate_observed_seq(timestamp_ms: int, random_base36: str) -> str:
    """Build the observed seq from time and an already JS-rendered random value."""
    if type(timestamp_ms) is not int or timestamp_ms < 0:
        raise ValueError('timestamp_ms must be a nonnegative integer')
    if not isinstance(random_base36, str) or not re.fullmatch(r'(?:0|0\.[0-9a-z]+)', random_base36):
        raise ValueError('random_base36 must be a JavaScript radix-36 fraction')
    number = timestamp_ms
    digits = ''
    while number:
        number, remainder = divmod(number, 36)
        digits = _BASE36[remainder] + digits
    return (digits or '0') + random_base36[2:6]


def random_base36_fragment(value: float) -> str:
    """Return the four characters of the observed JS radix-36 random slice.

    Shorter radix-36 numbers are retained when they round to the same binary64.
    This is an independently testable subset, not a general radix formatter.
    """
    if type(value) not in (float, int) or not 0 <= value < 1:
        raise ValueError('random value must be in [0, 1)')
    value = float(value)
    if value == 0:
        return ''
    numerator, denominator = value.as_integer_ratio()
    for size in range(1, 5):
        scale = 36**size
        base = numerator * scale // denominator
        candidates = [k for k in (base, base + 1) if 0 <= k < scale and float(Fraction(k, scale)) == value]
        if candidates:
            digit = min(candidates, key=lambda k: abs(k * denominator - numerator * scale))
            if digit * denominator != numerator * scale:
                raise ValueError('ambiguous JavaScript radix conversion near a boundary')
            break
    else:
        for size in range(1, 5):
            scale = 36**size
            base = numerator * scale // denominator
            if any(0 <= k < scale and abs(value - float(Fraction(k, scale))) <= 2 * math.ulp(value)
                   for k in (base, base + 1)):
                raise ValueError('ambiguous JavaScript radix conversion near a boundary')
        size = 4
        digit = numerator * (36**size) // denominator
    result = ''
    for _ in range(size):
        digit, remainder = divmod(digit, 36)
        result = _BASE36[remainder] + result
    return result


def generate_seq_from_random(timestamp_ms: int, random_value: float) -> str:
    fragment = random_base36_fragment(random_value)
    return generate_observed_seq(timestamp_ms, '0.' + fragment if fragment else '0')


class _Undefined:
    pass


UNDEFINED = _Undefined()


class JSBigInt(int):
    """Marks a synthetic JavaScript BigInt for observed serialization behavior."""


def _observed_js_number(value: float) -> str:
    """Format binary64 using the observed V8 JSON rules; not proven exhaustive."""
    if not math.isfinite(value):
        return 'null'
    if value == 0:
        return '0'
    text = repr(value).lower()
    if 1e-6 <= abs(value) < 1e21:
        return format(Decimal(text), 'f').removesuffix('.0')
    if 'e' not in text:
        text = format(value, '.17e')
    mantissa, exponent = text.split('e')
    exponent = int(exponent)
    return mantissa.removesuffix('.0') + 'e' + ('+' if exponent >= 0 else '') + str(exponent)


def _quote_observed_string(value: str) -> str:
    """Quote strings with the inspected SDK's observed surrogate escaping."""
    quoted = json.dumps(value, ensure_ascii=False)
    result = []
    for character in quoted:
        code = ord(character)
        if code > 0xffff:
            code -= 0x10000
            result.extend((f'\\u{0xd800 + (code >> 10):04x}', f'\\u{0xdc00 + (code & 0x3ff):04x}'))
        elif 0xd800 <= code <= 0xdfff:
            result.append(f'\\u{code:04x}')
        else:
            result.append(character)
    return ''.join(result)


def safe_stringify_subset(value) -> str:
    """Reproduce observed JSON behavior for a deliberately restricted type set."""
    active = set()

    def normalize(item, *, array_item=False):
        if item is UNDEFINED:
            return None if array_item else UNDEFINED
        if isinstance(item, JSBigInt):
            return None
        if type(item) is str:
            return item
        if item is None or type(item) is bool:
            return item
        if type(item) is int:
            if abs(item) > 2**53 - 1:
                raise ValueError('integer outside supported exact JS number range')
            return item
        if type(item) is float:
            if not math.isfinite(item):
                return None
            if item == 0:
                return 0
            return item
        if type(item) not in (list, dict):
            raise ValueError('unsupported value type')
        identity = id(item)
        if identity in active:
            return None
        active.add(identity)
        try:
            if isinstance(item, list):
                return [normalize(child, array_item=True) for child in item]
            if not all(isinstance(key, str) for key in item):
                raise ValueError('object keys must be strings')
            def array_index(key):
                if key == '0':
                    return 0
                if key and key[0] != '0' and key.isascii() and key.isdigit():
                    number = int(key)
                    if number < 2**32 - 1:
                        return number
                return None
            numeric = sorted((array_index(key), key) for key in item if array_index(key) is not None)
            keys = [key for _, key in numeric] + [key for key in item if array_index(key) is None]
            result = {}
            for key in keys:
                child = normalize(item[key])
                if child is not UNDEFINED:
                    result[key] = child
            return result
        finally:
            active.remove(identity)

    normalized = normalize(value)
    if normalized is UNDEFINED:
        normalized = None
    def encode(item):
        if type(item) is float:
            return _observed_js_number(item)
        if type(item) is str:
            return _quote_observed_string(item)
        if type(item) is list:
            return '[' + ','.join(encode(child) for child in item) + ']'
        if type(item) is dict:
            return '{' + ','.join(_quote_observed_string(key) + ':' + encode(child) for key, child in item.items()) + '}'
        return json.dumps(item, ensure_ascii=False, separators=(',', ':'), allow_nan=False)

    return encode(normalized)


def browser_feature_subset(user_agent: str, platform: str, language: str) -> dict[str, str]:
    """Return three fields verified against two synthetic browser profiles."""
    if not all(isinstance(item, str) for item in (user_agent, platform, language)):
        raise ValueError('browser features must be strings')
    return {'3': user_agent, '4': platform, '21': language}


def browser_flag_subset(webdriver: bool, cookie_enabled: bool, pdf_viewer_enabled: bool) -> dict[str, str]:
    """Return boolean fields observed in two synthetic values for each input."""
    if not all(type(item) is bool for item in (webdriver, cookie_enabled, pdf_viewer_enabled)):
        raise ValueError('browser flags must be booleans')
    return {'34': str(webdriver).lower(), '5': str(cookie_enabled).lower(),
            '4014': '1' if pdf_viewer_enabled else '0'}


def observed_v3_empty_context(channel: str) -> dict[str, str]:
    """Only the V3 feature context seen with an empty fresh browser profile."""
    if not isinstance(channel, str) or not channel:
        raise ValueError('channel must be a nonempty string')
    return {'1': '', '2': '', '3': channel, '4': ''}


def hardware_feature_subset(max_touch_points: int, logical_cores: int, memory_gb: int) -> dict[str, str]:
    """Return three fields observed as decimal strings in the inspected SDK."""
    values = (max_touch_points, logical_cores, memory_gb)
    if not all(type(item) is int and item >= 0 for item in values):
        raise ValueError('hardware features must be nonnegative integers')
    return dict(zip(('53', '54', '56'), map(str, values)))


def screen_feature_subset(width: int, height: int, available_width: int,
                          available_height: int, color_depth: int) -> dict[str, str]:
    """Return the independently observed screen fields, excluding unknown fields."""
    values = (width, height, available_width, available_height, color_depth)
    if not all(type(item) is int and item >= 0 for item in values):
        raise ValueError('screen features must be nonnegative integers')
    return {'10': f'{width}x{height}', '22': f'{available_width}x{available_height}', '50': str(color_depth)}


def timezone_network_feature_subset(timezone_offset_minutes: int,
                                    effective_type: str | None) -> dict[str, str]:
    """Return the observed timezone and network-type device fields."""
    if type(timezone_offset_minutes) is not int or (effective_type is not None and not isinstance(effective_type, str)):
        raise ValueError('expected an integer timezone offset and optional network type')
    return {'6': str(timezone_offset_minutes), '43': effective_type or ''}


def privacy_language_feature_subset(do_not_track: str | None,
                                    languages: list[str] | None) -> dict[str, str]:
    """Return the observed privacy and language-list device fields."""
    if do_not_track is not None and not isinstance(do_not_track, str):
        raise ValueError('do_not_track must be a string or None')
    if languages is not None and (not isinstance(languages, list) or
                                  not all(isinstance(value, str) for value in languages)):
        raise ValueError('languages must be a list of strings or None')
    return {'52': do_not_track or '', '60': ','.join(languages or [])}


def plugins_feature_subset(plugins: list[dict] | None) -> dict[str, str]:
    """Serialize observed plugin names, preserving order and empty entries."""
    if plugins is None:
        return {'8': ''}
    if not isinstance(plugins, list) or not all(isinstance(item, dict) for item in plugins):
        raise ValueError('plugins must be a list of objects or None')
    names = []
    for item in plugins:
        name = item.get('name', UNDEFINED)
        if name is UNDEFINED:
            names.append('undefined')
        elif name is None:
            names.append('null')
        elif isinstance(name, str):
            names.append(name)
        else:
            raise ValueError('unsupported plugin name')
    return {'8': ', '.join(names)}


def murmur3_js_low_bytes(text: str, seed: int = 256) -> str:
    """MurmurHash3 x86 32 over the low byte of each JavaScript UTF-16 unit."""
    if not isinstance(text, str) or type(seed) is not int or not 0 <= seed <= _MASK:
        raise ValueError('invalid MurmurHash3 input')
    data = text.encode('utf-16le', errors='surrogatepass')[::2]
    result = seed

    def rotate(value: int, bits: int) -> int:
        return ((value << bits) | (value >> (32 - bits))) & _MASK

    whole = len(data) // 4 * 4
    for offset in range(0, whole, 4):
        word = int.from_bytes(data[offset:offset + 4], 'little')
        word = rotate((word * 0xcc9e2d51) & _MASK, 15)
        word = (word * 0x1b873593) & _MASK
        result ^= word
        result = (rotate(result, 13) * 5 + 0xe6546b64) & _MASK
    if whole != len(data):
        word = int.from_bytes(data[whole:], 'little')
        word = rotate((word * 0xcc9e2d51) & _MASK, 15)
        result ^= (word * 0x1b873593) & _MASK
    result ^= len(data)
    result ^= result >> 16
    result = (result * 0x85ebca6b) & _MASK
    result ^= result >> 13
    result = (result * 0xc2b2ae35) & _MASK
    result ^= result >> 16
    return str(result & _MASK)


def canvas_fingerprint(data_url: str) -> str:
    """Hash the observed canvas data URL with the SDK's JS byte semantics."""
    if not isinstance(data_url, str):
        raise ValueError('canvas data URL must be a string')
    return murmur3_js_low_bytes(data_url + '|') if data_url else ''


def graphics_feature_subset(data_url: str, vendor: str, renderer: str) -> dict[str, str]:
    """Build the observed canvas and WebGL fields from collected values."""
    if not isinstance(vendor, str) or not isinstance(renderer, str):
        raise ValueError('WebGL vendor and renderer must be strings')
    return {'7': canvas_fingerprint(data_url), '13': vendor, '14': renderer}


def generate_observed_uuid(random_value: Callable[[], float]) -> str:
    """Reproduce the SDK's observed random-nibble UUID using an injected RNG."""
    digits = []
    for index in range(32):
        if index == 12:
            digits.append('4')
            continue
        value = random_value()
        if not isinstance(value, (float, int)) or not 0 <= value < 1:
            raise ValueError('random values must be in [0, 1)')
        digit = int(value * 4) + 8 if index == 16 else int(value * 16)
        digits.append(format(digit, 'x'))
    return ''.join(digits)


def generate_observed_v3_sign_key(random_value: Callable[[], float]) -> str:
    """Generate the observed 32-nibble V3 sign key using an injected RNG."""
    digits = []
    for _ in range(32):
        value = random_value()
        if type(value) not in (float, int) or not 0 <= value < 1:
            raise ValueError('random values must be in [0, 1)')
        digits.append(format(int(value * 16), 'x'))
    return ''.join(digits)


def load_or_create_observed_uuid(storage: MutableMapping[str, str], channel: str,
                                 random_value: Callable[[], float]) -> str:
    """Reproduce the observed localStorage empty/nonempty behavior."""
    key = observed_uuid_storage_key(channel)
    try:
        value = storage.get(key)
    except Exception:
        value = None
    if value is not None and not isinstance(value, str):
        raise ValueError('storage values must be strings')
    if value:
        return value
    value = generate_observed_uuid(random_value)
    try:
        storage[key] = value
    except Exception:
        pass
    return value


def encrypt_base64(text: str, key: str) -> str:
    return base64.b64encode(_encrypt_bytes(text.encode('utf-8'), key.encode('utf-8'))).decode('ascii')


def _encrypt_bytes(data: bytes, key: bytes) -> bytes:
    if not data:
        return b''
    padded = data + b'\0' * (-len(data) % 4)
    words = list(struct.unpack(f'<{len(padded) // 4}I', padded)) + [len(data)]
    key_bytes = (key + bytes(16))[:16]
    key_words = struct.unpack('<4I', key_bytes)
    total = 0
    last = words[-1]
    n = len(words)
    for _ in range(6 + 52 // n):
        total = (total + _DELTA) & _MASK
        selector = (total >> 2) & 3
        for index in range(n):
            following = words[(index + 1) % n]
            mix = (((last >> 5 ^ (following << 2) & _MASK) +
                    (following >> 3 ^ (last << 4) & _MASK)) ^
                   ((total ^ following) + (key_words[(index & 3) ^ selector] ^ last))) & _MASK
            words[index] = (words[index] + mix) & _MASK
            last = words[index]
    return struct.pack(f'<{n}I', *words)


def wrap_observed_v3_bytes(payload: bytes) -> str:
    """Encode an already constructed V3 byte sequence, not a device token generator."""
    if not isinstance(payload, bytes):
        raise TypeError('payload must be bytes')
    return 'v3:' + base64.b64encode(payload).decode('ascii')


def observed_v3_integer_bytes(value: int) -> bytes:
    """Encode the observed integer subset of the SDK's eight-byte conversion."""
    if type(value) is not int or abs(value) > (1 << 53) - 1:
        raise ValueError('value must be a JavaScript safe integer')
    return (value & ((1 << 64) - 1)).to_bytes(8, 'big')


def observed_v3_encrypt(payload: bytes, value: int, key: bytes) -> tuple[bytes, bytes]:
    """Reproduce the observed V3 transform for an eight-byte caller-supplied key."""
    if not isinstance(payload, bytes) or not isinstance(key, bytes) or len(key) != 8:
        raise ValueError('payload must be bytes and key must be eight bytes')
    value_bytes = observed_v3_integer_bytes(value)
    return _encrypt_bytes(payload, key + value_bytes), value_bytes


def observed_v3_from_serialized(serialized: bytes, marker: int, timestamp: int, key: bytes) -> str:
    """Build observed V3 bytes from caller-supplied SDK-compatible serialization."""
    if not isinstance(serialized, bytes):
        raise ValueError('serialized must be bytes')
    observed_v3_integer_bytes(marker)
    compressed = zlib.compress(bytes([marker & 255]) + serialized)
    encrypted, timestamp_bytes = observed_v3_encrypt(compressed, timestamp, key)
    return wrap_observed_v3_bytes(b'\x02' + timestamp_bytes + encrypted)


def observed_v3_from_object(value: dict, marker: int, key: bytes) -> str:
    """Encode objects within the currently supported SDK serialization subset."""
    if not isinstance(value, dict) or 'timestamp' not in value:
        raise ValueError('value must be an object with a timestamp')
    serialized = safe_stringify_subset(value).encode('utf-8')
    return observed_v3_from_serialized(serialized, marker, value['timestamp'], key)


def observed_v3_info_subset(*, features: dict, device_token: str, sign_key: str,
                            option: bool, timestamp: int, ret: int, msg: str,
                            collected_raw: dict | None = None,
                            generated_sign_key: str | None = None) -> dict:
    """Build observed V3 info with caller-provided collection and generated key."""
    if (not isinstance(features, dict) or type(option) is not bool or
            type(timestamp) is not int or type(ret) is not int or
            not all(isinstance(x, str) for x in (device_token, sign_key, msg))):
        raise ValueError('unsupported V3 info inputs')
    if device_token:
        raw = {}
    else:
        if not isinstance(collected_raw, dict) or not isinstance(generated_sign_key, str):
            raise ValueError('collected raw data and generated sign key are required')
        raw, sign_key = collected_raw, generated_sign_key
    return {'features': features, 'timestamp': timestamp, 'flags': 1,
            'deviceToken': device_token, 'raw': raw, 'ret': ret, 'msg': msg,
            'signKey': sign_key}


def build_request(*, payload: str, content_key: str, token_key: str,
                  timestamp: str, channel: str) -> dict:
    """Assemble observed fields from supplied values; does not collect a device."""
    if not all(isinstance(value, str) and value for value in
               (payload, content_key, token_key, timestamp, channel)):
        raise ValueError('nonempty string inputs are required')
    return {'req': {'content': encrypt_base64(payload, content_key),
                    'channel': channel, 'token': encrypt_base64(content_key, token_key),
                    'version': '1', 'type': '0', 'timestamp': timestamp}}


def derive_content_key(seed: str, seed_key: str) -> str:
    """Apply the observed outer key transformation to caller-supplied seeds."""
    if not isinstance(seed, str) or not isinstance(seed_key, str) or not seed or not seed_key:
        raise ValueError('nonempty string seeds are required')
    return encrypt_base64(seed, seed_key)


def derive_daily_key(timestamp_ms: int) -> str:
    """Return the observed UTC+8 business-day boundary in milliseconds."""
    if type(timestamp_ms) is not int or timestamp_ms < 0:
        raise ValueError('timestamp_ms must be a nonnegative integer')
    return str(timestamp_ms - (timestamp_ms + 28800000) % 86400000)


def read_sdk_uuid_key(path: Path) -> str:
    """Read the observed key only from the exact SDK sample that was analyzed."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != '928b203eb8cfeeedf1753f828041ce1fd517fe9f7e201544bd330a51d3461b18':
        raise ValueError('unsupported SDK file')
    matches = set(re.findall(rb'''["']([a-fA-F0-9]{32})["']''', data))
    if len(matches) != 1:
        raise ValueError('SDK key is ambiguous')
    return matches.pop().decode('ascii')


def build_observed_request(*, payload: str, uuid_seed: str, timestamp_ms: int,
                           channel: str, sdk_path: Path) -> dict:
    """Apply the observed 2.10 request transforms to an already-built payload."""
    if not isinstance(uuid_seed, str) or not uuid_seed:
        raise ValueError('uuid_seed must be a nonempty string')
    key = derive_content_key(uuid_seed, read_sdk_uuid_key(sdk_path))
    return build_request(payload=payload, content_key=key, token_key=derive_daily_key(timestamp_ms),
                         timestamp=str(timestamp_ms), channel=channel)


def build_observed_payload(*, timestamp_ms: int, sdk_info: dict, device_obj: dict,
                           product_info: dict, client_info: dict, statistics_info: dict,
                           extra_ids: dict, flags: int, require_type: int) -> dict:
    """Assemble observed fields; callers must provide the complete collected inputs."""
    if type(timestamp_ms) is not int or timestamp_ms < 0 or type(flags) is not int or type(require_type) is not int:
        raise ValueError('invalid timestamp, flags, or require type')
    if not all(isinstance(item, dict) for item in
               (sdk_info, device_obj, product_info, client_info, statistics_info, extra_ids)):
        raise ValueError('payload sections must be objects')
    return {'timestamp': timestamp_ms, 'sdkInfo': sdk_info, 'deviceObj': device_obj,
            'productInfo': product_info, 'clientInfo': client_info, 'statisticsInfo': statistics_info,
            'extraIds': extra_ids, 'flags': flags, 'requireType': require_type}


def build_observed_registration_request(*, payload: dict, uuid_seed: str,
                                        channel: str, sdk_path: Path) -> dict:
    """Serialize and encrypt an already collected payload; does not send it."""
    if not isinstance(payload, dict) or type(payload.get('timestamp')) is not int:
        raise ValueError('payload must contain an integer timestamp')
    return build_observed_request(payload=safe_stringify_subset(payload), uuid_seed=uuid_seed,
                                  timestamp_ms=payload['timestamp'], channel=channel, sdk_path=sdk_path)
