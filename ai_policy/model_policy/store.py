"""Private per-user data: discovery, research, reports and apply history. Nothing here is ever written into a repository."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets

from ..bundle import PolicyError
from ..catalogs import read_json, state_dir
from ..paseo import _private_dir

def now(): return datetime.now(timezone.utc)

def stamp(t=None): return (t or now()).strftime('%Y%m%dT%H%M%SZ')

def precise(t=None):
    """Sorts in the order things happened, also within one second and next to names made by stamp()."""
    return (t or now()).strftime('%Y%m%dT%H%M%S.%fZ')

def iso(t=None): return (t or now()).strftime('%Y-%m-%dT%H:%M:%SZ')

class Store:
    def __init__(self, home=None, directory=None):
        self.root=Path(directory) if directory is not None else state_dir(home)

    def directory(self, *parts):
        """A private (0700) directory below the state root, created when missing."""
        p=self.root
        _private_dir(p, 'state_dir_unsafe', create=True)
        for part in parts:
            p=p/part
            _private_dir(p, 'state_dir_unsafe', create=True)
        return p

    def write(self, relative, data):
        """Atomic 0600 write of text or bytes; returns the path."""
        parts=Path(relative).parts
        folder=self.directory(*parts[:-1])
        path=folder/parts[-1]
        if path.is_symlink(): raise PolicyError('state_symlink')
        tmp=folder/('.%s.%s.tmp'%(path.name, secrets.token_hex(6)))
        fd=os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data.encode('utf-8') if isinstance(data, str) else data); f.flush(); os.fsync(f.fileno())
            os.replace(tmp, path); tmp=None
        finally:
            if tmp is not None:
                try: os.unlink(tmp)
                except OSError: pass
        return path

    def write_json(self, relative, value):
        return self.write(relative, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)+'\n')

    def read(self, relative): return read_json(self.root/relative)

    def save_run(self, kind, value, t=None):
        """Keep every version and a `latest` copy."""
        self.write_json('%s/%s.json'%(kind, stamp(t)), value)
        return self.write_json('%s/latest.json'%kind, value)
