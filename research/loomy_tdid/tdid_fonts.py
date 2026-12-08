"""Observed browser font-availability detection for SDK device field 9."""

import json
from pathlib import Path


def font_detection_expression() -> str:
    fixture = Path(__file__).resolve().parent / 'fixtures' / 'font-candidates-synthetic.json'
    data = json.loads(fixture.read_text(encoding='utf-8'))
    names, bases = data['candidates'], data['baseline']
    if (not isinstance(names, list) or len(names) != 231 or not all(isinstance(x, str) for x in names) or
            bases != ['monospace', 'sans-serif', 'serif'] or
            data['font_size'] != '72px' or data['text'] != 'mmmmmmmmmmlli'):
        raise ValueError('unsupported font detection fixture')
    spec = json.dumps(data, ensure_ascii=True, separators=(',', ':')).replace('<', '\\u003c')
    return ("(()=>{const d=" + spec + ",container=document.createElement('div'),base=[];"
            "document.body.appendChild(container);try{for(const family of d.baseline){"
            "const s=document.createElement('span');s.style.fontSize=d.font_size;s.style.fontFamily=family;"
            "s.textContent=d.text;container.appendChild(s);base.push([s.offsetWidth,s.offsetHeight]);s.remove()}"
            "const found=[];for(const name of d.candidates){let hit=false;for(let i=0;i<d.baseline.length;i++){"
            "const s=document.createElement('span');s.style.fontSize=d.font_size;"
            "s.style.fontFamily=name+','+d.baseline[i];s.textContent=d.text;container.appendChild(s);"
            "try{if(s.offsetWidth!==base[i][0]||s.offsetHeight!==base[i][1])hit=true}finally{s.remove()}"
            "if(hit)break}"
            "if(hit)found.push(name)}return found.join(', ')}finally{document.body.removeChild(container)}})()")
