"""Observed JavaScript error-behavior fingerprint, device field 4018."""

from tdid_codec import safe_stringify_subset


def error_fingerprint_expression() -> str:
    """Execute the eight observed probes in the host JavaScript engine."""
    return ("(()=>{const ops=[()=>Number(-1).toFixed(-1),"
            "()=>Number.prototype.toPrecision.call(0,-1),()=>''.normalize('x'),"
            "()=>{let x=null;return x.x},()=>''+Symbol(),()=>Date.prototype.toISOString.call({}),"
            "()=>Object.defineProperty({},'a',null),()=>[].reduce(()=>0)];"
            "const lengths=[],messages=[];for(const f of ops){try{f();lengths.push(-1);messages.push('')}"
            "catch(e){let m='';try{if(e!=null&&e.message!=null)m=String(e.message)}catch{}"
            "lengths.push(m.length);messages.push(m)}}return {lengths,messages}})()")


def observed_error_fingerprint_field(environment: dict) -> str:
    """Serialize the verified error-message and UTF-16-length components."""
    if not isinstance(environment, dict) or set(environment) != {'lengths', 'messages'}:
        raise ValueError('invalid error fingerprint environment')
    lengths, messages = environment['lengths'], environment['messages']
    if not isinstance(lengths, list) or not isinstance(messages, list) or len(lengths) != 8 or len(messages) != 8:
        raise ValueError('invalid error fingerprint probes')
    for length, message in zip(lengths, messages):
        if type(length) is not int or not isinstance(message, str):
            raise ValueError('invalid error fingerprint result')
        units = len(message.encode('utf-16-le', errors='surrogatepass')) // 2
        if length != units and not (length == -1 and message == ''):
            raise ValueError('error fingerprint length does not match message')
    return safe_stringify_subset({'1': 1, '2': lengths, '3': messages})
