"""Offline BPE estimates of visible message text; never provider billing usage."""
import base64
import gzip
import hashlib
import json
import threading
from importlib.resources import files

import tiktoken


_encoding = None
_encoding_lock = threading.Lock()


def encoding():
    global _encoding
    if _encoding is None:
        with _encoding_lock:
            if _encoding is None:
                raw = gzip.decompress(files('codebuddy_proxy').joinpath('tokenizer_data').joinpath('cl100k_base.tiktoken.gz').read_bytes())
                if hashlib.sha256(raw).hexdigest() != '223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7':
                    raise ValueError('Bundled tokenizer checksum mismatch')
                ranks = {base64.b64decode(token): int(rank) for token, rank in (line.split() for line in raw.splitlines())}
                _encoding = tiktoken.Encoding(
                    name='cl100k_base_local', mergeable_ranks=ranks, special_tokens={},
                    pat_str=r"""'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s""")
    return _encoding


def count_text(text):
    return len(encoding().encode_ordinary(text)) if text else 0


def count_request(body):
    """Count the outgoing textual payload, excluding credentials and media data."""
    projection = {key: body[key] for key in ('tools', 'functions', 'tool_choice', 'response_format') if key in body}
    messages, excluded = [], 0
    for source in body.get('messages') or []:
        if not isinstance(source, dict):
            continue
        message = {key: source[key] for key in ('role', 'name', 'tool_call_id', 'tool_calls', 'function_call', 'reasoning_content') if key in source}
        content = source.get('content')
        if isinstance(content, str):
            message['content'] = content
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and part.get('type') in ('text', 'input_text', 'output_text') and isinstance(part.get('text'), str):
                    parts.append(part['text'])
                else:
                    excluded += 1
            message['content'] = ''.join(parts)
        elif content is not None:
            excluded += 1
        messages.append(message)
    if messages:
        projection['messages'] = messages
    text = json.dumps(projection, ensure_ascii=False, separators=(',', ':')) if projection else ''
    return count_text(text), excluded
