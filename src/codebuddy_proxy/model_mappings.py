"""Provider-scoped upstream model ID to routing name mappings."""
from __future__ import annotations

import json
from pathlib import Path
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json, _root_lock

SCOPES = ('workbuddy-domestic', 'workbuddy-global', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts')


class MappingError(ValueError):
    pass


def _valid(value):
    return isinstance(value, str) and value == value.strip() and 0 < len(value) <= 256 and not any(ord(c) < 32 for c in value)


def validate_mapping(scope, upstream, name):
    if scope not in SCOPES or not _valid(upstream) or (name is not None and not _valid(name)):
        raise MappingError('模型映射参数无效')


def provider_scope(provider, backend=None):
    if provider == 'workbuddy':
        return 'workbuddy-global' if backend == 'global' else 'workbuddy-domestic'
    return provider


class ModelMappings:
    def __init__(self, root):
        self.path = Path(root) / 'model-mappings.json'
        self.lock = _root_lock(Path(root))

    def read(self):
        with self.lock:
            if not self.path.exists(): return {}
            try:
                obj = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(obj, dict) or obj.get('version') != 1 or not isinstance(obj.get('mappings'), dict): raise ValueError()
                mappings = obj['mappings']
                for scope, entries in mappings.items():
                    if scope not in SCOPES or not isinstance(entries, dict): raise ValueError()
                    if any(not _valid(k) or not _valid(v) for k, v in entries.items()): raise ValueError()
                return mappings
            except (OSError, ValueError, TypeError):
                raise MappingError('模型映射配置损坏') from None

    def set(self, scope, upstream, name):
        validate_mapping(scope, upstream, name)
        with self.lock:
            mappings = self.read()
            entries = mappings.setdefault(scope, {})
            old = entries.get(upstream, upstream)
            if name is None or name == upstream: entries.pop(upstream, None)
            else: entries[upstream] = name
            if not entries: mappings.pop(scope, None)
            _atomic_json(self.path, {'version':1, 'mappings':mappings})
            return mappings, old, name or upstream


class ZeroBalanceModels:
    def __init__(self, root):
        self.path = Path(root) / 'zero-balance-models.json'
        self.lock = _root_lock(Path(root))

    def read(self):
        with self.lock:
            if not self.path.exists():
                return {}
            try:
                data = json.loads(self.path.read_text(encoding='utf-8'))
                models = data['models']
                if data['version'] != 1 or not isinstance(models, dict):
                    raise ValueError()
                for scope, entries in models.items():
                    if scope not in SCOPES or not isinstance(entries, list) or len(entries) != len(set(entries)):
                        raise ValueError()
                    if any(not _valid(value) for value in entries):
                        raise ValueError()
                return models
            except (OSError, ValueError, TypeError, KeyError):
                raise MappingError('零余额模型配置损坏') from None

    def set(self, scope, upstream, enabled):
        validate_mapping(scope, upstream, None)
        if type(enabled) is not bool:
            raise MappingError('零余额模型配置无效')
        with self.lock:
            models = self.read()
            entries = models.setdefault(scope, [])
            if enabled and upstream not in entries:
                entries.append(upstream)
            if not enabled and upstream in entries:
                entries.remove(upstream)
            if not entries:
                models.pop(scope, None)
            _atomic_json(self.path, {'version': 1, 'models': models})
            return models
