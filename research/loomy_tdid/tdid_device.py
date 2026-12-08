"""Collect the browser environment for independently verified device fields."""

import json
import re
from pathlib import Path

from tdid_canvas import canvas_expression, run_browser_expression
from tdid_audio import observed_audio256_fingerprint, offline_audio_256_expression
from tdid_dom import layout_fingerprint, layout_measurement_expression
from tdid_fonts import font_detection_expression
from tdid_intl import intl_environment_expression, observed_intl_field
from tdid_speech import speech_environment_expression, observed_speech_field
from tdid_heap import heap_environment_expression, observed_heap_field
from tdid_error_fingerprint import error_fingerprint_expression, observed_error_fingerprint_field
from tdid_environment_checks import iframe_environment_expression, observed_environment_checks_field
from tdid_webgl_extensions import webgl_extensions_expression, observed_webgl_extensions_field
from tdid_codec import (browser_feature_subset, browser_flag_subset, canvas_fingerprint, graphics_feature_subset,
                        hardware_feature_subset, plugins_feature_subset, privacy_language_feature_subset,
                        safe_stringify_subset, screen_feature_subset, timezone_network_feature_subset)


def webgl_details_expression() -> str:
    """Collect the WebGL detail object observed in the supported browser branch."""
    names = ('ALPHA_BITS', 'BLUE_BITS', 'DEPTH_BITS', 'GREEN_BITS', 'MAX_COMBINED_TEXTURE_IMAGE_UNITS',
             'MAX_CUBE_MAP_TEXTURE_SIZE', 'MAX_FRAGMENT_UNIFORM_VECTORS', 'MAX_RENDERBUFFER_SIZE',
             'MAX_TEXTURE_IMAGE_UNITS', 'MAX_TEXTURE_SIZE', 'MAX_VARYING_VECTORS', 'MAX_VERTEX_ATTRIBS',
             'MAX_VERTEX_TEXTURE_IMAGE_UNITS', 'MAX_VERTEX_UNIFORM_VECTORS', 'RED_BITS', 'RENDERER',
             'SHADING_LANGUAGE_VERSION', 'STENCIL_BITS', 'VENDOR', 'VERSION')
    return ("(()=>{const g=document.createElement('canvas').getContext('webgl');"
            "if(!g)return null;const ex=g.getSupportedExtensions(),"
            "a=g.getExtension('EXT_texture_filter_anisotropic'),attr=g.getContextAttributes();"
            "if(!ex||!attr)throw Error('WebGL details unavailable');"
            "const general={MAX_ANISOTROPY:a?g.getParameter(a.MAX_TEXTURE_MAX_ANISOTROPY_EXT):null,"
            "ANTIALIAS:attr.antialias?'yes':'no'};"
            "for(const k of ['ALIASED_LINE_WIDTH_RANGE','ALIASED_POINT_SIZE_RANGE','MAX_VIEWPORT_DIMS'])"
            "general[k]='['+Array.from(g.getParameter(g[k])).join(', ')+']';"
            "for(const k of " + json.dumps(names) + ")general[k]=g.getParameter(g[k]);"
            "const shaderPrecision={};for(const stage of ['VERTEX_SHADER','FRAGMENT_SHADER'])"
            "for(const kind of ['HIGH_FLOAT','MEDIUM_FLOAT','LOW_FLOAT','HIGH_INT','MEDIUM_INT','LOW_INT']){"
            "const p=g.getShaderPrecisionFormat(g[stage],g[kind]);if(!p)throw Error('shader precision unavailable');"
            "for(const n of ['precision','rangeMin','rangeMax'])shaderPrecision[stage+' '+kind+' '+n]=p[n]}"
            "return {extensions:JSON.stringify(ex),general,shaderPrecision}})()")


def math_fingerprint_expression() -> str:
    """Compute the observed math inputs in the browser's own JS engine."""
    return ("(()=>{const m=Math,e=m.exp(1),e2=m.exp(2);return {"
            "acos:m.acos(0.12312423423423424),acosh:m.acosh(1e308),"
            "acoshPf:m.log(1e154+m.sqrt(1e308-1)),asin:m.asin(0.12312423423423424),"
            "asinh:m.asinh(1),asinhPf:m.log(1+m.sqrt(2)),atanh:m.atanh(0.5),"
            "atanhPf:m.log(3)/2,atan:m.atan(0.5),sin:m.sin(-1e300),sinh:m.sinh(1),"
            "sinhPf:e-1/e/2,cos:m.cos(10.000000000123),cosh:m.cosh(1),coshPf:(e+1/e)/2,"
            "tan:m.tan(-1e300),tanh:m.tanh(1),tanhPf:(e2-1)/(e2+1),exp:e,"
            "expm1:m.expm1(1),expm1Pf:e-1,log1p:m.log1p(10),log1pPf:m.log(11),"
            "powPI:m.pow(m.PI,-100)}})()")


def shadow_fingerprint_expression() -> str:
    """Reproduce the observed closed Shadow DOM capability probe."""
    return ("(()=>{try{const e=document.createElement('div'),r=e.attachShadow({mode:'closed'});"
            "return String(e.shadowRoot)+'|'+String(r.mode)}catch{return ''}})()")


def canvas_function_expression() -> str:
    """Read the observed canvas export function's own string representation."""
    return "(()=>{try{return document.createElement('canvas').toDataURL.toString()}catch{return ''}})()"


def browser_build_id_expression() -> str:
    """Read and stringify buildID using the observed browser semantics."""
    return "(()=>{try{const value=navigator.buildID;return value==null?'':String(value)}catch{return ''}})()"


def browser_vendor_flags_expression() -> str:
    """Read the five browser feature flags observed in device field 83."""
    return ("(()=>{try{return [Number(!!window.chrome),Number(!!navigator.webkitPersistentStorage),"
            "Number('mozInnerScreenX' in window),Number(!!navigator.mozGetUserMedia),"
            "Number(!!window.safari)].join(',')}catch{return null}})()")


def media_capabilities_expression() -> str:
    """Probe the audio/video MIME lists observed in this SDK version."""
    fixture = Path(__file__).resolve().parent / 'fixtures' / 'media-synthetic.json'
    calls = json.loads(fixture.read_text(encoding='utf-8'))['43']['calls']
    if (not isinstance(calls, list) or len(calls) != 29 or
            not all(set(x) == {'element', 'mime'} and x['element'] in ('AUDIO', 'VIDEO') and
                    isinstance(x['mime'], str) for x in calls)):
        raise ValueError('unsupported media query fixture')
    spec = json.dumps(calls, ensure_ascii=True, separators=(',', ':')).replace('<', '\\u003c')
    return ("(()=>{const qs=" + spec + ",a=document.createElement('audio'),"
            "v=document.createElement('video'),out={audio:[],video:[]};"
            "for(const q of qs){const isAudio=q.element==='AUDIO',el=isAudio?a:v;"
            "if(el.canPlayType(q.mime))out[isAudio?'audio':'video'].push(q.mime)}"
            "return {audio:out.audio.join(','),video:out.video.join(',')}})()")


def browser_environment_expression(draw: dict) -> str:
    """Return a local JS expression; its result contains sensitive device information."""
    canvas = canvas_expression(draw)
    emoji_fixture = Path(__file__).resolve().parent / 'fixtures' / 'canvas-emoji-drawing.json'
    emoji_canvas = canvas_expression(json.loads(emoji_fixture.read_text(encoding='utf-8'))['draw'])
    layout_fixture = Path(__file__).resolve().parent / 'fixtures' / 'dom-drawing-synthetic.json'
    layout = layout_measurement_expression(json.loads(layout_fixture.read_text(encoding='utf-8')))
    return ("(async()=>{const n=navigator,s=screen,c=document.createElement('canvas');"
            "const g=c.getContext('webgl');const e=g&&g.getExtension('WEBGL_debug_renderer_info');"
            "let ua=null;try{if(n.userAgentData)ua=await n.userAgentData.getHighEntropyValues("
            "['brands','architecture','model','bitness','wow64','platform','platformVersion',"
            "'uaFullVersion','fullVersionList'])}catch{}"
            "return {user_agent:n.userAgent,platform:n.platform,language:n.language,build_id:" + browser_build_id_expression() + ","
            "webdriver:n.webdriver,cookies:n.cookieEnabled,pdf:n.pdfViewerEnabled,"
            "touch:n.maxTouchPoints,cores:n.hardwareConcurrency,memory:n.deviceMemory,"
            "width:s.width,height:s.height,available_width:s.availWidth,available_height:s.availHeight,"
            "color_depth:s.colorDepth,timezone:new Date().getTimezoneOffset(),"
            "effective_type:n.connection?.effectiveType??null,do_not_track:n.doNotTrack??null,"
            "languages:n.languages?Array.from(n.languages):null,"
            "plugins:n.plugins?Array.from(n.plugins,p=>({name:p.name})):null,"
            "mime_descriptions:n.mimeTypes?Array.from(n.mimeTypes,m=>m.description):null,"
            "vendor:g&&e?g.getParameter(e.UNMASKED_VENDOR_WEBGL):'',"
            "renderer:g&&e?g.getParameter(e.UNMASKED_RENDERER_WEBGL):'',canvas:" + canvas +
            ",emoji_canvas:" + emoji_canvas +
            ",webgl:" + webgl_details_expression() + ",math:" + math_fingerprint_expression() +
            ",ua_high:ua,intl:" + intl_environment_expression() + ",speech:" + speech_environment_expression() +
            ",shadow:" + shadow_fingerprint_expression() +
            ",canvas_function:" + canvas_function_expression() +
            ",vendor_flags:" + browser_vendor_flags_expression() +
            ",iframe_environment:" + iframe_environment_expression() +
            ",error_fingerprint:" + error_fingerprint_expression() +
            ",heap:" + heap_environment_expression() +
            ",webgl_extensions:" + webgl_extensions_expression() +
            ",media:" + media_capabilities_expression() + ",layout:" + layout +
            ",fonts:" + font_detection_expression() + ",audio256:await (" + offline_audio_256_expression() + ")}})()")


def observed_page_dimensions(dimensions: dict) -> dict[str, str]:
    """Format the host page dimensions verified against two SDK samples."""
    keys = ('body_width', 'body_height', 'outer_width', 'outer_height', 'inner_width', 'inner_height')
    if (not isinstance(dimensions, dict) or set(dimensions) != set(keys)
            or any(type(dimensions[k]) is not int or dimensions[k] < 0 for k in keys)):
        raise ValueError('page dimensions must contain six nonnegative integers')
    return {'40': f"{dimensions['body_width']}x{dimensions['body_height']}",
            '48': ','.join(str(dimensions[k]) for k in keys[2:])}


def observed_mime_descriptions(descriptions: list[str]) -> str:
    """Join the browser MIME descriptions in the order observed in the SDK."""
    if not isinstance(descriptions, list) or not all(isinstance(x, str) for x in descriptions):
        raise ValueError('MIME descriptions must be a list of strings')
    return ', '.join(descriptions)


def observed_browser_identity(user_agent: str) -> dict[str, str]:
    """Recognize only UA shapes checked against the original SDK."""
    if not isinstance(user_agent, str):
        raise ValueError('user agent must be a string')
    version = r'([0-9]+(?:\.[0-9]+)*)'
    windows = (r'Mozilla/5\.0 \(Windows NT 10\.0; Win64; x64\) '
               r'AppleWebKit/537\.36 \(KHTML, like Gecko\) Chrome/')
    headless_windows = (r'Mozilla/5\.0 \(Windows NT 10\.0; Win64; x64\) '
                        r'AppleWebKit/537\.36 \(KHTML, like Gecko\) HeadlessChrome/')
    linux = (r'Mozilla/5\.0 \(X11; Linux x86_64\) '
             r'AppleWebKit/537\.36 \(KHTML, like Gecko\) Chrome/')
    cases = (
        ('Edge', windows + version + r' Safari/537\.36 Edg/' + version, 'Blink', 'Windows:10'),
        ('Chrome Headless', headless_windows + version + r' Safari/537\.36', 'Blink', 'Windows:10'),
        ('Chrome', windows + version + r' Safari/537\.36', 'Blink', 'Windows:10'),
        ('Chrome', linux + version + r' Safari/537\.36', 'Blink', 'Linux:x86_64'),
        ('Firefox', r'Mozilla/5\.0 \(X11; Linux x86_64; rv:' + version +
                    r'\) Gecko/20100101 Firefox/' + version, 'Gecko', 'Linux:x86_64'),
        ('Safari', r'Mozilla/5\.0 \(Macintosh; Intel Mac OS X 13_6\) AppleWebKit/605\.1\.15 '
                   r'\(KHTML, like Gecko\) Version/' + version + r' Safari/605\.1\.15', 'WebKit', 'Mac OS:13.6'),
    )
    for name, pattern, engine, operating_system in cases:
        match = re.fullmatch(pattern, user_agent)
        if match:
            browser_version = match.group(2) if name in ('Edge', 'Firefox') else match.group(1)
            engine_version = '605.1.15' if name == 'Safari' else match.group(1)
            return {'17': name, '18': browser_version, '19': f'{engine}:{engine_version}',
                    '20': operating_system}
    return {}


def observed_ua_parenthesized(user_agent: str) -> str:
    """Return the first nonempty parenthesized substring observed in field 4001."""
    if not isinstance(user_agent, str):
        raise ValueError('user agent must be a string')
    match = re.search(r'\(([^)]+)\)', user_agent)
    return match.group(1) if match else ''


def device_fields_from_environment(environment: dict, *, page_url: str | None = None,
                                   page_charset: str | None = None,
                                   page_dimensions: dict | None = None) -> dict[str, str]:
    """Convert only known fields; unavailable inputs fail instead of being invented."""
    e = environment
    result = {}
    result.update(browser_feature_subset(e['user_agent'], e['platform'], e['language']))
    result['4001'] = observed_ua_parenthesized(e['user_agent'])
    browser_identity = observed_browser_identity(e['user_agent'])
    result.update(browser_identity)
    result.update(browser_flag_subset(e['webdriver'], e['cookies'], e['pdf']))
    if 'build_id' in e:
        if e['build_id'] is not None and not isinstance(e['build_id'], str):
            raise ValueError('invalid browser build ID')
        result['55'] = e['build_id'] or ''
    result.update(hardware_feature_subset(e['touch'], e['cores'], e['memory']))
    if browser_identity:
        architecture = '' if browser_identity['17'] == 'Safari' else 'amd64'
        result['16'] = f"{architecture}:{e['cores']}"
    result.update(screen_feature_subset(e['width'], e['height'], e['available_width'],
                                        e['available_height'], e['color_depth']))
    result.update(timezone_network_feature_subset(e['timezone'], e['effective_type']))
    result.update(privacy_language_feature_subset(e['do_not_track'], e['languages']))
    result.update(plugins_feature_subset(e['plugins']))
    if e.get('mime_descriptions') is not None:
        result['23'] = observed_mime_descriptions(e['mime_descriptions'])
    result.update(graphics_feature_subset(e['canvas'], e['vendor'], e['renderer']))
    result['58'] = canvas_fingerprint(e['emoji_canvas'])
    result['77'] = result['7']
    result['15'] = '' if e['webgl'] is None else safe_stringify_subset(e['webgl'])
    result['68'] = safe_stringify_subset(e['math'])
    if e.get('intl') is not None:
        result['4020'] = observed_intl_field(e['intl'])
    if e.get('heap') is not None:
        result['4019'] = observed_heap_field(e['heap'])
    if e.get('webgl_extensions') is not None:
        result['4021'] = observed_webgl_extensions_field(e['webgl_extensions'])
    if e.get('vendor_flags') is not None:
        if not isinstance(e['vendor_flags'], str) or not re.fullmatch(r'[01](?:,[01]){4}', e['vendor_flags']):
            raise ValueError('invalid browser vendor flags')
        result['83'] = e['vendor_flags']
    if e.get('iframe_environment') is not None:
        result['4025'] = observed_environment_checks_field(e['iframe_environment'])
    if e.get('error_fingerprint') is not None:
        result['4018'] = observed_error_fingerprint_field(e['error_fingerprint'])
    if 'shadow' in e:
        if not isinstance(e['shadow'], str):
            raise ValueError('invalid Shadow DOM result')
        result['91'] = e['shadow']
    if 'canvas_function' in e:
        if not isinstance(e['canvas_function'], str):
            raise ValueError('invalid canvas function result')
        result['32'] = e['canvas_function']
    if 'speech' in e:
        result['4007'] = '' if e['speech'] is None else observed_speech_field(e['speech'])
    if e['ua_high'] is not None:
        result['70'] = safe_stringify_subset(e['ua_high'])
    result.update({'11': e['media']['audio'], '12': e['media']['video']})
    result['57'] = layout_fingerprint(e['layout'])
    if not isinstance(e['fonts'], str):
        raise ValueError('font detection result must be a string')
    result['9'] = e['fonts']
    result['4008'] = observed_audio256_fingerprint(e['audio256'])
    if page_url is not None:
        if not isinstance(page_url, str):
            raise ValueError('page URL must be a string')
        result['73'] = page_url
    if page_charset is not None:
        if not isinstance(page_charset, str):
            raise ValueError('page charset must be a string')
        result['74'] = page_charset
    if page_dimensions is not None:
        result.update(observed_page_dimensions(page_dimensions))
    return result


def collect_device_fields(browser: Path, draw: dict, *, timeout: int = 35,
                          page_url: str | None = None, page_charset: str | None = None,
                          page_dimensions: dict | None = None) -> dict[str, str]:
    """Collect locally; page values must describe the host, not the temporary probe."""
    if page_url is not None and not isinstance(page_url, str):
        raise ValueError('page URL must be a string')
    if page_charset is not None and not isinstance(page_charset, str):
        raise ValueError('page charset must be a string')
    if page_dimensions is not None:
        observed_page_dimensions(page_dimensions)
    expression = browser_environment_expression(draw)
    text = run_browser_expression(browser, '(async()=>JSON.stringify(await (' + expression + ')))()',
                                  timeout=timeout, virtual_time_ms=70000)
    try:
        environment = json.loads(text)
        if not isinstance(environment, dict):
            raise ValueError('not an object')
        return device_fields_from_environment(environment, page_url=page_url, page_charset=page_charset,
                                              page_dimensions=page_dimensions)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError('browser device collection returned incomplete data') from exc
