"""The managed blocks in this machine's global instruction files, filled with the assignments being installed."""
import os
from pathlib import Path

from .. import globalblocks as gb
from ..bundle import PolicyError, digest
from ..catalogs import claude_dir

def path_for(host, home=None):
    if host=='claude': return claude_dir(home)/'CLAUDE.md'
    env=os.environ.get('CODEX_HOME') if home is None else None
    return (Path(env) if env else (Path(home) if home is not None else Path.home())/'.codex')/'AGENTS.md'

def _hash(raw): return None if raw is None else digest(raw)

def _target(host, path, before, after, changes=0, blocks=()):
    return {'host':host, 'target':str(path), 'before':before, 'after':after, 'before_sha256':_hash(before), 'after_sha256':_hash(after), 'changes':changes, 'blocks':list(blocks)}

def public(t): return {k:v for k, v in t.items() if k not in ('before', 'after')}

def _current(path):
    return gb._read_target(path) if os.path.lexists(path) else None

def _render(host, path, raw, config):
    cfg=dict(gb.load_config(), routing=config)
    present={r[0] for r in gb.scan(gb._decode(raw or b''), host, cfg)}
    plan=gb.plan_sync(raw or b'', path, host, cfg, selected=gb.selected_blocks(host, cfg, 'orca' in present), insert=True)
    return _target(host, path, raw, plan['new_raw'], plan['body']['changes'], [{'name':b['name'], 'action':b['action']} for b in plan['body']['blocks']])

def plan(config, home=None):
    """(targets, problems) for every tool this machine assigned and has a settings folder for."""
    targets, problems=[], []
    for host in gb.HOSTS:
        path=path_for(host, home)
        if host not in config['hosts'] or not path.parent.is_dir(): continue
        try: targets.append(_render(host, path, _current(path), config))
        except PolicyError as e: problems.append('guidance %s (%s): %s'%(host, path, e))
    return targets, problems

def undo(record, saved, config, home=None):
    """The target that takes one file back. Untouched since: the saved bytes. Edited around the blocks: only the blocks go back."""
    path=path_for(record['host'], home)
    if str(path)!=record['target']: raise PolicyError('guidance_target_moved')
    raw=_current(path)
    if _hash(raw)==record['after_sha256']: return _target(record['host'], path, raw, saved, 1)
    if raw is None or config is None: raise PolicyError('guidance_modified_after_apply: %s'%path)
    return _render(record['host'], path, raw, config)

def inverse(t): return _target(t['host'], t['target'], t['after'], t['before'], t['changes'])

def write(t):
    path=Path(t['target'])
    if _hash(_current(path))!=t['before_sha256']: raise PolicyError('target_changed')
    if t['after'] is None: path.unlink(); return
    if t['before'] is None:
        fd=os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, 'wb') as f: f.write(t['after']); f.flush(); os.fsync(f.fileno())
    else: gb._write_atomic(path, t['after'], t['before_sha256'], os.stat(path).st_mode & 0o777)
    if _current(path)!=t['after']: raise PolicyError('post_write_verification_failed')
