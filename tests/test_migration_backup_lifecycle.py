import importlib.util
import json
import pathlib
import sys
import shutil
import types
from types import SimpleNamespace
from unittest import mock

import pytest

MODULE = pathlib.Path(__file__).resolve().parents[1] / 'scripts' / 'fleet_to_claude.py'
spec = importlib.util.spec_from_file_location('fleet_to_claude_lifecycle', MODULE)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def setup_finalize(tmp_path, monkeypatch):
    bundle = tmp_path / 'bundle'
    cutover = bundle / 'cutover'
    cutover.mkdir(parents=True)
    parent = tmp_path / 'private'
    parent.mkdir(mode=0o700)
    monkeypatch.setattr(migration, 'BACKUP_PARENT', parent, raising=False)
    private = parent / 'migration-test'
    private.mkdir(mode=0o700)
    backup = private / 'workspace'
    backup.mkdir()
    (backup / 'dirty').write_text('recoverable')
    entry = {'name': 'test', 'uuid': 'id', 'provider': 'claude', 'desired': 'parked'}
    for name, value in {'engagement-proof.json': {'passed': True, 'uuid': 'id', 'remote_url': 'https://claude.ai/code/session_abc'}, 'jobs-before.json': [],
                        'source-before.json': {'name': 'test', 'uuid': 'source-id', 'provider': 'codex', 'desired': 'parked'}, 'armed-before.json': {},
                        'published-row.json': entry}.items():
        (cutover / name).write_text(json.dumps(value))
    promotion = cutover / 'promotion'
    promotion.mkdir()
    (promotion / 'promotion.json').write_text(json.dumps({'source': {'name': 'test', 'uuid': 'source-id', 'provider': 'codex'}, 'target': entry, 'registry': str(tmp_path / 'registry.json')}))
    (bundle / 'candidate.json').write_text(json.dumps({'uuid': 'id', 'provider': 'claude', 'source_provenance': {'session_id': 'source-id'}}))
    runtime = tmp_path / 'runtime'
    (runtime / 'overwatch').mkdir(parents=True)
    (runtime / 'overwatch' / 'armed.json').write_text('{}')
    jobs = tmp_path / 'jobs.json'
    jobs.write_text('{"jobs": []}')
    monkeypatch.setattr(migration, 'RT', runtime)
    monkeypatch.setattr(migration, 'JOBS', jobs)
    monkeypatch.setitem(sys.modules, 'fleet_reg', types.SimpleNamespace(REG=str(tmp_path / 'registry.json'), load=lambda: {'sessions': [entry]}))
    monkeypatch.setitem(sys.modules, 'fleet_overwatch', types.SimpleNamespace())
    # Receipt identifies the exact backup created by prepare, not a similarly named folder.
    st = backup.stat()
    (bundle / 'workspace-backup.json').write_text(json.dumps({'directory': private.name, 'directory_device': private.stat().st_dev, 'directory_inode': private.stat().st_ino, 'device': st.st_dev, 'inode': st.st_ino, 'bundle_device': bundle.stat().st_dev, 'bundle_inode': bundle.stat().st_ino, 'source_uuid': 'source-id', 'candidate_uuid': 'id'}))
    return SimpleNamespace(name='test', bundle=str(bundle), focus_note=''), backup, cutover


def test_successful_finalize_removes_owned_backup(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    migration.finalize(args)
    assert (cutover / 'COMPLETE.json').is_file()
    assert not backup.exists()


def test_swapped_receipt_does_not_delete_other_transaction(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path / 'one', monkeypatch)
    registry = sys.modules['fleet_reg']
    other_args, other_backup, _ = setup_finalize(tmp_path / 'two', monkeypatch)
    monkeypatch.setattr(migration, 'BACKUP_PARENT', other_backup.parent.parent)
    monkeypatch.setitem(sys.modules, 'fleet_reg', registry)
    (pathlib.Path(args.bundle) / 'workspace-backup.json').write_bytes(
        (pathlib.Path(other_args.bundle) / 'workspace-backup.json').read_bytes())
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (other_backup / 'dirty').exists()


def test_cleanup_restart_after_quarantine(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    real = migration.os.rename
    def interrupted(*a, **kw):
        real(*a, **kw)
        raise OSError('crash after rename')
    with monkeypatch.context() as m:
        m.setattr(migration.os, 'rename', interrupted)
        with pytest.raises(SystemExit):
            migration.finalize(args)
    assert (cutover / 'COMPLETE.json').is_file()
    migration.finalize(args)
    assert not backup.parent.exists()
    migration.finalize(args)


def test_cleanup_restart_after_partial_deletion(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    (backup / 'nested').mkdir()
    (backup / 'nested' / 'file').write_text('x')
    def interrupted(fd):
        migration.os.unlink('dirty', dir_fd=fd)
        raise OSError('interrupted')
    with monkeypatch.context() as m:
        m.setattr(migration, '_empty_fd', interrupted)
        with pytest.raises(SystemExit):
            migration.finalize(args)
    assert (cutover / 'COMPLETE.json').exists()
    migration.finalize(args)
    assert not backup.parent.exists()


def test_cleanup_does_not_follow_symlink(tmp_path, monkeypatch):
    args, backup, _ = setup_finalize(tmp_path, monkeypatch)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep').write_text('safe')
    (backup / 'link').symlink_to(outside, target_is_directory=True)
    migration.finalize(args)
    assert (outside / 'keep').read_text() == 'safe'


def test_failure_to_sync_completion_preserves_backup(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    real = migration.os.fsync
    count = [0]
    def fail_directory(fd):
        count[0] += 1
        if count[0] == 2:
            raise OSError('fsync failed')
        real(fd)
    with monkeypatch.context() as m:
        m.setattr(migration.os, 'fsync', fail_directory)
        with pytest.raises(OSError):
            migration.finalize(args)
    assert (backup / 'dirty').exists()
    assert (cutover / 'COMPLETE.json').exists()
    migration.finalize(args)
    assert not backup.parent.exists()


def test_failed_finalize_preserves_backup(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    (cutover / 'engagement-proof.json').write_text('{"passed": false}')
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup / 'dirty').read_text() == 'recoverable'


def test_unowned_backup_is_preserved(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    (pathlib.Path(args.bundle) / 'workspace-backup.json').unlink()
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup / 'dirty').read_text() == 'recoverable'


def test_foreign_proof_refuses_finalize_before_side_effects(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    (cutover / 'engagement-proof.json').write_text(json.dumps({'passed': True, 'uuid': 'foreign'}))
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup / 'dirty').read_text() == 'recoverable'
    assert not (cutover / 'COMPLETE.json').exists()


def test_backup_substitution_is_never_deleted(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    backup.rename(backup.parent / 'saved-backup')
    backup.mkdir()
    (backup / 'unrelated').write_text('must survive')
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup.parent / 'saved-backup' / 'dirty').exists()
    assert (backup / 'unrelated').exists()
    assert not (cutover / 'COMPLETE.json').exists()


def test_private_directory_substitution_is_never_deleted(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    private = backup.parent
    private.rename(private.parent / 'saved')
    private.mkdir(mode=0o700)
    (private / 'workspace').mkdir()
    (private / 'workspace' / 'unrelated').write_text('must survive')
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (private.parent / 'saved' / 'workspace' / 'dirty').exists()
    assert (private / 'workspace' / 'unrelated').exists()
    assert not (cutover / 'COMPLETE.json').exists()


def test_substitution_during_quarantine_is_detected(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    real_rename = migration.os.rename
    def swap_then_rename(src, dst, **kwargs):
        real_rename(backup, backup.parent / 'saved-backup')
        backup.mkdir()
        (backup / 'unrelated').write_text('must survive')
        return real_rename(src, dst, **kwargs)
    monkeypatch.setattr(migration.os, 'rename', swap_then_rename)
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup.parent / 'saved-backup' / 'dirty').exists()
    assert (backup.parent / 'quarantine' / 'unrelated').exists()
    assert (cutover / 'COMPLETE.json').exists()


def test_insecure_private_directory_refuses_cleanup(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    backup.parent.chmod(0o755)
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup / 'dirty').exists()
    assert not (cutover / 'COMPLETE.json').exists()


@pytest.mark.parametrize('filename,key,value', [
    ('source-before.json', 'uuid', 'foreign'),
    ('source-before.json', 'name', 'foreign'),
    ('published-row.json', 'uuid', 'foreign'),
    ('promotion/promotion.json', 'registry', '/foreign/registry'),
    ('candidate.json', 'uuid', 'foreign'),
])
def test_mismatched_bundle_identity_refuses_finalize(tmp_path, monkeypatch, filename, key, value):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    path = (pathlib.Path(args.bundle) if filename == 'candidate.json' else cutover) / filename
    record = json.loads(path.read_text())
    record[key] = value
    path.write_text(json.dumps(record))
    with pytest.raises(SystemExit):
        migration.finalize(args)
    assert (backup / 'dirty').exists()
    assert not (cutover / 'COMPLETE.json').exists()
