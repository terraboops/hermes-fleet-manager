import json
import sys
import types
from types import SimpleNamespace

import pytest
from tests.test_migration_backup_lifecycle import migration, setup_finalize


def test_failed_engagement_invalidates_stale_proof(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    transcript = tmp_path / 'transcript'
    transcript.write_text('')
    entry = {'name': 'test', 'short': 't', 'uuid': 'id', 'provider': 'claude', 'cwd': str(tmp_path)}
    monkeypatch.setitem(sys.modules, 'fleet_reg', types.SimpleNamespace(load=lambda: {'sessions': [entry]}, transcript_path=lambda e: transcript))
    monkeypatch.setitem(sys.modules, 'fleet_input', types.SimpleNamespace(read_input=lambda name: {'box_found': False}))
    def dispatch(cmd):
        marker = json.loads((cutover / 'engagement-dispatch.json').read_text())['marker']
        calls = [{'type': 'tool_use', 'id': str(i), 'name': n, 'input': v} for i, (n, v) in enumerate([('Bash', {'command': 'pwd'}), ('Bash', {'command': 'git status --short'}), ('Read', {})])]
        rows = [{'type': 'assistant', 'sessionId': 'id', 'cwd': str(tmp_path), 'message': {'content': calls}},
                {'type': 'user', 'sessionId': 'id', 'cwd': str(tmp_path), 'message': {'content': [{'type': 'tool_result', 'tool_use_id': str(i)} for i in range(3)]}},
                {'type': 'assistant', 'sessionId': 'id', 'cwd': str(tmp_path), 'message': {'stop_reason': 'end_turn', 'content': marker}}]
        transcript.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        return ''
    monkeypatch.setattr(migration, '_cmd', dispatch)
    args.timeout = 1
    with pytest.raises(SystemExit, match='composer not clear'):
        migration.engage(args)
    assert not (cutover / 'engagement-proof.json').exists()
    assert (backup / 'dirty').exists()


def test_finalize_retry_after_resuming_overwatch(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    job = {'id': 'watch', 'name': 'test-overwatch', 'enabled': True, 'state': 'scheduled', 'prompt': 'old'}
    unrelated = {'id': 'other', 'name': 'other', 'enabled': True, 'state': 'scheduled', 'prompt': 'leave alone'}
    (cutover / 'jobs-before.json').write_text(json.dumps([job]))
    armed = {'test': {'name': 'test-overwatch'}}
    (cutover / 'armed-before.json').write_text(json.dumps(armed))
    (migration.RT / 'overwatch' / 'armed.json').write_text(json.dumps(armed))
    current = dict(job, enabled=False, state='paused')
    def save():
        migration.JOBS.write_text(json.dumps({'jobs': [current, unrelated]}))
    save()
    def refresh(name, focus):
        if current['enabled']:
            raise ValueError('refresh requires exactly one paused job')
        current['prompt'] = 'refreshed'
        save()
        return 'watch'
    monkeypatch.setitem(sys.modules, 'fleet_overwatch', types.SimpleNamespace(refresh_paused=refresh))
    def command(cmd):
        assert cmd == ['hermes', 'cron', 'resume', 'watch']
        current.update(enabled=True, state='scheduled')
        save()
        return ''
    monkeypatch.setattr(migration, '_cmd', command)
    real_save = migration._durable_save
    def interrupt(root, name, obj):
        if name == 'COMPLETE.json':
            raise OSError('interrupted after resume')
        return real_save(root, name, obj)
    with monkeypatch.context() as m:
        m.setattr(migration, '_durable_save', interrupt)
        with pytest.raises(OSError, match='interrupted'):
            migration.finalize(args)
    migration.finalize(args)
    assert (cutover / 'COMPLETE.json').exists()
    assert not backup.exists()
    assert json.loads(migration.JOBS.read_text())['jobs'][1] == unrelated
