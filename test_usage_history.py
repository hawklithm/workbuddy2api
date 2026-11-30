import asyncio
import datetime as dt
import json
from pathlib import Path
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codebuddy_proxy import traffic
from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.usage_history import UsageHistory, client_record, find_usage


@pytest.fixture
def history(tmp_path):
    return UsageHistory(tmp_path / 'proxy', home=tmp_path / 'home', buddy_home=tmp_path / 'buddy')


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), 'utf-8')


def test_client_precedence_cache_and_zero():
    value = {'timestamp': '2026-11-20T12:00:00+08:00', 'message': {'usage': {'input_tokens': 0, 'output_tokens': 4}},
             'providerData': {'usage': {'input_tokens': 999, 'output_tokens': 99}, 'rawUsage': {'cache_creation_input_tokens': 7}, 'model': 'm'}}
    day, model, values = client_record(value)
    assert day == '2026-11-20' and model == 'm'
    assert values == [0, 4, 7, 1, 0, 0]
    assert client_record({'usage': {'input_tokens': True, 'output_tokens': 5}}) is None
    assert client_record({'usage': {'input_tokens': 11, 'output_tokens': 2, 'prompt_cache_miss_tokens': 11, 'cache_read_input_tokens': 9}})[2] == [11, 2, 0, 1, 0, 0]


def test_client_scan_cache_invalidation_missing_time_and_subagents(history, monkeypatch):
    root = history.home / '.workbuddy/projects/p'
    root.mkdir(parents=True)
    path = root / 'one.jsonl'
    record = {'timestamp': 1795161600000, 'providerData': {'model': 'm', 'usage': {'input_tokens': 100, 'output_tokens': 20}}}
    path.write_text(json.dumps(record) + '\n' + json.dumps({'usage': {'input_tokens': 999}}) + '\n{broken}\n')
    write_json(root / 'subagents/duplicate.jsonl', record)
    result = history.snapshot('2026-11-01', '2026-11-28', '.workbuddy')
    assert result['totals']['total_tokens'] == 120
    source = next(s for s in result['sources'] if s['id'] == '.workbuddy')
    assert source['files'] == 1 and source['skipped'] == 2 and source['partial']
    original = history.client_file
    monkeypatch.setattr(history, 'client_file', lambda path: pytest.fail('unchanged file should use durable cache'))
    history.updated_at = 0
    assert history.snapshot('2026-11-01', '2026-11-28', '.workbuddy')['totals']['total_tokens'] == 120
    monkeypatch.setattr(history, 'client_file', original)
    with path.open('a') as stream:
        stream.write(json.dumps(record) + '\n')
    history.updated_at = 0
    assert history.snapshot('2026-11-01', '2026-11-28', '.workbuddy')['totals']['total_tokens'] == 240
    # The cache contains only aggregates, never content or session titles.
    with sqlite3.connect(history.path) as db:
        payload = db.execute('SELECT payload FROM scans').fetchone()[0]
        assert 'providerData' not in payload and 'timestamp' not in payload


def test_durable_proxy_correction_once_restart_and_source_isolation(history):
    day = dt.datetime(2026, 11, 20, 12).timestamp()
    meter = traffic.TrafficMeter(clock=lambda: day, history=history.record)
    activity = meter.start('trae', 'account', 'm')
    activity.request(1000, 0)
    activity.feed({'usage': {'prompt_tokens': 100, 'completion_tokens': 5}})
    activity.finish(); activity.finish()
    write_json(history.buddy / 'trae/api_gateway_logs.json', [
        {'ts': int(day * 1000), 'promptTokens': 100, 'completionTokens': 5, 'model': 'm'}])
    restarted = UsageHistory(history.root, home=history.home, buddy_home=history.buddy)
    result = restarted.snapshot('2026-11-20', '2026-11-20', 'proxy-trae')
    assert result['totals']['total_tokens'] == 105 and result['totals']['records'] == 1
    assert result['totals']['estimated_records'] == 0
    assert restarted.snapshot('2026-11-20', '2026-11-20', 'buddy-trae')['totals']['total_tokens'] == 105
    # An invalid source cannot silently fall back to a different source.
    assert restarted.snapshot('2026-11-20', '2026-11-20', 'missing-source')['source'] is None


def test_ledger_does_not_add_client_or_dimension_buckets(history):
    write_json(history.buddy / 'token_daily.json', {'days': {'2026-11-20': {
        'accounts': {'u1': {'gateway': {'input': 100, 'output': 5, 'cached': 80}, 'client': {'input': 999, 'output': 999}}},
        'gatewayModels': {'m': {'input': 100, 'output': 5}}, 'gatewayTruncated': True}}})
    result = history.snapshot('2026-11-20', '2026-11-20', 'buddy-workbuddy')
    assert result['totals']['total_tokens'] == 105
    assert result['accounts'][0]['account_id'] == 'u1'
    assert result['models'][0]['model'] == 'unknown'
    assert next(s for s in result['sources'] if s['id'] == 'buddy-workbuddy')['partial']


def test_trae_missing_fields_zero_and_encrypted_status(history):
    write_json(history.buddy / 'trae/api_gateway_logs.json', [
        {'ts': 1795161600000, 'promptTokens': 0, 'completionTokens': 3},
        {'ts': 1795161600000, 'promptTokens': 20},
        {'ts': 1795161600000}, {'promptTokens': 999}])
    plain = history.buddy / 'trae/client_plain/database.db'
    plain.parent.mkdir(parents=True)
    plain.write_bytes(b'encrypted database')
    result = history.snapshot('2026-11-01', '2026-11-28', 'buddy-trae')
    assert result['totals']['total_tokens'] == 23
    assert result['totals']['incomplete_records'] == 1
    assert next(s for s in result['sources'] if s['id'] == 'trae-client')['reason'] == 'trae_database_encrypted'


def test_trae_plaintext_export_is_read_only_and_mirrored_tables_not_added(history):
    plain = history.buddy / 'trae/client_plain/database.db'
    plain.parent.mkdir(parents=True)
    with sqlite3.connect(plain) as db:
        for table in ('messages', 'mirror'):
            db.execute(f'CREATE TABLE {table} (timestamp INTEGER, content TEXT)')
            db.execute(f'INSERT INTO {table} VALUES (?,?)', (1795161600000, json.dumps({'usage': {'inputTokens': 7, 'outputTokens': 2}, 'model': 'm'})))
    before = plain.read_bytes()
    result = history.snapshot('2026-11-01', '2026-11-28', 'trae-client')
    assert result['totals']['total_tokens'] == 9
    assert plain.read_bytes() == before


def test_history_api_local_only_no_store_and_date_validation(history, monkeypatch):
    monkeypatch.setattr('codebuddy_proxy.usage_history.history_for', lambda root: history)
    manager = SimpleNamespace(store=SimpleNamespace(root=history.root))
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 50000)) as client:
        response = client.get('/admin/api/overview/history?start=2026-11-01&end=2026-11-28')
        assert response.status_code == 200 and 'no-store' in response.headers['cache-control']
        assert response.json()['sources']
        assert client.get('/admin/api/overview/history?start=bad&end=2026-11-28').status_code == 400
        assert client.get('/admin/api/overview/history?start=2020-01-01&end=2026-11-28').status_code == 400
    with TestClient(app, base_url='http://127.0.0.1', client=('192.0.2.1', 50000)) as client:
        assert client.get('/admin/api/overview/history?start=2026-11-01&end=2026-11-28').status_code == 403


def test_failed_history_write_does_not_break_finished_request(caplog):
    def fail(activity):
        raise OSError('disk error')
    meter = traffic.TrafficMeter(history=fail)
    activity = meter.start('workbuddy', 'a', 'm'); activity.finish()
    assert not meter.active and meter.completed == 1
    assert 'Could not persist token history' in caplog.text


def test_async_finish_does_not_block_loop_and_survives_cancellation():
    async def run():
        started, release, saved = threading.Event(), threading.Event(), threading.Event()
        def record(activity):
            started.set()
            release.wait(5)
            saved.set()
        meter = traffic.TrafficMeter(history=record)
        activity = meter.start('trae', 'a', 'm')
        task = asyncio.create_task(activity.finish_async())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert not meter.active and meter.completed == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert await asyncio.to_thread(saved.wait, 2)
        assert not activity.finish(), 'a finished activity is never persisted twice'
    asyncio.run(run())


def test_concurrent_persistence_preserves_each_request_once(history):
    def write(index):
        activity = SimpleNamespace(id=f'request-{index}', provider='workbuddy-global', account_id='a', model='m',
                                   started_at=dt.datetime(2026, 11, 20, 12).timestamp(), counts=[10, 1], source=lambda:'estimated')
        history.record(activity); history.record(activity)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(24)))
    result = history.snapshot('2026-11-20', '2026-11-20', 'proxy-workbuddy-global', 'workbuddy-global')
    assert result['totals']['total_tokens'] == 264
    assert result['totals']['records'] == result['totals']['estimated_records'] == 24


def test_native_usage_arrays_count_messages_without_nested_double_counting():
    assert find_usage({'metrics': {'input': 999, 'output': 99}}) == []
    result = find_usage([{'model':'m', 'usage': {'inputTokens': 2, 'outputTokens': 1}},
                         {'usage': {'inputTokens': 5, 'outputTokens': 0}, 'message': {'usage': {'inputTokens': 3, 'outputTokens': 0}}}])
    assert sum(values[0] + values[1] for _, values in result) == 6


def test_all_sources_merge_date_provider_and_account_namespaces(history):
    day=dt.datetime(2026,11,20,12).timestamp()
    for provider,amount in [('trae',10),('loomy',20)]:
        activity=SimpleNamespace(id=provider,provider=provider,account_id='same',model='m',started_at=day,counts=[amount,1],source=lambda:'upstream')
        history.record(activity)
    write_json(history.buddy/'trae/api_gateway_logs.json',[{'ts':int(day*1000),'promptTokens':30,'completionTokens':2,'model':'m'}])
    result=history.snapshot('2026-11-20','2026-11-20','all')
    assert result['source']=='all' and result['totals']['total_tokens']==64 and result['totals']['records']==3
    assert result['potential_overlap']
    same=[r for r in result['accounts'] if r['account_id']=='same']
    assert {(r['provider'],r['input_tokens']) for r in same}=={('trae',10),('loomy',20)}
    assert result['models'][0]['input_tokens']==60
    assert result['series'][0]['input_tokens']==60
    assert history.snapshot('2026-11-20','2026-11-20',None,'trae')['totals']['total_tokens']==43
    assert history.snapshot('2026-11-20','2026-11-20','proxy-trae')['totals']['total_tokens']==11
    assert history.snapshot('2026-11-21','2026-11-21','all')['totals']['total_tokens']==0
    assert history.snapshot('2026-11-20','2026-11-20','not-a-source')['source'] is None


def test_aggregate_cache_ttl_forced_refresh_and_insert_invalidation(history,monkeypatch):
    now=[100.0];history.clock=lambda:now[0]
    first=history.snapshot('2026-11-20','2026-11-20','all')
    assert not first['cache_hit'] and first['cache_ttl_seconds']==30
    first['totals']['input_tokens']=999
    assert history.snapshot('2026-11-20','2026-11-20','all')['totals']['input_tokens']==0
    original_refresh=history.refresh;scans=[]
    def refresh():scans.append(1);original_refresh()
    monkeypatch.setattr(history,'refresh',refresh)
    now[0]=129.9;assert history.snapshot('2026-11-20','2026-11-20','all')['cache_hit']
    now[0]=130.1;assert not history.snapshot('2026-11-20','2026-11-20','all')['cache_hit'] and scans==[]
    now[0]=161;assert not history.snapshot('2026-11-20','2026-11-20','all')['cache_hit'] and len(scans)==1
    assert not history.snapshot('2026-11-20','2026-11-20','all',refresh=True)['cache_hit'] and len(scans)==2
    activity=SimpleNamespace(id='new',provider='loomy',account_id='a',model='m',started_at=dt.datetime(2026,11,20,12).timestamp(),counts=[9,1],source=lambda:'upstream')
    history.record(activity)
    result=history.snapshot('2026-11-20','2026-11-20','all')
    assert not result['cache_hit'] and result['totals']['total_tokens']==10


def test_cache_keys_isolate_filters_and_concurrent_misses_share_scan(history,monkeypatch):
    original=history.refresh;scans=[]
    def refresh():scans.append(1);original()
    monkeypatch.setattr(history,'refresh',refresh)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:history.snapshot('2026-11-20','2026-11-20','all'),range(4)))
    assert len(scans)==1 and sum(r['cache_hit'] for r in results)==3
    assert not history.snapshot('2026-11-20','2026-11-20','all','trae')['cache_hit']
    assert not history.snapshot('2026-11-21','2026-11-21','all')['cache_hit']
    for day in range(1,22):history.snapshot(f'2026-11-{day:02d}',f'2026-11-{day:02d}','all')
    assert len(history.query_cache)<=16


def test_manual_refresh_bypasses_external_scan_and_query_ttls(history):
    path=history.home/'.workbuddy/projects/p/one.jsonl';path.parent.mkdir(parents=True)
    row={'timestamp':'2026-11-20T12:00:00+08:00','usage':{'input_tokens':9,'output_tokens':1}}
    path.write_text(json.dumps(row)+'\n',encoding='utf-8')
    assert history.snapshot('2026-11-20','2026-11-20','all')['totals']['total_tokens']==10
    with path.open('a',encoding='utf-8') as stream:stream.write(json.dumps(row)+'\n')
    assert history.snapshot('2026-11-20','2026-11-20','all')['totals']['total_tokens']==10
    refreshed=history.snapshot('2026-11-20','2026-11-20','all',refresh=True)
    assert refreshed['totals']['total_tokens']==20 and not refreshed['cache_hit']
