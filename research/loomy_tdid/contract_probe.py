"""Run isolated, network-blocked observations of the SDK's public entrypoints."""
import html
import http.server
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import threading
from tdid_canvas import temporary_browser_directory

ROOT = Path(__file__).resolve().parent
SDK = Path(os.environ.get('TDID_SDK_PATH', r'E:\Temp\loomy-sdk-analysis\TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js'))
if not SDK.is_file():
    raise SystemExit('Set TDID_SDK_PATH to the analyzed SDK sample')
PAGE = r'''<!doctype html><meta charset="utf-8"><pre id="result">pending</pre><script>
const observed={events:[],network:[]};
function record(url,method,kind){try{const u=new URL(String(url),location.href);const event={method,kind,origin:u.origin,path:u.pathname};observed.network.push(event);observed.events.push({event:'network',method,kind,origin:u.origin,path:u.pathname})}catch{observed.network.push({method,kind,origin:'invalid'})}}
window.fetch=async (url,opts)=>{record(url,opts?.method||'GET','fetch');throw Error('offline')};
const open=XMLHttpRequest.prototype.open;
XMLHttpRequest.prototype.open=function(method,url,...args){this._observe={method,url};return open.call(this,method,url,...args)};
XMLHttpRequest.prototype.send=function(body){record(this._observe.url,this._observe.method,'xhr');try{const v=JSON.parse(body)?.req?.channel;if(typeof v==='string'&&/^\d{1,16}$/.test(v)){observed.network[observed.network.length-1].channel=v;observed.events[observed.events.length-1].channel=v}}catch{}this.abort()};
Object.defineProperty(navigator,'sendBeacon',{value:function(){observed.network.push({method:'POST',kind:'beacon'});return false}});
const src=Object.getOwnPropertyDescriptor(HTMLImageElement.prototype,'src');Object.defineProperty(HTMLImageElement.prototype,'src',{...src,set:function(){observed.network.push({method:'GET',kind:'image'});return src.set.call(this,'data:image/gif;base64,R0lGODlhAQABAAAAACw=')}});
window.onerror=(m)=>observed.events.push({event:'window_error',message:String(m).slice(0,120)});
</script><script src="/sdk.js"></script><script>
const scenario=new URLSearchParams(location.search).get('scenario');
let lastSeq;
function callback(result){observed.events.push({event:'callback',ret:result?.ret,err:result?.err,seqType:typeof result?.seq,seqLength:typeof result?.seq==='string'?result.seq.length:null,seqNumeric:typeof result?.seq==='string'&&/^\d+$/.test(result.seq),seqAlphanumeric:typeof result?.seq==='string'&&/^[a-z0-9]+$/i.test(result.seq),sameSeqAsPrevious:lastSeq===undefined?null:lastSeq===result?.seq,keys:result&&typeof result==='object'?Object.keys(result).sort():[],deviceTokenType:typeof result?.deviceToken,deviceTokenLength:typeof result?.deviceToken==='string'?result.deviceToken.length:null,tokenStartsT6:typeof result?.deviceToken==='string'?result.deviceToken.startsWith('T6_'):null,isDowngrade:typeof result?.isDowngrade==='boolean'?result.isDowngrade:null,ticketIDLength:typeof result?.ticketID==='string'?result.ticketID.length:null,ticketTAIDLength:typeof result?.ticketTAID==='string'?result.ticketTAID.length:null});lastSeq=result?.seq}
function invoke(label,fn){try{const r=fn();observed.events.push({event:label,type:typeof r,...(label==='getSDKVer'?{result:r}: {})})}catch(e){observed.events.push({event:label,error:String(e.message).slice(0,160)})}}
if(scenario==='sdk_info')invoke('getSDKVer',()=>window._TDID.getSDKVer());
if(scenario==='init_missing')invoke('init',()=>window._TDID.init({},callback));
if(scenario==='init_string')invoke('init',()=>window._TDID.init({channel:'109171'},callback));
if(scenario==='init_number')invoke('init',()=>window._TDID.init({channel:109171},callback));
if(scenario==='init_empty')invoke('init',()=>window._TDID.init({channel:''},callback));
if(scenario==='init_zero')invoke('init',()=>window._TDID.init({channel:0},callback));
if(scenario==='init_object')invoke('init',()=>window._TDID.init({channel:{}},callback));
if(scenario==='init_bool')invoke('init',()=>window._TDID.init({channel:true},callback));
if(scenario==='init_no_callback')invoke('init',()=>window._TDID.init({channel:109171}));
if(scenario==='init_nan')invoke('init',()=>window._TDID.init({channel:NaN},callback));
if(scenario==='init_infinite')invoke('init',()=>window._TDID.init({channel:Infinity},callback));
if(scenario==='init_whitespace')invoke('init',()=>window._TDID.init({channel:'   '},callback));
if(scenario==='init_long')invoke('init',()=>window._TDID.init({channel:'a'.repeat(65)},callback));
if(scenario==='init_negative')invoke('init',()=>window._TDID.init({channel:-1},callback));
if(scenario==='init_fraction')invoke('init',()=>window._TDID.init({channel:1.5},callback));
if(scenario==='init_no_options')invoke('init',()=>window._TDID.init(undefined,callback));
if(scenario==='init_repeat_same'){invoke('init1',()=>window._TDID.init({channel:109171},r=>{callback(r);invoke('init2',()=>window._TDID.init({channel:109171},callback))}))}
if(scenario==='init_repeat_other'){invoke('init1',()=>window._TDID.init({channel:109171},r=>{callback(r);invoke('init2',()=>window._TDID.init({channel:987654},callback))}))}
if(scenario==='init_repeat_concurrent'){invoke('init1',()=>window._TDID.init({channel:109171},callback));invoke('init2',()=>window._TDID.init({channel:987654},callback))}
if(scenario==='init_invalid_then_valid'){invoke('init1',()=>window._TDID.init({},r=>{callback(r);invoke('init2',()=>window._TDID.init({channel:109171},callback))}))}
if(scenario==='init_valid_then_invalid'){invoke('init1',()=>window._TDID.init({channel:109171},r=>{callback(r);invoke('init2',()=>window._TDID.init({},callback))}))}
if(scenario==='init_concurrent_invalid'){invoke('init1',()=>window._TDID.init({channel:109171},callback));invoke('init2',()=>window._TDID.init({},callback))}
if(scenario==='v2_before')invoke('v2',()=>window._TDID.getDeviceTokenV2(callback,false));
if(scenario==='v2_no_callback')invoke('v2',()=>window._TDID.getDeviceTokenV2(undefined,false));
if(scenario==='v2_after_init')invoke('init',()=>window._TDID.init({channel:109171},r=>{callback(r);invoke('v2',()=>window._TDID.getDeviceTokenV2(callback,false))}));
if(scenario==='v2_during_init'){invoke('init',()=>window._TDID.init({channel:109171},callback));invoke('v2',()=>window._TDID.getDeviceTokenV2(callback,false))}
if(scenario==='ticket_before')invoke('ticket',()=>window._TDID.getTicket(callback));
if(scenario==='v1_before')invoke('v1',()=>window._TDID.getDeviceToken(callback));
if(scenario==='v3_before')invoke('v3',()=>window._TDID.getDeviceTokenV3(callback,false));
if(scenario==='ticket_after')invoke('init',()=>window._TDID.init({channel:109171},()=>invoke('ticket',()=>window._TDID.getTicket(callback))));
if(scenario==='v1_after')invoke('init',()=>window._TDID.init({channel:109171},()=>invoke('v1',()=>window._TDID.getDeviceToken(callback))));
if(scenario==='v3_after')invoke('init',()=>window._TDID.init({channel:109171},()=>invoke('v3',()=>window._TDID.getDeviceTokenV3(callback,false))));
setTimeout(()=>document.getElementById('result').textContent=JSON.stringify(observed),scenario==='ticket_after'||scenario==='v3_after'?65000:12000);
</script>'''


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/':
            data, content_type = PAGE.encode(), 'text/html; charset=utf-8'
        elif path == '/sdk.js':
            data, content_type = SDK.read_bytes(), 'application/javascript'
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.end_headers()
        self.wfile.write(data)


def run() -> None:
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    observations = {}
    try:
        scenarios = sys.argv[1:] or ('sdk_info', 'init_missing', 'init_string', 'init_number', 'init_empty', 'init_zero', 'init_object', 'init_bool', 'init_no_callback', 'v2_before', 'v2_no_callback', 'v2_after_init', 'v2_during_init')
        for scenario in scenarios:
            with temporary_browser_directory('tdid-contract-') as profile:
                budget = '70000' if scenario in ('ticket_after', 'v3_after') else '16000'
                args = [r'C:\Program Files\Google\Chrome\Application\chrome.exe', '--headless=new', '--disable-gpu',
                        '--disable-extensions', '--disable-background-networking', '--no-first-run',
                        '--host-resolver-rules=MAP * 0.0.0.0, EXCLUDE 127.0.0.1', '--user-data-dir=' + profile,
                        '--virtual-time-budget=' + budget, '--dump-dom', f'http://127.0.0.1:{server.server_port}/?scenario={scenario}']
                result = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                        timeout=45, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), check=True)
                match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.S)
                if not match: raise ValueError(f'no result for {scenario}')
                observations[scenario] = json.loads(html.unescape(match.group(1)))
                print(scenario, observations[scenario]['events'], flush=True)
    finally:
        server.shutdown()
        server.server_close()
    name = 'contract-focused.json' if sys.argv[1:] else 'contract-observation.json'
    (ROOT / name).write_text(json.dumps(observations, indent=2), encoding='utf-8')


if __name__ == '__main__':
    run()
