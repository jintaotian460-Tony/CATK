# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Tony Tian (CATK)

"""Claude (Magpie) Harness integration over temporary read-only stdio MCP."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from uuid import UUID

from core.desktop_chats import EVIDENCE_ID, MAX_QUESTION, MAX_TURN_SECONDS, MCP_NAME
from core.rpc_transport import BridgeError, Cancelled


@dataclass(frozen=True)
class ClaudeGateway:
    base_url: str
    api_key: str
    auth_scheme: str = 'bearer'
    source: str = ''

    def __repr__(self) -> str:
        masked = '<redacted>' if self.api_key else ''
        return (
            f'ClaudeGateway(base_url={self.base_url!r}, api_key={masked!r}, '
            f'auth_scheme={self.auth_scheme!r}, source={self.source!r})'
        )


@dataclass(frozen=True)
class ClaudeModel:
    id: str
    display_name: str
    reasoning_levels: tuple[str, ...] = ()
    owned_by: str = ''


@dataclass(frozen=True)
class ClaudeReply:
    session_id: str
    answer: str
    evidence_ids: tuple[str, ...] = ()
    model: str = ''


def _gateway_config_dirs(local_appdata: Path | None) -> list[Path]:
    dirs: list[Path] = []
    if local_appdata is None:
        return dirs
    packages = local_appdata / 'Packages'
    if packages.is_dir():
        for candidate in sorted(packages.glob('Claude_*/LocalCache/Local/Claude-3p/configLibrary')):
            if candidate.is_dir():
                dirs.append(candidate)
    direct = local_appdata / 'Claude-3p' / 'configLibrary'
    if direct.is_dir():
        dirs.append(direct)
    return dirs


def discover_gateway(*, env=None, local_appdata: Path | None = None) -> ClaudeGateway | None:
    """Locate an explicit Anthropic-compatible gateway (env or Claude Desktop 3p)."""
    environ = os.environ if env is None else env
    base_url = (
        environ.get('CATK_CLAUDE_BASE_URL')
        or environ.get('ANTHROPIC_BASE_URL')
        or ''
    ).strip()
    api_key = (
        environ.get('CATK_CLAUDE_API_KEY')
        or environ.get('ANTHROPIC_AUTH_TOKEN')
        or environ.get('ANTHROPIC_API_KEY')
        or ''
    ).strip()
    if base_url:
        scheme = 'bearer' if (
            environ.get('ANTHROPIC_AUTH_TOKEN') or environ.get('CATK_CLAUDE_API_KEY')
        ) else 'x-api-key'
        return ClaudeGateway(base_url, api_key, scheme, 'env')

    local = local_appdata
    if local is None and environ.get('LOCALAPPDATA'):
        local = Path(environ['LOCALAPPDATA'])
    for lib in _gateway_config_dirs(local):
        try:
            meta = json.loads((lib / '_meta.json').read_text(encoding='utf-8'))
            applied_id = meta.get('appliedId') if isinstance(meta, dict) else None
            if (not isinstance(applied_id, str) or not applied_id
                    or '/' in applied_id or '\\' in applied_id or '..' in applied_id):
                continue
            cfg = json.loads((lib / f'{applied_id}.json').read_text(encoding='utf-8'))
            if not isinstance(cfg, dict):
                continue
            url = str(cfg.get('inferenceGatewayBaseUrl') or '').strip()
            key = str(cfg.get('inferenceGatewayApiKey') or '').strip()
            scheme = str(cfg.get('inferenceGatewayAuthScheme') or 'bearer').strip()
            if url:
                return ClaudeGateway(url, key, scheme or 'bearer', str(lib.parent.name))
        except (OSError, ValueError, TypeError):
            continue
    return None


def list_models(gateway: ClaudeGateway | None = None, *,
                settings_path: Path | None = None,
                timeout: float = 3.0) -> list[ClaudeModel]:
    """Fetch live models from *gateway* (e.g. Magpie /v1/models), falling back to settings.json."""
    if gateway is not None and gateway.base_url.startswith(('http://', 'https://')):
        url = gateway.base_url.rstrip('/') + '/v1/models'
        req = urllib.request.Request(url)
        if gateway.api_key:
            req.add_header('Authorization', f'Bearer {gateway.api_key}')
            if gateway.auth_scheme.lower() != 'bearer':
                req.add_header('x-api-key', gateway.api_key)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode('utf-8', errors='replace'))
            rows = payload.get('data') if isinstance(payload, dict) else None
            if isinstance(rows, list):
                models: list[ClaudeModel] = []
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                        continue
                    levels = row.get('reasoning_levels')
                    if not isinstance(levels, list):
                        levels = []
                    models.append(ClaudeModel(
                        id=row['id'],
                        display_name=str(row.get('display_name') or row['id']),
                        reasoning_levels=tuple(str(level) for level in levels if isinstance(level, str)),
                        owned_by=str(row.get('owned_by') or ''),
                    ))
                if models:
                    return models
        except (OSError, urllib.error.URLError, ValueError, TypeError):
            pass

    cfg_path = settings_path or (Path.home() / '.claude' / 'settings.json')
    try:
        data = json.loads(cfg_path.read_text(encoding='utf-8'))
        model_settings = data.get('modelSettings') if isinstance(data, dict) else None
        if isinstance(model_settings, dict):
            return [
                ClaudeModel(id=mid, display_name=mid, reasoning_levels=('low', 'medium', 'high'))
                for mid in model_settings if isinstance(mid, str) and mid.strip()
            ]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, '<redacted>')
    return text


class ClaudeChats:
    """Invoke Claude Code CLI against an explicit, revocable CaptureLease."""

    def __init__(self, directory: Path, *, executable: str | None = None,
                 settings_path: Path | None = None, local_appdata: Path | None = None) -> None:
        self.directory = directory.resolve()
        self.executable = executable or os.environ.get('CATK_CLAUDE_EXE')
        self.settings_path = Path(settings_path) if settings_path is not None else None
        self.local_appdata = Path(local_appdata) if local_appdata is not None else None
        self._packaged = getattr(sys, 'frozen', False)
        self._adapter_path = Path(__file__).resolve().parents[1] / 'tools' / 'osvanta_capture_mcp.py'
        exe_path = Path(sys.executable).resolve()
        if self._packaged:
            self.mcp_command = exe_path.with_name('OsvantaCaptureMCP.exe')
        else:
            self.mcp_command = exe_path

    def _mcp_args(self, capture_dir: Path) -> list[str]:
        if self._packaged:
            return [str(capture_dir)]
        return ['-B', str(self._adapter_path), str(capture_dir)]

    def _command(self) -> str:
        if self.executable:
            try:
                return str(Path(self.executable).resolve(strict=True))
            except OSError as exc:
                raise BridgeError('未找到指定的 Claude CLI，请检查 CATK_CLAUDE_EXE。') from exc
        found = shutil.which('claude')
        if found:
            return found
        fallback = Path.home() / '.local' / 'bin' / ('claude.exe' if os.name == 'nt' else 'claude')
        if fallback.is_file():
            return str(fallback)
        raise BridgeError('未找到 Claude CLI（claude.exe），请先安装 Claude Code。')

    def models(self, cancel=None) -> tuple[list[ClaudeModel], str]:
        if cancel is not None and cancel():
            raise Cancelled('已取消。')
        gateway = discover_gateway(local_appdata=self.local_appdata)
        items = list_models(gateway, settings_path=self.settings_path)
        if gateway is not None and gateway.base_url:
            host = gateway.base_url.removeprefix('http://').removeprefix('https://').rstrip('/')
            return items, f'Magpie ({host})'
        if items:
            return items, 'settings.json'
        return items, 'Claude 默认'

    def build_instructions(self, scope: str, *, has_references: bool = False) -> str:
        instructions = (
            f'CATK 已授权当前分析访问一个只读临时波形快照。请调用工具 mcp__{MCP_NAME}__query_capture'
            f'（或工具 {MCP_NAME} / query_capture），参数 capture={scope!r}。'
            '先调用 operation="describe", arguments={} 获取允许的查询参数，'
            '再对照目标、下发指令、状态与实测反馈。清晰区分「未变化」「无样本」「原因未确认」。'
            '在回答中直接引用工具返回的 ev- 或 src- 编号（如 [ev-1]、[src-1]），便于 CATK 双击定位。'
            '若快照已撤销，请提示用户重新授权。'
        )
        if has_references:
            instructions += (
                '当前快照已绑定项目参考资料，可通过 osvanta_lookup_reference 按类型'
                '（c/a2l/dbc/requirement）检索已授权版本的代码或需求，并引用工具返回的 src- 编号。'
            )
        return instructions

    def build_desktop_prompt(self, scope: str, question: str, *,
                             has_references: bool = False) -> str:
        return (
            f'{self.build_instructions(scope, has_references=has_references)}\n\n'
            f'用户问题：{question.strip()}'
        )

    def desktop_mcp_config_snippet(self, capture_dir: Path | None = None) -> str:
        target = (capture_dir or self.directory).resolve()
        payload = {
            'mcpServers': {
                MCP_NAME: {
                    'command': str(self.mcp_command),
                    'args': self._mcp_args(target),
                }
            }
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _child_env(gateway: ClaudeGateway | None) -> dict[str, str]:
        env = dict(os.environ)
        env.pop('CLAUDECODE', None)
        if gateway is not None and gateway.base_url:
            env.setdefault('ANTHROPIC_BASE_URL', gateway.base_url)
            if gateway.api_key:
                env.setdefault('ANTHROPIC_AUTH_TOKEN', gateway.api_key)
                if gateway.auth_scheme.lower() != 'bearer':
                    env.setdefault('ANTHROPIC_API_KEY', gateway.api_key)
        return env

    def ask(self, scope: str, question: str, cancel, *, model: str = '', effort: str = '',
            cwd: Path | None = None, use_project_memory: bool = True,
            session_id: str = '', has_references: bool = False,
            capture_directory: Path | None = None) -> ClaudeReply:
        text = question.strip()
        if not text or len(question) > MAX_QUESTION:
            raise BridgeError(f'请输入 1 至 {MAX_QUESTION} 字的分析问题。')
        if cancel is not None and cancel():
            raise Cancelled('已取消。')

        resumed_id = str(UUID(session_id)) if session_id else ''
        exe = self._command()
        gateway = discover_gateway(local_appdata=self.local_appdata)
        env = self._child_env(gateway)
        work = self.directory.parent / 'claude-shared-work'
        work.mkdir(parents=True, exist_ok=True)
        capture_dir = (capture_directory or self.directory).resolve()

        mcp_payload = {
            'mcpServers': {
                MCP_NAME: {
                    'command': str(self.mcp_command),
                    'args': self._mcp_args(capture_dir),
                }
            }
        }
        mcp_file: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=work, prefix='claude-mcp-', suffix='.json',
                delete=False, mode='w', encoding='utf-8',
            ) as stream:
                json.dump(mcp_payload, stream, ensure_ascii=False)
                mcp_file = Path(stream.name)

            argv = [
                exe, '-p',
                '--output-format', 'json',
                '--strict-mcp-config',
                '--mcp-config', str(mcp_file),
                '--permission-mode', 'plan',
            ]
            if model:
                argv.extend(['--model', model])
            if effort:
                argv.extend(['--effort', effort])
            if resumed_id:
                argv.extend(['--resume', resumed_id])
            if cwd is not None and cwd.is_dir() and use_project_memory:
                run_cwd = str(cwd)
                argv.extend([
                    '--tools', 'Read,Grep,Glob',
                    '--allowedTools', f'mcp__{MCP_NAME}__query_capture,Read,Grep,Glob',
                ])
            else:
                run_cwd = str(work)
                argv.extend([
                    '--tools', '',
                    '--allowedTools', f'mcp__{MCP_NAME}__query_capture',
                    '--setting-sources', '',
                ])
            argv.extend([
                '--append-system-prompt',
                self.build_instructions(scope, has_references=has_references),
                text,
            ])

            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=run_cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                )
            except OSError as exc:
                raise BridgeError('无法启动 Claude CLI，请检查安装。') from exc

            out_chunks: list[str] = []
            err_chunks: list[str] = []

            def _drain(pipe, sink: list[str]) -> None:
                try:
                    sink.append(pipe.read())
                finally:
                    pipe.close()

            t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
            t_out.start()
            t_err.start()

            deadline = time.monotonic() + MAX_TURN_SECONDS
            while proc.poll() is None:
                if cancel is not None and cancel():
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise Cancelled('已取消。')
                if time.monotonic() >= deadline:
                    proc.kill()
                    raise BridgeError('Claude 分析超时；已撤销本次取数。')
                time.sleep(0.1)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            stdout = ''.join(out_chunks).strip()
            stderr = ''.join(err_chunks).strip()
        finally:
            if mcp_file is not None:
                mcp_file.unlink(missing_ok=True)

        secret = gateway.api_key if gateway is not None else ''
        try:
            payload = json.loads(stdout) if stdout else {}
        except ValueError:
            payload = {}

        if proc.returncode != 0 or payload.get('is_error'):
            detail = (payload.get('result') if isinstance(payload, dict) else '') or stderr or stdout or f'退出码 {proc.returncode}'
            detail = _redact_secret(str(detail).strip()[:300], secret)
            raise BridgeError(f'Claude 分析失败：{detail}')

        answer = str(payload.get('result') or '')[:24_000]
        sid = str(payload.get('session_id') or resumed_id or '')
        ids = tuple(dict.fromkeys(EVIDENCE_ID.findall(answer)))
        usage = payload.get('modelUsage')
        used_model = next(iter(usage), model) if isinstance(usage, dict) and usage else model
        return ClaudeReply(session_id=sid, answer=answer, evidence_ids=ids, model=used_model)
