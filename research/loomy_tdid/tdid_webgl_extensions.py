"""Observed WebGL extension-list fingerprint for TDID field 4021."""

from tdid_codec import murmur2_ascii, safe_stringify_subset


def webgl_extensions_expression() -> str:
    """Collect each context's list; failures are represented as unavailable."""
    return ("(()=>{try{const read=kind=>{const c=document.createElement('canvas'),"
            "g=c.getContext(kind);if(!g)return [];const a=g.getSupportedExtensions()||[];"
            "const ext=g.getExtension('WEBGL_lose_context');if(ext)ext.loseContext();return a};"
            "return {one:read('webgl'),two:read('webgl2')}}catch{return null}})()")


def observed_webgl_extensions_field(environment: dict) -> str:
    """Serialize the observed list lengths and signed MurmurHash2 values."""
    if not isinstance(environment, dict) or set(environment) != {'one', 'two'}:
        raise ValueError('invalid WebGL extensions environment')
    values = []
    for name in ('one', 'two'):
        extensions = environment[name]
        if not isinstance(extensions, list) or any(not isinstance(x, str) or not x.isascii() for x in extensions):
            raise ValueError('unsupported WebGL extension list')
        if not extensions:
            values.extend((0, 0, 0))
            continue
        def signed_hash(items):
            number = murmur2_ascii(','.join(items), 256)
            return number if number < 2**31 else number - 2**32
        values.extend((len(extensions), signed_hash(sorted(extensions)), signed_hash(extensions)))
    return safe_stringify_subset({str(i): value for i, value in enumerate(values)})
