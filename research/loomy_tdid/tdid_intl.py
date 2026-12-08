"""Known browser-side inputs used by the observed locale fingerprint."""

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
