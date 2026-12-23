"""The managed blocks in this machine's global instruction files, filled with the assignments being installed."""
import os
from pathlib import Path
import secrets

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

def _regions(raw, host):
    text=gb._decode(raw or b'')
    return text, gb.scan(text, host, gb.load_config())

def _without_change(current, before, written, host):
    """`current` with the managed blocks taken back to `before`; everything a person wrote around them since `written` stays."""
    now, mine=_regions(current, host); old, theirs=_regions(before, host); new, ours=_regions(written, host)
    if [(r[0], gb._region(now, r[1], r[2])) for r in mine]!=[(r[0], gb._region(new, r[1], r[2])) for r in ours]: return None   # edited inside a block
    if [r[0] for r in theirs]==[r[0] for r in ours]:
        out=[]; pos=0
        for (_, s, e, _), (_, bs, be, _) in zip(mine, theirs): out+=[now[pos:s], gb._region(old, bs, be)]; pos=e
        return ''.join(out)+now[pos:]
    if len(theirs)>1 or not ours: return None
    # The blocks replaced one older block, or were added at the end of the file.
    kept=''.join(now[a[2]:b[1]] for a, b, x, y in zip(mine, mine[1:], ours, ours[1:]) if now[a[2]:b[1]]!=new[x[2]:y[1]])
    head, tail=now[:mine[0][1]], kept+now[mine[-1][2]:]
    if theirs: return head+gb._region(old, theirs[0][1], theirs[0][2])+tail
    gap=new[len(old):ours[0][1]]
    if gap and head.endswith(gap) and (not tail or head[:-len(gap)].endswith('\n')): head=head[:-len(gap)]
    return head+tail

def undo(record, saved, written, home=None):
    """The target that takes one file back. Untouched since: the saved bytes. Edited around the blocks: only the blocks go back."""
    path=path_for(record['host'], home)
    if str(path)!=record['target']: raise PolicyError('guidance_target_moved')
    raw=_current(path)
    if _hash(raw)==record['before_sha256']: return _target(record['host'], path, raw, raw)   # an interrupted apply never got here
    if _hash(raw)==record['after_sha256']: return _target(record['host'], path, raw, saved, 1)
    text=_without_change(raw, saved, written, record['host']) if raw is not None and written is not None else None
    if text is None: raise PolicyError('guidance_modified_after_apply: %s'%path)
    return _target(record['host'], path, raw, None if saved is None and not text.strip() else text.encode('utf-8'), 1)

def inverse(t): return _target(t['host'], t['target'], t['after'], t['before'], t['changes'])

def write(t):
    path=Path(t['target'])
    if _hash(_current(path))!=t['before_sha256']: raise PolicyError('target_changed')
    if t['after'] is None: path.unlink(); return
    if t['before'] is None: _create(path, t['after'])
    else: gb._write_atomic(path, t['after'], t['before_sha256'], os.stat(path).st_mode & 0o777)
    if _current(path)!=t['after']: raise PolicyError('post_write_verification_failed')

def _create(path, data):
    """A new file appears complete or not at all, and never replaces one that appeared meanwhile."""
    tmp=path.parent/('.%s.%s.tmp'%(path.name, secrets.token_hex(6)))
    fd=os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, 'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        try: os.link(tmp, path)
        except FileExistsError: raise PolicyError('target_changed')
    finally: os.unlink(tmp)

def put_back(t):
    """Undo one write, however far it got."""
    if _hash(_current(Path(t['target'])))!=t['before_sha256']: write(inverse(t))
