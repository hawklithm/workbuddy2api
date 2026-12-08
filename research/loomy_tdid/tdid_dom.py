"""Observed DOM rectangle measurement and encoding for SDK field 57."""

import hashlib
import json
import math

try:
    from .tdid_codec import _observed_js_number, safe_stringify_subset
except ImportError:
    from tdid_codec import _observed_js_number, safe_stringify_subset


_RECT_FIELDS = ('x', 'y', 'left', 'top', 'right', 'bottom', 'width', 'height')


def layout_measurement_expression(fixture: dict) -> str:
    assignments = fixture.get('assignments') if isinstance(fixture, dict) else None
    if not isinstance(assignments, list) or len(assignments) != 6:
        raise ValueError('unsupported layout fixture')
    rows = []
    for index in range(0, 6, 2):
        style, text = assignments[index:index + 2]
        if (style.get('key') != 'style' or text.get('key') != 'innerText' or
                not isinstance(style.get('value'), str) or not isinstance(text.get('value'), str) or
                '[dynamic]' in (style['value'], text['value'])):
            raise ValueError('unsupported layout fixture')
        rows.append({'style': style['value'], 'text': text['value']})
    spec = json.dumps(rows, ensure_ascii=True, separators=(',', ':')).replace('<', '\\u003c')
    return ("(()=>{const rows=" + spec + ",out=[];for(const row of rows){"
            "const div=document.createElement('div'),span=document.createElement('span');"
            "div.style=row.style;span.innerText=row.text;div.append(span);document.body.appendChild(div);"
            "try{const rects=span.getClientRects();if(!rects.length)throw Error('empty layout');"
            "const group={};for(let i=0;i<rects.length;i++)group[i]=rects[i].toJSON();"
            "const r=rects[0];out.push({rects:group,first:['x','y','left','top','right','bottom','width','height']"
            ".map(k=>r[k])})}finally{document.body.removeChild(div)}}return out})()")


def layout_fingerprint(measurements: list[dict]) -> str:
    """Serialize and hash three caller-supplied rectangle groups."""
    if not isinstance(measurements, list) or len(measurements) != 3:
        raise ValueError('three rectangle groups are required')
    result = []
    for group in measurements:
        if not isinstance(group, dict) or not isinstance(group.get('rects'), dict):
            raise ValueError('invalid rectangle group')
        first = group.get('first')
        if (not isinstance(first, list) or len(first) != len(_RECT_FIELDS) or
                not all(type(value) in (int, float) and math.isfinite(value) for value in first)):
            raise ValueError('invalid rectangle coordinates')
        digest = hashlib.sha1(safe_stringify_subset(group['rects']).encode('utf-8')).hexdigest()
        result.append(digest + ':' + ':'.join(_observed_js_number(float(value)) for value in first) + ',')
    return ''.join(result)
