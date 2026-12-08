"""Components of the observed TDID browser-environment checks."""

import re

from tdid_codec import safe_stringify_subset


def observed_vendor_property_groups(names: list[str]) -> dict[str, list[str]]:
    """Filter window own-property names in source order, as in field 4025."""
    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
        raise ValueError('invalid window property names')
    return {str(index): [name for name in names if re.search(pattern, name, re.IGNORECASE | re.ASCII)]
            for index, pattern in ((5, 'moz'), (6, 'webkit'), (7, 'apple'))}


def iframe_vendor_property_names_expression() -> str:
    """Read own names from a newly attached same-origin iframe and remove it."""
    return ("(()=>{const frame=document.createElement('iframe');try{"
            "document.body.appendChild(frame);const w=frame.contentWindow;"
            "if(!w)throw Error('iframe window unavailable');return Object.getOwnPropertyNames(w)"
            "}finally{if(frame.parentNode)frame.parentNode.removeChild(frame)}})()")


def iframe_method_checks_expression() -> str:
    """Evaluate characterized iframe and appendChild checks using JS variable w."""
    return ("(()=>{let ncCw=0,ncCwNull=0,ncAppendNew=0,ncAppendExt=0;"
            "try{void HTMLIFrameElement.prototype.contentWindow}catch(e){ncCw=Number(e?.constructor?.name==='TypeError')}"
            "try{ncCwNull=Number(document.createElement('iframe').contentWindow===null)}catch{}"
            "try{const f=document.createElement('div').appendChild,ref=w.Element.prototype.appendChild,"
            "ts=w.Function.prototype.toString;ncAppendNew=Number(ts.call(f)===ts.call(ref));"
            "try{Reflect.construct(function(){},[],f)}catch(e){ncAppendExt=Number(e instanceof TypeError)}}catch{}"
            "return {ncCw,ncCwNull,ncAppendNew,ncAppendExt}})()")


def console_debug_check_expression() -> str:
    """Evaluate the observed console check using JS variable w."""
    return ("(()=>{try{const t=Function.prototype.toString.call(w.console.debug);"
            "return Number(!/^function\\s+\\w*\\s*\\(\\)\\s*\\{\\s*\\[native code\\]\\s*\\}$/.test(t))}"
            "catch{return 1}})()")


def iframe_environment_expression() -> str:
    """Collect the characterized subset of field 4025 from a fresh iframe."""
    return ("(()=>{const frame=document.createElement('iframe');try{"
            "document.body.appendChild(frame);const w=frame.contentWindow;"
            "if(!w)throw Error('iframe window unavailable');const n=w.navigator;"
            "const checks=" + iframe_method_checks_expression() + ",debug=" + console_debug_check_expression() + ";"
            "return {rawUa:n.userAgent,uaOwn:Number(!!Object.getOwnPropertyDescriptor(n,'userAgent')),"
            "rawPlatform:n.platform,canvasFunction:w.document.createElement('canvas').toDataURL.toString(),"
            "names:Object.getOwnPropertyNames(w),...checks,debug}"
            "}finally{if(frame.parentNode)frame.parentNode.removeChild(frame)}})()")


def observed_environment_checks_field(environment: dict) -> str:
    """Serialize the characterized twelve values of device field 4025."""
    names = ('rawUa', 'uaOwn', 'rawPlatform', 'canvasFunction', 'names',
             'ncCw', 'ncCwNull', 'ncAppendNew', 'ncAppendExt', 'debug')
    if not isinstance(environment, dict) or set(environment) != set(names):
        raise ValueError('invalid iframe environment')
    if any(not isinstance(environment[k], str) for k in ('rawUa', 'rawPlatform', 'canvasFunction')):
        raise ValueError('invalid iframe string value')
    if any(type(environment[k]) is not int or environment[k] not in (0, 1)
           for k in ('uaOwn', 'ncCw', 'ncCwNull', 'ncAppendNew', 'ncAppendExt', 'debug')):
        raise ValueError('invalid iframe check result')
    groups = observed_vendor_property_groups(environment['names'])
    values = {'1': environment['rawUa'], '2': environment['uaOwn'],
              '3': environment['rawPlatform'], '4': environment['canvasFunction'], **groups,
              '8': environment['ncCw'], '9': environment['ncCwNull'],
              '10': environment['ncAppendNew'], '11': environment['ncAppendExt'],
              '12': environment['debug']}
    return safe_stringify_subset(values)
