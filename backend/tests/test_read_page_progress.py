"""Actual delivered pages, compaction, and recovery use the existing agent loop."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path

from app.application.code_agent import agent_loop
from app.application.code_agent.command_progress import CommandProgress
from app.application.code_agent.loop_helpers import TOOL_RESULT_LLM_LIMIT
from app.application.code_agent.tools._files import tool_read_file
from app.application.code_agent.working_set import FileWorkingSet


def deliver(state, messages, path, step, **args):
    result = tool_read_file(path.parent, path=path.name, **args)
    assert result['ok'], result
    params = {'path': path.name, **args}
    stub = state.unchanged_read(name='read_file', args=params, ok=True, text=result['text'],
                                messages=messages, page=result['read_page'])
    message = {'role': 'tool', 'name': 'read_file', 'content': stub or result['text']}
    messages.append(message)
    if not stub:
        state.record(name='read_file', args=params, ok=True, text=result['text'], step=step,
                     message=message, page=result['read_page'])
    return result, stub


def test_coverage_uses_delivered_ranges_not_requested_line_limit(tmp_path):
    path = tmp_path / 'long.md'
    path.write_text('строка данных\n' * 2500, encoding='utf-8')
    state, messages = FileWorkingSet(root=tmp_path, working_dir=None), []
    first, stub = deliver(state, messages, path, 1)
    assert not stub and first['read_page']['has_more']
    same, stub = deliver(state, messages, path, 2, limit=10000)
    assert same['read_page']['end'] == first['read_page']['end']
    assert stub and first['read_page']['next_cursor'] in stub
    # Smaller, fully covered requests are repeats, even with different arguments.
    _, stub = deliver(state, messages, path, 3, limit=1)
    assert stub and first['read_page']['next_cursor'] in stub
    if os.name == 'nt':
        assert state.unchanged_read(name='read_file', args={'path': str(path).upper()}, ok=True,
            text=same['text'], messages=messages, page=same['read_page'])
    second, stub = deliver(state, messages, path, 4, cursor=first['read_page']['next_cursor'])
    assert not stub and second['read_page']['start'] == first['read_page']['end']


def test_compaction_and_in_place_projection_do_not_suppress_missing_text(tmp_path):
    path = tmp_path / 'long.md'
    path.write_text('строка\n' * 3000, encoding='utf-8')
    state, messages = FileWorkingSet(root=tmp_path, working_dir=None), []
    first, _ = deliver(state, messages, path, 1)
    messages[0]['content'] = 'compacted excerpt'
    _, stub = deliver(state, messages, path, 2)
    assert not stub
    messages.clear()
    _, stub = deliver(state, messages, path, 3)
    assert not stub
    block = state.block(num_ctx=32768, read_text=lambda path: 'fragment')
    assert first['read_page']['next_cursor'] in block
    assert 'не подтверждение чтения всего файла' in block


def test_file_version_and_actual_message_control_coverage(tmp_path):
    path = tmp_path / 'f.md'
    path.write_text('версия один\n', encoding='utf-8')
    state, messages = FileWorkingSet(root=tmp_path, working_dir=None), []
    first, _ = deliver(state, messages, path, 1)
    path.write_text('версия два\n', encoding='utf-8')
    second, stub = deliver(state, messages, path, 2)
    assert not stub and first['read_page']['sha256'] != second['read_page']['sha256']
    state.record(name='edit_file', args={'path': path.name}, ok=True, text='ok', step=3, message={})
    _, stub = deliver(state, messages, path, 4)
    assert not stub
    # A generic truncated projection must never count as fully delivered.
    state, messages = FileWorkingSet(root=tmp_path, working_dir=None), []
    result = tool_read_file(tmp_path, path=path.name)
    message = {'role': 'tool', 'content': result['text'][:12]}
    messages.append(message)
    state.record(name='read_file', args={'path': path.name}, ok=True, text=result['text'], step=1,
                 message=message, page=result['read_page'])
    assert not state.unchanged_read(name='read_file', args={'path': path.name}, ok=True,
                                   text=result['text'], page=result['read_page'], messages=messages)


def test_only_proven_stale_reads_consume_repeat_budget_and_resume_preserves_it():
    tracker = CommandProgress()
    sha = 'a' * 64
    for _ in range(20):
        assert tracker.observe_file_read(path='f', sha256=sha, repeated=False) is None
    for index in range(4):
        result = tracker.observe_file_read(path='f', sha256=sha, repeated=True)
        assert (result['status'] if result else None) == ('warning' if index == 2 else None)
        tracker = CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot())))
    result = tracker.observe_file_read(path='f', sha256=sha, repeated=True)
    assert result['status'] == 'answer_only'
    assert 'не исполнен' not in result['text']
    assert tracker.observe_file_read(path='f', sha256=sha, repeated=False) is None
    assert tracker.observe_file_read(path='f', sha256=sha, repeated=True) is None


def test_alternating_stale_files_are_bounded_but_new_versions_are_not():
    tracker = CommandProgress()
    for index in range(5):
        result = tracker.observe_file_read(path=str(index % 2), sha256='a' * 64, repeated=True)
        assert result is None or (index == 4 and result['status'] == 'warning')
    result = tracker.observe_file_read(path='1', sha256='a' * 64, repeated=True)
    assert result['status'] == 'answer_only' and result['alternating_cycle']
    assert tracker.observe_file_read(path='1', sha256='b' * 64, repeated=False) is None
    assert tracker.observe_file_read(path='1', sha256='b' * 64, repeated=True) is None


def test_file_recovery_does_not_change_web_budget_and_new_data_breaks_streak():
    tracker = CommandProgress()
    for _ in range(3):
        assert tracker.before_dispatch('web_search', {'queries': ['q']}, cwd='.') is None
        tracker.observe('web_search', {'queries': ['q']}, {'ok': True})
        result = tracker.observe_file_read(path='A', sha256='a' * 64, repeated=True)
        assert not result or result['status'] == 'warning'
    tracker = CommandProgress()
    for _ in range(4):
        result = tracker.observe_file_read(path='A', sha256='a' * 64, repeated=True)
        assert not result or result['status'] == 'warning'
    tracker = CommandProgress.from_snapshot(json.loads(json.dumps(tracker.snapshot())))
    assert tracker.observe_file_read(path='B', sha256='b' * 64, repeated=False) is None
    assert tracker.observe_file_read(path='A', sha256='a' * 64, repeated=True) is None


def reply(arguments=None):
    calls = ([{'id': 'call', 'function': {'name': 'read_file', 'arguments': arguments}}]
             if arguments is not None else [])
    return {'message': {'content': '' if calls else 'Прочитано.', 'tool_calls': calls}}


def test_agent_delivers_whole_pages_while_ui_keeps_its_preview(tmp_path, monkeypatch):
    path = tmp_path / 'long.md'
    body = ('данные для чтения\n' * 1100) + 'КОНЕЧНЫЙ_МАРКЕР\n'
    path.write_text(body, encoding='utf-8')
    seen, requested = [], []

    def chat(**kwargs):
        if not kwargs.get('tools'):
            return reply()
        seen.append(deepcopy(kwargs['messages']))
        assert len(seen) <= 12, repr(seen[-1][-3:])
        args = {'path': path.name}
        if requested:
            last = tool_read_file(tmp_path, **requested[-1])
            if not last['read_page']['has_more']:
                return reply()
            args['cursor'] = last['read_page']['next_cursor']
        requested.append(args)
        return reply(args)

    events = list(agent_loop.stream_code_agent(user_message='Прочитай long.md до конца.',
        project_root=tmp_path, chat_fn=chat, base_tools=['read_file'], num_ctx=65536,
        auto_remember=False, read_only=True, permission_mode='bypass'))
    assert events[-1]['stop_reason'] == 'answer', events[-1]
    tool_events = [item for item in events if item.get('type') == 'tool_call']
    assert len(tool_events) > 1 and not any(item['read_repeat'] for item in tool_events)
    assert any('[... truncated]' in item['result'] for item in tool_events)
    tool_messages = [item for item in seen[-1] if item.get('role') == 'tool' and item.get('name') == 'read_file']
    assert len(tool_messages) == len(requested)
    for args, message in zip(requested, tool_messages):
        page = tool_read_file(tmp_path, **args)
        assert page['text'] == message['content']
        assert len(message['content']) <= TOOL_RESULT_LLM_LIMIT
    assert 'КОНЕЧНЫЙ_МАРКЕР' in tool_messages[-1]['content']


def test_agent_recovers_from_repeated_pages_without_user_cancellation(tmp_path):
    (tmp_path / 'f.md').write_text('текст\n' * 3500, encoding='utf-8')
    calls = 0
    def chat(**kwargs):
        nonlocal calls
        if not kwargs.get('tools'):
            return reply()
        calls += 1
        assert calls <= 9, repr(kwargs['messages'][-3:])
        # Different limits still reread the same capped page.
        return reply({'path': 'f.md', 'limit': 2000 + calls})
    events = list(agent_loop.stream_code_agent(user_message='Прочитай f.md.', project_root=tmp_path,
        chat_fn=chat, base_tools=['read_file'], num_ctx=65536, auto_remember=False,
        read_only=True, permission_mode='bypass'))
    assert events[-1]['stop_reason'] == 'answer', events[-1]
    assert calls == 6  # one new page, five proven repeats, then answer without tools
    assert any(item.get('status') == 'answer_only' for item in events)
    assert not any(item.get('type') == 'cancelled' for item in events)


def test_stale_cursor_retry_exhaustion_does_not_block_a_fresh_read(tmp_path):
    path = tmp_path / 'f.md'
    original = 'старая версия\n'.encode('utf-8')
    stale_cursor = f'v1:{hashlib.sha256(original).hexdigest()}:0'
    path.write_text('новая версия\n', encoding='utf-8')
    calls = 0
    def chat(**kwargs):
        nonlocal calls
        if not kwargs.get('tools'):
            return reply()
        calls += 1
        assert calls <= 5
        if calls <= 3:
            return reply({'path': path.name, 'cursor': stale_cursor})
        return reply({'path': path.name}) if calls == 4 else reply()
    events = list(agent_loop.stream_code_agent(user_message='Прочитай f.md.', project_root=tmp_path,
        chat_fn=chat, base_tools=['read_file'], num_ctx=32768, auto_remember=False,
        read_only=True, permission_mode='bypass'))
    reads = [item for item in events if item.get('type') == 'tool_call']
    assert [item.get('error') for item in reads[:3]] == [
        'stale_read_cursor', 'stale_read_cursor', 'read_retry_exhausted']
    assert reads[3]['ok'] and 'новая версия' in reads[3]['result']
    assert events[-1]['stop_reason'] == 'answer'
