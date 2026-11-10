"""Portable activation contract fixtures; no installed service or real UI calls."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location('desktop_activation_launcher', Path(__file__).resolve().parents[2] / 'scripts/activate_elira.py')
activation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(activation)


@pytest.fixture
def installed(tmp_path):
    paths = {name: tmp_path / name for name in ('Published', 'StateRoot', 'Data')}
    for path in paths.values():
        path.mkdir()
    root = paths['Published'] / 'fixture-r1'
    exe = root / activation.EXECUTABLE
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b'fixture only, never executed')
    marker = root / 'src-tauri/activation.json'
    marker.write_text(json.dumps({'magic': activation.MAGIC, 'version': 1}), encoding='utf-8')
    records = paths['StateRoot'] / 'records'
    records.mkdir()
    (records / 'fixture-r1.json').write_text(json.dumps({'release_id': 'fixture-r1', 'status': 'verified',
        'root': str(root), 'executable': activation.EXECUTABLE, 'sha256': 'a' * 64}), encoding='utf-8')
    status = {'active': 'fixture-r1', 'running': True, 'desired_running': True, 'ui_pid': 42}
    return paths, status, exe, marker


def test_active_owned_published_process_is_required(installed):
    paths, status, exe, _ = installed
    assert activation.activation_plan(paths, status, lambda pid: exe) == (exe, 42)
    with pytest.raises(activation.ActivationError, match='exact active Published'):
        activation.activation_plan(paths, status, lambda pid: exe.parent / 'other.exe')
    with pytest.raises(activation.ActivationError, match='no running owned UI'):
        activation.activation_plan(paths, {**status, 'running': False}, lambda pid: exe)


@pytest.mark.parametrize('marker_value', [None, {'magic': 'OtherApp', 'version': 1},
    {'magic': activation.MAGIC, 'version': True}, {'magic': activation.MAGIC, 'version': 2}])
def test_old_or_wrong_protocol_never_reaches_process_invocation(installed, marker_value):
    paths, status, _, marker = installed
    if marker_value is None:
        marker.unlink()
    else:
        marker.write_text(json.dumps(marker_value), encoding='utf-8')
    with pytest.raises(activation.ActivationError, match='no supported activation protocol'):
        activation.activation_plan(paths, status, lambda pid: pytest.fail('Old marker reached process inspection'))


def acknowledgement(**updates):
    return {'magic': activation.MAGIC, 'version': 1, 'nonce': 'a' * 32, 'target': 'main',
            'ui_pid': 42, 'created_unix_ms': 20000, 'ok': True, 'error': None, **updates}


@pytest.mark.parametrize('updates', [{'nonce': 'b' * 32}, {'target': 'helpnet'}, {'ui_pid': 43},
    {'created_unix_ms': 1000}, {'version': True}, {'ok': 'true'}])
def test_ack_is_bound_to_nonce_target_process_protocol_and_freshness(updates):
    with pytest.raises(activation.ActivationError, match='stale or belongs'):
        activation.validate_ack(acknowledgement(**updates), 'a' * 32, 'main', 42, 19000, 21000)
    assert activation.validate_ack(acknowledgement(), 'a' * 32, 'main', 42, 19000, 21000)['ok']


def test_transport_uses_fixed_argument_list_and_removes_only_own_valid_ack(installed, monkeypatch):
    paths, _, exe, _ = installed
    nonce = 'a' * 32
    unrelated = paths['Data'] / 'keep.json'
    unrelated.write_text('user data', encoding='utf-8')
    monkeypatch.setattr(activation, 'activation_plan', lambda *args: (exe, 42))
    monkeypatch.setattr(activation.uuid, 'uuid4', lambda: SimpleNamespace(hex=nonce))
    monkeypatch.setattr(activation.time, 'time', lambda: 20.0)
    def run(args, **kwargs):
        assert args == [str(exe), '--activate-only', '--target', 'main', '--nonce', nonce]
        assert kwargs['timeout'] == 10
        (paths['Data'] / '.activation' / (nonce + '.json')).write_text(json.dumps(acknowledgement()), encoding='utf-8')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(activation.subprocess, 'run', run)
    activation.activate(paths, {}, 'main')
    assert unrelated.read_text(encoding='utf-8') == 'user data'
    assert not (paths['Data'] / '.activation' / (nonce + '.json')).exists()


def test_nonreceiver_is_failure_and_not_another_gui_backend(installed, monkeypatch):
    paths, _, exe, _ = installed
    monkeypatch.setattr(activation, 'activation_plan', lambda *args: (exe, 42))
    monkeypatch.setattr(activation.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=3))
    with pytest.raises(activation.ActivationError, match='receiver unavailable'):
        activation.activate(paths, {}, 'helpnet')
    with pytest.raises(activation.ActivationError, match='target must'):
        activation.activate(paths, {}, '../outside')


def test_linked_activation_path_is_rejected(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'link'
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('The test token cannot create a symlink')
    with pytest.raises(activation.ActivationError, match='link/reparse'):
        activation.plain(link / '.activation')


def test_timeout_is_propagated_without_replay(installed, monkeypatch):
    paths, _, exe, _ = installed
    monkeypatch.setattr(activation, 'activation_plan', lambda *args: (exe, 42))
    calls = []
    def timed_out(args, **kwargs):
        calls.append(args)
        raise activation.subprocess.TimeoutExpired(args, kwargs['timeout'])
    monkeypatch.setattr(activation.subprocess, 'run', timed_out)
    with pytest.raises(activation.subprocess.TimeoutExpired):
        activation.activate(paths, {}, 'main')
    assert len(calls) == 1
