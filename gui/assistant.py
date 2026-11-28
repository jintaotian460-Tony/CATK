# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Tony Tian (CATK)

"""The analysis assistant: a docked panel that analyses what is currently
on the plot, shows findings with evidence, and navigates the plot back to
each piece of evidence.

Local analysis reads decoded signals. The optional Agent uses a detached,
user-approved signal and time scope.
"""
from __future__ import annotations

import json
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.assistant_analysis import (
    AnalysisContext, AnalysisResult, Evidence, Finding, MAX_ANALYSIS_KEYS,
    analyze, measurement_source_id,
)
from core.assistant_tools import AnalysisTools
from core.claude_chats import ClaudeChats, ClaudeModel, ClaudeReply
from core.desktop_chats import DesktopChats, DesktopProject, MAX_QUESTION, chat_url
from core.project_agent import (
    BoundProject, ProjectAgent, ReferenceEvidence, bind_project,
    catalog_load_safe, catalog_path, ensure_catalog_file,
)
from core.rpc_transport import BridgeError, Cancelled
from core.shared_capture import CaptureLease
from gui.ui_style import ASSISTANT_PANEL_QSS

#: How the statistics range names itself, mapped to the panel's language.
_RANGE_LABELS = {
    'between the cursors': '双光标之间',
    'in the visible range': '可见范围',
}

def _fmt(value: float) -> str:
    return f'{value:.6g}'


# ── Context capture ────────────────────────────────────────────────────────

def capture_context(window) -> AnalysisContext:
    """Snapshot the analysis context of a MainWindow: the selected rows of
    the plot's signal table (every plotted signal when none is selected),
    and the same range its statistics columns use — between the cursors
    when both are on, else the visible range, else the whole recording.
    """
    panel = getattr(window, 'plot_panel', None)
    path = getattr(window, 'measurement_path', None) or ''
    keys: list[str] = []
    if panel is not None:
        keys = list(panel.selected_keys()) or list(panel.plotted_keys())
    rng = panel.statistics_range() if panel is not None else None
    if rng is not None:
        t0, t1, source = float(rng[0]), float(rng[1]), rng[2]
        label = _RANGE_LABELS.get(source, source)
    else:
        t0 = t1 = None
        label = '全程'
    store = getattr(window, 'store', None)
    return AnalysisContext(measurement=Path(path).name if path else '',
                           keys=tuple(keys), t0=t0, t1=t1, range_label=label,
                           source_id=measurement_source_id(store) if store is not None else '')


# ── Worker thread ──────────────────────────────────────────────────────────

class _AnalysisWorker(QObject):
    finished = Signal(object)
    failed = Signal(object, str)

    def __init__(self, store, context: AnalysisContext, cancel_check) -> None:
        super().__init__()
        self._store = store
        self._context = context
        self._cancel_check = cancel_check

    @Slot()
    def run(self) -> None:
        try:
            result = analyze(self._store, self._context,
                             cancel=self._cancel_check)
        except Exception as exc:  # the panel reports it; the app stays up
            self.failed.emit(self._context, f'{type(exc).__name__}: {exc}')
            return
        self.finished.emit(result)


# ── Agent worker (owns the Codex session off the GUI thread) ───────────────

@dataclass(frozen=True)
class _DesktopRequest:
    cancel: threading.Event
    question: str = ''
    scope: str = ''
    thread_id: str = ''
    project: DesktopProject | None = None
    has_references: bool = False
    backend: str = 'codex'
    claude_op: str = ''
    model: str = ''
    effort: str = ''
    cwd: Path | None = None
    use_project_memory: bool = True
    session_id: str = ''


class _DesktopWorker(QObject):
    answer_ready = Signal(object, object)
    failed = Signal(object, str)
    start_request = Signal(object)

    def __init__(self, desktop: DesktopChats, claude: ClaudeChats | None = None) -> None:
        super().__init__()
        self._desktop = desktop
        self._claude = claude
        self.start_request.connect(self.run)

    @Slot(object)
    def run(self, request: _DesktopRequest) -> None:
        cancelled = request.cancel.is_set
        try:
            if cancelled():
                raise Cancelled('已取消。')
            if request.backend == 'claude':
                if self._claude is None:
                    raise BridgeError('Claude 后端不可用。')
                if request.claude_op == 'models':
                    result = self._claude.models(cancelled)
                else:
                    result = self._claude.ask(
                        request.scope,
                        request.question,
                        cancelled,
                        model=request.model,
                        effort=request.effort,
                        cwd=request.cwd,
                        use_project_memory=request.use_project_memory,
                        session_id=request.session_id,
                        has_references=request.has_references,
                    )
            elif request.thread_id:
                result = self._desktop.read(request.thread_id, cancelled)
            elif request.scope:
                kwargs = {'project': request.project}
                if request.has_references:
                    kwargs['has_references'] = True
                result = self._desktop.create(request.scope, request.question, cancelled, **kwargs)
            else:
                result = self._desktop.projects(cancelled)
            if cancelled():
                raise Cancelled('已取消。')
        except BridgeError as exc:
            self.failed.emit(request, str(exc))
        except Exception as exc:
            self.failed.emit(request, f'请求失败（{type(exc).__name__}）。')
        else:
            self.answer_ready.emit(request, result)


# ── Panel ──────────────────────────────────────────────────────────────────

class AssistantPanel(QWidget):
    """The assistant's content widget; the MainWindow docks it. Shows the
    captured context, runs the local analyzer off the GUI thread, lists
    findings and evidence, and emits :attr:`evidenceActivated` for the
    window to zoom the plot. :attr:`recaptureRequested` fires from the
    capture button."""

    PRIVACY_NOTE = '本地分析的数据留在本机'
    evidenceActivated = Signal(object)
    recaptureRequested = Signal()
    shareRequested = Signal(str, object)
    claudeRequested = Signal(str)
    claudeDesktopCopyRequested = Signal(str)

    def __init__(self, parent: QWidget | None = None, *,
                 project_home: Path | None = None,
                 legacy_home: Path | None = None) -> None:
        super().__init__(parent)
        self.setObjectName('AssistantPanel')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(ASSISTANT_PANEL_QSS)
        self.setMinimumWidth(330)
        self._context: AnalysisContext | None = None
        self._running = False
        self._cancelled = False
        self._thread: QThread | None = None
        self._worker: _AnalysisWorker | None = None
        self._last_store = None
        self._last_measurement_path = ''
        self._ref_home = Path(project_home) if project_home is not None else None
        self._ref_agents: dict[str, ProjectAgent] = {}
        self._ref_error = ''

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 8)
        layout.setSpacing(8)

        # ── Context card ───────────────────────────────────────────────────
        context_card = QFrame()
        context_card.setObjectName('contextCard')
        ctx_layout = QVBoxLayout(context_card)
        ctx_layout.setContentsMargins(10, 8, 10, 8)
        ctx_layout.setSpacing(5)

        ctx_head = QHBoxLayout()
        ctx_head.setContentsMargins(0, 0, 0, 0)
        ctx_title = QLabel('本次分析上下文')
        ctx_title.setObjectName('sectionTitle')
        ctx_head.addWidget(ctx_title)
        ctx_head.addStretch(1)
        self.capture_btn = QPushButton('捕获当前上下文')
        self.capture_btn.setToolTip('把当前选中的信号与时间范围（双光标之间，'
                                    '否则可见范围）固定为本次分析的上下文')
        self.capture_btn.clicked.connect(self.recaptureRequested.emit)
        ctx_head.addWidget(self.capture_btn)
        ctx_layout.addLayout(ctx_head)

        self.context_label = QLabel('（尚未捕获）')
        self.context_label.setObjectName('mutedCaption')
        self.context_label.setWordWrap(True)
        ctx_layout.addWidget(self.context_label)

        self.status_label = QLabel('空闲')
        self.status_label.setObjectName('statusPill')
        self.status_label.setWordWrap(True)
        ctx_layout.addWidget(self.status_label)
        layout.addWidget(context_card)

        # ── Tabbed workspace (Local vs. Codex) ─────────────────────────────
        self.mode_tabs = QTabWidget()
        self.mode_tabs.setObjectName('assistantTabs')
        layout.addWidget(self.mode_tabs, stretch=1)

        local_tab = QWidget()
        local_layout = QVBoxLayout(local_tab)
        local_layout.setContentsMargins(8, 8, 8, 8)
        local_layout.setSpacing(6)

        local_actions = QHBoxLayout()
        local_actions.setContentsMargins(0, 0, 0, 0)
        local_actions.setSpacing(6)
        self.run_btn = QPushButton('开始分析')
        self.run_btn.setObjectName('primaryBtn')
        self.run_btn.setToolTip('对上下文里的信号做本地只读分析')
        self.run_btn.clicked.connect(self._on_run_clicked)
        self.stop_btn = QPushButton('停止')
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_analysis)
        local_actions.addWidget(self.run_btn)
        local_actions.addWidget(self.stop_btn)
        local_actions.addStretch(1)
        local_layout.addLayout(local_actions)

        local_split = QSplitter(Qt.Orientation.Vertical)
        local_split.setChildrenCollapsible(False)

        findings_pane = QWidget()
        findings_layout = QVBoxLayout(findings_pane)
        findings_layout.setContentsMargins(0, 2, 0, 2)
        findings_layout.setSpacing(4)
        res_title = QLabel('分析结果')
        res_title.setObjectName('sectionTitle')
        findings_layout.addWidget(res_title)
        self.findings_box = QTextEdit()
        self.findings_box.setReadOnly(True)
        self.findings_box.setPlaceholderText('点击「开始分析」对当前信号做本地只读分析。')
        findings_layout.addWidget(self.findings_box, stretch=1)
        local_split.addWidget(findings_pane)

        evidence_pane = QWidget()
        evidence_layout = QVBoxLayout(evidence_pane)
        evidence_layout.setContentsMargins(0, 4, 0, 0)
        evidence_layout.setSpacing(4)
        ev_title = QLabel('证据（双击定位到波形）')
        ev_title.setObjectName('sectionTitle')
        evidence_layout.addWidget(ev_title)
        self.evidence_list = QListWidget()
        self.evidence_list.itemActivated.connect(self._evidence_activated)
        evidence_layout.addWidget(self.evidence_list, stretch=1)
        local_split.addWidget(evidence_pane)
        local_split.setStretchFactor(0, 3)
        local_split.setStretchFactor(1, 2)
        local_layout.addWidget(local_split, stretch=1)
        self.mode_tabs.addTab(local_tab, '本地分析')

        self._desktop = (
            DesktopChats(
                project_home / 'codex-captures',
                legacy_directory=(Path(legacy_home) / 'codex-captures'
                                  if legacy_home is not None else None),
            )
            if project_home is not None and sys.platform == 'win32' else None
        )
        self._claude = (
            ClaudeChats(project_home / 'codex-captures')
            if project_home is not None and sys.platform == 'win32' else None
        )
        self._shared_lease: CaptureLease | None = None
        self._shared_chat_id = ''
        self._shared_question = ''
        self._claude_session_id = ''
        self._claude_history: list[tuple[str, str, str]] = []
        self._claude_models_loaded = False
        self._claude_models_source = ''
        self._desktop_request: _DesktopRequest | None = None
        self._desktop_thread: QThread | None = None
        self._desktop_worker: _DesktopWorker | None = None
        self._shutting_down = False
        if self._desktop is not None:
            self._project_file = project_home / 'assistant-codex-project.txt'
            try:
                self._project_id = self._project_file.read_text(encoding='utf-8').strip()
            except (OSError, UnicodeError):
                self._project_id = ''
            self._claude_prefs_file = project_home / 'assistant-claude-prefs.json'
            self._claude_prefs = self._load_claude_prefs()

            codex_tab = QWidget()
            codex_layout = QVBoxLayout(codex_tab)
            codex_layout.setContentsMargins(8, 8, 8, 8)
            codex_layout.setSpacing(6)

            ref_card = QFrame()
            ref_card.setObjectName('refCard')
            ref_card_layout = QVBoxLayout(ref_card)
            ref_card_layout.setContentsMargins(8, 7, 8, 7)
            ref_card_layout.setSpacing(5)

            backend_row = QHBoxLayout()
            backend_row.setContentsMargins(0, 0, 0, 0)
            backend_row.setSpacing(6)
            backend_row.addWidget(QLabel('分析后端'))
            self.backend_combo = QComboBox()
            self.backend_combo.setAccessibleName('AI 分析后端')
            self.backend_combo.addItem('Codex 桌面端', 'codex')
            self.backend_combo.addItem('Claude (Magpie)', 'claude')
            saved_backend = self._claude_prefs.get('backend', 'codex')
            backend_idx = self.backend_combo.findData(saved_backend)
            self.backend_combo.setCurrentIndex(backend_idx if backend_idx >= 0 else 0)
            self.backend_combo.currentIndexChanged.connect(self._on_backend_changed)
            backend_row.addWidget(self.backend_combo, stretch=1)
            ref_card_layout.addLayout(backend_row)

            self._codex_controls = QWidget()
            codex_ctrl_layout = QVBoxLayout(self._codex_controls)
            codex_ctrl_layout.setContentsMargins(0, 0, 0, 0)
            codex_ctrl_layout.setSpacing(5)
            projects = QHBoxLayout()
            projects.setContentsMargins(0, 0, 0, 0)
            projects.setSpacing(6)
            projects.addWidget(QLabel('Codex 项目'))
            self.codex_project_combo = QComboBox()
            self.codex_project_combo.setAccessibleName('Codex 项目')
            self.codex_project_combo.setPlaceholderText('请选择项目')
            self.codex_project_combo.currentIndexChanged.connect(self._change_codex_project)
            projects.addWidget(self.codex_project_combo, stretch=1)
            self.refresh_projects_btn = QPushButton('刷新项目')
            self.refresh_projects_btn.clicked.connect(self.refresh_codex_projects)
            projects.addWidget(self.refresh_projects_btn)
            codex_ctrl_layout.addLayout(projects)
            ref_card_layout.addWidget(self._codex_controls)

            self._claude_controls = QWidget()
            claude_ctrl_layout = QVBoxLayout(self._claude_controls)
            claude_ctrl_layout.setContentsMargins(0, 0, 0, 0)
            claude_ctrl_layout.setSpacing(5)

            claude_model_row = QHBoxLayout()
            claude_model_row.setContentsMargins(0, 0, 0, 0)
            claude_model_row.setSpacing(6)
            claude_model_row.addWidget(QLabel('Magpie 模型'))
            self.claude_model_combo = QComboBox()
            self.claude_model_combo.setAccessibleName('Claude 模型')
            self.claude_model_combo.setPlaceholderText('点击刷新加载模型')
            self.claude_model_combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            self.claude_model_combo.setMinimumContentsLength(14)
            self.claude_model_combo.currentIndexChanged.connect(self._on_claude_model_changed)
            claude_model_row.addWidget(self.claude_model_combo, stretch=1)
            self.claude_refresh_models_btn = QPushButton('刷新')
            self.claude_refresh_models_btn.clicked.connect(self.refresh_claude_models)
            claude_model_row.addWidget(self.claude_refresh_models_btn)
            claude_ctrl_layout.addLayout(claude_model_row)

            claude_cwd_row = QHBoxLayout()
            claude_cwd_row.setContentsMargins(0, 0, 0, 0)
            claude_cwd_row.setSpacing(6)
            claude_cwd_row.addWidget(QLabel('工作目录'))
            self.claude_cwd_combo = QComboBox()
            self.claude_cwd_combo.setAccessibleName('Claude 工作目录')
            self.claude_cwd_combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            self.claude_cwd_combo.setMinimumContentsLength(12)
            self._populate_claude_cwds()
            self.claude_cwd_combo.currentIndexChanged.connect(self._on_claude_cwd_changed)
            claude_cwd_row.addWidget(self.claude_cwd_combo, stretch=1)
            self.claude_browse_cwd_btn = QPushButton('选择…')
            self.claude_browse_cwd_btn.clicked.connect(self._browse_claude_cwd)
            claude_cwd_row.addWidget(self.claude_browse_cwd_btn)
            claude_ctrl_layout.addLayout(claude_cwd_row)

            claude_mem_row = QHBoxLayout()
            claude_mem_row.setContentsMargins(0, 0, 0, 0)
            claude_mem_row.setSpacing(6)
            claude_mem_row.addWidget(QLabel('思考强度'))
            self.claude_effort_combo = QComboBox()
            self.claude_effort_combo.setAccessibleName('思考强度')
            self.claude_effort_combo.addItem('默认', '')
            self.claude_effort_combo.currentIndexChanged.connect(self._on_claude_effort_changed)
            claude_mem_row.addWidget(self.claude_effort_combo)
            self.claude_memory_checkbox = QCheckBox('项目记忆 (只读)')
            self.claude_memory_checkbox.setChecked(
                bool(self._claude_prefs.get('use_project_memory', True))
            )
            self.claude_memory_checkbox.setToolTip(
                '选择工作目录后以只读方式带入 CLAUDE.md / MEMORY.md 并允许只读 Read/Grep；'
                '关闭或未选目录时完全纯净隔离。'
            )
            self.claude_memory_checkbox.toggled.connect(self._on_claude_memory_toggled)
            claude_mem_row.addWidget(self.claude_memory_checkbox, stretch=1)
            self.claude_new_session_btn = QPushButton('新对话')
            self.claude_new_session_btn.setToolTip('清空本轮 Claude 多轮会话上下文，重新开始')
            self.claude_new_session_btn.clicked.connect(self._new_claude_session)
            claude_mem_row.addWidget(self.claude_new_session_btn)
            claude_ctrl_layout.addLayout(claude_mem_row)
            ref_card_layout.addWidget(self._claude_controls)

            refs = QHBoxLayout()
            refs.setContentsMargins(0, 0, 0, 0)
            refs.setSpacing(6)
            refs.addWidget(QLabel('参考资料'))
            self.ref_project_combo = QComboBox()
            self.ref_project_combo.setAccessibleName('项目参考资料')
            self.ref_project_combo.addItem('不绑定资料', None)
            self.ref_project_combo.currentIndexChanged.connect(self._on_ref_project_changed)
            refs.addWidget(self.ref_project_combo, stretch=1)
            self.ref_version_combo = QComboBox()
            self.ref_version_combo.setAccessibleName('参考版本')
            self.ref_version_combo.addItem('自动识别', '')
            self.ref_version_combo.setEnabled(False)
            self.ref_version_combo.currentIndexChanged.connect(self._on_ref_version_changed)
            refs.addWidget(self.ref_version_combo)
            ref_card_layout.addLayout(refs)

            ref_footer = QHBoxLayout()
            ref_footer.setContentsMargins(0, 0, 0, 0)
            ref_footer.setSpacing(6)
            self.ref_status_label = QLabel('未绑定项目参考资料')
            self.ref_status_label.setObjectName('mutedCaption')
            self.ref_status_label.setWordWrap(True)
            ref_footer.addWidget(self.ref_status_label, stretch=1)
            self.ref_reload_btn = QPushButton('刷新')
            self.ref_reload_btn.clicked.connect(self.reload_reference_catalog)
            ref_footer.addWidget(self.ref_reload_btn)
            self.ref_config_btn = QPushButton('配置…')
            self.ref_config_btn.setToolTip('打开项目参考资料目录与 assistant-project-agents.json')
            self.ref_config_btn.clicked.connect(self._open_reference_config)
            ref_footer.addWidget(self.ref_config_btn)
            ref_card_layout.addLayout(ref_footer)
            codex_layout.addWidget(ref_card)

            self.question_input = QPlainTextEdit()
            self.question_input.setPlaceholderText('例如：目标变了，执行器为什么没跟上？')
            self.question_input.setFixedHeight(60)
            codex_layout.addWidget(self.question_input)

            self._codex_actions = QWidget()
            share_buttons = QHBoxLayout(self._codex_actions)
            share_buttons.setContentsMargins(0, 0, 0, 0)
            share_buttons.setSpacing(6)
            self.share_btn = QPushButton('在 Codex 中分析')
            self.share_btn.setObjectName('primaryBtn')
            self.share_btn.clicked.connect(self._on_share_clicked)
            self.read_chat_btn = QPushButton('刷新聊天')
            self.read_chat_btn.clicked.connect(self._read_shared_chat)
            self.revoke_btn = QPushButton('撤销取数')
            self.revoke_btn.setObjectName('dangerBtn')
            self.revoke_btn.clicked.connect(self._revoke_clicked)
            self.cancel_codex_btn = QPushButton('取消')
            self.cancel_codex_btn.clicked.connect(self._cancel_desktop)
            setup_btn = QPushButton('配置共享')
            setup_btn.setToolTip('复制注册 CATK 捕获工具的 PowerShell 命令')
            setup_btn.clicked.connect(self._copy_share_setup)
            for button in (self.share_btn, self.read_chat_btn, self.revoke_btn,
                           self.cancel_codex_btn):
                share_buttons.addWidget(button)
            share_buttons.addStretch(1)
            share_buttons.addWidget(setup_btn)
            codex_layout.addWidget(self._codex_actions)

            self._claude_actions = QWidget()
            claude_buttons = QHBoxLayout(self._claude_actions)
            claude_buttons.setContentsMargins(0, 0, 0, 0)
            claude_buttons.setSpacing(6)
            self.claude_run_btn = QPushButton('用 Claude 分析')
            self.claude_run_btn.setObjectName('primaryBtn')
            self.claude_run_btn.clicked.connect(self._on_claude_run_clicked)
            self.claude_stop_btn = QPushButton('取消')
            self.claude_stop_btn.clicked.connect(self._cancel_desktop)
            self.claude_revoke_btn = QPushButton('撤销取数')
            self.claude_revoke_btn.setObjectName('dangerBtn')
            self.claude_revoke_btn.clicked.connect(self._revoke_clicked)
            self.claude_copy_desktop_btn = QPushButton('复制给桌面版')
            self.claude_copy_desktop_btn.setToolTip(
                '开启本机捕获授权并复制提示词，可直接粘贴到 Claude Desktop 窗口'
            )
            self.claude_copy_desktop_btn.clicked.connect(self._on_claude_copy_desktop_clicked)
            for button in (self.claude_run_btn, self.claude_stop_btn, self.claude_revoke_btn):
                claude_buttons.addWidget(button)
            claude_buttons.addStretch(1)
            claude_buttons.addWidget(self.claude_copy_desktop_btn)
            codex_layout.addWidget(self._claude_actions)

            codex_split = QSplitter(Qt.Orientation.Vertical)
            codex_split.setChildrenCollapsible(False)

            reply_pane = QWidget()
            reply_layout = QVBoxLayout(reply_pane)
            reply_layout.setContentsMargins(0, 2, 0, 2)
            reply_layout.setSpacing(4)
            self._reply_title = QLabel('Codex 回复')
            self._reply_title.setObjectName('sectionTitle')
            reply_layout.addWidget(self._reply_title)
            self.codex_reply_box = QTextEdit()
            self.codex_reply_box.setReadOnly(True)
            self.codex_reply_box.setPlaceholderText('在 Codex 中发起分析后，回复会同步显示在此处。')
            reply_layout.addWidget(self.codex_reply_box, stretch=1)
            codex_split.addWidget(reply_pane)

            cev_pane = QWidget()
            cev_layout = QVBoxLayout(cev_pane)
            cev_layout.setContentsMargins(0, 4, 0, 0)
            cev_layout.setSpacing(4)
            self._cev_title = QLabel('证据（双击定位波形或查看资料）')
            self._cev_title.setObjectName('sectionTitle')
            cev_layout.addWidget(self._cev_title)
            self.codex_evidence_list = QListWidget()
            self.codex_evidence_list.itemActivated.connect(self._evidence_activated)
            cev_layout.addWidget(self.codex_evidence_list, stretch=1)
            codex_split.addWidget(cev_pane)
            codex_split.setStretchFactor(0, 3)
            codex_split.setStretchFactor(1, 2)
            codex_layout.addWidget(codex_split, stretch=1)

            self.mode_tabs.addTab(codex_tab, 'AI 协同')
            self._apply_backend_visibility()
            self.reload_reference_catalog()

        self.privacy_label = QLabel(self.PRIVACY_NOTE)
        self.privacy_label.setObjectName('mutedCaption')
        self.privacy_label.setWordWrap(True)
        layout.addWidget(self.privacy_label)
        self._update_desktop_buttons()

    def _fill_codex_projects(self, projects) -> None:
        combo = self.codex_project_combo
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem('不归入项目')
            selected = 0 if not self._project_id else -1
            for project in projects:
                combo.addItem(project.name, project)
                index = combo.count() - 1
                combo.setItemData(index, '\n'.join(map(str, project.roots)), Qt.ItemDataRole.ToolTipRole)
                if project.id == self._project_id:
                    selected = index
            combo.setCurrentIndex(selected)
        finally:
            combo.blockSignals(blocked)
        self._show_project_path()
        self._update_desktop_buttons()

    def _show_project_path(self) -> None:
        project = self.codex_project_combo.currentData()
        self.codex_project_combo.setToolTip('\n'.join(map(str, project.roots)) if project else '')

    def _change_codex_project(self) -> None:
        project = self.codex_project_combo.currentData()
        self._project_id = project.id if project else ''
        self._show_project_path()
        if self._shared_chat_id:
            self.findings_box.clear()
            if self._desktop is not None:
                self.codex_reply_box.clear()
        self.revoke_shared()
        try:
            self._project_file.parent.mkdir(parents=True, exist_ok=True)
            self._project_file.write_text(self._project_id + '\n', encoding='utf-8')
        except OSError:
            self.codex_status('项目已切换，无法保存下次启动的选择。')

    def refresh_codex_projects(self) -> None:
        if self._desktop is not None:
            self._start_desktop(_DesktopRequest(threading.Event()), '正在读取 Codex 项目…')

    def context(self) -> AnalysisContext | None:
        return self._context

    def set_context(self, context: AnalysisContext) -> None:
        if context == self._context:
            return
        self._cancelled = True
        self.revoke_shared()
        self.findings_box.clear()
        self.evidence_list.clear()
        self._context = context
        names = [key.rsplit('::', 1)[-1] for key in context.keys]
        if names:
            shown = '、'.join(names[:MAX_ANALYSIS_KEYS])
            if len(names) > MAX_ANALYSIS_KEYS:
                shown += f'（共 {len(names)} 条，仅使用前 {MAX_ANALYSIS_KEYS} 条）'
        else:
            shown = '无（选中信号表几行，或先绘制信号）'
        if context.t0 is not None and context.t1 is not None:
            span = (f'{_fmt(context.t0)} – {_fmt(context.t1)} s'
                    f'（{context.range_label}）')
        else:
            span = '全程'
        measurement = context.measurement or '（未命名测量）'
        self.context_label.setText(
            f'测量：{measurement}\n信号：{shown}\n范围：{span}')
        self.context_label.setToolTip('\n'.join(context.keys[:MAX_ANALYSIS_KEYS]))

    def is_running(self) -> bool:
        return self._running

    # ── Running ────────────────────────────────────────────────────────

    def _on_run_clicked(self) -> None:
        self.start_analysis(self._last_store)

    def start_analysis(self, store, synchronous: bool = False) -> None:
        """Analyse the captured context against *store*. ``synchronous``
        runs on the GUI thread (tests, very small stores); the default
        runs in a worker thread so the panel keeps a live 停止 button."""
        if self._running:
            return
        context = self._context
        if context is None or not context.keys:
            self.status_label.setText('请先捕获当前上下文（要有选中或已绘制的信号）。')
            return
        if store is None:
            self.status_label.setText('当前没有已解码的测量数据。')
            return
        self._last_store = store
        self._cancelled = False
        self._set_running(True)
        self.status_label.setText('分析中…')
        if synchronous:
            try:
                result = analyze(store, context)
            except Exception as exc:
                self._on_failed(context, f'{type(exc).__name__}: {exc}')
                return
            self._on_finished(result)
            return
        self._thread = QThread(self)
        self._worker = _AnalysisWorker(store, context,
                                       lambda: self._cancelled)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()

    def stop_analysis(self) -> None:
        if not self._running:
            return
        self._cancelled = True
        self.status_label.setText('正在取消…')

    def shutdown(self, wait_ms: int = 5000) -> None:
        """Request thread cleanup and retain workers until they stop."""
        if not self._shutting_down:
            self._shutting_down = True
            self._cancelled = True
            self.revoke_shared()
            if self._desktop_request is not None:
                self._desktop_request.cancel.set()
            for thread in (self._thread, self._desktop_thread):
                if thread is not None:
                    thread.quit()
            self._update_desktop_buttons()
        for thread in (self._thread, self._desktop_thread):
            if thread is not None and wait_ms:
                thread.wait(wait_ms)

    def _set_running(self, running: bool) -> None:
        self._running = running
        self.run_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)

    # ── Results ────────────────────────────────────────────────────────

    def _on_finished(self, result: AnalysisResult) -> None:
        self._set_running(False)
        if self._shutting_down or result.context is not self._context:
            return
        if result.cancelled or self._cancelled:
            self.status_label.setText(
                f'已取消（已得 {len(result.findings)} 条发现，'
                f'{len(result.evidence_rows)} 条证据）')
        else:
            self.status_label.setText(
                f'完成：{len(result.findings)} 条发现，'
                f'{len(result.evidence_rows)} 条证据')
        self._render_result(result)

    def _on_failed(self, context: AnalysisContext, message: str) -> None:
        self._set_running(False)
        if not self._shutting_down and context is self._context:
            self.status_label.setText(f'失败：{message}')

    def _render_result(self, result: AnalysisResult) -> None:
        lines = [f'【{finding.kind}】{finding.text}'
                 for finding in result.findings]
        self.findings_box.setPlainText('\n'.join(lines) or '（无发现）')
        self.evidence_list.clear()
        for ev in result.evidence_rows:
            name = ev.key.rsplit('::', 1)[-1]
            item = QListWidgetItem(
                f'{name} · {_fmt(ev.t0)}–{_fmt(ev.t1)} s · {ev.text}')
            item.setData(Qt.ItemDataRole.UserRole, ev)
            self.evidence_list.addItem(item)

    def _evidence_activated(self, item: QListWidgetItem) -> None:
        ev = item.data(Qt.ItemDataRole.UserRole)
        if ev is not None:
            self.evidenceActivated.emit(ev)

    # ── Agent questions ────────────────────────────────────────────────

    def _start_desktop(self, request: _DesktopRequest, status: str) -> None:
        if self._shutting_down or self._desktop_request is not None:
            return
        if self._desktop_worker is None:
            self._desktop_thread = QThread(self)
            self._desktop_worker = _DesktopWorker(self._desktop, self._claude)
            self._desktop_worker.moveToThread(self._desktop_thread)
            self._desktop_worker.answer_ready.connect(self._desktop_answer)
            self._desktop_worker.failed.connect(self._desktop_failed)
            self._desktop_thread.finished.connect(self._desktop_worker.deleteLater)
            self._desktop_thread.start()
        self._desktop_request = request
        self._update_desktop_buttons()
        self.status_label.setText(status)
        self._desktop_worker.start_request.emit(request)

    def active_backend(self) -> str:
        if self._desktop is None:
            return 'codex'
        return self.backend_combo.currentData() or 'codex'

    def _load_claude_prefs(self) -> dict:
        try:
            data = json.loads(self._claude_prefs_file.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _save_claude_prefs(self) -> None:
        if self._desktop is None:
            return
        model_data = self.claude_model_combo.currentData()
        model_id = model_data.id if isinstance(model_data, ClaudeModel) else self._claude_prefs.get('model', '')
        effort = self.claude_effort_combo.currentData() if self._claude_models_loaded else self._claude_prefs.get('effort', '')
        cwd = self.claude_cwd_combo.currentData() or ''
        recent: list[str] = []
        for idx in range(self.claude_cwd_combo.count()):
            val = self.claude_cwd_combo.itemData(idx)
            if isinstance(val, str) and val and val not in recent:
                recent.append(val)
        payload = {
            'backend': self.active_backend(),
            'model': model_id,
            'effort': effort or '',
            'cwd': cwd,
            'recent_cwds': recent[:8],
            'use_project_memory': self.claude_memory_checkbox.isChecked(),
        }
        self._claude_prefs = payload
        try:
            self._claude_prefs_file.parent.mkdir(parents=True, exist_ok=True)
            self._claude_prefs_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8',
            )
        except OSError:
            pass

    def _populate_claude_cwds(self) -> None:
        combo = self.claude_cwd_combo
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem('不指定目录（纯净隔离）', '')
            saved = str(self._claude_prefs.get('cwd') or '')
            seen = {''}
            candidates = list(self._claude_prefs.get('recent_cwds') or ())
            if saved and saved not in candidates:
                candidates.insert(0, saved)
            for raw in candidates:
                if isinstance(raw, str) and raw and raw not in seen:
                    seen.add(raw)
                    p = Path(raw)
                    combo.addItem(f'{p.name or raw} ({raw})', raw)
                    combo.setItemData(combo.count() - 1, raw, Qt.ItemDataRole.ToolTipRole)
            idx = combo.findData(saved)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            combo.blockSignals(blocked)

    def suggest_claude_cwd(self, path: str) -> None:
        if self._desktop is None or not path:
            return
        resolved = str(Path(path).resolve())
        if not Path(resolved).is_dir():
            return
        combo = self.claude_cwd_combo
        if combo.findData(resolved) < 0:
            p = Path(resolved)
            combo.addItem(f'{p.name or resolved} ({resolved})', resolved)
            combo.setItemData(combo.count() - 1, resolved, Qt.ItemDataRole.ToolTipRole)

    def _apply_backend_visibility(self) -> None:
        if self._desktop is None:
            return
        is_claude = self.active_backend() == 'claude'
        self._codex_controls.setVisible(not is_claude)
        self._codex_actions.setVisible(not is_claude)
        self._claude_controls.setVisible(is_claude)
        self._claude_actions.setVisible(is_claude)
        self._reply_title.setText('Claude 回复' if is_claude else 'Codex 回复')
        self.codex_reply_box.setPlaceholderText(
            '用 Claude 分析后，回复会显示在此处并支持继续追问。'
            if is_claude else '在 Codex 中发起分析后，回复会同步显示在此处。'
        )

    def _on_backend_changed(self) -> None:
        self.revoke_shared()
        self._apply_backend_visibility()
        self._save_claude_prefs()
        self._update_desktop_buttons()
        if self.active_backend() == 'claude' and not self._claude_models_loaded:
            self.refresh_claude_models()

    def refresh_claude_models(self) -> None:
        if self._desktop is not None and self._claude is not None:
            self._start_desktop(
                _DesktopRequest(threading.Event(), backend='claude', claude_op='models'),
                '正在读取 Claude / Magpie 模型…',
            )

    def _fill_claude_models(self, models: list[ClaudeModel], source_label: str) -> None:
        self._claude_models_loaded = True
        self._claude_models_source = source_label
        combo = self.claude_model_combo
        wanted_model = str(self._claude_prefs.get('model') or '')
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            if not models:
                combo.addItem('默认模型（未检测到 Magpie 列表）', ClaudeModel('', '默认模型'))
            else:
                for item in models:
                    label = item.display_name or item.id
                    combo.addItem(label, item)
                    combo.setItemData(combo.count() - 1, item.id, Qt.ItemDataRole.ToolTipRole)
            selected = 0
            for idx in range(combo.count()):
                data = combo.itemData(idx)
                if isinstance(data, ClaudeModel) and data.id == wanted_model:
                    selected = idx
                    break
            combo.setCurrentIndex(selected)
        finally:
            combo.blockSignals(blocked)
        self._populate_claude_efforts()
        self._save_claude_prefs()
        self._update_desktop_buttons()

    def _populate_claude_efforts(self) -> None:
        combo = self.claude_effort_combo
        model = self.claude_model_combo.currentData()
        levels = model.reasoning_levels if isinstance(model, ClaudeModel) else ()
        wanted = str(self._claude_prefs.get('effort') or '')
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem('默认', '')
            for level in levels:
                combo.addItem(level, level)
            idx = combo.findData(wanted)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            combo.blockSignals(blocked)

    def _on_claude_model_changed(self) -> None:
        self._populate_claude_efforts()
        self._save_claude_prefs()

    def _on_claude_effort_changed(self) -> None:
        self._save_claude_prefs()

    def _on_claude_cwd_changed(self) -> None:
        self.revoke_shared()
        self._save_claude_prefs()

    def _on_claude_memory_toggled(self) -> None:
        self.revoke_shared()
        self._save_claude_prefs()

    def _browse_claude_cwd(self) -> None:
        current = self.claude_cwd_combo.currentData() or ''
        chosen = QFileDialog.getExistingDirectory(
            self,
            '选择 Claude 只读工作目录',
            current,
            options=QFileDialog.Option.DontUseNativeDialog,
        )
        if not chosen:
            return
        resolved = str(Path(chosen).resolve())
        idx = self.claude_cwd_combo.findData(resolved)
        if idx < 0:
            p = Path(resolved)
            self.claude_cwd_combo.insertItem(1, f'{p.name or resolved} ({resolved})', resolved)
            self.claude_cwd_combo.setItemData(1, resolved, Qt.ItemDataRole.ToolTipRole)
            idx = 1
        self.claude_cwd_combo.setCurrentIndex(idx)

    def _new_claude_session(self) -> None:
        self.revoke_shared()
        if self._desktop is not None:
            self.codex_reply_box.clear()
        self.codex_status('已开启新的 Claude 对话。')

    def _on_claude_run_clicked(self) -> None:
        if self._desktop_request is not None or self._shutting_down:
            return
        context = self._context
        question = self.question_input.toPlainText().strip()
        if context is None or not context.keys:
            self.codex_status('请先捕获信号和时间范围。')
            return
        if not question or len(question) > MAX_QUESTION:
            self.codex_status(f'请输入 1 至 {MAX_QUESTION} 字的分析问题。')
            return
        if self._shared_lease is not None and self._claude_session_id:
            self.claudeRequested.emit(question)
            return
        bound = self.resolve_bound_project(self._last_store, self._last_measurement_path)
        model = self.claude_model_combo.currentData()
        model_name = (model.display_name or model.id) if isinstance(model, ClaudeModel) and model.id else '默认模型'
        effort = self.claude_effort_combo.currentData() or '默认'
        cwd = self.claude_cwd_combo.currentData() or ''
        memory_on = bool(cwd) and self.claude_memory_checkbox.isChecked()
        prompt = QMessageBox(self)
        prompt.setWindowTitle('共享到 Claude (Magpie)')
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setText(
            '允许 Claude（只读模式）通过本机捕获 MCP 读取当前范围内的信号、单位与样本，'
            '并使用所选 Magpie 模型推理。\n撤销取数或切换测量会立即失效并开启新会话。'
        )
        details = [f'模型：{model_name}（推理深度：{effort}）']
        if cwd:
            details.append(f'工作目录：{cwd}（{"加载只读项目记忆 CLAUDE.md/MEMORY" if memory_on else "不加载项目记忆，纯净隔离"}）')
        else:
            details.append('工作目录：无（纯净隔离，不加载历史项目记忆）')
        if bound is not None:
            kinds = sorted({r.kind for r in (*bound.release_references, *bound.project_references)})
            details.append(f'项目参考资料：{bound.name} · {bound.version_label}（{"/".join(kinds) or "无"}）')
        details.append('')
        details.append(self.context_label.text())
        prompt.setInformativeText('\n'.join(details))
        prompt.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        prompt.setDefaultButton(QMessageBox.StandardButton.Cancel)
        prompt.button(QMessageBox.StandardButton.Yes).setText('授权并分析')
        if (prompt.exec() == QMessageBox.StandardButton.Yes and context is self._context
                and bound == self.resolve_bound_project(self._last_store, self._last_measurement_path)
                and not self._shutting_down and self._desktop_request is None):
            self.claudeRequested.emit(question)

    def _on_claude_copy_desktop_clicked(self) -> None:
        if self._desktop_request is not None or self._shutting_down:
            return
        context = self._context
        question = self.question_input.toPlainText().strip()
        if context is None or not context.keys:
            self.codex_status('请先捕获信号和时间范围。')
            return
        if not question or len(question) > MAX_QUESTION:
            self.codex_status(f'请输入 1 至 {MAX_QUESTION} 字的分析问题。')
            return
        self.claudeDesktopCopyRequested.emit(question)

    def begin_claude(self, snapshot, question: str, *,
                     bound_project: BoundProject | None = None) -> None:
        if (self._desktop is None or self._claude is None
                or self._desktop_request is not None or self._shutting_down):
            return
        if self._shared_lease is not None and not self._claude_session_id:
            self.revoke_shared()
        if self._shared_lease is None:
            try:
                self._shared_lease = CaptureLease(
                    AnalysisTools(snapshot, bound_project),
                    self._claude.directory,
                )
            except OSError:
                self.codex_status('无法开启本机捕获工具。')
                return
        model = self.claude_model_combo.currentData()
        model_id = model.id if isinstance(model, ClaudeModel) else ''
        effort = self.claude_effort_combo.currentData() or ''
        cwd_raw = self.claude_cwd_combo.currentData() or ''
        cwd = Path(cwd_raw) if cwd_raw else None
        self._start_desktop(
            _DesktopRequest(
                threading.Event(),
                question=question,
                scope=self._shared_lease.scope,
                has_references=bound_project is not None,
                backend='claude',
                claude_op='ask',
                model=model_id,
                effort=effort,
                cwd=cwd,
                use_project_memory=self.claude_memory_checkbox.isChecked(),
                session_id=self._claude_session_id,
            ),
            f'Claude 正在分析（{model.display_name if isinstance(model, ClaudeModel) and model.id else "默认模型"}）…',
        )

    def begin_claude_desktop_copy(self, snapshot, question: str, *,
                                  bound_project: BoundProject | None = None) -> None:
        if (self._desktop is None or self._claude is None
                or self._desktop_request is not None or self._shutting_down):
            return
        if self._shared_lease is not None:
            self.revoke_shared()
        try:
            self._shared_lease = CaptureLease(
                AnalysisTools(snapshot, bound_project),
                self._claude.directory,
            )
        except OSError:
            self.codex_status('无法开启本机捕获工具。')
            return
        prompt_text = self._claude.build_desktop_prompt(
            self._shared_lease.scope,
            question,
            has_references=bound_project is not None,
        )
        QApplication.clipboard().setText(prompt_text)
        self._update_desktop_buttons()
        self.codex_status('已开启本次取数并复制提示词；可在 Claude Desktop 窗口粘贴提问。')

    def codex_status(self, message: str, *, backend: str = '') -> None:
        target = backend or self.active_backend()
        prefix = 'Claude' if target == 'claude' else 'Codex'
        self.status_label.setText(f'{prefix}：{message}')

    def reload_reference_catalog(self) -> None:
        if self._desktop is None or self._ref_home is None:
            return
        selected_agent = self.ref_project_combo.currentData()
        selected_version = self.ref_version_combo.currentData() or ''
        agents, error = catalog_load_safe(catalog_path(self._ref_home))
        self._ref_agents = agents
        self._ref_error = error
        combo = self.ref_project_combo
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem('不绑定资料', None)
            index = 0
            for name in sorted(agents):
                combo.addItem(name, name)
                if name == selected_agent:
                    index = combo.count() - 1
            combo.setCurrentIndex(index)
        finally:
            combo.blockSignals(blocked)
        self._populate_reference_versions(
            keep_version=selected_version if combo.currentData() == selected_agent else '',
        )
        self.update_reference_preview(self._last_store, self._last_measurement_path)

    def _populate_reference_versions(self, keep_version: str = '') -> None:
        if self._desktop is None:
            return
        agent_name = self.ref_project_combo.currentData()
        agent = self._ref_agents.get(agent_name) if agent_name else None
        combo = self.ref_version_combo
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem('自动识别', '')
            index = 0
            if agent is not None:
                for version in sorted(agent.releases):
                    combo.addItem(version, version)
                    if version == keep_version:
                        index = combo.count() - 1
            combo.setCurrentIndex(index)
        finally:
            combo.blockSignals(blocked)
        idle = self._desktop_request is None and not self._shutting_down
        combo.setEnabled(idle and agent is not None)

    def _on_ref_project_changed(self) -> None:
        self._populate_reference_versions()
        self.revoke_shared()
        self.update_reference_preview(self._last_store, self._last_measurement_path)

    def _on_ref_version_changed(self) -> None:
        self.revoke_shared()
        self.update_reference_preview(self._last_store, self._last_measurement_path)

    def _open_reference_config(self) -> None:
        if self._ref_home is None:
            return
        path = ensure_catalog_file(catalog_path(self._ref_home))
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
        self.codex_status(f'已打开资料配置目录：{path.name}')

    def resolve_bound_project(self, store=None, measurement_path: str = '') -> BoundProject | None:
        if self._desktop is None:
            return None
        agent_name = self.ref_project_combo.currentData()
        if not agent_name or agent_name not in self._ref_agents:
            return None
        manual = self.ref_version_combo.currentData() or ''
        return bind_project(self._ref_agents[agent_name], store, measurement_path,
                            manual_version=manual)

    def update_reference_preview(self, store=None, measurement_path: str = '') -> None:
        self._last_store = store
        self._last_measurement_path = measurement_path or ''
        if self._desktop is None:
            return
        if self._ref_error:
            self.ref_status_label.setText(f'资料配置读取失败：{self._ref_error}')
            return
        bound = self.resolve_bound_project(store, measurement_path)
        if bound is None:
            self.ref_status_label.setText(
                '未绑定项目参考资料'
                if self._ref_agents
                else '未绑定项目参考资料（点「配置…」登记本地代码/需求）'
            )
            return
        kinds = sorted({r.kind for r in (*bound.release_references, *bound.project_references)})
        self.ref_status_label.setText(
            f'已绑定：{bound.name} · {bound.version_label} · 资料：{"/".join(kinds) or "无"}'
        )

    def _update_desktop_buttons(self) -> None:
        if self._desktop is None:
            return
        busy = self._desktop_request is not None
        idle = not busy and not self._shutting_down
        is_claude = self.active_backend() == 'claude'
        self.backend_combo.setEnabled(idle)
        self.codex_project_combo.setEnabled(idle)
        self.refresh_projects_btn.setEnabled(idle)
        self.claude_model_combo.setEnabled(idle)
        self.claude_effort_combo.setEnabled(idle and self.claude_effort_combo.count() > 0)
        self.claude_refresh_models_btn.setEnabled(idle)
        self.claude_cwd_combo.setEnabled(idle)
        self.claude_browse_cwd_btn.setEnabled(idle)
        self.claude_memory_checkbox.setEnabled(idle and bool(self.claude_cwd_combo.currentData()))
        self.claude_new_session_btn.setEnabled(idle and (bool(self._claude_session_id) or bool(self._claude_history)))
        self.ref_project_combo.setEnabled(idle)
        self.ref_version_combo.setEnabled(idle and self.ref_project_combo.currentData() is not None)
        self.ref_reload_btn.setEnabled(idle)
        self.ref_config_btn.setEnabled(idle)
        self.share_btn.setEnabled(idle and (bool(self._shared_chat_id)
                                            or self.codex_project_combo.currentIndex() >= 0))
        self.share_btn.setText('打开 Codex 聊天' if self._shared_chat_id else '在 Codex 中分析')
        self.read_chat_btn.setVisible(bool(self._shared_chat_id))
        self.read_chat_btn.setEnabled(idle)
        self.revoke_btn.setVisible(self._shared_lease is not None and not busy)
        self.cancel_codex_btn.setVisible(busy and not self._shutting_down)
        self.claude_run_btn.setEnabled(idle)
        self.claude_run_btn.setText('继续 Claude 追问' if (self._shared_lease is not None and self._claude_session_id) else '用 Claude 分析')
        self.claude_stop_btn.setVisible(busy and not self._shutting_down)
        self.claude_revoke_btn.setVisible(self._shared_lease is not None and not busy)
        self.claude_copy_desktop_btn.setEnabled(idle)
        if self._shared_lease is not None:
            self.privacy_label.setText(
                'Claude 可读取本次授权的信号和时间范围。'
                if is_claude else 'Codex 可读取本次授权的信号和时间范围。'
            )
        else:
            self.privacy_label.setText(self.PRIVACY_NOTE)

    def _copy_share_setup(self) -> None:
        QApplication.clipboard().setText(self._desktop.setup_command())
        self.codex_status('已复制 PowerShell 配置命令。运行后，在 Codex 设置 → MCP 服务器中点击重启。')

    def _on_share_clicked(self) -> None:
        if self._desktop_request is not None or self._shutting_down:
            return
        if self._shared_chat_id:
            self._open_shared_chat()
            return
        if self.codex_project_combo.currentIndex() < 0:
            self.codex_status('请选择 Codex 项目。')
            return
        context = self._context
        project = self.codex_project_combo.currentData()
        question = self.question_input.toPlainText().strip()
        if context is None or not context.keys:
            self.codex_status('请先捕获信号和时间范围。')
            return
        if not question or len(question) > MAX_QUESTION:
            self.codex_status(f'请输入 1 至 {MAX_QUESTION} 字的分析问题。')
            return
        bound = self.resolve_bound_project(self._last_store, self._last_measurement_path)
        prompt = QMessageBox(self)
        prompt.setWindowTitle('共享到 Codex 桌面端')
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setText('允许 Codex 模型读取当前捕获范围内的信号、单位和样本，'
                       '并立即开始分析（通常几分钟）。\n'
                       '问题和工具结果可保存在 Codex 聊天历史中。撤销取数会关闭后续访问。')
        project_label = project.name if project else '不归入项目'
        roots = '\n'.join(map(str, project.roots)) if project else ''
        destination = f'Codex 项目：{project_label}' + (f'\n{roots}' if roots else '')
        if bound is not None:
            kinds = sorted({r.kind for r in (*bound.release_references, *bound.project_references)})
            kinds_text = '/'.join(kinds) or '无'
            destination += f'\n项目参考资料：{bound.name} · {bound.version_label}（{kinds_text}）'
        prompt.setInformativeText(f'{destination}\n\n{self.context_label.text()}')
        prompt.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        prompt.setDefaultButton(QMessageBox.StandardButton.Cancel)
        prompt.button(QMessageBox.StandardButton.Yes).setText('授权并打开')
        if (prompt.exec() == QMessageBox.StandardButton.Yes and context is self._context
                and project == self.codex_project_combo.currentData()
                and bound == self.resolve_bound_project(self._last_store, self._last_measurement_path)
                and not self._shutting_down
                and self._desktop_request is None):
            self.shareRequested.emit(question, project)

    def begin_shared(self, snapshot, question: str, project: DesktopProject | None,
                     *, bound_project: BoundProject | None = None) -> None:
        if self._desktop is None or self._desktop_request is not None or self._shutting_down:
            return
        if self._shared_lease is not None:
            self.revoke_shared()
        try:
            self._shared_lease = CaptureLease(
                AnalysisTools(snapshot, bound_project),
                self._desktop.capture_directory(),
            )
        except OSError:
            self.codex_status('无法开启本机捕获工具。')
            return
        self._start_desktop(
            _DesktopRequest(
                threading.Event(),
                question=question,
                scope=self._shared_lease.scope,
                project=project,
                has_references=bound_project is not None,
            ),
            'Codex 正在分析（几分钟，取消点「取消」）…',
        )

    def _open_shared_chat(self) -> None:
        if QDesktopServices.openUrl(QUrl(chat_url(self._shared_chat_id))):
            self.codex_status('已打开 Codex 聊天，可在桌面端继续。')
        else:
            self.codex_status('无法打开 Codex 桌面端。')

    def _read_shared_chat(self) -> None:
        if self._shared_chat_id:
            self._start_desktop(_DesktopRequest(threading.Event(), thread_id=self._shared_chat_id),
                                '正在读取 Codex 聊天…')

    def revoke_shared(self) -> None:
        lease, self._shared_lease = self._shared_lease, None
        if lease is not None:
            lease.close()
        self._shared_chat_id = ''
        self._shared_question = ''
        self._claude_session_id = ''
        self._claude_history.clear()
        request = self._desktop_request
        if request is not None and (request.scope or request.thread_id):
            request.cancel.set()
        if self._desktop is not None:
            self.codex_evidence_list.clear()
        self._update_desktop_buttons()

    def _revoke_clicked(self) -> None:
        self.revoke_shared()
        self.codex_status('已撤销本次取数权限。')

    def _cancel_desktop(self) -> None:
        request = self._desktop_request
        if request is not None:
            request.cancel.set()
            if request.scope:
                self.revoke_shared()
            self.codex_status('正在取消…')

    def _finish_desktop(self, request: _DesktopRequest) -> bool:
        if request is not self._desktop_request:
            return False
        self._desktop_request = None
        self._update_desktop_buttons()
        return not request.cancel.is_set() and not self._shutting_down

    def _render_evidence_items(self, evidence) -> None:
        self.codex_evidence_list.clear()
        for ev in evidence:
            if isinstance(ev, Evidence):
                name = ev.key.rsplit('::', 1)[-1]
                item = QListWidgetItem(
                    f'[{ev.evidence_id}] {name} · {_fmt(ev.t0)}–{_fmt(ev.t1)} s · {ev.text}')
                item.setData(Qt.ItemDataRole.UserRole, ev)
                self.codex_evidence_list.addItem(item)
            elif isinstance(ev, ReferenceEvidence):
                item = QListWidgetItem(f'[{ev.evidence_id}] {ev.citation}')
                item.setToolTip(f'{ev.local_locator}\n\n{ev.excerpt}')
                item.setData(Qt.ItemDataRole.UserRole, ev)
                self.codex_evidence_list.addItem(item)

    def _desktop_answer(self, request: _DesktopRequest, answer) -> None:
        if not self._finish_desktop(request):
            return
        if request.backend == 'claude':
            if request.claude_op == 'models':
                models, source_label = answer
                self._fill_claude_models(models, source_label)
                self.status_label.setText(
                    f'Claude：{source_label}，已加载 {len(models)} 个模型。'
                    if models else 'Claude：未从网关获取到模型，将使用默认模型。'
                )
            elif isinstance(answer, ClaudeReply):
                self._claude_session_id = answer.session_id
                self._claude_history.append((request.question, answer.answer, answer.model))
                reply_text = '\n\n'.join(
                    f'【你】\n{q}\n\n【Claude · {m or "默认"}】\n{a or "（无文本回复）"}'
                    for q, a, m in self._claude_history
                )
                self.findings_box.setPlainText(reply_text)
                if self._desktop is not None:
                    self.codex_reply_box.setPlainText(reply_text)
                evidence = (self._shared_lease.evidence(answer.evidence_ids)
                            if self._shared_lease else ())
                self._render_evidence_items(evidence)
                self._update_desktop_buttons()
                self.status_label.setText(
                    f'Claude：{answer.model or "完成"}（{len(evidence)} 条可定位证据）'
                )
            return
        if request.thread_id:
            transcript, ids = answer
            evidence = self._shared_lease.evidence(ids) if self._shared_lease else ()
            reply_text = (
                f'【从 CATK 发起】\n{self._shared_question}\n\n'
                + (transcript or '（聊天暂无回复）')
            )
            self.findings_box.setPlainText(reply_text)
            if self._desktop is not None:
                self.codex_reply_box.setPlainText(reply_text)
            self._render_evidence_items(evidence)
            self.codex_status('已刷新 Codex 聊天。', backend='codex')
        elif request.scope:
            self._shared_chat_id = answer
            self._shared_question = request.question
            self._update_desktop_buttons()
            self._open_shared_chat()
            # Pull the finished transcript next tick, so the finished share
            # request stays observable and a pending read never races it.
            QTimer.singleShot(0, self._read_shared_chat)
        else:
            self._fill_codex_projects(answer)
            if self.active_backend() == 'claude' and not self._claude_models_loaded:
                self.refresh_claude_models()
            else:
                self.codex_status('项目列表已刷新。', backend='codex')

    def _desktop_failed(self, request: _DesktopRequest, message: str) -> None:
        if request is not self._desktop_request:
            return
        finished = self._finish_desktop(request)
        if request.scope:
            self.revoke_shared()
        if not self._shutting_down:
            if finished:
                prefix = 'Claude' if request.backend == 'claude' else 'Codex'
                self.status_label.setText(f'{prefix}：{message}')
            elif self.status_label.text().endswith('正在取消…'):
                prefix = 'Claude' if request.backend == 'claude' else 'Codex'
                self.status_label.setText(f'{prefix}：已取消。')
            if (request.backend == 'codex' and not request.scope and not request.thread_id
                    and self.active_backend() == 'claude' and not self._claude_models_loaded):
                self.refresh_claude_models()

    def invalidate_context(self, reason: str) -> None:
        """Retire the old measurement, scope and all its results."""
        self._cancelled = True
        self._last_store = None
        self._last_measurement_path = ''
        self._context = None
        self.context_label.setText('（尚未捕获）')
        self.context_label.setToolTip('')
        self.evidence_list.clear()
        self.findings_box.clear()
        if self._desktop is not None:
            self.codex_reply_box.clear()
        self.revoke_shared()
        self.update_reference_preview(None, '')
        self.status_label.setText(f'{reason}，请重新捕获上下文。')
