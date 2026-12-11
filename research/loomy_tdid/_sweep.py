"""Throwaway: attribute every device field to the sentinel cases that move it."""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent
results = json.loads((ROOT / 'case-snapshots.json').read_text(encoding='utf8'))
IGNORE = {'1', '73', '96', '4019'}
keys = sorted({k for snap in results.values() for k in snap}, key=int)
print(f'cases: {len(results)}  fields: {len(keys)}\n')
for key in keys:
    values = {case: snap[key] for case, snap in results.items() if key in snap}
    if len(set(values.values())) <= 1:
        continue
    if key in IGNORE:
        print(f'field {key}: (ignored, run-dependent)')
        continue
    # group cases by value
    groups = {}
    for case, value in values.items():
        groups.setdefault(value, []).append(case)
    print(f'field {key}:')
    for value, cases in groups.items():
        shown = value if len(str(value)) <= 70 else str(value)[:67] + '...'
        print(f'   {shown!r:>76}  <- cases {",".join(sorted(cases, key=int))}')
