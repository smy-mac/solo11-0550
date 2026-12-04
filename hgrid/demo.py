"""Run the shipped synthetic scenarios through the same service as the CLI."""
from pathlib import Path

from .contracts import read_json


def demo(store):
    store.init()
    cases = read_json(Path(__file__).resolve().parent.parent / 'fixtures' / 'demo.json')
    reports = {}
    for case in cases:
        seed = case['seed']
        store.seed(seed)
        entry = 'step' if seed['mode'] == 'joint' else seed['mode']
        reports[seed['scene']] = [store.execute(entry, request) for request in case['requests']]
    return dict(status='DEMO_COMPLETE', cases=reports)
