"""Observed hook-detection fingerprint, device field 96.

Field 96 records how the page reacts to a deliberately invalid property hook.
Its three parts were confirmed against a real snapshot: ``src`` is the native
source of ``getImageData``, ``prop`` is ``String(error)`` from installing a
getter with a non-function argument, and ``stk`` is ``String(error.stack)``
with newlines replaced by commas. ``src`` and ``prop`` are identical in every
browser; ``stk`` necessarily embeds the page origin and script position, so the
caller supplies it rather than having it invented here.
"""
import json


def hook_probe_expression() -> str:
    """Read the native source and the forced hook error, with a comma-joined stack."""
    return ("(()=>{const g=CanvasRenderingContext2D.prototype.getImageData,"
            "src=Function.prototype.toString.call(g);let prop='',stk='';"
            "try{Object.prototype.__defineGetter__.call(g,'getImageData',undefined)}"
            "catch(e){prop=String(e);stk=String(e&&e.stack)}"
            "return {src,prop,stk:stk.replace(/\\n/g,',')}})()")


def observed_hook_field(environment: dict) -> str:
    """Assemble field 96 from the collected probe parts."""
    if not isinstance(environment, dict) or set(environment) != {'src', 'prop', 'stk'}:
        raise ValueError('invalid hook probe environment')
    if not all(isinstance(environment[key], str) for key in ('src', 'prop', 'stk')):
        raise ValueError('hook probe parts must be strings')
    if not environment['src'] or not environment['prop'] or not environment['stk']:
        raise ValueError('hook probe parts must be nonempty')
    return json.dumps({'src': environment['src'], 'stk': environment['stk'], 'prop': environment['prop']},
                      ensure_ascii=False, separators=(',', ':'))
