"""Reproduce observed offline audio inputs and their confirmed transforms."""

import hashlib
import json
import math
import struct
from pathlib import Path

try:
    from .tdid_canvas import run_browser_expression
    from .tdid_codec import _observed_js_number
except ImportError:
    from tdid_canvas import run_browser_expression
    from tdid_codec import _observed_js_number


def offline_audio_expression() -> str:
    """Render both observed synthetic oscillator graphs in the browser engine."""
    return ("(async()=>{const C=window.OfflineAudioContext||window.webkitOfflineAudioContext;"
            "if(!C)throw Error('offline audio unavailable');"
            "let a=new C(1,256,44100),o=a.createOscillator();o.frequency.value=440;"
            "o.connect(a.destination);o.start();let first=Array.from((await a.startRendering()).getChannelData(0));"
            "let b=new C(1,44100,44100),p=b.createOscillator(),c=b.createDynamicsCompressor();"
            "p.type='triangle';p.frequency.value=10000;c.threshold.value=-50;c.knee.value=40;"
            "c.ratio.value=12;c.attack.value=0;c.release.value=0.25;"
            "p.connect(c);c.connect(b.destination);p.start(0);"
            "let second=Array.from((await b.startRendering()).getChannelData(0));"
            "return [first,second]})()")


def offline_audio_256_expression() -> str:
    """Render the observed 256-frame reference tone."""
    return ("(async()=>{const C=window.OfflineAudioContext||window.webkitOfflineAudioContext;"
            "if(!C)throw Error('offline audio unavailable');const c=new C(1,256,44100),o=c.createOscillator();"
            "o.frequency.value=440;o.connect(c.destination);o.start();"
            "return Array.from((await c.startRendering()).getChannelData(0))})()")


def collect_audio_buffers(browser: Path, *, timeout: int = 35) -> tuple[list[float], list[float]]:
    """Collect audio samples locally; values may be device-identifying."""
    text = run_browser_expression(browser, '(async()=>JSON.stringify(await (' + offline_audio_expression() + ')))()',
                                  timeout=timeout, virtual_time_ms=180000)
    try:
        data = json.loads(text)
        if (not isinstance(data, list) or len(data) != 2 or
                any(not isinstance(v, list) or len(v) != length for v, length in zip(data, (256, 44100))) or
                any(type(x) not in (int, float) or not math.isfinite(x) for v in data for x in v)):
            raise ValueError('invalid audio samples')
        return data[0], data[1]
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError('browser audio rendering failed') from exc


def observed_audio_sample_string(samples) -> str:
    """Convert finite Float32 samples to JS number strings and join without separators."""
    result = []
    for value in samples:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError('audio samples must be finite numbers')
        try:
            value = struct.unpack('<f', struct.pack('<f', value))[0]
        except (OverflowError, struct.error) as exc:
            raise ValueError('audio sample is outside Float32 range') from exc
        if not math.isfinite(value):
            raise ValueError('audio sample is outside Float32 range')
        result.append(_observed_js_number(value))
    return ''.join(result)


def observed_long_audio_sha1(samples) -> str:
    """Hash the observed 44100-sample JS string; its final destination is unknown."""
    samples = list(samples)
    if len(samples) != 44100:
        raise ValueError('exactly 44100 audio samples are required')
    text = observed_audio_sample_string(samples)
    return hashlib.sha1(text.encode('ascii')).hexdigest()


def observed_long_audio_aggregate(samples: list, *, slot29: float | None = None,
                                  layout: dict | None = None,
                                  webgl_extensions: dict | None = None) -> dict:
    """Assemble the verified asynchronous aggregation object for long audio.

    The observed SHA-1 digest is written to key 29 of a separate object and then
    grouped with field 57 and 4021 results. It was not present in the first
    deviceObj or registration payload, so this helper must not be treated as a
    registration field.
    """
    if not isinstance(samples, list) or len(samples) != 44100:
        raise ValueError('exactly 44100 audio samples are required')
    result = {'29': observed_long_audio_sha1(samples)}
    if slot29 is not None:
        if type(slot29) not in (int, float):
            raise ValueError('slot29 must be numeric')
        result['29'] = slot29  # host-captured post-hash value overrides digest
    if layout is not None:
        if not isinstance(layout, dict):
            raise ValueError('layout must be an object')
        result['57'] = layout
    if webgl_extensions is not None:
        if not isinstance(webgl_extensions, dict):
            raise ValueError('webgl_extensions must be an object')
        result['4021'] = webgl_extensions
    return result


def observed_audio256_fingerprint(samples) -> str:
    """Compare 256 finite Float32 samples with the observed 440 Hz reference."""
    if not isinstance(samples, (list, tuple)) or len(samples) != 256:
        raise ValueError('exactly 256 audio samples are required')
    count = total = 0
    for index, value in enumerate(samples):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError('audio samples must be finite numbers')
        try:
            value = struct.unpack('<f', struct.pack('<f', value))[0]
        except (OverflowError, struct.error) as exc:
            raise ValueError('audio sample is outside Float32 range') from exc
        if not math.isfinite(value):
            raise ValueError('audio sample is outside Float32 range')
        reference = math.floor(32767 * math.sin(2 * math.pi * 440 * index / 44100) + 0.5)
        actual = math.floor(32767 * value + 0.5)
        delta = actual - reference
        if delta:
            count += 1
            total += abs(delta)
    return f'256,{count},{total}'
