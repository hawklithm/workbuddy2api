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
