"""Device fields whose values were observed constant across every tested environment.

These fields did not change under any of the perturbations applied so far:
every navigator/screen getter throwing or returning null, all 24 sentinel
inputs, a shifted clock, and removed canvas/audio/WebGL/iframe/worker/speech
capabilities. They are therefore recorded as *observed constants*, not as
derived formulas. If a future environment produces a different value, the
constant is wrong and this module must be replaced by a real derivation.

``shortcut:`` values are fixed observations from one SDK build, upgrade when a
second environment shows any of them varying.
"""
import json

# Values observed in every run of this SDK build (2.10.0 / 201000 / 700609B5173DE3D4).
OBSERVED_CONSTANT_FIELDS = {
    '26': 'false',
    '27': 'true',
    '35': 'false',
    '41': '2',
    '45': 'false',
    '51': 'false',
    '67': '-1',
    '71': '257181095',
    '72': '1603587825',
    '78': '1603587825',
    '87': '0',
    '90': '-1',
    '4006': '3,',
    '99': '{"0":0,"1":0}',
    '4011': '{"0":0,"1":0,"2":0,"3":0}',
    '4016': '{"0":[],"1":[]}',
    '4017': '{"0":[],"1":[],"2":{"0":[],"1":[],"2":[],"3":0},"3":[]}',
    '4026': '0',
    '4027': '{"0":0,"1":0,"2":0}',
    '4028': '{"0":1,"1":0,"2":0,"3":0,"4":0,"5":1,"6":0,"8":0}',
    # Empty in every environment tested, including with WebGL, audio, SVG,
    # RTC and Intl removed. An empty string is a value here, not a failure.
    '2': '',
    '24': '',
    '25': '',
    '31': '',
    '42': '',
    '4005': '',
    # Comma-separated 0/1 vectors that did not move under any perturbation.
    '75': '0,0,1,1,0,0,0,1,1,0,1,0',
    '80': '1,0,0',
    '81': '0,0,0',
    '82': '0,0,0,0,0,0,0',
    '84': '0,0,0',
    '86': '0,0',
    # Same 256-frame fingerprint shape as 4008 but independent of the rendered
    # audio: overriding the oscillator to a flat 0.125 or to silence changed
    # 4008 exactly and left 4009 at '256,24,24'.
    '4009': '256,24,24',
}

# Fields 85, 89 and 86 are emitted only when the page still has
# Object.defineProperty and Object.prototype.__defineGetter__: deleting either
# removes all three. Their content was otherwise identical in every tested
# environment, including with sendBeacon patched or removed.
DEFINE_PROPERTY_DEPENDENT_FIELDS = {
    '85': '{"key":"window","result":"0:B"}',
    '89': '{"hooks":["sendBeacon"],"defs":[]}',
}


def define_property_expression() -> str:
    """Report whether the property-definition APIs the SDK's hooks rely on exist."""
    return ("(()=>{try{return {define_property:typeof Object.defineProperty==='function',"
            "define_getter:typeof Object.prototype.__defineGetter__==='function'}}"
            "catch{return null}})()")


def observed_constant_fields(overrides: dict | None = None,
                             *, define_property: bool = True,
                             define_getter: bool = True) -> dict[str, str]:
    """Return the constant fields, optionally overridden by a caller.

    An override exists so a host that observes different values can correct
    them without editing this table. The two hook-dependent fields are omitted
    when the page lacks the APIs the SDK needs to install its hooks.
    """
    result = dict(OBSERVED_CONSTANT_FIELDS)
    if define_property and define_getter:
        result.update(DEFINE_PROPERTY_DEPENDENT_FIELDS)
    if overrides is None:
        return result
    if not isinstance(overrides, dict):
        raise ValueError('constant field overrides must be a mapping')
    for key, value in overrides.items():
        if key not in OBSERVED_CONSTANT_FIELDS and key not in DEFINE_PROPERTY_DEPENDENT_FIELDS:
            raise ValueError(f'not an observed constant field: {key}')
        if not isinstance(value, str):
            raise ValueError('constant field override must be a string')
        result[key] = value
    return result
