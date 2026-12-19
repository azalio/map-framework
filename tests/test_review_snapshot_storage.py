import json

import pytest

from tests.test_review_trusted_policy import runner


def test_legacy_snapshot_compaction(tmp_path):
    path = tmp_path / 'review-verdict-ledger.json'
    target = {'head': 'abc', 'context_files': [f'path/{i}' for i in range(5000)],
              'trusted_policy': {'files': [{'content': 'guide' * 1000}]}}
    check = {'before': target, 'after': target}
    receipt = {'target': target, 'sha256': 'abc', 'extra': {'target': {'context_files': []}}}
    row = {'target': target, 'receipts': {'default:monitor': receipt}}
    ledger = {'schema_version': 'review_verdict_ledger.v1',
              'convergence': {'rounds': [{'round_id': str(i), **row} for i in range(12)]},
              'execution_checks': {'suite': check}, 'execution_check_history': [check] * 98,
              'code_approval': {'target': target}}
    path.write_text(json.dumps(ledger))
    original_size = path.stat().st_size
    loaded = runner._read_review_ledger(tmp_path)
    runner._write_json_file(path, loaded)
    stored = json.loads(path.read_bytes())['convergence']['rounds'][0]
    witness = stored['receipts']['default:monitor']
    assert 'context_files' not in witness['target']
    assert witness['target'] == stored['target'] and witness['extra'] == receipt['extra']
    assert path.stat().st_size < original_size / 100
    assert loaded == ledger == runner._read_review_ledger(tmp_path)
    blob, = tmp_path.glob('review-snapshot-*.json')
    saved = blob.stat().st_mtime_ns
    runner._write_json_file(path, runner._read_review_ledger(tmp_path))
    assert blob.stat().st_mtime_ns == saved
    blob.write_bytes(b'{}')
    with pytest.raises(ValueError):
        runner._read_review_ledger(tmp_path)
    with pytest.raises(ValueError):
        runner._write_json_file(path, ledger)
    assert blob.read_bytes() == b'{}'
    blob.unlink()
    blob.symlink_to(path)
    with pytest.raises((OSError, ValueError)):
        runner._read_review_ledger(tmp_path)
