"""Known browser-side inputs used by the observed locale fingerprint."""

import json

try:
    from .tdid_codec import murmur3_js_low_bytes, safe_stringify_subset
except ImportError:
    from tdid_codec import murmur3_js_low_bytes, safe_stringify_subset


_KINDS = ('timeZone', 'calendar', 'collation', 'currency', 'numberingSystem', 'unit')


def number_format_expression() -> str:
    """Reproduce confirmed entries 7-14; this is not the complete field 4020."""
    return ("(()=>{const safe=f=>{try{return f()}catch{return ''}};return {"
            "'7':safe(()=>new Intl.NumberFormat('en-US',{style:'currency',currency:'USD'}).format(-0)),"
            "'8':safe(()=>new Intl.NumberFormat('en-US',{}).format(1e21)),"
            "'9':safe(()=>new Intl.NumberFormat('en-US',{}).format(Number.MAX_SAFE_INTEGER)),"
            "'10':safe(()=>new Intl.NumberFormat('en-US',{maximumFractionDigits:20}).format(0.1+0.2)),"
            "'11':safe(()=>new Intl.NumberFormat('en-US',{}).format(1234567.89)),"
            "'12':safe(()=>new Intl.NumberFormat('de-DE',{}).format(1234567.89)),"
            "'13':safe(()=>new Intl.NumberFormat('ar-EG',{}).format(1234567.89)),"
            "'14':safe(()=>new Intl.NumberFormat('zh-CN',{style:'currency',currency:'CNY'}).format(1234567.89))"
            "}})()")


def intl_environment_expression() -> str:
    """Collect the observed Intl inputs in the browser's own implementation."""
    return ("(()=>{const available=typeof Intl.supportedValuesOf==='function',"
            "kinds=['timeZone','calendar','collation','currency','numberingSystem','unit'];"
            "let opts={};try{opts=new Intl.DateTimeFormat().resolvedOptions()}catch{}"
            "return {available,lists:kinds.map(k=>{try{return available?Intl.supportedValuesOf(k):[]}catch{return []}}),"
            "numbers:" + number_format_expression() + ","
            "numbering:opts.numberingSystem??'',hour:opts.hourCycle??''}})()")


def observed_intl_list_hash(items: list[str]) -> str:
    """Sort by JavaScript UTF-16 units and hash the pipe-joined list."""
    if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
        raise ValueError('Intl values must be a list of strings')
    if not items:
        return ''
    ordered = sorted(items, key=lambda item: item.encode('utf-16be', errors='surrogatepass'))
    return murmur3_js_low_bytes('|'.join(ordered))


def intl_timezone_expression() -> str:
    """Collect the parts of device field 4013, which describes the local zone."""
    return ("(()=>{const d=new Date(),o=new Intl.DateTimeFormat().resolvedOptions();"
            "const part=(type)=>{try{const p=new Intl.DateTimeFormat(o.locale,{timeZoneName:type})"
            ".formatToParts(d).find(x=>x.type==='timeZoneName');return p?p.value:''}catch{return ''}};"
            "const fixed=new Date(Date.UTC(2020,0,1,5));"
            "let hour='';try{hour=new Intl.DateTimeFormat(o.locale,{hour:'numeric'}).format(fixed)}catch{}"
            "const zero=(()=>{try{return String(new Intl.NumberFormat(o.locale,{useGrouping:false}).format(0))}"
            "catch{return '0'}})();"
            "return {offset:d.getTimezoneOffset(),long:part('long'),timezone:o.timeZone,"
            "locale:o.locale,calendar:o.calendar,numbering_zero:zero,hour:hour}})()")


def observed_timezone_field(environment: dict) -> str:
    """Assemble device field 4013 from the collected zone parts.

    Key 9 formats a fixed UTC 05:00 instant, so it is that constant's local hour
    rather than the current time; in UTC+8 it is always ``13时``.
    """
    keys = {'offset', 'long', 'timezone', 'locale', 'calendar', 'numbering_zero', 'hour'}
    if not isinstance(environment, dict) or set(environment) != keys:
        raise ValueError('invalid timezone environment')
    if type(environment['offset']) is not int:
        raise ValueError('invalid timezone offset')
    for key in keys - {'offset'}:
        if not isinstance(environment[key], str):
            raise ValueError('timezone parts must be strings')
    field = {'0': environment['offset'], '1': environment['offset'], '2': '', '3': '',
             '4': environment['long'], '5': environment['timezone'], '6': environment['locale'],
             '7': environment['calendar'], '8': environment['numbering_zero'],
             '9': environment['hour']}
    return json.dumps(field, ensure_ascii=False, separators=(',', ':'))


def observed_intl_field(environment: dict) -> str:
    """Assemble field 4020 for the observed supported and unsupported branches."""
    if not isinstance(environment, dict) or type(environment.get('available')) is not bool:
        raise ValueError('invalid Intl environment')
    lists, numbers = environment.get('lists'), environment.get('numbers')
    if (not isinstance(lists, list) or len(lists) != len(_KINDS)
            or any(not isinstance(items, list) or not all(isinstance(x, str) for x in items) for items in lists)
            or not isinstance(numbers, dict) or set(numbers) != {str(i) for i in range(7, 15)}
            or not all(isinstance(value, str) for value in numbers.values())
            or not isinstance(environment.get('numbering'), str) or not isinstance(environment.get('hour'), str)):
        raise ValueError('invalid Intl environment')
    if not environment['available'] and any(lists):
        raise ValueError('unavailable Intl interface cannot provide lists')
    fields = {'0': len(lists[0])}
    fields.update({str(i + 1): observed_intl_list_hash(items)
                   for i, items in enumerate(lists)})
    fields.update(numbers)
    fields.update({'15': environment['numbering'], '16': environment['hour']})
    return safe_stringify_subset(fields)
