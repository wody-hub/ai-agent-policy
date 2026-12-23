"""Install, update, check and remove the model-policy-update skill for each agent.

    python3 -B -m ai_policy.skills install --dry-run
    python3 -B -m ai_policy.skills install --plan-sha256 <value from the dry run>

The skill is copied, with the code it needs, so it keeps working if this checkout moves. Only files recorded as installed here are
ever changed or removed; anything edited by the user is left alone. Installing never touches the routing policy or agent settings."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sys

from .bundle import PolicyError
from .catalogs import read_json, state_dir

SKILL='model-policy-update'
LIBRARY=('__init__.py', 'bundle.py', 'catalogs.py', 'paseo.py', 'routing.py')
# Claude Code reads its own folder. Codex, Gemini CLI and Antigravity all read the shared ~/.agents/skills.
AGENTS={'claude':('claude', '.claude'), 'codex':('shared', '.codex'), 'gemini':('shared', '.gemini'), 'antigravity':('shared', '.gemini')}
REPO_ROOT=Path(__file__).resolve().parent.parent

def sha(data): return hashlib.sha256(data).hexdigest()

def _home(home): return Path(home) if home is not None else Path.home()

def skill_root(target, home=None):
    if target=='claude':
        env=os.environ.get('CLAUDE_CONFIG_DIR') if home is None else None
        return (Path(env) if env else _home(home)/'.claude')/'skills'/SKILL
    return _home(home)/'.agents'/'skills'/SKILL

def manifest_file(home=None): return _home(home)/'.config'/'ai-agent-policy'/'skills'/SKILL/'installation.json'

def select_targets(agents, home=None, which=shutil.which):
    if agents=='all': names=list(AGENTS)
    elif agents=='auto':
        names=[n for n, (_, folder) in AGENTS.items() if (_home(home)/folder).is_dir() or which({'antigravity':'agy'}.get(n, n))]
    else:
        names=[n.strip() for n in agents.split(',') if n.strip()]
        unknown=sorted(set(names)-set(AGENTS))
        if unknown: raise PolicyError('unknown_agent: %s'%unknown[0])
    targets=sorted({AGENTS[n][0] for n in names})
    if not targets: raise PolicyError('no_supported_agent_found')
    return targets

def source_files(root=REPO_ROOT):
    """{path inside the installed skill: bytes}."""
    skill=Path(root)/'skills'/SKILL
    if not (skill/'SKILL.md').is_file(): raise PolicyError('skill_source_missing')
    out={}
    for p in sorted(skill.rglob('*')):
        if p.is_file() and not p.is_symlink() and '__pycache__' not in p.parts and p.name!='.DS_Store':
            out[p.relative_to(skill).as_posix()]=p.read_bytes()
    package=Path(root)/'ai_policy'
    for name in LIBRARY: out['scripts/lib/ai_policy/'+name]=(package/name).read_bytes()
    for p in sorted((package/'model_policy').glob('*.py')): out['scripts/lib/ai_policy/model_policy/'+p.name]=p.read_bytes()
    return out

def policy_checkout(root=REPO_ROOT):
    """The checkout the installed skill should edit. A linked git worktree is temporary, so its main checkout is recorded instead."""
    root=Path(root)
    git=root/'.git'
    if git.is_file():
        line=git.read_text(encoding='utf-8').strip()
        if line.startswith('gitdir:'):
            gitdir=Path(line[7:].strip())
            if not gitdir.is_absolute(): gitdir=(root/gitdir).resolve()
            if gitdir.parent.name=='worktrees' and gitdir.parent.parent.name=='.git': return gitdir.parent.parent.parent
    return root

def load_manifest(home=None):
    data=read_json(manifest_file(home))
    if data is None:
        if manifest_file(home).exists(): raise PolicyError('installation_record_damaged: %s'%manifest_file(home))
        return {'schema':1, 'skill':SKILL, 'targets':{}}
    if data.get('schema')!=1 or data.get('skill')!=SKILL or not isinstance(data.get('targets'), dict): raise PolicyError('installation_record_damaged')
    # The record decides what may be deleted, so it can only name our two targets and paths inside them.
    for target, record in data['targets'].items():
        files=record.get('files') if isinstance(record, dict) else None
        if target not in ('claude', 'shared') or not isinstance(files, dict) or not isinstance(record.get('path'), str) or not all(map(_inside, files)):
            raise PolicyError('installation_record_damaged')
    return data

def _inside(rel):
    """A plain relative path that cannot leave the skill folder."""
    return isinstance(rel, str) and rel!='' and '\\' not in rel and '\0' not in rel and not rel.startswith('/') \
        and all(part not in ('', '.', '..') for part in rel.split('/'))

def _current(root, rel):
    """sha of an installed file, None when absent. Symlinks and non-files are never written through."""
    if not _inside(rel): raise PolicyError('path_outside_skill_folder: %s'%rel)
    path=root/rel
    for p in [path]+[q for q in path.parents if root in q.parents or q==root]:
        if p.is_symlink(): raise PolicyError('symlink_in_skill_folder: %s'%p)
    if not path.exists(): return None
    if not path.is_file(): raise PolicyError('not_a_file: %s'%path)
    return sha(path.read_bytes())

def plan(command, targets, home=None, source=None, repo=None, overwrite=False):
    """What would happen, per file. Actions: create, update, keep, delete; conflicts stop the run."""
    manifest=load_manifest(home)
    files={} if command=='remove' else (source if source is not None else source_files())
    actions, conflicts, kept=[], [], []
    for target in targets:
        root=skill_root(target, home)
        record=manifest['targets'].get(target)
        recorded=(record or {}).get('files', {})
        if record and Path(record['path'])!=root: conflicts.append({'target':target, 'reason':'installed_at_another_path', 'path':record['path']}); continue
        if command=='remove' and record is None: continue
        if not record and root.exists() and command!='remove':
            foreign=[p for p in root.rglob('*') if p.is_file() and (p.relative_to(root).as_posix() not in files or sha(p.read_bytes())!=sha(files[p.relative_to(root).as_posix()]))]
            if foreign or root.is_symlink():
                conflicts.append({'target':target, 'reason':'unmanaged_skill_with_the_same_name', 'path':str(root)}); continue
        if root.is_symlink(): conflicts.append({'target':target, 'reason':'symlinked_skill_folder', 'path':str(root)}); continue
        for rel in sorted(set(files)|set(recorded)):
            current=_current(root, rel)
            new=sha(files[rel]) if rel in files else None
            old=recorded.get(rel)
            row={'target':target, 'file':rel, 'current':current, 'new':new}
            if new is None:
                if current is None: continue
                if current==old: actions.append(dict(row, action='delete'))
                else: kept.append(dict(row, reason='modified_by_user'))
            elif current is None: actions.append(dict(row, action='create'))
            elif current==new: actions.append(dict(row, action='keep'))
            elif current==old: actions.append(dict(row, action='update'))
            elif overwrite: actions.append(dict(row, action='update', overwrites_local_edit=True))
            else: conflicts.append({'target':target, 'reason':'modified_by_user', 'file':rel})
    result={'command':command, 'targets':{t:str(skill_root(t, home)) for t in targets}, 'actions':actions, 'conflicts':conflicts, 'kept':kept,
            'policy_repo':None if command=='remove' else str(repo or policy_checkout()), 'version':None if command=='remove' else sha(
                json.dumps(sorted((k, sha(v)) for k, v in files.items())).encode())[:12]}
    result['plan_sha256']=sha(json.dumps([command, actions, result['targets'], result['policy_repo']], sort_keys=True).encode())
    return result, files, manifest

def _sha_of(path): return sha(path.read_bytes()) if path.is_file() and not path.is_symlink() else None

def _write(path, data, mode=0o644, expected=...):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp=path.parent/('.%s.%s.tmp'%(path.name, secrets.token_hex(6)))
    fd=os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, 'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        # Checked last, right before the swap, so an edit made while we were writing is not lost.
        if expected is not ... and _sha_of(path)!=expected: raise PolicyError('file_changed_during_install: %s'%path)
        os.replace(tmp, path); tmp=None
    finally:
        if tmp is not None:
            try: os.unlink(tmp)
            except OSError: pass

def _prune(root):
    """Remove only directories that are empty."""
    if not root.is_dir(): return
    for folder in sorted((p for p in root.rglob('*') if p.is_dir() and not p.is_symlink()), key=lambda p: -len(p.parts))+[root]:
        try: folder.rmdir()
        except OSError: pass

def execute(command, targets, plan_sha256, home=None, source=None, repo=None, overwrite=False, writer=_write):
    """Carry out exactly the planned changes; on any failure put every file back."""
    result, files, manifest=plan(command, targets, home, source, repo, overwrite)
    if result['conflicts']: raise PolicyError('install_conflict: %s'%result['conflicts'][0]['reason'])
    if plan_sha256!=result['plan_sha256']: raise PolicyError('plan_hash_mismatch: run --dry-run again')
    backup_root=state_dir(home)/'skill-backups'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    changes=[a for a in result['actions'] if a['action']!='keep']
    done=[]
    record_before=manifest_file(home).read_bytes() if manifest_file(home).exists() else None
    try:
        for a in changes:
            root=skill_root(a['target'], home); path=root/a['file']
            if _current(root, a['file'])!=a['current']: raise PolicyError('file_changed_during_install: %s'%path)
            previous=path.read_bytes() if a['current'] else None
            if previous is not None: _write(backup_root/a['target']/a['file'], previous, 0o600)
            if a['action']=='delete':
                done.append((path, previous, None))
                if _sha_of(path)!=a['current']: raise PolicyError('file_changed_during_install: %s'%path)
                path.unlink()
            else:
                done.append((path, previous, a['new']))
                writer(path, files[a['file']], expected=a['current'])
        for target in targets:
            if command=='remove': manifest['targets'].pop(target, None)
            else: manifest['targets'][target]={'path':str(skill_root(target, home)), 'files':{k:sha(v) for k, v in files.items()}}
        if command!='remove':
            manifest.update(version=result['version'], policy_repo=result['policy_repo'],
                            installed_at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
        if manifest['targets']: writer(manifest_file(home), (json.dumps(manifest, indent=2, sort_keys=True)+'\n').encode(), expected=None if record_before is None else sha(record_before))
        elif manifest_file(home).exists(): manifest_file(home).unlink()
    except BaseException:
        for path, previous, written in reversed(done):
            try:
                # Undo only what is still exactly as we left it; anything edited since stays.
                if _sha_of(path)!=written: continue
                if previous is None:
                    if path.exists(): path.unlink()
                else: _write(path, previous)
            except (OSError, PolicyError): pass
        if record_before is not None:
            try: _write(manifest_file(home), record_before)
            except OSError: pass
        for target in targets:
            if command!='remove': _prune(skill_root(target, home))
        raise
    if command=='remove':
        for target in targets: _prune(skill_root(target, home))
    return dict(result, applied=True, changed=len(changes), backup=str(backup_root) if backup_root.is_dir() else None)

def check(targets, home=None, source=None):
    result, files, manifest=plan('install', targets, home, source)
    return {'installed':{t:t in manifest['targets'] for t in targets}, 'up_to_date':not result['conflicts'] and all(a['action']=='keep' for a in result['actions']),
            'installed_version':manifest.get('version'), 'source_version':result['version'], 'policy_repo':manifest.get('policy_repo'),
            'conflicts':result['conflicts']}

def main(argv=None):
    p=argparse.ArgumentParser(prog='ai_policy.skills', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('command', choices=('install', 'update', 'check', 'remove'))
    p.add_argument('--agents', default='auto', help='auto, all, or a list: claude,codex,gemini,antigravity')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--plan-sha256')
    p.add_argument('--overwrite', action='store_true', help='replace locally edited skill files (a backup is kept)')
    p.add_argument('--policy-repo', help='checkout whose policy the skill compares and applies (default: this checkout, or its main one)')
    p.add_argument('--home', help=argparse.SUPPRESS)
    a=p.parse_args(argv)
    command='install' if a.command=='update' else a.command
    try:
        targets=sorted(load_manifest(a.home)['targets']) if command=='remove' and a.agents=='auto' else select_targets(a.agents, a.home)
        if command=='check': out=check(targets, a.home)
        else:
            repo=Path(a.policy_repo).resolve() if a.policy_repo else None
            if repo is not None and not (repo/'policy'/'model-routing.json').is_file(): raise PolicyError('policy_repo_invalid')
            if a.dry_run or not a.plan_sha256: out=dict(plan(command, targets, a.home, repo=repo, overwrite=a.overwrite)[0], applied=False)
            else: out=execute(command, targets, a.plan_sha256, a.home, repo=repo, overwrite=a.overwrite)
    except (PolicyError, OSError) as e:
        print(json.dumps({'error':str(e)}), file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if out.get('conflicts') else 0

if __name__=='__main__': raise SystemExit(main())
