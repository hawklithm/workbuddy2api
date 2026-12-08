"""Decode the instruction stream used by the examined TDID SDK version.

This is an offline analysis utility, not a device token implementation.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path


def decode_instructions(encoded: str) -> list[int]:
    data = base64.b64decode(encoded, validate=True)
    result: list[int] = []
    pos = 0
    while pos < len(data):
        value = 0
        for shift in (0, 7, 14, 21, 28):
            if pos >= len(data):
                raise ValueError('truncated instruction stream')
            byte = data[pos]
            pos += 1
            value |= (byte & (0xff if shift == 28 else 0x7f)) << shift
            if byte < 128 or shift == 28:
                value &= 0xffffffff
                signed = value if value < 0x80000000 else value - 0x100000000
                result.append((signed >> 1) ^ -(signed & 1))
                break
    return result


def read_instructions(path: Path) -> list[int]:
    source = path.read_text(encoding='utf-8')
    matches = re.findall(r'TURING\("([A-Za-z0-9+/=]+)"\s*,', source)
    if len(matches) != 1:
        raise ValueError('unexpected SDK bytecode format')
    return decode_instructions(matches[0])


def read_v3_static_key(path: Path) -> bytes:
    """Extract the eight SDK-version-specific bytes observed at VM construction."""
    if hashlib.sha256(path.read_bytes()).hexdigest() != '928b203eb8cfeeedf1753f828041ce1fd517fe9f7e201544bd330a51d3461b18':
        raise ValueError('unsupported SDK file')
    code = read_instructions(path)
    expected = ((393720, 39), (393723, 26), (393731, 41), (393735, 26),
                (393743, 41), (393747, 26), (393755, 41), (393759, 26),
                (393767, 41), (393771, 45), (393775, 9))
    if any(code[index] != opcode for index, opcode in expected):
        raise ValueError('unexpected V3 key instruction layout')
    return bytes(code[index] for index in (393725, 393730, 393737, 393742,
                                           393749, 393754, 393761, 393766))


if __name__ == '__main__':
    sdk = Path(os.environ.get('TDID_SDK_PATH', r'E:\Temp\loomy-sdk-analysis\TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js'))
    instructions = read_instructions(sdk)
    print('instructions:', len(instructions))
    print('window around observed request assembly:', instructions[207600:207645])
