import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def read(spec, folder):
    result = subprocess.run(
        [sys.executable, '-B', '-m', 'asian_fee_audit.cli', 'run-spec', '--spec', str(spec),
         '--state-dir', str(folder), '--reset', '--full'],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def run():
    base = ROOT / 'scenarios' / 'usual_valid.json'
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        data = read(base, root / 'control')
        assert data['summary']['final_payoff'] == '4', 'Control: normal valuation is wrong'
        spec = json.loads(base.read_text())
        spec['events'].append(dict(
            spec['events'][-1], event_id='old-quote-arrives-later', value='107',
            source_time='2026-12-04T09:45:00+08:00', received_at='2026-12-04T10:01:10+08:00',
            note='Synthetic older quote arrives late',
        ))
        spec['point_in_time_queries'].append(dict(name='after_late', as_of='2026-12-04T10:03:00+08:00'))
        sample = root / 'case.json'
        sample.write_text(json.dumps(spec))
        data = read(sample, root / 'case')
        before, after = [r['snapshot'] for r in data['point_in_time'][-2:]]
        assert (before['prices']['L2'], before['payoff']) == ('108', '4')
        print('Control: the current synthetic source is 108 and the calculated payoff is 4.', flush=True)
        got = after['prices']['L2'], after['payoff']
        assert got == ('108', '4'), f'G1_TIMELINE: delayed older quote changed a valid value: {got}'


if __name__ == '__main__':
    run()
