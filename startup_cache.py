"""Validate opt-in startup work and encode the guest's generic configuration."""

import json
from pathlib import Path


def _object(value, allowed, label):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError(f'invalid {label} settings')
    return value


def _bool(value, label):
    if type(value) is not bool:
        raise ValueError(f'{label} must be true or false')
    return value


def _integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{label} must be between {low} and {high}')
    return value


def load(config, cwd):
    path = config / 'startup-cache.json'
    if not path.exists():
        return None
    value = _object(json.loads(path.read_text()),
                    ('metadata', 'command_cache', 'budget_ms', 'window_ms', 'diagnostics'), 'startup cache')
    metadata = _object(value.get('metadata', {}), ('enabled', 'paths', 'max_entries'), 'metadata')
    cache = _object(value.get('command_cache', {}),
                    ('enabled', 'preexecute', 'ttl_ms', 'max_output_bytes', 'queries'), 'command cache')
    paths = metadata.get('paths', [])
    if not isinstance(paths, list) or len(paths) > 32 or any(
            not isinstance(p, str) or not p or len(p) > 4096 or '\0' in p for p in paths):
        raise ValueError('metadata.paths must contain at most 32 paths')
    enabled = _bool(cache.get('enabled', False), 'command_cache.enabled')
    preexecute = _bool(cache.get('preexecute', False), 'command_cache.preexecute')
    if preexecute and not enabled:
        raise ValueError('preexecute requires command_cache.enabled')
    queries = cache.get('queries', [])
    if not isinstance(queries, list) or len(queries) > 32:
        raise ValueError('command_cache.queries must contain at most 32 argv vectors')
    for query in queries:
        if (not isinstance(query, list) or not 1 <= len(query) <= 128
                or any(not isinstance(arg, str) or '\0' in arg for arg in query)
                or not query[0] or sum(len(arg.encode()) for arg in query) > 16384):
            raise ValueError('each query must be a bounded nonempty argv vector')
    budget = _integer(value.get('budget_ms', 1500), 1, 5000, 'budget_ms')
    result = dict(metadata_paths=paths if _bool(metadata.get('enabled', False), 'metadata.enabled') else [],
                  max_entries=_integer(metadata.get('max_entries', 64), 1, 256, 'metadata.max_entries'),
                  query_cache=None, preexecute=preexecute, budget_ms=budget,
                  window_ms=_integer(value.get('window_ms', 10000), budget, 60000, 'window_ms'),
                  diagnostics=_bool(value.get('diagnostics', False), 'diagnostics'))
    settings = dict(ttl_ms=_integer(cache.get('ttl_ms', 1500), 1, 5000, 'command_cache.ttl_ms'),
                    max_output_bytes=_integer(cache.get('max_output_bytes', 65536), 1, 65536, 'max_output_bytes'),
                    queries=[[str(cwd) if arg == '{cwd}' else arg for arg in query] for query in queries])
    if enabled:
        if not queries:
            raise ValueError('enabled command cache requires explicit read-only queries')
        result['query_cache'] = settings
    return result if result['metadata_paths'] or enabled else None
