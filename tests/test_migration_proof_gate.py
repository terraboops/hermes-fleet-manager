import json
import pytest
from tests.test_migration_backup_lifecycle import migration, setup_finalize


def test_legacy_proof_without_remote_control_cannot_finalize(tmp_path, monkeypatch):
    args, backup, cutover = setup_finalize(tmp_path, monkeypatch)
    (cutover / 'engagement-proof.json').write_text(json.dumps({'passed': True, 'uuid': 'id'}))
    with pytest.raises(SystemExit, match='identity/proof'):
        migration.finalize(args)
    assert (backup / 'dirty').exists()
    assert not (cutover / 'COMPLETE.json').exists()
