"""Offline worktree, helpers, steering, approval and landing exercise."""
from contextlib import nullcontext
from pathlib import Path
import sys, tempfile
from . import checkpoint, config, runtime, store

HELPER = r"""#!/usr/bin/env python3
import os
from pathlib import Path
report = Path(os.environ['RELAY_FINAL_FILE'])
if Path(__file__).stem == 'tests-glm':
    Path('test_calc.py').write_text('from calc import add\n\ndef test_add():\n    assert add(2,3) == 5\n')
    report.write_text('Added test_calc.py')
else:
    report.write_text('Audited calc.py: ' + Path('calc.py').read_text())
print('{"type":"turn.completed"}')
"""

def run_demo(keep=False):
    opts = dict(prefix='agent_relay_demo_', dir=str(config.temp_dir()))
    with nullcontext(tempfile.mkdtemp(**opts)) if keep else tempfile.TemporaryDirectory(**opts) as folder:
        base = Path(folder)
        repo, trees = base / 'sample_repo', base / 'trees'
        repo.mkdir()
        for args in [('init', '-q', '-b', 'main'), ('config', 'user.name', 'Demo'), ('config', 'user.email', 'demo@example.com')]:
            checkpoint.git(repo, *args)
        (repo / 'calc.py').write_text('def add(a,b): return a-b\n')
        checkpoint.git(repo, 'add', 'calc.py')
        checkpoint.git(repo, 'commit', '-qm', 'initial buggy calc')
        print('[1/7] Initialize worktree with approval gate', flush=True)
        run = store.init_run(root=base / 'runs', wt_root=trees, repo=repo, worktree=True, min_free_gib=0,
                             brief='Fix calc.add with helper tests', worker='codex', reviewer='deepseek', runtime_config=None,
                             participants=dict(worker=dict(provider='generic', model='mock-worker'), reviewer=dict(provider='manual')),
                             helper_policy='worktree', verify_policy='ask', verify_timeout=30,
                             verify_cmd=f'{sys.executable} -c "import calc; assert calc.add(2,3)==5"')
        calc = Path(store.load(run)['workspace']['worktree_path']) / 'calc.py'
        print('[2/7] Launch audit and isolated test author', flush=True)
        modes = {'audit-ds': 'inherit', 'tests-glm': 'worktree'}
        for name, mode in modes.items():
            script = base / f'{name}.py'
            script.write_text(HELPER)
            script.chmod(0o700)
            runtime.helper_add(run, name=name, provider_name='generic', workspace_mode=mode,
                               cmd_override=str(script), brief=name, wt_root=trees)
        helpers = runtime.helper_wait(run, list(modes), timeout=30)
        assert all(h['status'] == 'completed' for h in helpers.values()), helpers
        with store.edit(run) as st:
            checkpoint.land_helper_patch(st, st['helpers']['tests-glm'])
        print('[3/7] Queue steering')
        note = store.steer_add(run, 'Document add()')['steering']
        print('[4/7] Submit first checkpoint')
        calc.write_text('def add(a,b): return a+b\n')
        store.post_event(run, actor='worker', at=1, kind='READY_FOR_REVIEW', body='Fixed add and added tests')
        print('[5/7] Revise and resubmit with docstring')
        store.post_event(run, actor='reviewer', at=2, kind='REVISE', body='Add docstring')
        calc.write_text('def add(a,b):\n    """Return the sum."""\n    return a+b\n')
        with store.edit(run) as st:
            store.inject_steering(st, store.pending_steering(st), 'demo-worker', 3)
        result = store.post_event(run, actor='worker', at=3, kind='READY_FOR_REVIEW', body='Documented add',
                                  steer_dispositions=[dict(id=note['id'], disposition='adopted', evidence='calc.add docstring')])
        print('[6/7] Approve and verify the revised checkpoint')
        vid = store.load(run)['verifications'][-1]['verify_id']
        store.verify_approve(run, vid, expected_sha=result['event']['checkpoint_sha'])
        check = runtime.run_verification(run, vid)
        assert check['outcome'] == 'pass', check
        store.post_event(run, actor='reviewer', at=4, kind='ACCEPT', body='Verified')
        print('[7/7] Land and clean')
        with store.edit(run) as st:
            landed = checkpoint.land(run, st, commit_msg='Fix calc.add and add tests', do_clean=True)
        assert landed['committed'] and landed['cleaned']
        print('DEMO PASSED', landed['commit_sha'])
        return dict(ok=True, run=str(run), repo=str(repo), landed=landed, kept=keep)
