"""Observed JavaScript heap-memory component of the TDID device object."""

import math

try:
    from .tdid_codec import safe_stringify_subset
except ImportError:
    from tdid_codec import safe_stringify_subset


def heap_environment_expression() -> str:
    """Collect browser heap values and the observed availability state."""
    return ("(()=>{try{const m=performance.memory;if(!m)return {status:-1,values:[]};"
            "const keys=['totalJSHeapSize','usedJSHeapSize','jsHeapSizeLimit'];"
            "if(keys.some(k=>!(k in m)))return {status:0,values:[]};"
            "const values=keys.map(k=>m[k]);"
            "if(values.some(v=>typeof v!=='number'||!Number.isFinite(v)))return {status:-1,values:[]};"
            "return {status:1,values}}catch{return {status:-1,values:[]}}})()")


def observed_heap_field(environment: dict) -> str:
    """Serialize the supported heap state and floor observed numeric values."""
    if not isinstance(environment, dict) or type(environment.get('status')) is not int:
        raise ValueError('invalid heap environment')
    status, values = environment['status'], environment.get('values')
    if status not in (-1, 0, 1) or not isinstance(values, list):
        raise ValueError('invalid heap environment')
    if status == 1:
        if len(values) != 3 or any(type(v) not in (int, float) or not math.isfinite(v)
                                   or abs(v) > (1 << 53) - 1 for v in values):
            raise ValueError('invalid heap values')
        result = [math.floor(v) for v in values]
    else:
        if values:
            raise ValueError('unavailable heap state must not contain values')
        result = [0, 0, 0]
    return safe_stringify_subset({'1': status, '2': result[0], '3': result[1], '4': result[2]})
