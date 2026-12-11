#!/usr/bin/env python3
"""Move ONE registered Codex session back to Claude Code, keeping its context.

Stages (each writes receipts into --bundle; run from the fleet runtime dir):

  prepare   snapshot source + clone the project tree, launch a read-only Claude
            candidate on a fresh native UUID, wait for the mechanical gate
  cutover   pause the session's jobs, park + close source and candidate, promote the
            candidate under the stable name with the operational launch args, resume
  engage    one post-cutover native tools/context check, then /rc
  finalize  refresh the paused overwatch prompt in place, resume the jobs, read back

Never edits sources it did not park; never marks a session `up` unless it was up
before. Wraps claude_handoff.py and fleet_reg.promote; adds only the glue between them.
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import tempfile
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
RT = pathlib.Path(os.path.expanduser('~/.hermes/scripts/cc-watch'))
for p in (str(RT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
BACKUP_PARENT = pathlib.Path(os.path.expanduser('~/.hermes'))
JOBS = pathlib.Path(os.path.expanduser('~/.hermes/cron/jobs.json'))
FOCUS_START = 'ALREADY DECIDED - do NOT re-ask these:\n'
FOCUS_END = '\nEACH RUN:'


def extract_focus(prompt):
    """The standing focus block of a rendered overwatch prompt ('' when absent)."""
    if FOCUS_START not in prompt:
        return ''
    return prompt.split(FOCUS_START, 1)[1].split(FOCUS_END, 1)[0].strip()


def _cmd(args, cwd=None):
    p = subprocess.run(args, cwd=cwd or RT, text=True, capture_output=True)
    if p.returncode:
        raise RuntimeError('%s failed: %s %s' % (args, p.stdout, p.stderr))
    return p.stdout


def _entry(fleet_reg, name):
    rows = [e for e in fleet_reg.load()['sessions'] if e.get('name') == name]
    if len(rows) != 1:
        raise SystemExit('name must match exactly one registry row')
    return rows[0]


def _save(root, name, obj):
    (root / name).write_text(json.dumps(obj, indent=2, default=str))


def _durable_save(root, name, obj):
    fd, tmp = tempfile.mkstemp(prefix='.complete-', dir=root)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, root / name)
        d = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _jobs_for(entry):
    jobs = json.loads(JOBS.read_text())['jobs']
    return [j for j in jobs if entry['name'] in json.dumps(j) or (entry.get('uuid') and entry['uuid'] in json.dumps(j))]


def _live(name):
    return subprocess.run(['tmux', 'has-session', '-t', '=' + name], capture_output=True).returncode == 0


def _private_fd(path, expected=None, dir_fd=None):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path, flags, dir_fd=dir_fd)
    st = os.fstat(fd)
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o700
            or (expected is not None and (st.st_dev, st.st_ino) != expected)):
        os.close(fd)
        raise ValueError('private directory ownership, mode, or identity mismatch')
    return fd


def _backup_receipt(bundle):
    receipt = json.loads((bundle / 'workspace-backup.json').read_text())
    name = receipt['directory']
    if not isinstance(name, str) or not name.startswith('migration-') or pathlib.Path(name).name != name:
        raise ValueError('invalid backup directory')
    st = bundle.stat()
    candidate = json.loads((bundle / 'candidate.json').read_text())
    if (receipt['bundle_device'], receipt['bundle_inode']) != (st.st_dev, st.st_ino) or receipt['candidate_uuid'] != candidate['uuid'] or receipt['source_uuid'] != candidate['source_provenance']['session_id']:
        raise ValueError('backup transaction identity mismatch')
    return receipt


def _backup_path(bundle):
    receipt = _backup_receipt(bundle)
    return BACKUP_PARENT / receipt['directory'] / 'workspace'


def _empty_fd(fd):
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                if not os.path.samestat(st, os.fstat(child)):
                    raise ValueError('directory changed during cleanup')
                _empty_fd(child)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


def _remove_backup(bundle, preflight=False):
    # All rename and deletion operations are relative to held, private directory fds.
    # A substituted migration directory or workspace is never removed.
    try:
        r = _backup_receipt(bundle)
        parent = _private_fd(BACKUP_PARENT)
        try:
            try:
                private = _private_fd(r['directory'], (r['directory_device'], r['directory_inode']), parent)
            except FileNotFoundError:
                if preflight:
                    raise
                return
            try:
                try:
                    before = os.stat('workspace', dir_fd=private, follow_symlinks=False)
                    name = 'workspace'
                except FileNotFoundError:
                    try:
                        before = os.stat('quarantine', dir_fd=private, follow_symlinks=False)
                        name = 'quarantine'
                    except FileNotFoundError:
                        if preflight:
                            raise
                        before = None
                if before is None:
                    pass
                elif (not stat.S_ISDIR(before.st_mode) or before.st_uid != os.getuid()
                        or (before.st_dev, before.st_ino) != (r['device'], r['inode'])):
                    raise ValueError('workspace backup identity mismatch')
                elif preflight:
                    if name != 'workspace':
                        raise ValueError('backup already quarantined')
                    return
                elif name == 'workspace':
                    try:
                        os.stat('quarantine', dir_fd=private, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ValueError('quarantine already exists')
                    os.rename('workspace', 'quarantine', src_dir_fd=private, dst_dir_fd=private)
                if before is not None:
                    fd = os.open('quarantine', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=private)
                    try:
                        moved = os.fstat(fd)
                        if (moved.st_dev, moved.st_ino) != (r['device'], r['inode']):
                            raise ValueError('quarantined backup identity mismatch')
                        _empty_fd(fd)
                    finally:
                        os.close(fd)
                    os.rmdir('quarantine', dir_fd=private)
            finally:
                os.close(private)
            os.rmdir(r['directory'], dir_fd=parent)
        finally:
            os.close(parent)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit('workspace backup cleanup refused or failed: ' + str(exc)) from exc


def prepare(a):
    import fleet_reg
    import claude_handoff
    src = _entry(fleet_reg, a.name)
    if src.get('provider') != 'codex':
        raise SystemExit('source is not a Codex session')
    bundle = pathlib.Path(a.bundle).expanduser()
    cwd = pathlib.Path(src['cwd'])
    state = _cmd(['python3', 'fleet_state.py', a.name])
    if not state.startswith(('IDLE', 'NEEDS-INPUT')):
        raise SystemExit('source not quiescent: ' + state.strip())
    record = claude_handoff.prepare(fleet_reg.transcript_path(src), src['uuid'], bundle,
                                    pathlib.Path(a.instruction_file).read_text())
    plan = claude_handoff.plan_candidate(record, src, a.candidate_name, a.model, cwd / a.document,
                                         json.loads(pathlib.Path(a.facts_file).read_text()), str(fleet_reg.REG))
    git = subprocess.run(['git', '-C', str(cwd), 'status', '--porcelain', '-z'], capture_output=True)
    (bundle / 'git-before.bin').write_bytes(git.stdout)
    if (bundle / 'workspace-backup.json').exists():
        raise SystemExit('workspace backup receipt already exists')
    parent_fd = _private_fd(BACKUP_PARENT)
    try:
        private = pathlib.Path(tempfile.mkdtemp(prefix='migration-', dir=BACKUP_PARENT))
        private_stat = private.lstat()
    finally:
        os.close(parent_fd)
    backup = private / 'workspace'
    subprocess.run(['cp', '-cR', str(cwd), str(backup)], check=True)
    backup_stat = backup.lstat()
    _save(bundle, 'workspace-backup.json', {'directory': private.name,
          'directory_device': private_stat.st_dev, 'directory_inode': private_stat.st_ino,
          'device': backup_stat.st_dev, 'inode': backup_stat.st_ino,
          'bundle_device': bundle.stat().st_dev, 'bundle_inode': bundle.stat().st_ino,
          'source_uuid': src['uuid'], 'candidate_uuid': plan['target']['uuid']})
    checks = []
    for item in git.stdout.split(b'\0'):
        if not item:
            continue
        rel = os.fsdecode(item[3:])
        p, q = cwd / rel, backup / rel
        if p.is_file():
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            if hashlib.sha256(q.read_bytes()).hexdigest() != h:
                raise SystemExit('backup differs from tree: ' + rel)
            checks.append({'path': rel, 'sha256': h})
    _save(bundle, 'workspace-checks.json', checks)
    print(json.dumps(claude_handoff.launch_candidate(plan)), flush=True)
    name = plan['target']['name']
    end = time.monotonic() + 30
    while time.monotonic() < end:
        pane = _cmd(['tmux', 'capture-pane', '-p', '-t', '=' + name + ':'])
        if 'Quick safety check:' in pane and str(cwd) in pane and '❯ No, exit' in pane and 'Yes, I trust this folder' in pane:
            _cmd(['tmux', 'send-keys', '-t', '=' + name + ':', 'Down'])
            if '❯ Yes, I trust this folder' not in _cmd(['tmux', 'capture-pane', '-p', '-t', '=' + name + ':']):
                raise SystemExit('trust menu not on the expected option')
            _cmd(['tmux', 'send-keys', '-t', '=' + name + ':', 'Enter'])
            break
        try:
            claude_handoff.native_path(plan)
            break
        except ValueError:
            time.sleep(.5)
    print(json.dumps(claude_handoff.wait_candidate(plan, timeout=a.timeout), indent=2), flush=True)


def cutover(a):
    import fleet_reg
    import fleet_harness
    import fleet_input
    src = _entry(fleet_reg, a.name)
    bundle = pathlib.Path(a.bundle).expanduser()
    T = bundle / 'cutover'
    T.mkdir(mode=0o700, exist_ok=False)
    target = json.loads((bundle / 'candidate.json').read_text())
    _save(T, 'source-before.json', src)
    jobs = _jobs_for(src)
    _save(T, 'jobs-before.json', jobs)
    _save(T, 'armed-before.json', json.loads((RT / 'overwatch/armed.json').read_text()))
    for j in jobs:
        if j.get('enabled'):
            _cmd(['hermes', 'cron', 'pause', j['id']])
    state = _cmd(['python3', 'fleet_state.py', a.name])
    if not state.startswith(('IDLE', 'NEEDS-INPUT')) and src.get('desired') != 'parked':
        raise SystemExit('source not quiescent: ' + state.strip())
    _save(T, 'source-state.json', {'state': state})
    cwd = pathlib.Path(src['cwd'])
    backup = _backup_path(bundle)
    git = subprocess.run(['git', '-C', str(cwd), 'status', '--porcelain', '-z'], capture_output=True)
    checks = []
    for item in git.stdout.split(b'\0'):
        if not item:
            continue
        rel = os.fsdecode(item[3:])
        p = cwd / rel
        if p.is_file():
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            if backup.exists() and (backup / rel).is_file() and hashlib.sha256((backup / rel).read_bytes()).hexdigest() != h:
                raise SystemExit('dirty file changed since the backup: ' + rel + '; take a new backup first')
            checks.append({'path': rel, 'sha256': h})
    _save(T, 'dirty-verified.json', checks)
    _cmd(['python3', 'fleet_boot.py', 'park', src['name']])
    if _live(src['name']):
        _cmd(['tmux', 'kill-session', '-t', '=' + src['name']])
    if _live(target['name']):
        _cmd(['tmux', 'kill-session', '-t', '=' + target['name']])
    p = pathlib.Path(target['source_provenance']['transcript'])
    old = (bundle / 'source-transcript.jsonl').read_bytes()
    now = p.read_bytes()
    if not now.startswith(old):
        raise SystemExit('source transcript rewrote history; reconcile first')
    (T / 'source-delta.jsonl').write_bytes(now[len(old):])
    _save(T, 'source-hashes.json', {'old': hashlib.sha256(old).hexdigest(),
                                    'final': hashlib.sha256(now).hexdigest(), 'delta_bytes': len(now) - len(old)})
    import fleet_autonomy
    args = json.loads(pathlib.Path(a.args_file).read_text())
    try:
        fleet_autonomy.check_unowned_restrictions(src, args, a.allow_restricted)
    except ValueError as exc:
        raise SystemExit(str(exc))
    target['args'] = fleet_autonomy.carry_over(src, args)
    _save(T, 'autonomy-carry.json', {'args_file': args, 'carried': fleet_autonomy.auto_mode_allow(target['args']),
                                     'final_args': target['args']})
    if src.get('auto_mode_allow'):
        target['auto_mode_allow'] = src['auto_mode_allow']
    _save(T, 'operational-candidate.json', target)
    entry = fleet_reg.promote(src['name'], target, src['uuid'], str(T / 'promotion'))
    _save(T, 'published-row.json', entry)
    launch = fleet_harness.shell_line(entry, resume=entry['uuid'])
    _cmd(['tmux', 'new-session', '-d', '-s', src['name'], '-c', src['cwd'], launch])
    deadline = time.monotonic() + 90
    seen = []
    inp = {}
    while time.monotonic() < deadline:
        inp = fleet_input.read_input(src['name'])
        if inp.get('menu'):
            _save(T, 'startup-blocker.json', inp)
            raise SystemExit('startup menu; preserved, never auto-answered: ' + json.dumps(inp))
        if inp.get('box_found') and inp.get('empty'):
            seen.append(inp)
            if len(seen) >= 2:
                break
        time.sleep(1)
    if len(seen) < 2:
        raise SystemExit('no prompt-free composer: ' + json.dumps(inp))
    _save(T, 'prompt-free.json', seen)
    print(a.name, 'published and resumed', entry['uuid'], '(desired=parked until finalize)')


def engage(a):
    import fleet_reg
    import fleet_input
    T = pathlib.Path(a.bundle).expanduser() / 'cutover'
    for name in ('engagement-proof.json', 'rc-consumed-proof.json'):
        (T / name).unlink(missing_ok=True)
    d = os.open(T, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(d)
    finally:
        os.close(d)
    e = _entry(fleet_reg, a.name)
    if e.get('provider') != 'claude':
        raise SystemExit('entry is not on claude')
    T = pathlib.Path(a.bundle).expanduser() / 'cutover'
    marker = 'CUTOVER-TOOLS-' + e['short'] + '-' + datetime.datetime.now().strftime('%Y%m%d%H%M%S')
    p = pathlib.Path(fleet_reg.transcript_path(e))
    start = p.stat().st_size
    prompt = ('Migration-only harmless validation, NOT a work nudge. The provider move has completed; this is a '
              'native tools/context check. Run exactly pwd and git status --short using Bash (separate calls), then Read '
              'one existing task-relevant local file and state one specific finding from it. Do not edit, install, run '
              'models, use the network or answer pending decisions. End the final response with the exact line ' + marker)
    f = T / 'engagement-prompt.txt'
    f.write_text(prompt)
    _save(T, 'engagement-dispatch.json', {'offset': start, 'marker': marker})
    print(_cmd(['bash', 'fleet_dispatch.sh', e['name'], str(f), '60']), flush=True)
    deadline = time.monotonic() + a.timeout
    while True:
        rows = [json.loads(x) for x in p.read_bytes()[start:].splitlines() if x.strip()]
        seg = [r for r in rows if r.get('type') in ('user', 'assistant')]
        finals = [r for r in seg if r['type'] == 'assistant' and r.get('message', {}).get('stop_reason') == 'end_turn'
                  and marker in json.dumps(r['message']['content'])]
        if finals:
            break
        if time.monotonic() > deadline:
            raise SystemExit('no final reply; inspect the transcript, never redispatch')
        time.sleep(1)
    calls = {b['id']: b for r in seg if r['type'] == 'assistant' and isinstance(r['message'].get('content'), list)
             for b in r['message']['content'] if b.get('type') == 'tool_use'}
    ok = {b['tool_use_id'] for r in seg if r['type'] == 'user' and isinstance(r['message'].get('content'), list)
          for b in r['message']['content'] if b.get('type') == 'tool_result' and not b.get('is_error')}
    good = [calls[k] for k in calls.keys() & ok]
    need = [any(x['name'] == 'Bash' and x['input'].get('command') == c for x in good) for c in ('pwd', 'git status --short')]
    if not all(need) or not any(x['name'] == 'Read' for x in good):
        raise SystemExit('tool gate failed: ' + json.dumps([x['name'] for x in good]))
    if not all(r.get('sessionId') == e['uuid'] and r.get('cwd') == e['cwd'] for r in seg):
        raise SystemExit('identity/cwd mismatch in segment')
    print(json.dumps(finals[-1]['message']['content'])[:1500], flush=True)
    inp = fleet_input.read_input(e['name'])
    if not (inp.get('box_found') and inp.get('empty') and not inp.get('menu')):
        raise SystemExit('composer not clear for /rc: ' + json.dumps(inp))
    control = '/rc ' + e['short']
    _cmd(['tmux', 'send-keys', '-t', '=' + e['name'] + ':', '-l', control])
    end = time.monotonic() + 10
    while control not in json.dumps(fleet_input.read_input(e['name'])):
        if time.monotonic() > end:
            raise SystemExit('control composer not confirmed')
        time.sleep(.2)
    _cmd(['tmux', 'send-keys', '-t', '=' + e['name'] + ':', 'Enter'])
    end = time.monotonic() + 30
    while True:
        pane = _cmd(['tmux', 'capture-pane', '-p', '-t', '=' + e['name'] + ':'])
        urls = re.findall(r'https://claude.ai/code/session_[A-Za-z0-9]+', pane)
        if 'Remote Control' in pane and urls and 'Continue' in pane:
            break
        if time.monotonic() > end:
            raise SystemExit('RC not observed')
        time.sleep(.5)
    _save(T, 'rc-consumed-proof.json', {'uuid': e['uuid'], 'remote_url': urls[-1], 'browser_access': 'unverified'})
    _cmd(['tmux', 'send-keys', '-t', '=' + e['name'] + ':', 'Escape'])
    _durable_save(T, 'engagement-proof.json', {'passed': True, 'uuid': e['uuid'], 'final': finals[-1], 'tools': good, 'remote_url': urls[-1]})
    print('RC', urls[-1])


def finalize(a):
    import fleet_reg
    import fleet_overwatch
    e = _entry(fleet_reg, a.name)
    T = pathlib.Path(a.bundle).expanduser() / 'cutover'
    try:
        proof = json.loads((T / 'engagement-proof.json').read_text())
        source = json.loads((T / 'source-before.json').read_text())
        published = json.loads((T / 'published-row.json').read_text())
        candidate = json.loads((T.parent / 'candidate.json').read_text())
        promotion = json.loads((T / 'promotion' / 'promotion.json').read_text())
        src = promotion['source']
        target = promotion['target']
        source_id = source['uuid']
        target_id = e['uuid']
        valid = (isinstance(source_id, str) and bool(source_id)
                 and isinstance(target_id, str) and bool(target_id)
                 and source_id != target_id
                 and source['name'] == src['name'] == e['name'] == a.name
                 and source['uuid'] == src['uuid']
                 and source['provider'] == src['provider'] == 'codex'
                 and target['name'] == published['name'] == e['name']
                 and target['uuid'] == published['uuid'] == candidate['uuid'] == target_id
                 and target['provider'] == published['provider'] == candidate['provider'] == e['provider'] == 'claude'
                 and candidate['source_provenance']['session_id'] == source_id
                 and proof['passed'] is True and proof['uuid'] == target_id
                 and isinstance(proof['remote_url'], str)
                 and re.fullmatch(r'https://claude.ai/code/session_[A-Za-z0-9]+', proof['remote_url']) is not None
                 and os.path.realpath(promotion['registry']) == os.path.realpath(fleet_reg.REG))
        if not valid:
            raise ValueError('identity mismatch')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit('finalize identity/proof not established: ' + str(exc)) from exc
    complete = T / 'COMPLETE.json'
    try:
        receipt_hash = hashlib.sha256((T.parent / 'workspace-backup.json').read_bytes()).hexdigest()
        _backup_receipt(T.parent)
        if complete.exists():
            recorded = json.loads(complete.read_text())
            if (recorded['backup_receipt_sha256'] != receipt_hash or recorded['entry']['uuid'] != target_id
                    or recorded['source_uuid'] != source_id):
                raise ValueError('completion record mismatch')
            # A prior attempt may have failed after replace but before directory fsync.
            with complete.open('rb') as f:
                os.fsync(f.fileno())
            d = os.open(T, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(d)
            finally:
                os.close(d)
            _remove_backup(T.parent)
            print(a.name, 'COMPLETE', target_id, '(cleanup resumed)')
            return
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit('finalize backup transaction not established: ' + str(exc)) from exc
    _remove_backup(T.parent, preflight=True)
    old = json.loads((T / 'jobs-before.json').read_text())
    was_up = source.get('desired') == 'up'
    before = json.loads((T / 'armed-before.json').read_text())
    for j in old:
        if j.get('name', '').endswith('-overwatch'):
            focus = extract_focus(j['prompt']) + '\n' + (a.focus_note or '')
            focus = focus.strip()
            armed = json.loads((RT / 'overwatch/armed.json').read_text())
            if armed.get(e['name']) != before.get(e['name']) or not isinstance(armed.get(e['name']), dict) or armed[e['name']].get('name') != j['name']:
                raise SystemExit('overwatch ownership mismatch')
            rows = json.loads(JOBS.read_text())['jobs']
            matches = [x for x in rows if x.get('id') == j['id'] and x.get('name') == j['name']]
            if len(matches) != 1:
                raise SystemExit('overwatch job identity mismatch')
            current = matches[0]
            receipt_file = T / ('overwatch-refresh-' + hashlib.sha256(j['id'].encode()).hexdigest() + '.json')
            if receipt_file.exists():
                receipt = json.loads(receipt_file.read_text())
                if receipt != {'id': j['id'], 'focus': focus, 'prompt': current['prompt']}:
                    raise SystemExit('overwatch refresh receipt mismatch')
            else:
                if current.get('enabled') or current.get('state') != 'paused':
                    raise SystemExit('overwatch not paused and no refresh receipt')
                if fleet_overwatch.refresh_paused(e['name'], focus) != j['id']:
                    raise SystemExit('overwatch refresh job mismatch')
                current = next(x for x in json.loads(JOBS.read_text())['jobs'] if x['id'] == j['id'])
                _durable_save(T, receipt_file.name, {'id': j['id'], 'focus': focus, 'prompt': current['prompt']})
        current = next(x for x in json.loads(JOBS.read_text())['jobs'] if x['id'] == j['id'])
        if j.get('enabled') and not current.get('enabled'):
            _cmd(['hermes', 'cron', 'resume', j['id']])
    now = json.loads(JOBS.read_text())['jobs']
    after = [next(x for x in now if x['id'] == j['id']) for j in old]
    for j, b in zip(old, after):
        for k in ('id', 'enabled', 'state', 'schedule', 'context_from', 'deliver', 'origin', 'monitor_script'):
            if j.get(k) != b.get(k):
                raise SystemExit('job field changed: %s %s' % (j['id'], k))
        if j.get('name', '').endswith('-overwatch') and ('CODEX PROVIDER OVERRIDE' in b['prompt']):
            raise SystemExit('overwatch prompt still codex-shaped')
    armed = json.loads((RT / 'overwatch/armed.json').read_text())
    before = json.loads((T / 'armed-before.json').read_text())
    if armed.get(e['name']) != before.get(e['name']):
        raise SystemExit('armed entry changed')
    if was_up:
        _cmd(['python3', str(RT / 'fleet_boot.py'), 'up', e['name']])
    pub = _entry(fleet_reg, e['name'])
    if pub['provider'] != 'claude' or pub['uuid'] != e['uuid'] or pub['desired'] != ('up' if was_up else 'parked'):
        raise SystemExit('published row readback mismatch')
    _save(T, 'jobs-after.json', after)
    _durable_save(T, 'COMPLETE.json', {'at': datetime.datetime.now().astimezone().isoformat(), 'entry': pub,
                  'source_uuid': source_id, 'backup_receipt_sha256': receipt_hash,
                  'watch_ids': [j['id'] for j in after]})
    _remove_backup(T.parent)
    print(a.name, 'COMPLETE', pub['uuid'], 'desired=' + pub['desired'])
    print('Workspace backup removed after verification.')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='stage', required=True)
    for n in ('prepare', 'cutover', 'engage', 'finalize'):
        p = sub.add_parser(n)
        p.add_argument('name')
        p.add_argument('--bundle', required=True)
        p.add_argument('--timeout', type=float, default=180)
        if n == 'prepare':
            p.add_argument('--instruction-file', required=True)
            p.add_argument('--document', required=True, help='file inside the project, relative to its cwd')
            p.add_argument('--facts-file', required=True)
            p.add_argument('--candidate-name', required=True)
            p.add_argument('--model', default='opus')
        if n == 'cutover':
            p.add_argument('--args-file', required=True, help='JSON list: the operational claude launch args')
            p.add_argument('--allow-restricted', action='store_true',
                           help='permit --safe-mode/--restricted although the source had neither')
        if n == 'finalize':
            p.add_argument('--focus-note', default='')
    a = ap.parse_args(argv)
    globals()[a.stage](a)


if __name__ == '__main__':
    main()
