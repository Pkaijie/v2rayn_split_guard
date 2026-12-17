"""Preview route changes and request one-time rebuild consent only when relevant."""
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QVBoxLayout

from .common import read_json
from .routes import needs_rebuild_consent, plan_routes, preview_text, rebuildable
from .theme import AMBER, MUTED, button, dialog, label, text_box


class RoutePreview(QDialog):
    KEEP_ACTIVE = 2

    def __init__(self, parent, report, config):
        super().__init__(parent)
        self.setWindowTitle('路由变更预览')
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        screen = parent.screen().availableGeometry()
        self.resize(min(1000, int(screen.width() * .9)), min(700, int(screen.height() * .9)))
        self.setMinimumSize(min(580, self.width()), min(360, self.height()))
        self.report, self.config = report, config
        self.opened = time.time()
        self.plan = self.rebuild_choice = self.choice_dialog = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label('确认路由变更', 24, bold=True))
        layout.addWidget(label('核对目标、网卡、旧网关、新网关和持久化设置，再决定是否执行。', 13, MUTED))
        self.adopt = QCheckBox('接管本次目标已有的主机静态路由，允许更新旧网关和重复记录')
        self.adopt.setChecked(True)
        self.cleanup = QCheckBox('清理已失效的旧节点路由，仅限本工具管理范围')
        layout.addWidget(self.adopt)
        layout.addWidget(self.cleanup)
        self.preview = text_box()
        self.preview.setMaximumBlockCount(0)
        layout.addWidget(self.preview, 1)
        footer = QHBoxLayout()
        self.choice_button = button('重新选择冲突处理方式', self.open_choice)
        self.apply_button = button('确认并应用', self.advance, True)
        footer.addWidget(self.choice_button)
        footer.addStretch()
        footer.addWidget(button('取消', self.reject))
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)
        self.choice_button.hide()
        try:
            self.managed = read_json(parent.data/'managed.json', []) or []
        except (OSError, ValueError):
            self.preview.setPlainText('无法核对已有路由的管理范围，请检查管理记录后重试。')
            self.apply_button.setEnabled(False)
            return
        self.adopt.toggled.connect(self.scope_changed)
        self.cleanup.toggled.connect(self.scope_changed)
        self.refresh_plan()

    def scope_changed(self):
        if self.choice_dialog is not None:
            self.choice_dialog.reject()
        self.rebuild_choice = None
        self.refresh_plan()

    def refresh_plan(self):
        self.plan = None
        self.choice_button.hide()
        try:
            plan = plan_routes(self.report, self.config, self.managed, self.adopt.isChecked(),
                               self.cleanup.isChecked(), allow_rebuild=self.rebuild_choice is True)
            # A change of choice must not renew an old snapshot.
            plan['created'] = self.opened
            eligible = bool(rebuildable(plan))
            pending = eligible and self.rebuild_choice is None
            self.choice_button.setVisible(eligible and not pending)
            self.preview.setPlainText(preview_text(plan, rebuild_pending=pending))
            blocked = needs_rebuild_consent(plan) and not plan['allow_rebuild'] and not pending
            self.apply_button.setEnabled(not blocked)
            self.plan = plan
            if pending:
                self.apply_button.setText('下一步 · 选择冲突处理方式')
            elif plan['creates'] or plan['deletes']:
                self.apply_button.setText('确认并应用（管理员）')
            else:
                self.apply_button.setText('核验 / 保存接管选择')
        except (ValueError, KeyError, TypeError) as error:
            self.preview.setPlainText('无法准备变更\n\n' + str(error))
            self.apply_button.setText('确认并应用')
            self.apply_button.setEnabled(False)

    def open_choice(self):
        if self.choice_dialog is not None or self.plan is None:
            return
        rows = rebuildable(self.plan)
        if not rows:
            return
        prompt = dialog(self, '选择冲突处理方式', 760, 450)
        self.choice_dialog = prompt
        layout = QVBoxLayout(prompt)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label('本次是否允许重建冲突的活动路由？', 21, bold=True))
        if needs_rebuild_consent(self.plan):
            detail = '本次需要替换路由的 metric，可能移除现有活动记录。选择“不允许重建”将暂停应用。'
        else:
            detail = '优先保留活动路由并补写持久记录。仅当系统报告重复且持久记录仍缺失时，才会按本次授权重建。'
        layout.addWidget(label(detail))
        records = text_box()
        records.setMaximumBlockCount(0)
        records.setPlainText('\n'.join(
            f"{r['prefix']}    {r.get('alias', '')} (#{r['index']})    下一跳 {r['gateway']}    metric={r['metric']}"
            for r in rows))
        layout.addWidget(records, 1)
        layout.addWidget(label('重建会暂时移除冲突的活动路由，连接可能中断或改走系统默认路由。', 13, AMBER))
        layout.addWidget(label('选择仅对本次清单有效。返回预览并确认后才会执行。', 13, MUTED))
        footer = QHBoxLayout()
        prompt.cancel_button = button('取消', prompt.reject)
        prompt.keep_button = button('不允许重建', lambda: prompt.done(self.KEEP_ACTIVE))
        prompt.allow_button = button('允许冲突时重建', prompt.accept, True)
        footer.addWidget(prompt.cancel_button)
        footer.addStretch()
        footer.addWidget(prompt.keep_button)
        footer.addWidget(prompt.allow_button)
        layout.addLayout(footer)
        prompt.cancel_button.setDefault(True)
        prompt.finished.connect(self.choice_finished)
        prompt.open()

    def choice_finished(self, result):
        self.choice_dialog = None
        if result not in (QDialog.DialogCode.Accepted, self.KEEP_ACTIVE) or self.parent().closing:
            return
        self.rebuild_choice = result == QDialog.DialogCode.Accepted
        self.refresh_plan()

    def advance(self):
        parent = self.parent()
        if parent.busy or parent.closing or self.choice_dialog is not None or self.plan is None:
            return
        if self.rebuild_choice is None and rebuildable(self.plan):
            self.open_choice()
            return
        if needs_rebuild_consent(self.plan) and not self.plan['allow_rebuild']:
            return
        plan, self.plan = self.plan, None
        self.accept()
        parent.apply_plan(plan)
