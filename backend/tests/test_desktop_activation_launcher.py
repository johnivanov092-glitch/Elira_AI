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
def desktop(tmp_path):
    exe = tmp_path / 'src-tauri/target/debug/elira-desktop.exe'
    exe.parent.mkdir(parents=True)
    exe.touch()
    data = tmp_path / 'data'
    data.mkdir()
    return exe, data


def test_missing_build_has_no_receiver(tmp_path):
    assert not activation.activate(tmp_path / 'unbuilt.exe', tmp_path, 'main')


def acknowledgement(**updates):
    return {'magic': activation.MAGIC, 'version': 1, 'nonce': 'a' * 32, 'target': 'main',
            'ui_pid': 42, 'created_unix_ms': 20000, 'ok': True, 'error': None, **updates}


@pytest.mark.parametrize('updates', [{'nonce': 'b' * 32}, {'target': 'helpnet'}, {'ui_pid': 43},
    {'created_unix_ms': 1000}, {'version': True}, {'ok': 'true'}])
def test_ack_is_bound_to_nonce_target_process_protocol_and_freshness(updates):
    with pytest.raises(activation.ActivationError, match='stale or belongs'):
        activation.validate_ack(acknowledgement(**updates), 'a' * 32, 'main', 42, 19000, 21000)
    assert activation.validate_ack(acknowledgement(), 'a' * 32, 'main', 42, 19000, 21000)['ok']


@pytest.mark.parametrize('window', ['main', 'helpnet'])
def test_transport_uses_fixed_argument_list_and_removes_only_own_valid_ack(desktop, monkeypatch, window):
    exe, data = desktop
    nonce = 'a' * 32
    unrelated = data / 'keep.json'
    unrelated.write_text('user data', encoding='utf-8')
    monkeypatch.setattr(activation, 'process_image', lambda pid: exe)
    monkeypatch.setattr(activation.uuid, 'uuid4', lambda: SimpleNamespace(hex=nonce))
    monkeypatch.setattr(activation.time, 'time', lambda: 20.0)
    def run(args, **kwargs):
        assert args == [str(exe), '--activate-only', '--target', window, '--nonce', nonce]
        assert kwargs['timeout'] == 10
        (data / '.activation' / (nonce + '.json')).write_text(json.dumps(acknowledgement(target=window)), encoding='utf-8')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(activation.subprocess, 'run', run)
    assert activation.activate(exe, data, window)
    assert unrelated.read_text(encoding='utf-8') == 'user data'
    assert not (data / '.activation' / (nonce + '.json')).exists()


def test_no_receiver_allows_cold_start(desktop, monkeypatch):
    exe, data = desktop
    monkeypatch.setattr(activation, 'process_image', lambda pid: exe)
    monkeypatch.setattr(activation.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=3))
    assert not activation.activate(exe, data, 'helpnet')
    with pytest.raises(activation.ActivationError, match='target must'):
        activation.activate(exe, data, '../outside')


@pytest.mark.parametrize('window', ['main', 'helpnet'])
def test_start_launches_built_desktop_without_waiting(desktop, monkeypatch, window):
    exe, data = desktop
    monkeypatch.setenv('CARGO_TARGET_DIR', str(exe.parents[1]))
    monkeypatch.setenv('ELIRA_DATA_DIR', str(data))
    monkeypatch.setattr(activation.sys, 'argv', ['activate_elira.py', '--start', '--target', window])
    launches = []

    def launch(args, *, cwd, env, stdin, stdout, stderr, creationflags):
        assert args == [str(exe)]
        assert cwd == Path(activation.__file__).resolve().parents[1]
        assert env['ELIRA_START_WINDOW'] == window
        assert stdin == activation.subprocess.DEVNULL
        assert Path(stdout.name) == data / 'desktop.log'
        assert stderr == activation.subprocess.STDOUT
        expected_flags = activation.subprocess.CREATE_NO_WINDOW if activation.os.name == 'nt' else 0
        assert creationflags == expected_flags
        launches.append(args)

    monkeypatch.setattr(activation.subprocess, 'Popen', launch)
    assert activation.main() == 0
    assert len(launches) == 1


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


def test_timeout_is_propagated_without_replay(desktop, monkeypatch):
    exe, data = desktop
    monkeypatch.setattr(activation, 'process_image', lambda pid: exe)
    calls = []
    def timed_out(args, **kwargs):
        calls.append(args)
        raise activation.subprocess.TimeoutExpired(args, kwargs['timeout'])
    monkeypatch.setattr(activation.subprocess, 'run', timed_out)
    with pytest.raises(activation.subprocess.TimeoutExpired):
        activation.activate(exe, data, 'main')
    assert len(calls) == 1

def test_rejects_ack_from_another_checkout(desktop, monkeypatch):
    exe, data = desktop
    monkeypatch.setattr(activation.uuid, 'uuid4', lambda: SimpleNamespace(hex='a' * 32))
    monkeypatch.setattr(activation.time, 'time', lambda: 20.0)
    monkeypatch.setattr(activation, 'process_image', lambda pid: exe.parent / 'other.exe')

    def respond(*args, **kwargs):
        ack = data / '.activation' / ('a' * 32 + '.json')
        ack.write_text(json.dumps(acknowledgement()), encoding='utf-8')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(activation.subprocess, 'run', respond)
    with pytest.raises(activation.ActivationError, match='this checkout'):
        activation.activate(exe, data, 'main')
