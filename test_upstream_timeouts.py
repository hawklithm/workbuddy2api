import asyncio
import json

import pytest

from codebuddy_proxy import upstream_timeouts as settings


def test_defaults_and_partial_configuration(tmp_path, monkeypatch):
    config = tmp_path / 'timeouts.json'
    assert settings.load_timeouts(config) == settings.DEFAULTS
    config.write_text(json.dumps({'loomy': {'read': 450}, 'workbuddy': {'connect': 10}}))
    values = settings.load_timeouts(config)
    monkeypatch.setattr(settings, 'TIMEOUTS', values)
    assert (settings.upstream_timeout('loomy').connect, settings.upstream_timeout('loomy').read) == (15, 450)
    assert (settings.upstream_timeout('workbuddy').connect, settings.upstream_timeout('workbuddy').read) == (10, 300)
    assert settings.upstream_timeout('trae').read == 300


@pytest.mark.parametrize('value', [0, -1, True, '30', None])
def test_invalid_configuration_fails_clearly(tmp_path, value):
    config = tmp_path / 'timeouts.json'
    config.write_text(json.dumps({'qoder': {'read': value}}))
    with pytest.raises(ValueError, match='qoder.read'):
        settings.load_timeouts(config)


@pytest.mark.parametrize('idle,total,expected', [(.02, 1, 'idle'), (1, .02, 'total')])
def test_stream_deadline_interrupts_pending_read(idle, total, expected):
    async def stalled():
        yield 'first'
        await asyncio.Event().wait()
    async def run():
        values = []
        with pytest.raises(settings.StreamLimitTimeout) as raised:
            async for line in settings.timed_lines(stalled(), idle, total):
                values.append(line)
        assert values == ['first']
        assert raised.value.kind == expected
    asyncio.run(run())
