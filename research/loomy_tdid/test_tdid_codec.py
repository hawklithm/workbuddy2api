import json
import asyncio
import os
import shutil
import subprocess
import struct
from pathlib import Path

import pytest

from tdid_codec import JSBigInt, UNDEFINED, safe_stringify_subset, _observed_js_number, murmur2_ascii, murmur2_js_units, observed_uuid_storage_key, load_or_create_observed_uuid, browser_feature_subset, browser_flag_subset, observed_v3_empty_context, hardware_feature_subset, screen_feature_subset, build_observed_request, build_request, derive_content_key, derive_daily_key, encrypt_base64, generate_observed_seq, generate_seq_from_random, random_base36_fragment, generate_observed_uuid, read_sdk_uuid_key, observed_v2_success_envelope, observed_v2_callback_subset, observed_ticket_success_envelope
from tdid_vm import decode_instructions, read_instructions
from tdid_contract import ObservedSdk, IncompleteProtocolError, SyntheticV2Internal

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / 'fixtures'


def sdk_sample():
    configured = os.environ.get('TDID_SDK_PATH')
    path = Path(configured) if configured else Path(r'E:\Temp\loomy-sdk-analysis\TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js')
    if not path.is_file():
        pytest.skip('set TDID_SDK_PATH to the analyzed official SDK sample')
    return path


def oracle(tmp_path, script):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the independent V8 oracle')
    output = tmp_path / 'vectors.json'
    subprocess.run([node, str(ROOT / script), str(output)], check=True, capture_output=True)
    return json.loads(output.read_text(encoding='utf-8'))


def test_synthetic_vectors_captured_from_original_sdk():
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    samples = observation['synthetic']
    assert len(samples) >= 6
    for sample in samples:
        assert sample['result'] == sample['repeat']
        assert encrypt_base64(sample['input'], sample['key']) == sample['result']


def test_serialization_subset_matches_original_sdk():
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    expected = {entry['name']: entry['result'] for entry in observation['synthetic_stringify']}
    cyclic = {}; cyclic['self'] = cyclic
    shared = {'v': 1}
    cases = {'simple': {'b':2, 'a':'中文', 'arr':[True, None, 'x']},
             'numbers': {'negzero':-0.0, 'nan':float('nan'), 'inf':float('inf')},
             'undefined': {'a':UNDEFINED, 'b':None, 'arr':[UNDEFINED]},
             'integerkeys': {'11':'a', '2':'b', '01':'c', 'z':1},
             'cycle':cyclic, 'shared':{'a':shared, 'b':shared},
             'bigint':{'a':JSBigInt(1)}, 'lone_surrogate':{'s':'\ud800'},
             'paired_surrogate':{'s':'\ud83c\udf0d'}, 'unicode':{'s':'é中🌍😀'},
             'undefined_top':UNDEFINED}
    for name, value in cases.items():
        assert safe_stringify_subset(value) == expected[name]
    assert safe_stringify_subset({'f': 0.25, 'small': 1e-7, 'large': 1e20}) == '{"f":0.25,"small":1e-7,"large":100000000000000000000}'


def test_js_float_formatting_against_synthetic_v8_oracle(tmp_path):
    rows = oracle(tmp_path, 'float_oracle.js')
    assert len(rows) > 100000
    for row in rows:
        value = struct.unpack('>d', bytes.fromhex(row['hex']))[0]
        assert _observed_js_number(value) == row['output']


def test_sequence_composition_matches_original_sdk():
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    for case in observation['synthetic_seq_cases']:
        assert generate_observed_seq(1234567890123, case['random36']) == case['result']
    for case in observation['synthetic_seq_vectors']:
        assert generate_seq_from_random(1234567890123, case['n']) == case['result']
    assert generate_seq_from_random(1234567890123, 0.5) == 'fr5hugnfi'
    assert generate_seq_from_random(1234567890123, 0) == 'fr5hugnf'
    with pytest.raises(ValueError):
        generate_observed_seq(1000, 'not-js-base36')


def test_sequence_boundary_oracle_never_silently_mismatches(tmp_path):
    rows = oracle(tmp_path, 'seq_oracle.js')
    accepted = 0
    refused = 0
    for row in rows:
        try:
            fragment = random_base36_fragment(row['value'])
        except ValueError as exc:
            assert 'ambiguous' in str(exc)
            refused += 1
        else:
            accepted += 1
            assert fragment == row['fragment']
    assert accepted > 0 and refused > 0


def test_python_decoder_matches_original_vm_instruction_window():
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    instructions = read_instructions(sdk_sample())
    assert len(instructions) == 394237
    assert instructions[207600:207645] == observation['bytecode_window']


def test_two_independent_synthetic_runs_agree_on_selected_slots():
    runs = [json.loads((FIXTURES / name).read_text(encoding='utf-8'))
            for name in ('sentinel-observation.json', 'sentinel-observation-2.json')]
    expected = {'hardwareConcurrency': ['54'], 'deviceMemory': ['56'], 'maxTouchPoints': ['53']}
    assert all(run['sentinel_slots'] == expected for run in runs)


def test_screen_dimensions_in_two_synthetic_runs():
    for name in ('sentinel-observation-3.json', 'sentinel-observation-4.json'):
        run = json.loads((FIXTURES / name).read_text(encoding='utf-8'))
        assert run['sentinel_slots']['colorDepth'] == ['50']
        assert run['sentinel_substrings']['width'] == ['10']
        assert run['sentinel_substrings']['height'] == ['10']
        assert run['sentinel_substrings']['availWidth'] == ['22']
        assert '22' in run['sentinel_substrings']['availHeight']


def test_user_agent_platform_language_in_two_synthetic_runs():
    expected = {'platform': ['4'], 'language': ['21'], 'userAgent': ['3']}
    for name in ('sentinel-observation-5.json', 'sentinel-observation-6.json'):
        run = json.loads((FIXTURES / name).read_text(encoding='utf-8'))
        assert run['sentinel_slots'] == expected


def test_decoder_rejects_truncated_varint():
    with pytest.raises(ValueError, match='truncated'):
        decode_instructions('gA==')


def test_request_fields_match_observed_transform_order():
    request = build_request(payload='hello world', content_key='secret', token_key='key',
                            channel='109171', timestamp='1234567890123')
    assert request['req']['content'] == '+eKzCen2qVNA9++5W7nKUQ=='
    assert request['req']['token'] == encrypt_base64('secret', 'key')
    assert set(request['req']) == {'channel', 'content', 'timestamp', 'token', 'type', 'version'}
    with pytest.raises(ValueError):
        build_request(payload='', content_key='secret', token_key='key', channel='1', timestamp='1')
    assert derive_content_key('abc', 'key') == 'EpnQVCMygwI='


def test_daily_key_uses_utc8_midnight_and_matches_runtime_observation():
    assert derive_daily_key(28800000) == '-28800000'
    assert derive_daily_key(57600000) == '57600000'
    assert derive_daily_key(143999999) == '57600000'
    assert derive_daily_key(144000000) == '144000000'
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    assert observation['relations'][0]['token_key_is_utc8_day_start'] is True
    assert observation['uuid_key_matches_static'] is True
    with pytest.raises(ValueError):
        derive_daily_key(-1)


def test_request_builder_requires_the_analyzed_sample(tmp_path):
    sdk = sdk_sample()
    assert len(read_sdk_uuid_key(sdk)) == 32
    request = build_observed_request(payload='{"example":1}', uuid_seed='a' * 32,
                                     timestamp_ms=1234567890123, channel='109171', sdk_path=sdk)
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    assert request == observation['synthetic_request']
    assert set(request['req']) == {'channel', 'content', 'timestamp', 'token', 'type', 'version'}
    assert len(request['req']['token']) == 72
    wrong = tmp_path / 'unknown.js'
    wrong.write_bytes(b'example')
    with pytest.raises(ValueError, match='unsupported'):
        read_sdk_uuid_key(wrong)


def test_uuid_generation_matches_synthetic_browser_observations():
    assert generate_observed_uuid(lambda: 0.1) == '11111111111141118111111111111111'
    assert generate_observed_uuid(lambda: 0.5) == '8888888888884888a888888888888888'
    for name in ('sentinel-observation-7.json', 'sentinel-observation-8.json'):
        observation = json.loads((FIXTURES / name).read_text(encoding='utf-8'))
        assert observation['seed_parent_call']['seed_matches_simple_math_random'] is True
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    assert observation['seed_parent_call']['seed_matches_math_sequence']['matched'] is True
    with pytest.raises(ValueError):
        generate_observed_uuid(lambda: 1.0)


def test_ascii_hash_and_storage_key_match_original_sdk():
    observation = json.loads((FIXTURES / 'vm-observation.json').read_text(encoding='utf-8'))
    for case in observation['synthetic_hash']:
        assert murmur2_js_units(case['input']) == case['result']
        if case['input'].isascii():
            assert murmur2_ascii(case['input']) == case['result']
    assert observed_uuid_storage_key('109171') == observation['seed_parent_call']['storage_sources'][0]['key']
    other = json.loads((FIXTURES / 'channel-observation.json').read_text(encoding='utf-8'))
    assert observed_uuid_storage_key('987654') == other['seed_parent_call']['storage_sources'][0]['key']
    for channel in ('1', '42', '999999'):
        sample = json.loads((FIXTURES / f'channel-{channel}.json').read_text(encoding='utf-8'))
        assert observed_uuid_storage_key(channel) == sample['seed_parent_call']['storage_sources'][0]['key']
    for channel, name in [('测试', 'zh'), ('🌍', 'emoji')]:
        sample = json.loads((FIXTURES / f'channel-unicode-{name}.json').read_text(encoding='utf-8'))
        assert observed_uuid_storage_key(channel) == sample['seed_parent_call']['storage_sources'][0]['key']
    with pytest.raises(ValueError):
        murmur2_ascii('设备')


def test_storage_seed_reuse_and_empty_recovery_match_sdk():
    values = {'valid': '0123456789ab4def8123456789abcdef',
              'upper': '0123456789AB4DEF8123456789ABCDEF',
              'invalid': 'not-a-uuid', 'blank': '', 'hex': 'a' * 32}
    key = observed_uuid_storage_key('109171')
    for name, value in values.items():
        observation = json.loads((FIXTURES / f'storage-{name}.json').read_text(encoding='utf-8'))
        storage = {key:value}
        actual = load_or_create_observed_uuid(storage, '109171', lambda:0.1)
        assert (actual == value) == observation['seed_parent_call']['seed_equals_supplied']
        assert storage[key] == actual
    assert load_or_create_observed_uuid({}, '109171', lambda:0.1) == '11111111111141118111111111111111'


def test_storage_denials_match_observed_single_call_fallbacks():
    class DeniedStorage(dict):
        def __init__(self, deny_read, deny_write):
            super().__init__(); self.deny_read = deny_read; self.deny_write = deny_write
        def get(self, key, default=None):
            if self.deny_read: raise PermissionError('synthetic read denial')
            return super().get(key, default)
        def __setitem__(self, key, value):
            if self.deny_write: raise PermissionError('synthetic write denial')
            return super().__setitem__(key, value)
    for mode, deny_read, deny_write in [('read', True, False), ('write', False, True), ('both', True, True)]:
        observation = json.loads((FIXTURES / f'storage-deny-{mode}.json').read_text(encoding='utf-8'))
        storage = DeniedStorage(deny_read, deny_write)
        seed = load_or_create_observed_uuid(storage, '109171', lambda:0.1)
        assert observation['seed_parent_call']['seed_is_uuid4'] is True
        assert seed == '11111111111141118111111111111111'
        assert bool(storage) == (not deny_write)


def test_temporary_browser_profile_reuses_seed_across_processes():
    observation = json.loads((FIXTURES / 'reuse-observation.json').read_text(encoding='utf-8'))
    assert observation['same_seed'] is True
    assert observation['second_sources']
    assert all(item == {'operation': 'read', 'scope': 'local'} for item in observation['second_sources'])


def test_local_storage_clear_recreates_temporary_seed():
    observation = json.loads((FIXTURES / 'reuse-after-clear.json').read_text(encoding='utf-8'))
    assert observation['same_seed'] is False
    assert {'operation': 'write', 'scope': 'local'} in observation['second_sources']


def test_synthetic_server_error_is_not_a_successful_ticket():
    observation = json.loads((FIXTURES / 'mock-response-negative.json').read_text(encoding='utf-8'))
    assert observation['mock_transport']['status'] == 200
    assert 'v2:-1002' in observation['events']
    assert any(item['path'] == '/event/report' for item in observation['network'])


def test_success_ret_does_not_imply_nonempty_device_token():
    observation = json.loads((FIXTURES / 'mock-response-observation.json').read_text(encoding='utf-8'))
    assert observation['mock_transport']['status'] == 200
    assert observation['v2_result']['ret'] == 0
    assert observation['v2_result']['deviceToken_length'] == 0


def test_mock_nested_response_triggers_ticket_field_reads_but_no_token():
    observation = json.loads((FIXTURES / 'mock-response-nested.json').read_text(encoding='utf-8'))
    assert observation['v2_result']['deviceToken_length'] == 0
    accesses = {(entry['key'], entry['value_type']) for entry in observation['vm_response_accesses']}
    assert ('dfp', 'object') in accesses
    assert ('ticketID', 'string') in accesses


def test_internal_v2_result_conversions_against_original_sdk():
    observation = json.loads((FIXTURES / 'mock-response-nested.json').read_text(encoding='utf-8'))
    for case in observation['synthetic_v2']:
        actual = observed_v2_success_envelope(case['token'], case['ticket'], 100, 200, 300, False, 'synthetic-error')
        assert actual == case['raw']
        assert observed_v2_callback_subset(actual, 'synthetic-seq') == case['callback']
    samples = {case['name']:case for case in observation['synthetic_v2_errors']}
    for name, raw in [('outer_error', {'ret':-123, 'err':'synthetic-error'}),
                      ('inner_error', {'ret':0, 'res':{'ret':-456, 'err':'synthetic-inner'}}),
                      ('empty', {'ret':0})]:
        assert observed_v2_callback_subset(raw, 'synthetic-seq') == samples[name]['result']
    with pytest.raises(ValueError):
        observed_v2_callback_subset(None, 'synthetic-seq')
    assert observed_ticket_success_envelope('synthetic-ticket', 3600, 'synthetic-tdid', 'synthetic-taid') == observation['synthetic_ticket']


def test_python_feature_subsets_match_original_sdk_synthetic_samples():
    cases = [
        ('sentinel-observation.json', hardware_feature_subset(77, 153, 127)),
        ('sentinel-observation-2.json', hardware_feature_subset(73, 151, 123)),
        ('sentinel-observation-3.json', screen_feature_subset(2331, 1553, 2301, 1501, 27)),
        ('sentinel-observation-4.json', screen_feature_subset(2333, 1551, 2303, 1503, 29)),
        ('sentinel-observation-5.json', browser_feature_subset('Mozilla/5.0 TDIDBrowserAlpha', 'TDIDPlatformAlpha', 'x-tdidalpha')),
        ('sentinel-observation-6.json', browser_feature_subset('Mozilla/5.0 TDIDBrowserBeta', 'TDIDPlatformBeta', 'x-tdidbeta')),
    ]
    for name, expected in cases:
        observed = json.loads((FIXTURES / name).read_text(encoding='utf-8'))
        assert observed['synthetic_feature_values'] == expected
    with pytest.raises(ValueError):
        hardware_feature_subset(True, 8, 16)


def test_boolean_feature_subsets_match_original_sdk():
    for case, field, value in [(11, '34', True), (12, '34', False), (13, '5', True),
                               (14, '5', False), (15, '4014', True), (16, '4014', False)]:
        observation = json.loads((FIXTURES / f'sentinel-observation-{case}.json').read_text(encoding='utf-8'))
        args = {'webdriver': False, 'cookie_enabled': False, 'pdf_viewer_enabled': False}
        args[{'34':'webdriver', '5':'cookie_enabled', '4014':'pdf_viewer_enabled'}[field]] = value
        assert {field: browser_flag_subset(**args)[field]} == observation['synthetic_feature_values']
    with pytest.raises(ValueError):
        browser_flag_subset(1, True, False)


def test_v3_fresh_profile_context_matches_two_channels():
    for channel in ('109171', '42'):
        observed = json.loads((FIXTURES / f'v3-{channel}.json').read_text(encoding='utf-8'))
        expected = observed_v3_empty_context(channel)
        assert observed['v3_feature_channel_match'] is True
        assert set(observed['v3_feature_shape']) == set(expected)
        for key, value in expected.items():
            assert observed['v3_feature_shape'][key]['type'] == 'string'
            assert observed['v3_feature_shape'][key]['length'] == len(value)
        assert observed['v2_result']['isDowngrade'] is True


def test_public_entrypoint_failure_contract_and_init_queue():
    observed = json.loads((FIXTURES / 'contract-observation.json').read_text(encoding='utf-8'))
    async def timeout():
        raise TimeoutError()
    async def run():
        for scenario, options in [('init_missing', {}), ('init_empty', {'channel': ''}),
                                  ('init_object', {'channel': {}}), ('init_bool', {'channel': True}),
                                  ('init_string', {'channel': '109171'}), ('init_zero', {'channel': 0})]:
            sdk = ObservedSdk(seq_factory=lambda: '012345678901', transport=timeout)
            events = []
            assert sdk.init(options, events.append) is None
            assert not events
            await asyncio.sleep(0)
            original = observed[scenario]['events'][-1]
            assert events[0]['ret'] == original['ret'] and events[0]['err'] == original['err']
            assert sorted(events[0]) == original['keys']
        sdk = ObservedSdk(seq_factory=lambda: '012345678901', transport=timeout)
        events = []
        assert sdk.get_device_token_v2(events.append) is None
        await sdk.wait_pending()
        original = observed['v2_before']['events'][-1]
        assert events[0]['ret'] == original['ret'] and events[0]['err'] == original['err']
        assert sorted(events[0]) == original['keys'] and events[0]['deviceToken'] == ''
        sdk = ObservedSdk(seq_factory=lambda: '012345678901', transport=timeout)
        events = []
        sdk.init({'channel': 109171}, events.append)
        sdk.get_device_token_v2(events.append)
        await sdk.wait_pending()
        expected = [row['ret'] for row in observed['v2_during_init']['events'] if row['event'] == 'callback']
        assert [event['ret'] for event in events] == expected
        assert events[-1]['err'] == 'request timeout' and events[-1]['deviceToken'] == ''
        assert sdk.get_sdk_ver() == observed['sdk_info']['events'][0]['result']
    asyncio.run(run())


def test_unimplemented_success_response_is_explicit():
    async def success(): return {}
    async def run():
        sdk = ObservedSdk(seq_factory=lambda: '012345678901', transport=success)
        sdk.init({'channel': 109171})
        sdk.get_device_token_v2(lambda result: None)
        with pytest.raises(IncompleteProtocolError, match='successful response'):
            await sdk.wait_pending()
    asyncio.run(run())


def test_synthetic_internal_v2_output_is_delivered_to_callback():
    async def synthetic():
        return SyntheticV2Internal(observed_v2_success_envelope('synthetic-token', 'key', 1, 2, 0, False, 'gw'))
    async def run():
        sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=synthetic)
        callbacks = []
        sdk.init({'channel': 109171})
        sdk.get_device_token_v2(callbacks.append)
        await sdk.wait_pending()
        assert callbacks == [{'ret': 0, 'deviceToken': 'synthetic-token', 'seq': 'synthetic-seq', 'err': ''}]
    asyncio.run(run())


def test_init_starts_background_transport_and_v2_shares_it():
    calls = []
    async def timeout():
        calls.append('request')
        raise TimeoutError()
    async def run():
        sdk = ObservedSdk(seq_factory=lambda: '012345678901', transport=timeout)
        events = []
        sdk.init({'channel': 109171}, events.append)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [event['ret'] for event in events] == [0]
        assert calls == ['request']
        sdk.get_device_token_v2(events.append)
        await sdk.wait_pending()
        assert [event['ret'] for event in events] == [0, -1012]
        assert calls == ['request']
    asyncio.run(run())


def test_repeated_init_preserves_first_channel_in_observed_scenarios():
    observed = json.loads((FIXTURES / 'contract-focused.json').read_text(encoding='utf-8'))
    async def timeout(): raise TimeoutError()
    async def run():
        for scenario, second in [('init_repeat_concurrent', {'channel': 987654}),
                                 ('init_concurrent_invalid', {})]:
            counter = iter(['first', 'second'])
            sdk = ObservedSdk(seq_factory=lambda: next(counter), transport=timeout)
            events = []
            sdk.init({'channel':109171}, events.append)
            sdk.init(second, events.append)
            await asyncio.sleep(0)
            await sdk.wait_pending()
            original = [e for e in observed[scenario]['events'] if e['event'] == 'callback']
            assert [e['ret'] for e in events] == [e['ret'] for e in original] == [0, 0]
            assert events[0]['seq'] != events[1]['seq']
            assert sdk.channel == 109171
            assert [n['channel'] for n in observed[scenario]['network'] if 'channel' in n] == ['109171']
    asyncio.run(run())


def test_other_public_entrypoints_match_observed_failure_contracts():
    observed = json.loads((FIXTURES / 'contract-other.json').read_text(encoding='utf-8'))
    async def timeout(): raise TimeoutError()
    async def run():
        for scenario, method in [('ticket_before','get_ticket'), ('v1_before','get_device_token'),
                                 ('v3_before','get_device_token_v3')]:
            sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=timeout)
            callbacks = []
            assert getattr(sdk, method)(callbacks.append) is None
            await sdk.wait_pending()
            original = [e for e in observed[scenario]['events'] if e['event'] == 'callback'][0]
            assert sorted(callbacks[0]) == original['keys']
            assert callbacks[0]['ret'] == original['ret'] and callbacks[0]['err'] == original['err']
            assert callbacks[0].get('deviceToken', '') == ''
            if method == 'get_ticket': assert callbacks[0]['ticketID'] == callbacks[0]['ticketTAID'] == ''
            if method == 'get_device_token_v3': assert callbacks[0]['isDowngrade'] is False
        for scenario, method in [('ticket_after','get_ticket'), ('v1_after','get_device_token')]:
            sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=timeout)
            callbacks = []
            sdk.init({'channel':109171})
            getattr(sdk, method)(callbacks.append)
            await sdk.wait_pending()
            original = [e for e in observed[scenario]['events'] if e['event'] == 'callback'][0]
            assert sorted(callbacks[0]) == original['keys']
            assert callbacks[0]['ret'] == original['ret'] and callbacks[0]['err'] == original['err']
        sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=timeout)
        sdk.init({'channel':109171})
        sdk.get_device_token_v3(lambda value: None)
        with pytest.raises(IncompleteProtocolError, match='V3 local downgrade'):
            await sdk.wait_pending()
        fallback = [e for e in observed['v3_after']['events'] if e['event'] == 'callback'][0]
        assert fallback['ret'] == 0 and fallback['isDowngrade'] is True and fallback['deviceTokenLength'] > 0
    asyncio.run(run())


def test_v3_outer_encoding_matches_original_synthetic_bytes():
    from tdid_codec import wrap_observed_v3_bytes

    fixture = json.loads((FIXTURES / 'v3-wrapper.json').read_text(encoding='utf-8'))
    assert fixture['actual_token_wrapper_matches'] is True
    for vector in fixture['vectors']:
        if vector['wrapped'] is not None:
            assert wrap_observed_v3_bytes(bytes(vector['input'])) == vector['wrapped']
    with pytest.raises(TypeError):
        wrap_observed_v3_bytes('not bytes')


def test_v3_integer_encoding_matches_original_synthetic_values():
    from tdid_codec import observed_v3_integer_bytes

    vectors = json.loads((FIXTURES / 'v3-integer.json').read_text(encoding='utf-8'))
    for vector in vectors:
        if isinstance(vector['input'], int):
            assert list(observed_v3_integer_bytes(vector['input'])) == vector['output']
    for value in (True, 1.5, 1 << 53, -(1 << 53)):
        with pytest.raises(ValueError):
            observed_v3_integer_bytes(value)


def test_v3_encrypt_matches_original_synthetic_vectors():
    from tdid_codec import observed_v3_encrypt

    vectors = json.loads((FIXTURES / 'v3-encryption-bulk.json').read_text(encoding='utf-8'))
    assert len(vectors) == 96
    for vector in vectors:
        encrypted, value_bytes = observed_v3_encrypt(bytes(vector['data']), vector['n'], bytes(vector['key']))
        assert list(encrypted) == vector['result']['encryptData']
        assert list(value_bytes) == vector['result']['encryptMsArr']
    with pytest.raises(ValueError):
        observed_v3_encrypt(b'data', 0, b'short')


def test_v3_assembly_matches_original_synthetic_objects():
    import zlib
    from tdid_codec import observed_v3_from_serialized

    vectors = json.loads((FIXTURES / 'v3-full-synthetic.json').read_text(encoding='utf-8'))
    assert len(vectors) == 9
    for vector in vectors:
        plain = zlib.decompress(bytes(vector['plain']['bytes']))
        assert plain[0] == vector['n'] & 255
        assert observed_v3_from_serialized(plain[1:], vector['n'], vector['obj']['timestamp'],
                                           bytes(vector['key'])) == vector['result']
    with pytest.raises(ValueError):
        observed_v3_from_serialized('invalid', 0, 0, bytes(8))


def test_v3_object_encoding_matches_original_synthetic_objects():
    import zlib
    from tdid_codec import observed_v3_from_object

    examples = json.loads((FIXTURES / 'v3-full-synthetic.json').read_text(encoding='utf-8'))
    for vector in examples:
        assert observed_v3_from_object(vector['obj'], vector['n'], bytes(vector['key'])) == vector['result']
    vectors = json.loads((FIXTURES / 'v3-object-bulk.json').read_text(encoding='utf-8'))
    assert len(vectors) == 32
    for vector in vectors:
        serialized = safe_stringify_subset(vector['obj']).encode('utf-8')
        assert zlib.compress(bytes([vector['marker'] & 255]) + serialized) == bytes(vector['compressed'])
        assert observed_v3_from_object(vector['obj'], vector['marker'], bytes(vector['key'])) == vector['result']
    with pytest.raises(ValueError):
        observed_v3_from_object({}, 0, bytes(8))


def test_v3_static_key_matches_original_runtime(tmp_path):
    import hashlib
    from tdid_vm import read_v3_static_key

    fixture = json.loads((FIXTURES / 'v3-input-shapes.json').read_text(encoding='utf-8'))
    assert fixture['key_same_fresh_profiles'] is True
    assert fixture['key_source']['same_object'] is True
    assert hashlib.sha256(read_v3_static_key(sdk_sample())).hexdigest() == fixture['sdk_static_key_sha256']
    wrong = tmp_path / 'wrong-sdk.js'
    wrong.write_text('not the expected SDK', encoding='utf-8')
    with pytest.raises(ValueError, match='unsupported SDK'):
        read_v3_static_key(wrong)


def test_v3_info_subset_matches_original_synthetic_cases():
    from tdid_codec import observed_v3_info_subset

    vectors = json.loads((FIXTURES / 'v3-info-synthetic.json').read_text(encoding='utf-8'))
    assert len(vectors) == 6
    for vector in vectors:
        _, token, key, option, timestamp, ret, msg = vector['args']
        expected = vector['result']
        assert observed_v3_info_subset(
            features=expected['features'], device_token=token, sign_key=key, option=option,
            timestamp=timestamp, ret=ret, msg=msg, collected_raw=expected['raw'],
            generated_sign_key=expected['signKey']) == expected
    with pytest.raises(ValueError, match='collected raw'):
        observed_v3_info_subset(features={}, device_token='', sign_key='', option=False,
                                timestamp=0, ret=0, msg='')


def test_v3_sign_key_matches_original_rng_vectors():
    from tdid_codec import generate_observed_v3_sign_key

    fixture = json.loads((FIXTURES / 'v3-sign-key-synthetic.json').read_text(encoding='utf-8'))
    for vector in fixture['fixed']:
        assert vector['math_calls'] == 64 and vector['crypto_calls'] == 0
        assert generate_observed_v3_sign_key(lambda: vector['n']) == vector['first'] == vector['second']
    sequence = fixture['sequence']
    values = iter(sequence['values'])
    assert generate_observed_v3_sign_key(lambda: next(values)) == sequence['result']
    assert sequence['calls'] == 32
    with pytest.raises(ValueError):
        generate_observed_v3_sign_key(lambda: 1)


def test_timezone_and_network_fields_match_original_synthetic_cases():
    from tdid_codec import timezone_network_feature_subset

    vectors = json.loads((FIXTURES / 'timezone-network-synthetic.json').read_text(encoding='utf-8'))
    inputs = [(137, 'tdid-network-alpha'), (-211, 'tdid-network-beta'), (0, None), (0, None)]
    assert len(vectors) == len(inputs)
    for vector, args in zip(vectors, inputs):
        assert timezone_network_feature_subset(*args) == vector['values']
    with pytest.raises(ValueError):
        timezone_network_feature_subset(True, None)


def test_privacy_and_languages_match_original_synthetic_cases():
    from tdid_codec import privacy_language_feature_subset

    vectors = json.loads((FIXTURES / 'privacy-language-synthetic.json').read_text(encoding='utf-8'))
    inputs = [('tdid-dnt-alpha', ['x-tdid-alpha', 'x-tdid-secondary-alpha']),
              ('tdid-dnt-beta', ['x-tdid-beta', 'x-tdid-secondary-beta']), (None, []), (None, None)]
    assert len(vectors) == len(inputs)
    for vector, args in zip(vectors, inputs):
        assert privacy_language_feature_subset(*args) == vector['values']
    with pytest.raises(ValueError):
        privacy_language_feature_subset(None, [1])


def test_plugins_match_original_synthetic_cases():
    from tdid_codec import plugins_feature_subset

    vectors = json.loads((FIXTURES / 'plugins-synthetic.json').read_text(encoding='utf-8'))
    inputs = [[{'name': 'tdid-plugin-alpha'}, {'name': 'tdid-plugin-beta'}],
              [{'name': 'tdid-plugin-zeta'}, {'name': 'tdid-plugin-delta'}, {'name': 'tdid-plugin-zeta'}],
              None, [], [{'name': ''}, {'name': 'tdid-plugin-mid'}, {'name': ''}],
              [{}, {'name': None}, {'name': 'tdid-plugin-end'}]]
    assert len(vectors) == len(inputs)
    for vector, plugins in zip(vectors, inputs):
        assert plugins_feature_subset(plugins) == vector['values']
    with pytest.raises(ValueError):
        plugins_feature_subset([{'name': 42}])


def test_v2_http_errors_match_original_synthetic_responses():
    from tdid_contract import SyntheticHttpResponse, observed_v2_http_error

    observed = json.loads((FIXTURES / 'response-cases-synthetic.json').read_text(encoding='utf-8'))
    cases = {'resp_negative': (200, {'data': {'resp': {'ret': -123}}}),
             'resp_positive': (200, {'data': {'resp': {'ret': 123}}}),
             'missing_resp': (200, {'data': {}}), 'badjson': (200, None),
             'http429': (429, {}), 'http500': (500, {}),
             'code_neg1': (200, {'data': {'resp': {'ret': -1}}}),
             'code_1': (200, {'data': {'resp': {'ret': 1}}}),
             'code_999': (200, {'data': {'resp': {'ret': 999}}}),
             'code_100000': (200, {'data': {'resp': {'ret': 100000}}}),
             'code_neg100000': (200, {'data': {'resp': {'ret': -100000}}}),
             'code_string': (200, {'data': {'resp': {'ret': '123'}}}),
             'code_null': (200, {'data': {'resp': {'ret': None}}})}
    for name, (status, payload) in cases.items():
        result = observed[name]['result']
        assert observed_v2_http_error(SyntheticHttpResponse(status, payload)) == (result['ret'], result['err'])

    async def run():
        async def transport(): return SyntheticHttpResponse(429, {})
        sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=transport)
        callbacks = []
        sdk.init({'channel': 109171})
        sdk.get_device_token_v2(callbacks.append)
        await sdk.wait_pending()
        assert callbacks == [{'ret': -100429, 'err': 'network failed', 'seq': 'synthetic-seq', 'deviceToken': ''}]
    asyncio.run(run())

    with pytest.raises(IncompleteProtocolError, match='successful response'):
        observed_v2_http_error(SyntheticHttpResponse(200, {'data': {'resp': {'ret': 0}}}))


def test_canvas_and_webgl_match_original_synthetic_inputs():
    from tdid_codec import canvas_fingerprint, graphics_feature_subset

    hashes = json.loads((FIXTURES / 'canvas-hash-synthetic.json').read_text(encoding='utf-8'))
    assert len(hashes['bulk']) == 160
    for sample in hashes['inputs'] + hashes['bulk']:
        assert canvas_fingerprint(sample['input']) == sample['result']
    graphics = json.loads((FIXTURES / 'graphics-synthetic.json').read_text(encoding='utf-8'))
    assert graphics_feature_subset('data:image/png;base64,VERJREE=', 'TDID_GPU_VENDOR_ALPHA',
                                   'TDID_GPU_RENDERER_ALPHA') == graphics[0]['values']
    assert graphics_feature_subset('data:image/png;base64,VERJREI=', 'TDID_GPU_VENDOR_BETA',
                                   'TDID_GPU_RENDERER_BETA') == graphics[1]['values']


def test_canvas_expression_matches_original_in_same_browser():
    from tdid_canvas import canvas_expression

    fixture = json.loads((FIXTURES / 'canvas-drawing-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['replay_matches'] and fixture['python_replay_matches']
    assert 'fillText' in canvas_expression(fixture['draw'])
    with pytest.raises(ValueError):
        canvas_expression({'width': 300, 'height': 150, 'ops': [{'method': 'eval', 'args': []}]})


def test_canvas_collection_uses_local_browser():
    import base64
    from tdid_canvas import collect_canvas_data_url

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local canvas test')
    fixture = json.loads((FIXTURES / 'canvas-drawing-synthetic.json').read_text(encoding='utf-8'))
    result = collect_canvas_data_url(browser, fixture['draw'])
    assert base64.b64decode(result.split(',', 1)[1]).startswith(b'\x89PNG\r\n\x1a\n')


def test_device_fields_match_original_in_same_browser():
    from tdid_device import device_fields_from_environment

    fixture = json.loads((FIXTURES / 'device-same-environment.json').read_text(encoding='utf-8'))
    assert fixture['error'] is None and len(fixture['fields']) == 29
    assert all(fixture['fields'].values())
    with pytest.raises(KeyError):
        device_fields_from_environment({})


def test_page_dimensions_match_original_synthetic_cases():
    from tdid_device import observed_page_dimensions

    fixture = json.loads((FIXTURES / 'page-dimensions-synthetic.json').read_text(encoding='utf-8'))
    for case in fixture['cases']:
        assert case['original_matches'] is True
        assert observed_page_dimensions(case['input']) == case['fields']
    with pytest.raises(ValueError, match='page dimensions'):
        observed_page_dimensions({'body_width': 1})
    with pytest.raises(ValueError, match='page dimensions'):
        observed_page_dimensions({**fixture['cases'][0]['input'], 'inner_width': True})


def test_mime_descriptions_match_original_synthetic_cases():
    from tdid_device import observed_mime_descriptions

    fixture = json.loads((FIXTURES / 'mime-descriptions-synthetic.json').read_text(encoding='utf-8'))
    for case in fixture['cases']:
        assert case['original_matches'] is True
        assert observed_mime_descriptions(case['input']) == case['field23']
    with pytest.raises(ValueError, match='MIME descriptions'):
        observed_mime_descriptions(['ok', None])


def test_speech_voice_field_matches_original_synthetic_cases():
    from tdid_speech import observed_speech_field

    fixture = json.loads((FIXTURES / 'speech-voices-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['same_browser_snapshot_matches'] == [True, True]
    for case in fixture['cases']:
        assert observed_speech_field(case['input']) == case['output']
    with pytest.raises(ValueError, match='voice entry'):
        observed_speech_field({'voices': [{}], 'language': 'en-US', 'locale': 'en-US'})


def test_shadow_fingerprint_matches_original_branches():
    from tdid_canvas import run_browser_expression
    from tdid_device import shadow_fingerprint_expression

    fixture = json.loads((FIXTURES / 'shadow-dom-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['normal_matches'] == fixture['synthetic_matches'] == fixture['failure_matches'] == [True, True]
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expr = shadow_fingerprint_expression()
    script = ("(()=>{const results=[" + expr + "];"
              "Element.prototype.attachShadow=function(){Object.defineProperty(this,'shadowRoot',"
              "{configurable:true,value:'synthetic-visible'});return {mode:'synthetic-mode'}};"
              "results.push(" + expr + ");Element.prototype.attachShadow=undefined;"
              "results.push(" + expr + ");Element.prototype.attachShadow=()=>{throw Error('synthetic')};"
              "results.push(" + expr + ");return JSON.stringify(results)})()")
    assert json.loads(run_browser_expression(browser, script)) == [
        'null|closed', 'synthetic-visible|synthetic-mode', '', '']


def test_canvas_function_string_matches_original_branches():
    from tdid_canvas import run_browser_expression
    from tdid_device import canvas_function_expression

    fixture = json.loads((FIXTURES / 'canvas-function-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['python_same_browser_matches'] == [True, True]
    assert fixture['throw_original_empty'] == [True, True]
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expr = canvas_function_expression()
    script = ("(()=>{const f=HTMLCanvasElement.prototype.toDataURL;"
              "Object.defineProperty(f,'toString',{configurable:true,value:()=> 'synthetic-canvas'});"
              "const custom=" + expr + ";"
              "Object.defineProperty(f,'toString',{configurable:true,value(){throw Error('synthetic')}});"
              "return JSON.stringify([custom," + expr + "])})()")
    assert json.loads(run_browser_expression(browser, script)) == ['synthetic-canvas', '']


def test_speech_unavailable_branches_match_original():
    from tdid_canvas import run_browser_expression
    from tdid_speech import speech_environment_expression

    fixture = json.loads((FIXTURES / 'speech-voices-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['unavailable_original_field'] == ['', '', '']
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expression = speech_environment_expression()
    script = ("(()=>{const results=[];for(const s of [undefined,{},"
              "{getVoices(){throw Error('synthetic')}}]){"
              "Object.defineProperty(window,'speechSynthesis',{configurable:true,value:s});"
              "results.push(" + expression + ")}return JSON.stringify(results)})()")
    assert json.loads(run_browser_expression(browser, script)) == [None, None, None]


def test_browser_identity_matches_observed_ua_shapes():
    from tdid_device import observed_browser_identity, observed_ua_parenthesized

    fixture = json.loads((FIXTURES / 'browser-identity-synthetic.json').read_text(encoding='utf-8'))
    assert len(fixture['same_browser_matches']) == 2
    assert all(all(row.values()) for row in fixture['same_browser_matches'])
    for case in fixture['cases']:
        assert observed_browser_identity(case['user_agent']) == case['fields']
    assert observed_browser_identity('unknown-browser/1.0') == {}
    assert observed_browser_identity(fixture['cases'][0]['user_agent'] + ' OPR/120.0') == {}
    for case in fixture['parentheses_cases']:
        assert observed_ua_parenthesized(case['input']) == case['output']


def test_browser_build_id_uses_js_string_conversion_and_recovers_getter_errors():
    from tdid_canvas import run_browser_expression
    from tdid_device import browser_build_id_expression

    fixture = json.loads((FIXTURES / 'build-id-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['nonstring_matches'] == [True, True, True, True]
    assert fixture['getter_error_match'] is True
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expr = browser_build_id_expression()
    script = ("(()=>{const results=[];for(const v of [12345,false,0,{synthetic:true},null,undefined]){"
              "Object.defineProperty(navigator,'buildID',{configurable:true,value:v});results.push(" + expr + ")}"
              "Object.defineProperty(navigator,'buildID',{configurable:true,get(){throw Error('synthetic')}});"
              "results.push(" + expr + ");return JSON.stringify(results)})()")
    assert json.loads(run_browser_expression(browser, script)) == [
        '12345', 'false', '0', '[object Object]', '', '', '']


def test_intl_number_replay_matches_original_in_browser():
    from tdid_canvas import run_browser_expression
    from tdid_intl import number_format_expression

    fixture = json.loads((FIXTURES / 'intl-number-synthetic.json').read_text(encoding='utf-8'))
    assert len(fixture['same_browser_runs']) == 2
    assert all(all(run.values()) and set(run) == set(map(str, range(7, 15)))
               for run in fixture['same_browser_runs'])
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    result = json.loads(run_browser_expression(browser, 'JSON.stringify(' + number_format_expression() + ')'))
    assert set(result) == set(map(str, range(7, 15)))
    assert result['7'].startswith('-')


def test_intl_field_uses_observed_supported_values_and_hashes():
    from tdid_intl import observed_intl_field, observed_intl_list_hash

    fixture = json.loads((FIXTURES / 'intl-supported-synthetic.json').read_text(encoding='utf-8'))
    assert all(fixture['full_matches']) and fixture['missing_branch_match']
    assert fixture['native_python_matches'] == [True, True]
    cases = fixture['hash_cases']
    assert all(observed_intl_list_hash(case['input']) == case['output'] for case in cases)
    lists = [case['input'] for case in cases[:5]] + [['last']]
    numbers = {str(i): f'synthetic-{i}' for i in range(7, 15)}
    env = {'available': True, 'lists': lists, 'numbers': numbers, 'numbering': 'test', 'hour': ''}
    result = json.loads(observed_intl_field(env))
    assert result['0'] == 0
    assert [result[str(i + 1)] for i in range(5)] == [case['output'] for case in cases[:5]]
    assert result['15'] == 'test' and result['16'] == ''
    env.update(available=False, lists=[[] for _ in range(6)])
    missing = json.loads(observed_intl_field(env))
    assert missing['0'] == 0 and all(missing[str(i)] == '' for i in range(1, 7))
    env['lists'][0] = ['unexpected']
    with pytest.raises(ValueError, match='cannot provide lists'):
        observed_intl_field(env)


def test_intl_supported_values_failures_are_isolated():
    from tdid_canvas import run_browser_expression
    from tdid_intl import intl_environment_expression, observed_intl_field

    fixture = json.loads((FIXTURES / 'intl-supported-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['failure_python_matches'] == [True, True]
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expression = intl_environment_expression()
    script = ("(()=>{const original=Intl.supportedValuesOf;"
              "Intl.supportedValuesOf=k=>{if(k==='currency')throw Error('synthetic');return original(k)};"
              "const partial=" + expression + ";"
              "Intl.supportedValuesOf=()=>{throw Error('synthetic')};"
              "return JSON.stringify([partial," + expression + "])})()")
    partial, failed = json.loads(run_browser_expression(browser, script))
    partial_field = json.loads(observed_intl_field(partial))
    failed_field = json.loads(observed_intl_field(failed))
    assert partial_field['4'] == '' and all(partial_field[str(i)] for i in (1, 2, 3, 5, 6))
    assert failed_field['0'] == 0 and all(failed_field[str(i)] == '' for i in range(1, 7))


def test_intl_number_format_failures_are_isolated():
    from tdid_canvas import run_browser_expression
    from tdid_intl import number_format_expression

    fixture = json.loads((FIXTURES / 'intl-supported-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['number_failure_python_matches'] == [True, True]
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expression = number_format_expression()
    script = ("(()=>{const Original=Intl.NumberFormat;"
              "Intl.NumberFormat=new Proxy(Original,{construct(t,a,n){"
              "if(a[0]==='de-DE')throw Error('synthetic');return Reflect.construct(t,a,n)}});"
              "const partial=" + expression + ";"
              "Intl.NumberFormat=new Proxy(Original,{construct(){throw Error('synthetic')}});"
              "return JSON.stringify([partial," + expression + "])})()")
    partial, failed = json.loads(run_browser_expression(browser, script))
    assert partial['12'] == '' and all(partial[str(i)] for i in (7, 8, 9, 10, 11, 13, 14))
    assert all(value == '' for value in failed.values())


def test_intl_date_options_failure_preserves_other_fields():
    from tdid_canvas import run_browser_expression
    from tdid_intl import intl_environment_expression, observed_intl_field

    fixture = json.loads((FIXTURES / 'intl-supported-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['date_failure_python_matches'] == [True, True]
    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    expression = intl_environment_expression()
    script = ("(()=>{const Original=Intl.DateTimeFormat;"
              "Object.defineProperty(Original.prototype,'resolvedOptions',"
              "{configurable:true,value(){throw Error('synthetic')}});"
              "const optionsFailure=" + expression + ";"
              "Intl.DateTimeFormat=new Proxy(Original,{construct(){throw Error('synthetic')}});"
              "return JSON.stringify([optionsFailure," + expression + "])})()")
    results = json.loads(run_browser_expression(browser, script))
    for result in results:
        field = json.loads(observed_intl_field(result))
        assert field['15'] == field['16'] == ''
        assert all(field[str(i)] for i in range(1, 15))


def test_browser_expression_waits_for_real_async_result():
    from tdid_canvas import run_browser_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    value = run_browser_expression(browser,
        "new Promise(resolve => setTimeout(() => resolve('x'.repeat(1100000)), 250))",
        timeout=15, virtual_time_ms=1)
    assert len(value) == 1100000 and value[:1] == 'x' and value[-1:] == 'x'


def test_device_collection_uses_local_browser():
    from tdid_device import collect_device_fields

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local device collection')
    fixture = json.loads((FIXTURES / 'canvas-drawing-synthetic.json').read_text(encoding='utf-8'))
    fields = collect_device_fields(browser, fixture['draw'])
    # Field 9 is deliberately absent: the SDK computes font detection but never
    # writes it into deviceObj, so producing it by default would be wrong.
    baseline = {'2', '3', '4', '5', '6', '7', '8', '10', '11', '12', '13', '14', '15', '21', '22',
                '23', '24', '25', '26', '27', '31', '32', '33', '34', '35', '41', '42', '43', '45', '46',
                '49', '50', '51', '52', '53', '54', '55', '56', '57', '58', '60', '61', '67', '68', '71',
                '72', '75', '77', '78', '80', '81', '82', '83', '84', '85', '86', '87', '89', '90', '91',
                '96', '97', '99', '4001', '4005', '4006', '4007', '4008', '4009', '4011', '4014', '4016',
                '4013', '4017', '4018', '4019', '4020', '4021', '4025', '4026', '4027', '4028', '4030'}
    assert set(fields) - baseline in (set(), {'70'}, {'16', '17', '18', '19', '20'},
                                      {'16', '17', '18', '19', '20', '70'})
    assert baseline <= set(fields)
    assert all(isinstance(value, str) for value in fields.values())
    details = json.loads(fields['15'])
    assert set(details) == {'extensions', 'general', 'shaderPrecision'}
    assert len(details['shaderPrecision']) == 36
    assert len(json.loads(fields['68'])) == 24


def test_high_entropy_ua_matches_original_and_missing_branches():
    from tdid_device import device_fields_from_environment

    fixture = json.loads((FIXTURES / 'ua-high-entropy-synthetic.json').read_text(encoding='utf-8'))
    build_fixture = json.loads((FIXTURES / 'build-id-synthetic.json').read_text(encoding='utf-8'))
    assert build_fixture['string_matches'] == build_fixture['missing_matches'] == [True, True]
    assert len(fixture['40']['shape']['keys']) == 10
    assert all(all(item.values()) for item in fixture['40']['shape']['comparisons'])
    for scenario in ('41', '42'):
        assert fixture[scenario]['branch_matches'] is True and fixture[scenario]['branch_error'] is None
    env = {'user_agent': 'synthetic', 'platform': 'synthetic', 'language': 'x-test',
           'webdriver': False, 'cookies': True, 'pdf': True, 'touch': 0, 'cores': 2, 'memory': 4,
           'width': 800, 'height': 600, 'available_width': 800, 'available_height': 600,
           'color_depth': 24, 'timezone': 0, 'effective_type': None, 'do_not_track': None,
           'languages': [], 'plugins': [], 'vendor': '', 'renderer': '', 'canvas': '',
           'emoji_canvas': '', 'webgl': None, 'math': {}, 'ua_high': None,
           'media': {'audio': '', 'video': ''},
           'layout': [{'rects': {}, 'first': [0] * 8} for _ in range(3)], 'fonts': '', 'audio256': [0] * 256}
    assert '70' not in device_fields_from_environment(env)
    env['ua_high'] = {'architecture': 'synthetic', 'mobile': False}
    assert json.loads(device_fields_from_environment(env)['70']) == env['ua_high']
    assert '73' not in device_fields_from_environment(env)
    url = 'https://example.invalid/device?test=1#fragment'
    assert device_fields_from_environment(env, page_url=url)['73'] == url
    with pytest.raises(ValueError, match='page URL'):
        device_fields_from_environment(env, page_url=123)
    assert '74' not in device_fields_from_environment(env)
    assert device_fields_from_environment(env, page_charset='synthetic-charset-a')['74'] == 'synthetic-charset-a'
    assert device_fields_from_environment(env, page_charset='synthetic-charset-b')['74'] == 'synthetic-charset-b'
    with pytest.raises(ValueError, match='page charset'):
        device_fields_from_environment(env, page_charset=123)
    ua_cases = json.loads((FIXTURES / 'browser-identity-synthetic.json').read_text(encoding='utf-8'))['cases']
    for case in ua_cases:
        env['user_agent'] = case['user_agent']
        for cores in (7, 13):
            env['cores'] = cores
            architecture = '' if case['fields']['17'] == 'Safari' else 'amd64'
            assert device_fields_from_environment(env)['16'] == f'{architecture}:{cores}'
    env['speech'] = None
    assert device_fields_from_environment(env)['4007'] == ''
    for build_id, expected in [('synthetic_build_a', 'synthetic_build_a'),
                               ('synthetic_build_b', 'synthetic_build_b'), ('', ''), (None, '')]:
        env['build_id'] = build_id
        assert device_fields_from_environment(env)['55'] == expected


def test_media_capabilities_match_original_synthetic_cases():
    fixture = json.loads((FIXTURES / 'media-synthetic.json').read_text(encoding='utf-8'))
    for value in fixture.values():
        assert value['matches'] == {'11': True, '12': True} and value['error'] is None
        assert len(value['calls']) == 29
    assert fixture['45']['values'] == {'11': '', '12': ''}
    assert all('webm' in item for item in fixture['44']['values'].values())


def test_layout_fingerprint_matches_original():
    from tdid_dom import layout_fingerprint, layout_measurement_expression

    fixture = json.loads((FIXTURES / 'dom-drawing-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['python_replay_matches'] and fixture['hash_and_values_match']
    assert 'getClientRects' in layout_measurement_expression(fixture)
    sample = json.loads((FIXTURES / 'layout-fingerprint-synthetic.json').read_text(encoding='utf-8'))
    assert layout_fingerprint(sample['groups']) == sample['result']
    with pytest.raises(ValueError):
        layout_fingerprint([])


def test_font_detection_matches_original_and_synthetic_branches():
    from tdid_fonts import font_detection_expression

    fixture = json.loads((FIXTURES / 'font-candidates-synthetic.json').read_text(encoding='utf-8'))
    assert len(fixture['candidates']) == 231
    assert fixture['replay_matches'] and fixture['invalid_css_candidate_handled']
    assert 'offsetWidth' in font_detection_expression()
    branches = json.loads((FIXTURES / 'font-branches-synthetic.json').read_text(encoding='utf-8'))
    assert set(branches) == {'46', '47'}
    assert all(item['matches'] is True and item['error'] is None for item in branches.values())


def test_math_fingerprint_matches_original_in_same_browser():
    formulas = json.loads((FIXTURES / 'math-formula-synthetic.json').read_text(encoding='utf-8'))
    inputs = json.loads((FIXTURES / 'math-inputs-synthetic.json').read_text(encoding='utf-8'))
    assert len(formulas) == 24 and all(formulas.values())
    assert inputs['same_after_environment_changes'] is True


def test_secondary_canvas_fields_match_original():
    fixture = json.loads((FIXTURES / 'canvas-emoji-drawing.json').read_text(encoding='utf-8'))
    assert fixture['python_replay_matches'] is True
    vectors = json.loads((FIXTURES / 'canvas-relations-synthetic.json').read_text(encoding='utf-8'))
    for vector in vectors:
        values = vector['values']
        assert values['7'] == values['58'] == values['77']


def test_webgl_format_matches_original_in_same_browser():
    fixture = json.loads((FIXTURES / 'webgl-format-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['extensions']['json'] and fixture['antialias']['yesno']
    assert fixture['anisotropy_matches']
    assert all(value['bracket_space'] for value in fixture['ranges'].values())
    assert len(fixture['precision']) == 36 and all(fixture['precision'].values())
    assert all(value['direct'] for key, value in fixture['general'].items()
               if key not in {'ALIASED_LINE_WIDTH_RANGE', 'ALIASED_POINT_SIZE_RANGE', 'MAX_VIEWPORT_DIMS'})


def test_webgl_unavailable_branches_match_original():
    fixture = json.loads((FIXTURES / 'webgl-failures.json').read_text(encoding='utf-8'))
    assert set(fixture) == {'34', '35', '36', '37'}
    for value in fixture.values():
        assert value['error'] is None
        assert value['matches'] == {'13': True, '14': True, '15': True}
    assert all(fixture['34']['fields']['fields'][key]['empty'] for key in ('13', '14', '15'))
    assert fixture['36']['fields']['anisotropy_present'] is True
    assert fixture['36']['fields']['anisotropy'] is None


def test_full_payload_assembly_and_encryption_matches_original():
    from tdid_codec import build_observed_payload, build_observed_registration_request

    vectors = json.loads((FIXTURES / 'request-full-synthetic.json').read_text(encoding='utf-8'))
    assert len(vectors) == 2
    sdk = sdk_sample()
    for vector in vectors:
        source = vector['payload']
        payload = build_observed_payload(timestamp_ms=source['timestamp'], sdk_info=source['sdkInfo'],
            device_obj=source['deviceObj'], product_info=source['productInfo'], client_info=source['clientInfo'],
            statistics_info=source['statisticsInfo'], extra_ids=source['extraIds'], flags=source['flags'],
            require_type=source['requireType'])
        assert safe_stringify_subset(payload) == vector['serialized']
        request = build_observed_registration_request(payload=payload, uuid_seed=vector['seed'],
                                                       channel=vector['channel'], sdk_path=sdk)
        assert request == {'req': vector['req']}


def test_registration_transport_sends_observed_json_to_injected_opener():
    from io import BytesIO
    from urllib.error import HTTPError
    from tdid_transport import REGISTRATION_URL, RegistrationResponse, submit_registration

    fixture = json.loads((FIXTURES / 'registration-transport-synthetic.json').read_text(encoding='utf-8'))
    assert fixture['headers'] == [{'name': 'content-type', 'value': 'application/json'}]
    assert fixture['with_credentials'] is False
    vector = json.loads((FIXTURES / 'request-full-synthetic.json').read_text(encoding='utf-8'))[0]
    request = {'req': vector['req']}

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"synthetic":true}'

    def opener(outgoing, *, timeout):
        assert outgoing.full_url == REGISTRATION_URL and outgoing.get_method() == 'POST'
        assert outgoing.get_header('Content-type') == 'application/json'
        assert json.loads(outgoing.data) == request and timeout == 5
        return Response()

    assert submit_registration(request, timeout=5, opener=opener) == RegistrationResponse(200, b'{"synthetic":true}')

    def http_error(outgoing, *, timeout):
        raise HTTPError(outgoing.full_url, 429, 'synthetic', {}, BytesIO(b'synthetic-error'))

    assert submit_registration(request, timeout=5, opener=http_error) == RegistrationResponse(429, b'synthetic-error')
    with pytest.raises(ValueError):
        submit_registration({'req': {}}, timeout=5, opener=opener)


def test_minimal_success_response_does_not_invent_a_ticket():
    import asyncio
    from tdid_contract import SyntheticHttpResponse, observed_empty_v2_success

    fixture = json.loads((FIXTURES / 'response-empty-success-synthetic.json').read_text(encoding='utf-8'))
    response = SyntheticHttpResponse(200, fixture['response'])
    expected = {'ret': 0, 'deviceToken': '', 'seq': 'synthetic-seq', 'err': ''}
    assert fixture['sdk_result']['ret'] == expected['ret']
    assert fixture['sdk_result']['deviceToken_length'] == 0
    assert observed_empty_v2_success(response, 'synthetic-seq') == expected
    for payload in ({'data': {'resp': {'ret': 0, 'token': 'synthetic'}}},
                    {'data': {'resp': {'ret': False}}}):
        with pytest.raises(IncompleteProtocolError):
            observed_empty_v2_success(SyntheticHttpResponse(200, payload), 'synthetic-seq')

    async def run():
        async def transport(): return response
        sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=transport)
        results = []
        sdk.init({'channel': 'synthetic'}, lambda _: None)
        sdk.get_device_token_v2(results.append)
        await sdk.wait_pending()
        assert results == [expected]

        async def limited(): return SyntheticHttpResponse(429, fixture['response'])
        sdk = ObservedSdk(seq_factory=lambda: 'synthetic-seq', transport=limited)
        results = []
        sdk.init({'channel': 'synthetic'}, lambda _: None)
        sdk.get_device_token_v2(results.append)
        await sdk.wait_pending()
        assert results[0]['ret'] == -100429
        assert results[0]['deviceToken'] == ''

    asyncio.run(run())


def test_registration_identity_uses_stored_seed_for_field_and_encryption():
    from tdid_registration import prepare_observed_registration

    evidence = json.loads((FIXTURES / 'device-id-link.json').read_text(encoding='utf-8'))
    assert all(case['equals_seed'] and case['seed_available'] for case in evidence.values())
    assert evidence['valid']['equals_supplied'] and evidence['invalid']['equals_supplied']
    assert not evidence['blank']['equals_supplied']
    vector = json.loads((FIXTURES / 'request-full-synthetic.json').read_text(encoding='utf-8'))[1]
    source = vector['payload']
    storage = {observed_uuid_storage_key(vector['channel']): vector['seed']}
    kwargs = dict(channel=vector['channel'], storage=storage, random_value=lambda: 0.5,
                  timestamp_ms=vector['ts'], sdk_path=sdk_sample(), device_fields=source['deviceObj'],
                  sdk_info=source['sdkInfo'], product_info=source['productInfo'],
                  client_info=source['clientInfo'], statistics_info=source['statisticsInfo'],
                  extra_ids=source['extraIds'], flags=source['flags'], require_type=source['requireType'])
    # The synthetic original request deliberately uses a different device ID; replace it for this linkage check.
    kwargs['device_fields'] = {k: v for k, v in source['deviceObj'].items() if k != '1'}
    prepared = prepare_observed_registration(**kwargs)
    assert prepared.payload['deviceObj']['1'] == vector['seed']
    assert prepared.request == build_observed_request(payload=safe_stringify_subset(prepared.payload),
        uuid_seed=vector['seed'], timestamp_ms=vector['ts'], channel=vector['channel'], sdk_path=kwargs['sdk_path'])
    assert vector['seed'] not in repr(prepared)
    kwargs['storage'] = {}
    kwargs['random_value'] = lambda: 0.1
    created = prepare_observed_registration(**kwargs)
    kwargs['random_value'] = lambda: 0.9
    repeated = prepare_observed_registration(**kwargs)
    assert created.payload['deviceObj']['1'] == '11111111111141118111111111111111'
    assert repeated.payload['deviceObj']['1'] == created.payload['deviceObj']['1']
    kwargs['device_fields'] = {'1': 'different'}
    with pytest.raises(ValueError, match='does not match'):
        prepare_observed_registration(**kwargs)


def test_audio_graph_matches_original_in_same_browser():
    from tdid_audio import offline_audio_expression

    fixture = json.loads((FIXTURES / 'audio-operations.json').read_text(encoding='utf-8'))
    assert fixture['replay_error'] is None and fixture['replay_matches'] == [True, True]
    assert [v['args'] for v in fixture['operations'] if v['kind'] == 'construct'] == [
        [1, 256, 44100], [1, 44100, 44100]]
    assert 'createDynamicsCompressor' in offline_audio_expression()


def test_audio_collection_uses_local_browser():
    from tdid_audio import collect_audio_buffers

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local audio test')
    first, second = collect_audio_buffers(browser)
    assert len(first) == 256 and len(second) == 44100


def test_audio_sample_string_matches_v8_synthetic_float32(tmp_path):
    from tdid_audio import observed_audio_sample_string

    fixture = json.loads((FIXTURES / 'audio-operations.json').read_text(encoding='utf-8'))
    assert fixture['joined_matches_buffers'] == [False, True]
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable for synthetic V8 comparison')
    result = tmp_path / 'audio-floats.json'
    subprocess.run([node, str(ROOT / 'audio-float-oracle.js'), str(result)], check=True)
    rows = json.loads(result.read_text(encoding='utf-8'))
    assert len(rows) > 11000
    samples = [struct.unpack('<f', struct.pack('<I', row['bits']))[0] for row in rows]
    assert observed_audio_sample_string(samples) == ''.join(row['result'] for row in rows)
    with pytest.raises(ValueError):
        observed_audio_sample_string([float('nan')])


def test_long_audio_hash_matches_observed_original():
    import hashlib
    from tdid_audio import observed_long_audio_sha1

    evidence = json.loads((FIXTURES / 'audio-long-digest-synthetic.json').read_text(encoding='utf-8'))
    for case in evidence['cases']:
        assert case['original_matches_sha1'] is True
        value = case['sample']
        expected = hashlib.sha1((str(value) * 44100).encode('ascii')).hexdigest()
        assert observed_long_audio_sha1([value] * 44100) == expected
    with pytest.raises(ValueError, match='44100'):
        observed_long_audio_sha1([0.125])


def test_audio256_fingerprint_matches_original_and_v8(tmp_path):
    from tdid_audio import observed_audio256_fingerprint

    fixture = json.loads((FIXTURES / 'audio256-synthetic.json').read_text(encoding='utf-8'))
    for case in ('49', '50'):
        vector = fixture[case]
        assert vector['slots'] == ['4008']
        assert observed_audio256_fingerprint([vector['sample']] * 256) == vector['result']
    assert fixture['real_browser']['candidate_matches'] and fixture['real_browser']['replay_matches']
    assert fixture['real_browser']['slots'] == ['4008']
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable for synthetic V8 comparison')
    path = tmp_path / 'audio256.json'
    subprocess.run([node, str(ROOT / 'audio256-oracle.js'), str(path)], check=True)
    vectors = json.loads(path.read_text(encoding='utf-8'))
    assert len(vectors) == 128
    for vector in vectors:
        assert observed_audio256_fingerprint(vector['samples']) == vector['result']
    with pytest.raises(ValueError):
        observed_audio256_fingerprint([])


def test_browser_expression_stops_after_real_timeout():
    from tdid_canvas import run_browser_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local browser test')
    with pytest.raises(TimeoutError):
        run_browser_expression(browser, 'new Promise(() => {})', timeout=2)


def test_heap_field_synthetic_original_comparisons():
    from tdid_heap import observed_heap_field

    cases = [
        ({'status': 1, 'values': [123456789, 23456789, 345678901]}, [1, 123456789, 23456789, 345678901]),
        ({'status': 1, 'values': [987654321, 87654321, 1987654321]}, [1, 987654321, 87654321, 1987654321]),
        ({'status': 1, 'values': [1000.9, 200.1, 9999.99]}, [1, 1000, 200, 9999]),
        ({'status': 1, 'values': [0, 0, 0]}, [1, 0, 0, 0]),
        ({'status': 0, 'values': []}, [0, 0, 0, 0]),
        ({'status': -1, 'values': []}, [-1, 0, 0, 0]),
    ]
    for environment, expected in cases:
        assert json.loads(observed_heap_field(environment)) == dict(zip(('1', '2', '3', '4'), expected))
    for invalid in ({'status': 1, 'values': [True, 1, 2]}, {'status': 1, 'values': [float('nan'), 1, 2]},
                    {'status': 0, 'values': [1]}, {'status': 2, 'values': []}):
        with pytest.raises(ValueError):
            observed_heap_field(invalid)


def test_heap_environment_browser_synthetic_cases():
    from tdid_canvas import run_browser_expression
    from tdid_heap import heap_environment_expression, observed_heap_field

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for local heap collection')
    expression = """(()=>{const out=[]; const collect=()=>""" + heap_environment_expression() + """;
      for (const value of [null, {}, {totalJSHeapSize:1000.9,usedJSHeapSize:200.1,jsHeapSizeLimit:9999.99},
          {totalJSHeapSize:'123',usedJSHeapSize:12.2,jsHeapSizeLimit:500},
          {totalJSHeapSize:NaN,usedJSHeapSize:1,jsHeapSizeLimit:2}]) {
        Object.defineProperty(performance,'memory',{configurable:true,value}); out.push(collect());
      }
      Object.defineProperty(performance,'memory',{configurable:true,get(){throw Error('synthetic')}});
      out.push(collect()); return JSON.stringify(out);})()"""
    values = json.loads(run_browser_expression(browser, expression))
    actual = [json.loads(observed_heap_field(value)) for value in values]
    assert actual == [dict(zip(('1', '2', '3', '4'), row)) for row in
                      ([-1, 0, 0, 0], [0, 0, 0, 0], [1, 1000, 200, 9999],
                       [-1, 0, 0, 0], [-1, 0, 0, 0], [-1, 0, 0, 0])]


def test_webgl_extensions_field_original_synthetic_vectors():
    from tdid_webgl_extensions import observed_webgl_extensions_field

    cases = [
        ({'one': ['SYN_B', 'SYN_A'], 'two': ['SYN_Z', 'SYN_X', 'SYN_Y']},
         [2, -1264271426, -579914902, 3, -543569529, -2947493]),
        ({'one': ['SYN_C', 'SYN_A', 'SYN_C'], 'two': ['SYN_Y', 'SYN_X']},
         [3, -1993247078, 1910030489, 2, -619568671, 1013998042]),
        ({'one': [], 'two': []}, [0, 0, 0, 0, 0, 0]),
    ]
    for env, expected in cases:
        assert json.loads(observed_webgl_extensions_field(env)) == dict(zip(map(str, range(6)), expected))
    with pytest.raises(ValueError):
        observed_webgl_extensions_field({'one': ['非ASCII'], 'two': []})


def test_webgl_extensions_collection_failure_and_empty():
    from tdid_canvas import run_browser_expression
    from tdid_webgl_extensions import webgl_extensions_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for WebGL collection')
    read = webgl_extensions_expression()
    expression = """(()=>{const get=HTMLCanvasElement.prototype.getContext;
      HTMLCanvasElement.prototype.getContext=()=>null; const missing=""" + read + """;
      HTMLCanvasElement.prototype.getContext=()=>({getSupportedExtensions(){throw Error('synthetic')}});
      const failed=""" + read + """; HTMLCanvasElement.prototype.getContext=get;
      return JSON.stringify({missing,failed});})()"""
    result = json.loads(run_browser_expression(browser, expression))
    assert result == {'missing': {'one': [], 'two': []}, 'failed': None}


def test_uuid_seed_field_is_supplied_and_validated():
    """Field 1 is the stored seed: emitted only when supplied, and validated."""
    from tdid_codec import generate_observed_uuid, load_or_create_observed_uuid
    from tdid_device import device_fields_from_environment

    environment = {'user_agent': 'synthetic', 'platform': 'synthetic', 'language': 'x-test',
                   'webdriver': False, 'cookies': True, 'pdf': True, 'touch': 0, 'cores': 2, 'memory': 4,
                   'width': 800, 'height': 600, 'available_width': 800, 'available_height': 600,
                   'color_depth': 24, 'timezone': 0, 'effective_type': None, 'do_not_track': None,
                   'languages': [], 'plugins': [], 'vendor': '', 'renderer': '', 'canvas': '',
                   'emoji_canvas': '', 'webgl': None, 'math': {}, 'ua_high': None,
                   'media': {'audio': '', 'video': ''},
                   'layout': [{'rects': {}, 'first': [0] * 8} for _ in range(3)], 'fonts': '',
                   'audio256': [0] * 256}
    seed = '0123456789abcdef0123456789abcdef'
    assert device_fields_from_environment(environment).get('1') is None
    assert device_fields_from_environment(environment, uuid_seed=seed)['1'] == seed
    for bad in ('', 'XYZ', seed.upper(), seed[:-1]):
        with pytest.raises(ValueError):
            device_fields_from_environment(environment, uuid_seed=bad)

    # The generator and the storage path agree on the same seed.
    storage = {}
    created = load_or_create_observed_uuid(storage, '109171', lambda: 0.5)
    assert created == generate_observed_uuid(lambda: 0.5)
    assert load_or_create_observed_uuid(storage, '109171', lambda: 0.1) == created


def test_console_methods_match_observed_field97():
    """Field 97 is the browser's own console method list, in insertion order."""
    from tdid_canvas import run_browser_expression
    from tdid_device import console_methods_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for console method test')
    actual = run_browser_expression(browser, console_methods_expression(), timeout=25)
    expected = ('debug,error,info,log,warn,dir,dirxml,table,trace,group,groupCollapsed,groupEnd,'
                'clear,count,countReset,assert,profile,profileEnd,time,timeLog,timeEnd,timeStamp,'
                'context,createTask,memory')
    assert actual == expected
    assert run_browser_expression(browser, 'Object.keys(console).length', timeout=25) == '25'


def test_hook_probe_matches_observed_field96_parts():
    """Field 96's src and prop are environment-independent; only stk has the origin."""
    from tdid_canvas import run_browser_expression
    from tdid_device import observed_hook_field
    from tdid_hooks import hook_probe_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for hook probe test')
    actual = json.loads(run_browser_expression(browser, 'JSON.stringify((' + hook_probe_expression() + '))', timeout=25))
    assert actual['src'] == 'function getImageData() { [native code] }'
    assert actual['prop'] == 'TypeError: Object.prototype.__defineGetter__: Expecting function'
    assert actual['stk'].startswith(actual['prop'] + ',')
    assert '\n' not in actual['stk'] and ' at getImageData.__defineGetter__ (<anonymous>)' in actual['stk']
    assert list(json.loads(observed_hook_field(actual))) == ['src', 'stk', 'prop']
    with pytest.raises(ValueError):
        observed_hook_field({'src': actual['src'], 'prop': actual['prop']})
    with pytest.raises(ValueError):
        observed_hook_field({**actual, 'stk': ''})


def test_vendor_prefix_and_pixel_ratio_match_observed_fields():
    """Fields 46/61 track window.chrome; field 49 is the device pixel ratio."""
    from tdid_canvas import run_browser_expression
    from tdid_device import pixel_ratio_expression, vendor_prefix_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for vendor prefix test')
    prefix = json.loads(run_browser_expression(browser, 'JSON.stringify((' + vendor_prefix_expression() + '))', timeout=25))
    assert prefix['prefix'] == 'webkit-chrome-'
    assert prefix['chrome_present'] == 'true'
    # A falsy window.chrome empties the prefix but leaves presence true.
    falsy = json.loads(run_browser_expression(
        browser, "JSON.stringify((()=>{window.chrome=0;return (" + vendor_prefix_expression() + ")})())", timeout=25))
    assert falsy['prefix'] == 'webkit--' and falsy['chrome_present'] == 'true'
    ratio = run_browser_expression(browser, pixel_ratio_expression(), timeout=25)
    assert ratio == run_browser_expression(browser, 'String(window.devicePixelRatio)', timeout=25)


def test_browser_vendor_flags_synthetic_original_vectors():
    from tdid_canvas import run_browser_expression
    from tdid_device import browser_vendor_flags_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for browser capability test')
    read = browser_vendor_flags_expression()
    script = """(()=>{const flags=[];const keys=[[window,'chrome'],[navigator,'webkitPersistentStorage'],
      [window,'mozInnerScreenX'],[navigator,'mozGetUserMedia'],[window,'safari']];
      for(let i=-1;i<5;i++){for(const [o,k] of keys)delete o[k];
        for(const j of [0,1,3,4])Object.defineProperty(keys[j][0],keys[j][1],{configurable:true,value:undefined});
        if(i>=0)Object.defineProperty(keys[i][0],keys[i][1],{configurable:true,value:i===2?0:{}});
        flags.push(""" + read + """);}return JSON.stringify(flags)})()"""
    actual = json.loads(run_browser_expression(browser, script))
    fixture = json.loads((FIXTURES / 'browser-vendor-flags-synthetic.json').read_text(encoding='utf-8'))
    assert actual == [fixture['baseline'], *fixture['individual_enabled'].values()]


def test_environment_vendor_property_groups_original_synthetic_vectors():
    from tdid_environment_checks import observed_vendor_property_groups

    fixture = json.loads((FIXTURES / 'environment-checks-synthetic.json').read_text(encoding='utf-8'))
    for case in fixture['cases']:
        assert observed_vendor_property_groups(case['input']) == case['output']
    assert observed_vendor_property_groups([]) == {'5': [], '6': [], '7': []}
    with pytest.raises(ValueError):
        observed_vendor_property_groups(['moz', None])


def test_iframe_property_collection_matches_browser_and_removes_frame():
    from tdid_canvas import run_browser_expression
    from tdid_environment_checks import iframe_vendor_property_names_expression, observed_vendor_property_groups

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for iframe test')
    read = iframe_vendor_property_names_expression()
    script = """(()=>{const before=document.querySelectorAll('iframe').length;const names=""" + read + """;
      const after=document.querySelectorAll('iframe').length;return JSON.stringify({names,before,after,
      expected:{'5':names.filter(x=>/moz/i.test(x)),'6':names.filter(x=>/webkit/i.test(x)),
      '7':names.filter(x=>/apple/i.test(x))}})})()"""
    result = json.loads(run_browser_expression(browser, script))
    assert result['before'] == result['after']
    assert observed_vendor_property_groups(result['names']) == result['expected']


def test_iframe_environment_collects_and_cleans_up():
    from tdid_canvas import run_browser_expression
    from tdid_environment_checks import iframe_environment_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for iframe environment collection')
    read = iframe_environment_expression()
    script = """(()=>{const before=document.querySelectorAll('iframe').length;const x=""" + read + """;
      return JSON.stringify({clean:before===document.querySelectorAll('iframe').length,
      valid:typeof x.rawUa==='string'&&typeof x.rawPlatform==='string'&&
      typeof x.canvasFunction==='string'&&Array.isArray(x.names)&&[0,1].includes(x.uaOwn)})})()"""
    result = json.loads(run_browser_expression(browser, script))
    assert result['clean'] and result['valid']


def test_environment_checks_field_serializes_synthetic_inputs():
    from tdid_environment_checks import observed_environment_checks_field

    env = {'rawUa': 'SYN_UA', 'uaOwn': 1, 'rawPlatform': 'SYN_PLATFORM',
           'canvasFunction': 'SYN_CANVAS', 'names': ['SYN_mOz', 'SYN_WEBKIT', 'SYN_apple'],
           'ncCw': 1, 'ncCwNull': 0, 'ncAppendNew': 1, 'ncAppendExt': 0, 'debug': 1}
    assert json.loads(observed_environment_checks_field(env)) == {
        '1': 'SYN_UA', '2': 1, '3': 'SYN_PLATFORM', '4': 'SYN_CANVAS',
        '5': ['SYN_mOz'], '6': ['SYN_WEBKIT'], '7': ['SYN_apple'],
        '8': 1, '9': 0, '10': 1, '11': 0, '12': 1}
    with pytest.raises(ValueError):
        observed_environment_checks_field({**env, 'debug': True})


def test_iframe_method_and_debug_checks_original_synthetic_vectors():
    from tdid_canvas import run_browser_expression
    from tdid_environment_checks import iframe_method_checks_expression, console_debug_check_expression

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for iframe method checks')
    checks = iframe_method_checks_expression()
    debug = console_debug_check_expression()
    script = """(()=>{const frame=document.createElement('iframe');document.body.appendChild(frame);
      const w=frame.contentWindow, proto=HTMLIFrameElement.prototype, d=Object.getOwnPropertyDescriptor(proto,'contentWindow'),
      node=Node.prototype, a=Object.getOwnPropertyDescriptor(node,'appendChild'), out={getters:[],methods:[],debug:[]};
      const check=()=>""" + checks + """;
      try{for(const kind of ['native','null','object','undefined','false','error','typeerror','missing']){
        if(kind==='native')Object.defineProperty(proto,'contentWindow',d);
        if(kind==='null')Object.defineProperty(proto,'contentWindow',{configurable:true,get(){return null}});
        if(kind==='object')Object.defineProperty(proto,'contentWindow',{configurable:true,get(){return {}}});
        if(kind==='undefined')Object.defineProperty(proto,'contentWindow',{configurable:true,get(){return undefined}});
        if(kind==='false')Object.defineProperty(proto,'contentWindow',{configurable:true,get(){return false}});
        if(kind==='error')Object.defineProperty(proto,'contentWindow',{configurable:true,get(){throw Error()}});
        if(kind==='typeerror')Object.defineProperty(proto,'contentWindow',{configurable:true,get(){throw TypeError()}});
        if(kind==='missing')delete proto.contentWindow; const v=check();out.getters.push([v.ncCw,v.ncCwNull]);}
        Object.defineProperty(proto,'contentWindow',d);
        for(const f of [a.value,function appendChild(){},()=>{},new Proxy(a.value,{}),a.value.bind(null)]){
          Object.defineProperty(node,'appendChild',{...a,value:f});const v=check();
          out.methods.push([v.ncAppendNew,v.ncAppendExt]);}
      }finally{Object.defineProperty(proto,'contentWindow',d);Object.defineProperty(node,'appendChild',a);frame.remove()}
      const debugCheck=(w)=>""" + debug + """;
      for(const x of [{console:{debug:console.debug}},{console:{debug:function debug(){}}},
        {console:{debug:new Proxy(console.debug,{})}},{console:{debug:console.debug.bind(console)}},{}])
        out.debug.push(debugCheck(x));return JSON.stringify(out)})()"""
    result = json.loads(run_browser_expression(browser, script))
    assert result['getters'] == [[1,1],[0,1],[0,0],[0,0],[0,0],[0,0],[1,0],[0,0]]
    assert result['methods'] == [[1,1],[0,0],[0,1],[0,1],[0,1]]
    assert result['debug'] == [0,1,0,0,1]


def test_error_fingerprint_serialization_and_utf16_length():
    from tdid_error_fingerprint import observed_error_fingerprint_field

    environment = {'lengths': [-1, 2, 0, 1, 2, 3, 4, 5],
                   'messages': ['', '😀', '', 'a', 'ab', 'abc', 'abcd', 'abcde']}
    result = json.loads(observed_error_fingerprint_field(environment))
    assert result == {'1': 1, '2': environment['lengths'], '3': environment['messages']}
    with pytest.raises(ValueError):
        observed_error_fingerprint_field({**environment, 'lengths': [-1] * 8})


def test_error_fingerprint_browser_success_and_throw_branches():
    from tdid_canvas import run_browser_expression
    from tdid_error_fingerprint import error_fingerprint_expression, observed_error_fingerprint_field

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for JavaScript error probes')
    expression = error_fingerprint_expression()
    script = """(()=>{const orig=Number.prototype.toFixed,out=[];try{
      Number.prototype.toFixed=function(){return 'SYN_OK'};out.push(""" + expression + """);
      Number.prototype.toFixed=function(){throw Error('SYN_ERROR')};out.push(""" + expression + """);
      }finally{Number.prototype.toFixed=orig}return JSON.stringify(out)})()"""
    environments = json.loads(run_browser_expression(browser, script))
    results = [json.loads(observed_error_fingerprint_field(e)) for e in environments]
    assert results[0]['2'][0] == -1 and results[0]['3'][0] == ''
    assert results[1]['2'][0] == 9 and results[1]['3'][0] == 'SYN_ERROR'
    assert results[0]['2'][1:] == results[1]['2'][1:]
    assert results[0]['3'][1:] == results[1]['3'][1:]


def test_webgl_pixel_comparison_original_synthetic_vectors():
    from tdid_webgl_probe import expected_webgl_pixel, observed_webgl_pixel_counts

    assert observed_webgl_pixel_counts([[0] * 256 for _ in range(4)]) == {'3': [64,64,64,64], '4': [64,64,64,64]}
    assert observed_webgl_pixel_counts([[255] * 256 for _ in range(4)]) == {'3': [64,64,64,48], '4': [0,0,0,0]}
    assert observed_webgl_pixel_counts([[0,0,0,255] * 64 for _ in range(4)])['4'] == [0,0,0,0]
    assert observed_webgl_pixel_counts([[255,255,255,0] * 64 for _ in range(4)])['4'] == [0,0,0,0]
    for extra, expected_count in ((0, 0), (1, 64)):
        frames=[]
        for test, tolerance in enumerate((2,3,3,1)):
            frame=[]
            for y in range(8):
                for x in range(8):
                    for value in expected_webgl_pixel(test,x,y):
                        delta=tolerance+extra
                        frame.append(value + (delta if value+delta <= 255 else -delta))
            frames.append(frame)
        assert observed_webgl_pixel_counts(frames) == {'3': [expected_count]*4, '4': [0]*4}
    with pytest.raises(ValueError):
        observed_webgl_pixel_counts([[0] * 255 for _ in range(4)])


def test_webgl_render_probe_local_browser():
    from tdid_canvas import run_browser_expression
    from tdid_webgl_probe import webgl_render_environment_expression, observed_webgl_pixel_counts

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for WebGL rendering')
    result = json.loads(run_browser_expression(browser, 'JSON.stringify(' + webgl_render_environment_expression() + ')'))
    if result is None:
        pytest.skip('WebGL unavailable for rendering')
    counts = observed_webgl_pixel_counts(result['frames'])
    assert len(counts['3']) == len(counts['4']) == 4
    assert all(0 <= n <= 64 for n in counts['3'] + counts['4'])
    assert type(result['precision']) is int and result['precision'] >= 0


def test_dom4030_measurement_matches_original_synthetic_cases():
    from tdid_dom4030 import observed_dom4030_result

    first = {'lineRects':2, 'floatLeftRatio':130/300, 'floatWidthRatio':190/300,
             'tableRatio':250/300, 'flexCssWidth':50, 'flexOffsetWidth':50,
             'scrollClientHeight':40, 'scrollOffsetHeight':50}
    second = {'lineRects':1, 'floatLeftRatio':90/300, 'floatWidthRatio':200/300,
              'tableRatio':120/200, 'flexCssWidth':40, 'flexOffsetWidth':40,
              'scrollClientHeight':50, 'scrollOffsetHeight':50}
    assert observed_dom4030_result(first) == {'7':19,'8':[2,0.43,0.63,0.83,50,50,40,50]}
    assert observed_dom4030_result(second) == {'7':7,'8':[1,0.3,0.67,0.6,40,40,50,50]}
    base = {'lineRects':3, 'floatLeftRatio':0.4, 'floatWidthRatio':0.6, 'tableRatio':5/6,
            'flexCssWidth':50, 'flexOffsetWidth':50, 'scrollClientHeight':50, 'scrollOffsetHeight':50}
    assert observed_dom4030_result(base)['7'] == 0
    assert observed_dom4030_result({**base,'lineRects':2})['7'] == 1
    assert observed_dom4030_result({**base,'floatLeftRatio':124/300})['7'] == 2
    assert observed_dom4030_result({**base,'tableRatio':247/300})['7'] == 4
    assert observed_dom4030_result({**base,'flexOffsetWidth':52})['7'] == 8
    assert observed_dom4030_result({**base,'scrollClientHeight':48})['7'] == 16


def test_dom4030_replay_in_local_browser():
    from tdid_canvas import run_browser_expression
    from tdid_dom4030 import dom4030_measurement_expression, observed_dom4030_result

    browser = Path(r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    if not browser.is_file():
        pytest.skip('Chrome unavailable for DOM measurement')
    expression = dom4030_measurement_expression()
    script = """(()=>{const before=document.querySelectorAll('iframe').length;const v=""" + expression + """;
      return JSON.stringify({v,clean:before===document.querySelectorAll('iframe').length})})()"""
    result = json.loads(run_browser_expression(browser, script))
    assert result['clean']
    output = observed_dom4030_result(result['v'])
    assert 0 <= output['7'] < 32 and len(output['8']) == 8
