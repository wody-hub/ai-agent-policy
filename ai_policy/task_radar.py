"""Install the shared Task Radar policy file and Paseo daemon prompt."""
import argparse
import json
from pathlib import Path
import re
import stat

from . import globalblocks
from .bundle import PolicyError, digest
from .paseo import _private_dir

SOURCE = Path(__file__).resolve().parent.parent / 'policy' / 'task-radar.md'
MARKER = 'ai-agent-policy:task-radar'
HEADER = '# 리스크제로 Task Radar 공통 정책'
BLOCK = re.compile(
    rf'^<!-- {MARKER}:start version=(\d+) -->\n.*?^<!-- {MARKER}:end -->$',
    re.MULTILINE | re.DOTALL,
)
VERSION = '1'


def with_policy(prompt, policy):
    rendered = globalblocks.render_block(MARKER, VERSION, policy).rstrip('\n')
    if MARKER not in prompt:
        return prompt + ('\n\n' if prompt else '') + rendered
    matches = list(BLOCK.finditer(prompt))
    if len(matches) != 1 or prompt.count(MARKER) != 2:
        raise PolicyError('task_radar_prompt_markers_invalid')
    match = matches[0]
    if int(match[1]) > int(VERSION):
        raise PolicyError('task_radar_prompt_newer')
    return prompt[:match.start()] + rendered + prompt[match.end():]


def targets(home):
    return (
        home / '.config' / 'ai-agent-policy' / 'task-radar.md',
        home / '.paseo' / 'config.json',
    )


def apply(home, write):
    source = SOURCE.read_bytes()
    body = source.decode('utf-8')
    if not body.startswith(HEADER + '\n') or MARKER in body:
        raise PolicyError('task_radar_source_invalid')

    policy_path, config_path = targets(home)
    existing_policy = None
    if policy_path.exists() or policy_path.is_symlink():
        existing_policy = globalblocks._read_target(policy_path)
        if not existing_policy.startswith((HEADER + '\n').encode('utf-8')):
            raise PolicyError('task_radar_target_unmanaged')

    original = globalblocks._read_target(config_path)
    config = json.loads(original)
    if not isinstance(config, dict):
        raise PolicyError('paseo_config_invalid')
    daemon = config.setdefault('daemon', {})
    if not isinstance(daemon, dict):
        raise PolicyError('paseo_daemon_config_invalid')
    prompt = daemon.get('appendSystemPrompt', '')
    if not isinstance(prompt, str):
        raise PolicyError('paseo_daemon_prompt_invalid')
    updated_prompt = with_policy(prompt, body)
    needs_policy = existing_policy != source
    needs_config = updated_prompt != prompt
    if write and needs_policy:
        _private_dir(policy_path.parent, 'policy_dir_unsafe', create=True)
        if existing_policy is None:
            globalblocks._write_private(policy_path, source, policy_path.parent)
        else:
            globalblocks._backup(globalblocks.default_state_dir(policy_path), policy_path, existing_policy)
            globalblocks._write_atomic(policy_path, source, digest(existing_policy), 0o600)
    if write and needs_config:
        daemon['appendSystemPrompt'] = updated_prompt
        updated = (json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
        globalblocks._backup(globalblocks.default_state_dir(config_path), config_path, original)
        globalblocks._write_atomic(config_path, updated, digest(original), stat.S_IMODE(config_path.stat().st_mode))
    if write:
        if globalblocks._read_target(policy_path) != source:
            raise PolicyError('task_radar_policy_verification_failed')
        check = json.loads(globalblocks._read_target(config_path))
        if check != config:
            raise PolicyError('paseo_config_verification_failed')
    return {
        'policy': ('installed' if write else 'pending') if needs_policy else 'current',
        'paseoPrompt': ('installed' if write else 'pending') if needs_config else 'current',
        'sha256': digest(source),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='write the policy file and update the daemon config')
    args = parser.parse_args()
    try:
        result = apply(Path.home(), args.apply)
    except (PolicyError, OSError, ValueError) as exc:
        result = {'error': str(exc) if isinstance(exc, PolicyError) else type(exc).__name__}
        print(json.dumps(result))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
