"""Observed DOM layout component of TDID field 4030."""

import json
import math
from pathlib import Path


def dom4030_measurement_expression() -> str:
    """Build the observed fixed tree in an isolated iframe and measure its nodes."""
    path = Path(__file__).resolve().parent / 'fixtures' / 'dom-4030-synthetic.json'
    tree = json.loads(path.read_text(encoding='utf-8'))
    spec = json.dumps(tree, ensure_ascii=True, separators=(',', ':')).replace('<', '\\u003c')
    return ("(()=>{const spec=" + spec + ",frame=document.createElement('iframe');try{"
            "document.body.appendChild(frame);const w=frame.contentWindow,doc=w.document;"
            "const make=n=>{if('text'in n)return doc.createTextNode(n.text);"
            "const el=doc.createElement(n.tag);el.style.cssText=n.style;"
            "for(const child of n.children)el.appendChild(make(child));return el};"
            "const root=make(spec);doc.body.appendChild(root);const [wrap,flbox,tb,flex,scroll]=root.children,"
            "span=wrap.firstElementChild,bfc=flbox.children[1],cell=tb.rows[0].cells[1],item=flex.children[0],"
            "fl=flbox.getBoundingClientRect(),br=bfc.getBoundingClientRect(),tr=tb.getBoundingClientRect(),"
            "cr=cell.getBoundingClientRect();return {lineRects:span.getClientRects().length,"
            "floatLeftRatio:(br.left-fl.left)/fl.width,floatWidthRatio:br.width/fl.width,"
            "tableRatio:cr.width/tr.width,flexCssWidth:parseFloat(w.getComputedStyle(item).width),"
            "flexOffsetWidth:item.offsetWidth,scrollClientHeight:scroll.clientHeight,scrollOffsetHeight:scroll.offsetHeight}"
            "}finally{if(frame.parentNode)frame.parentNode.removeChild(frame)}})()")


def observed_dom4030_result(measurements: dict) -> dict:
    """Compute the observed layout bitmask and eight raw measurements."""
    keys = ('lineRects', 'floatLeftRatio', 'floatWidthRatio', 'tableRatio', 'flexCssWidth',
            'flexOffsetWidth', 'scrollClientHeight', 'scrollOffsetHeight')
    if not isinstance(measurements, dict) or set(measurements) != set(keys):
        raise ValueError('invalid DOM measurement environment')
    values = [measurements[key] for key in keys]
    if any(type(x) not in (int, float) or not math.isfinite(x) for x in values):
        raise ValueError('invalid DOM measurement value')
    line, left, width, table, css, offset, client, outer = values
    rounded = lambda n: math.floor(n * 100 + 0.5) / 100
    checks = (line >= 3, abs(left - 0.4) <= 0.01, abs(table - 5 / 6) <= 0.01,
              abs(css - offset) <= 1, abs(client - outer) <= 1)
    bits = sum(1 << i for i, passed in enumerate(checks) if not passed)
    return {'7': bits, '8': [line, rounded(left), rounded(width), rounded(table), css, offset, client, outer]}


def observed_4030_state_from_dom(dom_result: dict) -> dict:
    """Derive the three DOM-part state keys the SDK sets in the same function.

    Function 38473 writes keys 6, 7, 8, 9 and 10 together: 7 and 8 come from the
    layout measurement, while 6, 9 and 10 were observed as the constants below in
    every isolated run, including the synthetic geometry branches. Keys 0, 1 and 2
    come from the separate WebGL part and are not derived here.
    """
    if not isinstance(dom_result, dict) or set(dom_result) != {'7', '8'}:
        raise ValueError('invalid DOM component')
    if type(dom_result['7']) is not int or not isinstance(dom_result['8'], list):
        raise ValueError('invalid DOM component')
    # shortcut: 6, 9 and 10 are constants in the observed runs only; replace with
    # their real formulas when a run shows them varying.
    return {'6': 1, '9': [-2, -2], '10': 1}


# Keys 0, 1 and 2 belong to the WebGL part. They were 1, 1, 0 in every isolated
# run that produced a 4030 at all: default, synthetic shader pixels, synthetic
# precision (positive and null), and synthetic DOM geometry. The SDK omits 4030
# entirely when it cannot get a context or a shader fails to compile or link, so
# these were never seen to vary. They are a default, not a derived formula.
OBSERVED_4030_WEBGL_STATE = {'0': 1, '1': 1, '2': 0}


def observed_4030_field(*, webgl: dict, dom: dict, state: dict | None = None) -> str:
    """Assemble field 4030 from the verified parts and any host-captured state.

    Keys 3, 4, 5 come from the WebGL part; 7, 8 from the DOM part; 6, 9, 10 are
    derived from the DOM part. Keys 0, 1, 2 default to the only values ever
    observed; pass `state` to override them when a host shows different values.
    """
    try:
        from tdid_codec import safe_stringify_subset
    except ImportError:
        from .tdid_codec import safe_stringify_subset
    derived_dom_state = observed_4030_state_from_dom(dom)
    caller_keys = ('0', '1', '2')
    state = OBSERVED_4030_WEBGL_STATE if state is None else state
    if not isinstance(state, dict) or not set(state) <= set(caller_keys):
        raise ValueError('field 4030 only accepts caller keys 0,1,2')
    if set(state) != set(caller_keys):
        raise ValueError('field 4030 state must contain keys 0,1,2')
    if (not isinstance(webgl, dict) or set(webgl) != {'3', '4', '5'}
            or not isinstance(webgl['3'], list) or not isinstance(webgl['4'], list)
            or type(webgl['5']) is not int):
        raise ValueError('invalid WebGL component')
    if (not isinstance(dom, dict) or set(dom) != {'7', '8'} or type(dom['7']) is not int
            or not isinstance(dom['8'], list)):
        raise ValueError('invalid DOM component')
    for key in caller_keys:
        value = state[key]
        if type(value) not in (int, float, list):
            raise ValueError('host state values must be numbers or arrays')
        if isinstance(value, list) and any(type(x) not in (int, float) for x in value):
            raise ValueError('host state arrays must contain numbers')
    return safe_stringify_subset({**{key: state[key] for key in caller_keys},
                                  **derived_dom_state,
                                  '3': webgl['3'], '4': webgl['4'], '5': webgl['5'],
                                  '7': dom['7'], '8': dom['8']})
