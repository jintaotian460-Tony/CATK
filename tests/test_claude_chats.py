# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Tony Tian (CATK)

"""Tests for core/claude_chats.py and dual-backend Claude (Magpie) assistant UI."""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
import sys
from unittest.mock import Mock
import urllib.request

import pytest

from core.claude_chats import (
    ClaudeChats,
    ClaudeGateway,
    ClaudeModel,
    ClaudeReply,
    discover_gateway,
    list_models,
)
from core.project_agent import ReferenceEvidence
from core.rpc_transport import BridgeError, Cancelled
from core.shared_capture import UNAVAILABLE, query_capture
from tests.test_assistant_agent_ui import _wait
from tests.test_assistant_tools import ACTUATOR_KEYS, _actuator_store
from tests.test_shared_desktop import capture_listener  # noqa: F401


def test_discover_gateway_reads_claude_3p_and_redacts_secret(tmp_path):
    lib = tmp_path / 'Packages' / 'Claude_abc123' / 'LocalCache' / 'Local' / 'Claude-3p' / 'configLibrary'
    lib.mkdir(parents=True)
    cfg_id = '00000000-0000-4000-8000-6d6167706965'
    (lib / '_meta.json').write_text(json.dumps({'appliedId': cfg_id}), encoding='utf-8')
    secret = 'magpie-super-secret-token'
    (lib / f'{cfg_id}.json').write_text(json.dumps({
        'inferenceGatewayBaseUrl': 'http://127.0.0.1:3425',
        'inferenceGatewayApiKey': secret,
        'inferenceGatewayAuthScheme': 'bearer',
    }), encoding='utf-8')

    gateway = discover_gateway(env={}, local_appdata=tmp_path)
    assert gateway == ClaudeGateway(
        base_url='http://127.0.0.1:3425',
        api_key=secret,
        auth_scheme='bearer',
        source='Claude-3p',
    )
    assert secret not in repr(gateway)

    env_gateway = discover_gateway(env={
        'ANTHROPIC_BASE_URL': 'http://127.0.0.1:4000',
        'ANTHROPIC_AUTH_TOKEN': 'env-token',
    }, local_appdata=tmp_path)
    assert env_gateway.base_url == 'http://127.0.0.1:4000'
    assert env_gateway.source == 'env'


def test_list_models_prefers_magpie_endpoint_and_falls_back_to_settings(tmp_path, monkeypatch):
    gateway = ClaudeGateway('http://127.0.0.1:3425', 'secret-key', 'bearer', 'Claude-3p')
    seen_headers = {}

    class FakeResp(BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def fake_urlopen(req, timeout=3):
        seen_headers.update(dict(req.header_items()))
        return FakeResp(json.dumps({
            'data': [
                {
                    'id': 'mythos-magpie-0784554645',
                    'display_name': 'GLM-5.4 · ZCode',
                    'reasoning_levels': ['low', 'high', 'max'],
                    'owned_by': 'zcode',
                },
                {
                    'id': 'mythos-magpie-9189869295[1m]',
                    'display_name': 'GPT-6.1-Sol · Codex',
                    'reasoning_levels': ['low', 'medium', 'high', 'xhigh'],
                },
            ],
        }).encode('utf-8'))

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    models = list_models(gateway)
    assert seen_headers.get('Authorization') == 'Bearer secret-key'
    assert [m.id for m in models] == ['mythos-magpie-0784554645', 'mythos-magpie-9189869295[1m]']
    assert models[0].display_name == 'GLM-5.4 · ZCode'
    assert models[0].reasoning_levels == ('low', 'high', 'max')

    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps({
        'modelSettings': {'mythos-magpie-fallback': {'autoCompactWindow': 272000}},
    }), encoding='utf-8')
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(OSError('offline')))
    fallback = list_models(gateway, settings_path=settings)
    assert [m.id for m in fallback] == ['mythos-magpie-fallback']


def test_claude_ask_isolation_vs_project_memory_and_error_redaction(tmp_path, monkeypatch):
    fake_exe = tmp_path / 'claude.exe'
    fake_exe.write_bytes(b'')
    proj_dir = tmp_path / 'proj'
    proj_dir.mkdir()
    secret = 'secret-gateway-key-xyz'

    monkeypatch.setattr('core.claude_chats.discover_gateway',
                        lambda **kw: ClaudeGateway('http://127.0.0.1:3425', secret, 'bearer', 'Claude-3p'))

    captured_runs = []

    class FakePipe:
        def __init__(self, text):
            self._text = text

        def read(self):
            return self._text

        def close(self):
            pass

    def make_popen(stdout_payload, returncode=0):
        class FakeProc:
            def __init__(self, argv, cwd=None, env=None, **kwargs):
                mcp_idx = argv.index('--mcp-config') + 1
                mcp_file = mcp_idx and argv[mcp_idx]
                with open(mcp_file, 'r', encoding='utf-8') as f:
                    mcp_json = json.load(f)
                captured_runs.append((list(argv), cwd, dict(env), mcp_json, mcp_file))
                self.stdout = FakePipe(stdout_payload)
                self.stderr = FakePipe('')
                self.returncode = returncode

            def poll(self):
                return self.returncode

            def terminate(self):
                pass

            def wait(self, timeout=None):
                pass

            def kill(self):
                pass
        return FakeProc

    chats = ClaudeChats(tmp_path / 'captures', executable=str(fake_exe))

    # 1. Pure isolated mode (no cwd / no project memory)
    monkeypatch.setattr('core.claude_chats.subprocess.Popen', make_popen(json.dumps({
        'is_error': False,
        'result': '分析完毕 [ev-1] [src-1]',
        'session_id': '12345678-1234-1234-1234-123456789abc',
        'modelUsage': {'mythos-magpie-0784554645': {'inputTokens': 10}},
    })))
    reply = chats.ask('a' * 48, '为什么未响应？', lambda: False,
                      model='mythos-magpie-0784554645', effort='high',
                      use_project_memory=False, has_references=True)
    argv, cwd, env, mcp_json, mcp_file = captured_runs[-1]
    assert reply.session_id == '12345678-1234-1234-1234-123456789abc'
    assert reply.evidence_ids == ('ev-1', 'src-1')
    assert reply.model == 'mythos-magpie-0784554645'
    assert '--setting-sources' in argv and argv[argv.index('--setting-sources') + 1] == ''
    assert argv[argv.index('--tools') + 1] == ''
    assert argv[argv.index('--permission-mode') + 1] == 'plan'
    assert 'osvanta_capture' in mcp_json['mcpServers']
    assert env['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:3425'
    assert env['ANTHROPIC_AUTH_TOKEN'] == secret
    assert secret not in ' '.join(argv)
    assert not (tmp_path / mcp_file).exists()

    # 2. Project memory mode with cwd + --resume
    reply2 = chats.ask('a' * 48, '继续追问', lambda: False,
                       model='mythos-magpie-0784554645', cwd=proj_dir,
                       use_project_memory=True, session_id=reply.session_id)
    argv2, cwd2, _, _, _ = captured_runs[-1]
    assert cwd2 == str(proj_dir)
    assert '--setting-sources' not in argv2
    assert argv2[argv2.index('--tools') + 1] == 'Read,Grep,Glob'
    assert 'Read,Grep,Glob' in argv2[argv2.index('--allowedTools') + 1]
    assert argv2[argv2.index('--resume') + 1] == reply.session_id
    assert reply2.answer == '分析完毕 [ev-1] [src-1]'

    # 3. Error redacts gateway key
    monkeypatch.setattr('core.claude_chats.subprocess.Popen', make_popen(json.dumps({
        'is_error': True,
        'result': f'bad auth {secret}',
    }), returncode=1))
    with pytest.raises(BridgeError) as exc_info:
        chats.ask('a' * 48, 'question', lambda: False)
    assert secret not in str(exc_info.value) and '<redacted>' in str(exc_info.value)

    # 4. Pre-cancelled raises Cancelled
    with pytest.raises(Cancelled):
        chats.ask('a' * 48, 'question', lambda: True)


@pytest.mark.skipif(sys.platform != 'win32', reason='The assistant desktop UI is Windows-only')
def test_dual_backend_claude_magpie_end_to_end_and_persistence(
        qapp, monkeypatch, tmp_path, capture_listener):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox
    from gui import app_data, assistant
    from gui.main_window import MainWindow

    src_c = tmp_path / 'climate.c'
    src_c.write_text('if (ok) {\n    DemoMotorCmd = 42;\n}\n', encoding='utf-8')
    (tmp_path / 'assistant-project-agents.json').write_text(json.dumps({
        'agents': [{
            'name': 'E702',
            'version_pattern': r'_(V\d{4})(?:\.|$)',
            'releases': {
                'V1335': [{'kind': 'c', 'path': str(src_c),
                           'sha256': sha256(src_c.read_bytes()).hexdigest()}],
            },
        }],
    }), encoding='utf-8')

    models = [
        ClaudeModel('mythos-magpie-0784554645', 'GLM-5.4 · ZCode', ('low', 'high', 'max')),
        ClaudeModel('mythos-magpie-9189869295[1m]', 'GPT-6.1-Sol · Codex', ('low', 'medium', 'high', 'xhigh')),
    ]
    ask_calls = []
    dialogs = []
    session_id = '12345678-1234-1234-1234-123456789abc'

    monkeypatch.setattr(app_data, 'per_user_folder', lambda: tmp_path)
    monkeypatch.setattr(MainWindow, '_settings_folder', staticmethod(lambda: tmp_path))
    monkeypatch.setattr(assistant.DesktopChats, 'projects', lambda _self, cancel: [])
    monkeypatch.setattr(assistant.ClaudeChats, 'models', lambda _self, cancel=None: (models, 'Magpie (127.0.0.1:3425)'))
    monkeypatch.setattr(assistant.QDesktopServices, 'openUrl', lambda _url: True)

    def fake_ask(_self, scope, question, cancel, *, model='', effort='', cwd=None,
                 use_project_memory=True, session_id='', has_references=False, capture_directory=None):
        ask_calls.append((scope, question, model, effort, cwd, use_project_memory, session_id, has_references))
        lease = panel._shared_lease
        ev_res = lease._dispatch({'operation': 'osvanta_compare_events', 'arguments': ACTUATOR_KEYS})
        ev_id = ev_res['data']['evidence'][0]['id']
        ref_res = lease._dispatch({'operation': 'osvanta_lookup_reference', 'arguments': {'kind': 'c', 'query': 'DemoMotorCmd'}})
        src_id = ref_res['data']['matches'][0]['id']
        return ClaudeReply(
            session_id='12345678-1234-1234-1234-123456789abc',
            answer=f'针对「{question}」确认延迟，参考 [{ev_id}] 与代码 [{src_id}]。',
            evidence_ids=(ev_id, src_id),
            model=model or 'GLM-5.4',
        )

    def fake_exec(box):
        title = box.windowTitle()
        dialogs.append((title, box.text(), box.informativeText()))
        if title == '共享到 Claude (Magpie)':
            return QMessageBox.StandardButton.Yes
        return QMessageBox.StandardButton.Close

    monkeypatch.setattr(assistant.ClaudeChats, 'ask', fake_ask)
    monkeypatch.setattr(QMessageBox, 'exec', fake_exec)

    window = MainWindow('CATK', '00.00.99')
    panel = window.assistant_panel
    try:
        window.store = _actuator_store()
        window.measurement_path = 'road_V1335.csv'
        window.add_signals_to_plot(list(ACTUATOR_KEYS.values()))
        window._assistant_first_show(True)
        _wait(qapp, lambda: panel._desktop_request is None)

        # Default backend preserves Codex; switch to Claude (Magpie).
        assert panel.active_backend() == 'codex'
        panel.backend_combo.setCurrentIndex(panel.backend_combo.findData('claude'))
        _wait(qapp, lambda: panel._desktop_request is None)
        assert panel.active_backend() == 'claude'
        assert panel.claude_model_combo.count() == 2
        panel.claude_model_combo.setCurrentIndex(1)
        assert panel.claude_effort_combo.count() == 5  # 默认 + low/medium/high/xhigh

        # Bind reference project + check turn 1 consent.
        panel.ref_project_combo.setCurrentIndex(1)
        panel.question_input.setPlainText('为什么没跟上？')
        panel.claude_run_btn.click()
        _wait(qapp, lambda: panel._desktop_request is None)

        assert len(ask_calls) == 1
        assert ask_calls[0][2] == 'mythos-magpie-9189869295[1m]'
        assert ask_calls[0][6] == ''
        assert ask_calls[0][7] is True
        assert 'GPT-6.1-Sol' in dialogs[0][2]
        assert panel.codex_evidence_list.count() == 2
        assert panel.codex_evidence_list.item(0).text().startswith('[ev-1]')
        assert panel.codex_evidence_list.item(1).text().startswith('[src-1]')
        assert isinstance(panel.codex_evidence_list.item(1).data(Qt.ItemDataRole.UserRole), ReferenceEvidence)
        assert 'Claude 可读取本次授权' in panel.privacy_label.text()

        # Activate both waveform evidence and reference evidence.
        zoom_calls = []
        monkeypatch.setattr(window.plot_panel, 'center_on_time',
                            lambda t, h, **kw: zoom_calls.append((t, h)))
        panel.codex_evidence_list.itemActivated.emit(panel.codex_evidence_list.item(0))
        panel.codex_evidence_list.itemActivated.emit(panel.codex_evidence_list.item(1))
        assert len(zoom_calls) == 1
        assert any(title == '项目参考资料证据' for title, _, _ in dialogs)

        # Follow-up question on the same scope reuses session_id without re-consenting.
        lease_before = panel._shared_lease
        panel.question_input.setPlainText('那第二步阈值是多少？')
        panel.claude_run_btn.click()
        _wait(qapp, lambda: panel._desktop_request is None)
        assert len(ask_calls) == 2
        assert ask_calls[1][6] == session_id
        assert panel._shared_lease is lease_before
        assert sum(1 for t, _, _ in dialogs if t == '共享到 Claude (Magpie)') == 1

        # Desktop copy puts instructions + scope on clipboard.
        panel.claude_copy_desktop_btn.click()
        clip = qapp.clipboard().text()
        assert panel._shared_lease.scope in clip
        assert '那第二步阈值是多少？' in clip

        # Switching measurement revokes lease & resets session.
        scoped = lease_before.scope
        window._release_store()
        assert panel._shared_lease is None
        assert panel._claude_session_id == ''
        with pytest.raises(ValueError, match=UNAVAILABLE):
            query_capture(tmp_path / 'codex-captures', scoped, 'describe', {})
    finally:
        panel.shutdown()
        window.deleteLater()
        qapp.processEvents()

    # Backend & model selection persist across panel restarts.
    reopened = assistant.AssistantPanel(project_home=tmp_path)
    try:
        assert reopened.active_backend() == 'claude'
        assert reopened._claude_prefs['model'] == 'mythos-magpie-9189869295[1m]'
    finally:
        reopened.shutdown()
