import json

import pytest

from ai_policy.bundle import PolicyError
from ai_policy.task_radar import HEADER, MARKER, apply, targets, with_policy


def test_preserves_prompt_around_managed_block():
    original = 'Existing prompt\n'
    previous = with_policy(original, 'Previous policy') + '\n\nManual suffix'
    updated = with_policy(previous, 'New policy')
    assert updated.startswith(original)
    assert updated.endswith('\n\nManual suffix')
    assert 'Previous policy' not in updated
    assert with_policy(updated, 'New policy') == updated


def test_rejects_broken_markers():
    with pytest.raises(PolicyError, match='task_radar_prompt_markers_invalid'):
        with_policy(f'<!-- {MARKER}:start version=1 -->', 'New policy')


def test_installs_shared_policy_and_keeps_other_daemon_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    policy, config = targets(tmp_path)
    config.parent.mkdir()
    original = {'daemon': {'appendSystemPrompt': 'Existing rule', 'resumeOnStartup': True}, 'extra': {'keep': 'yes'}}
    config.write_text(json.dumps(original))

    assert apply(tmp_path, write=False)['policy'] == 'pending'
    assert not policy.exists()
    assert apply(tmp_path, write=True)['paseoPrompt'] == 'installed'
    assert policy.read_text().startswith(HEADER)
    saved = json.loads(config.read_bytes())
    assert saved['daemon'].pop('appendSystemPrompt') == with_policy('Existing rule', policy.read_text())
    del original['daemon']['appendSystemPrompt']
    assert saved == original
    assert apply(tmp_path, write=False)['paseoPrompt'] == 'current'
