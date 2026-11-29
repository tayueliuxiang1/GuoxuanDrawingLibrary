"""浅色现代专业工程工作台主题样式（QSS）。

语义色常量集中在此处定义，页面代码只引用常量名，不硬编码色值，
便于统一维护与将来切换深色主题。
"""

from pathlib import Path


# 状态语义色（与 QSS 中 Badge / InlineAlert / 分级按钮保持严格一致）
COLOR_DANGER = "#B91C1C"    # 红：确认作废 / 阻断 / 文件级物理删除
COLOR_WARNING = "#B45309"   # 琥珀：待审 / 疑似作废 / 状态级变更
COLOR_SUCCESS = "#15803D"   # 绿：有效 / 已确认入库
COLOR_INFO = "#1668DC"      # 蓝：预确认 / 检索高亮 / 链接

LIGHT_WORKBENCH_QSS = """
QMainWindow, QWidget#RootContainer {
    background-color: #FFFFFF;
    color: #1F2329;
    font-size: 13px;
}

/* 左侧导航栏 */
QFrame#Sidebar {
    background-color: #F5F6F8;
    border-right: 1px solid #ECEEF2;
}

QLabel#BrandTitle {
    font-size: 17px;
    font-weight: 700;
    color: #1F2329;
}

QLabel#BrandSub {
    font-size: 11px;
    color: #606266;
}

QFrame#SidebarDivider {
    background-color: #ECEEF2;
    border: none;
    max-height: 1px;
    min-height: 1px;
}

QPushButton#NavButton, QPushButton#NavSettingsButton {
    text-align: left;
    padding: 7px 12px;
    border: 1px solid transparent;
    border-radius: 6px;
    color: #4E5969;
    background-color: transparent;
    font-size: 13px;
    font-weight: 500;
}

QPushButton#NavButton:hover, QPushButton#NavSettingsButton:hover {
    background-color: #EAECEF;
    color: #1F2329;
}

QPushButton#NavButton[active="true"], QPushButton#NavSettingsButton[active="true"] {
    background-color: #EBF2FF;
    color: #1668DC;
    font-weight: 700;
}

/* 窗口骨架与工作区 */
QFrame#TopBar {
    background-color: #FFFFFF;
    border-bottom: 1px solid #ECEEF2;
}

QStackedWidget#MainWorkspace, QWidget#DashboardPage {
    background-color: #F1F5F9;
}

QStatusBar#WorkbenchStatusBar {
    background-color: #FFFFFF;
    border-top: 1px solid #ECEEF2;
}

QStatusBar#WorkbenchStatusBar::item {
    border: none;
}

QStatusBar#WorkbenchStatusBar QLabel {
    color: #606266;
    font-size: 12px;
    padding: 3px 12px;
}

QFrame#Card, QFrame#SubCard, QFrame#ActionCard {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 8px;
}

QFrame#ActionCard:hover {
    background-color: #F8FAFC;
    border-color: #93C5FD;
}

QLabel#PageTitle {
    font-size: 17px;
    font-weight: 700;
    color: #1F2329;
}

QLabel#HeroTitle {
    font-size: 19px;
    font-weight: 700;
    color: #1F2329;
}

QLabel#SectionTitle {
    font-size: 13px;
    font-weight: 700;
    color: #1F2329;
}

QLabel#MutedText {
    color: #606266;
    font-size: 12px;
}

QLabel#MetricValue {
    font-size: 20px;
    font-weight: 700;
    color: #1668DC;
}

QLabel#MetricValueWarn {
    font-size: 20px;
    font-weight: 700;
    color: #B45309;
}

QLabel#MetricValueDanger {
    font-size: 20px;
    font-weight: 700;
    color: #B91C1C;
}

/* 状态徽标 */
QLabel#BadgeBlue {
    background-color: #EBF2FF;
    color: #1668DC;
    border: 1px solid #D4E3FA;
    border-radius: 3px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}

QLabel#BadgeGreen {
    background-color: #F0FDF4;
    color: #15803D;
    border: 1px solid #86EFAC;
    border-radius: 3px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}

QLabel#BadgeAmber {
    background-color: #FFFBEB;
    color: #B45309;
    border: 1px solid #FCD34D;
    border-radius: 3px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}

QLabel#BadgeRed {
    background-color: #FEF2F2;
    color: #B91C1C;
    border: 1px solid #FCA5A5;
    border-radius: 3px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}

QLabel#BadgeGray {
    background-color: #F5F6F8;
    color: #606266;
    border: 1px solid #DCDFE6;
    border-radius: 3px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}

/* 页内告警与状态条 */
QLabel#InlineAlertWarn {
    background-color: #FFFBEB;
    color: #92400E;
    border: 1px solid #F59E0B;
    border-radius: 4px;
    padding: 6px 8px;
    font-size: 12px;
}

QLabel#InlineAlertError {
    background-color: #FEF2F2;
    color: #991B1B;
    border: 1px solid #F87171;
    border-radius: 4px;
    padding: 6px 8px;
    font-size: 12px;
}

QLabel#InlineAlertSuccess {
    background-color: #F0FDF4;
    color: #166534;
    border: 1px solid #4ADE80;
    border-radius: 4px;
    padding: 6px 8px;
    font-size: 12px;
}

/* 按钮与直接操作 */
QPushButton, QToolButton {
    background-color: #F1F5F9;
    border: 1px solid #CBD5E1;
    border-radius: 5px;
    padding: 4px 12px;
    min-height: 20px;
    color: #1F2329;
}

QPushButton:hover, QToolButton:hover {
    background-color: #E2E8F0;
    border-color: #93C5FD;
}

QPushButton:focus, QToolButton:focus {
    border-color: #1668DC;
}

QPushButton:pressed, QToolButton:pressed {
    background-color: #CBD5E1;
}

QPushButton:disabled, QToolButton:disabled {
    background-color: #F8FAFC;
    border-color: #E2E8F0;
    color: #94A3B8;
}

QPushButton#PrimaryButton {
    background-color: #1668DC;
    border-color: #1668DC;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#PrimaryButton:hover, QPushButton#PrimaryButton:focus {
    background-color: #1256B8;
    border-color: #1256B8;
}

QPushButton#PrimaryButton:pressed {
    background-color: #114A9C;
    border-color: #114A9C;
}

QPushButton#PrimaryButton:disabled {
    background-color: #F5F6F8;
    border-color: #ECEEF2;
    color: #8C939D;
}

/* 次级删除/移除动作（列表移出/批清理）：浅红底描边，明显弱于物理删文件 */
QPushButton#DangerButton {
    background-color: #FFF5F5;
    border: 1px solid #F87171;
    color: #B91C1C;
    font-weight: 600;
}

QPushButton#DangerButton:hover {
    background-color: #FEE2E2;
    border-color: #B91C1C;
}

QPushButton#DangerButton:disabled {
    background-color: #F5F6F8;
    border-color: #F0F2F5;
    color: #8C939D;
}

/* 文件级不可逆物理删除：严格使用高危实心红底白字，醒目警示消除视觉混淆 */
QPushButton#DangerSolidButton {
    background-color: #DC2626;
    border: 1px solid #B91C1C;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#DangerSolidButton:hover, QPushButton#DangerSolidButton:focus {
    background-color: #B91C1C;
    border-color: #991B1B;
    color: #FFFFFF;
}

QPushButton#DangerSolidButton:pressed {
    background-color: #991B1B;
}

QPushButton#DangerSolidButton:disabled {
    background-color: #F87171;
    border-color: #EF4444;
    color: #FEE2E2;
}

/* 状态级变更（驳回/作废/标记异常）：琥珀描边警示，但不与删文件混淆 */
QPushButton#WarningOutlineButton, QPushButton#WarningButton {
    background-color: #FFFBEB;
    border: 1px solid #D97706;
    color: #B45309;
    font-weight: 600;
}

QPushButton#WarningOutlineButton:hover, QPushButton#WarningButton:hover {
    background-color: #FEF3C7;
    border-color: #B45309;
    color: #92400E;
}

QPushButton#WarningButton:pressed {
    background-color: #FDE68A;
}

QPushButton#WarningButton:disabled {
    background-color: #F5F6F8;
    border-color: #F0F2F5;
    color: #8C939D;
}

QPushButton#GhostButton {
    background-color: #F1F5F9;
    border: 1px solid #CBD5E1;
    border-radius: 5px;
    color: #334155;
}

QPushButton#GhostButton:hover {
    background-color: #E2E8F0;
    border-color: #93C5FD;
}

QPushButton#GhostButton:focus {
    border-color: #1668DC;
}

QPushButton#GhostButton:pressed {
    background-color: #CBD5E1;
}

QPushButton#GhostButton:disabled {
    background-color: #F8FAFC;
    border-color: #E2E8F0;
    color: #94A3B8;
}

/* 输入框与下拉 */
QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background-color: #FFFFFF;
    border: 1px solid #DCDFE6;
    border-radius: 6px;
    padding: 4px 8px;
    min-height: 20px;
    color: #1F2329;
}

QLineEdit#HeroSearchEdit {
    background-color: #FFFFFF;
    border: 1px solid #DCDFE6;
    border-radius: 6px;
    padding: 4px 12px;
    font-size: 13px;
    color: #1F2329;
}

QLineEdit#HeroSearchEdit:focus {
    border-color: #1668DC;
}

QLineEdit#TopSearchEdit {
    background-color: #F2F3F5;
    border: 1px solid transparent;
    border-radius: 16px;
    padding: 4px 12px;
    min-height: 22px;
    font-size: 13px;
    color: #1F2329;
}

QLineEdit#TopSearchEdit:focus {
    background-color: #FFFFFF;
    border-color: #1668DC;
}

QPushButton#InfoBadge {
    background-color: #EBF2FF;
    border: 1px solid #D4E3FA;
    border-radius: 10px;
    padding: 2px 10px;
    min-height: 18px;
    color: #1668DC;
    font-size: 12px;
    font-weight: 600;
}

QPushButton#InfoBadge:hover {
    background-color: #EDF4FF;
    border-color: #1668DC;
}

QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border-color: #1668DC;
}

QLineEdit:read-only {
    background-color: #F2F3F5;
    color: #606266;
}

QComboBox {
    padding-right: 26px;
}

QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 24px;
    border: none;
}

QComboBox::down-arrow {
    image: url("__COMBO_ARROW__");
    width: 12px;
    height: 12px;
}

QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    border: 1px solid #DCDFE6;
    selection-background-color: #EBF2FF;
    selection-color: #1668DC;
    outline: 0;
}

/* 高密度工程表格与树形对比列表 */
QTableWidget, QTreeWidget, QListWidget {
    background-color: #FFFFFF;
    border: 1px solid #DCDFE6;
    border-radius: 4px;
    gridline-color: #ECEEF2;
    selection-background-color: #EDF4FF;
    selection-color: #1F2329;
    alternate-background-color: #FFFFFF;
    font-size: 12px;
}

QTableWidget::item, QListWidget::item {
    padding: 3px 6px;
    border-bottom: 1px solid #F0F2F5;
}

QTreeWidget::item {
    padding: 3px 4px;
    border-bottom: 1px solid #F0F2F5;
}

QTableWidget::item:hover, QTreeWidget::item:hover, QListWidget::item:hover {
    background-color: #F5F7FA;
}

QTableWidget::item:selected, QTreeWidget::item:selected, QListWidget::item:selected {
    background-color: #EDF4FF;
    color: #1F2329;
}

QHeaderView::section {
    background-color: #F5F6F8;
    color: #1F2329;
    font-weight: 700;
    font-size: 12px;
    padding: 5px 6px;
    border: none;
    border-bottom: 1px solid #DCDFE6;
}

QTableCornerButton::section {
    background-color: #F5F6F8;
    border: none;
    border-bottom: 1px solid #DCDFE6;
}

/* 页签 */
QTabWidget::pane {
    border: 1px solid #DCDFE6;
    border-radius: 5px;
    background-color: #FFFFFF;
    top: -1px;
}

QTabBar::tab {
    background-color: #F5F6F8;
    color: #606266;
    border: 1px solid #DCDFE6;
    border-bottom: none;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
    padding: 5px 14px;
    margin-right: 3px;
    font-weight: 500;
}

QTabBar::tab:selected {
    background-color: #FFFFFF;
    color: #1668DC;
    font-weight: 700;
    border-bottom: 2px solid #FFFFFF;
}

QTabBar::tab:hover:!selected {
    background-color: #F2F3F5;
    color: #1F2329;
}

/* 下拉菜单（收敛「更多操作」低频项） */
QMenu {
    background-color: #FFFFFF;
    border: 1px solid #8C939D;
    border-radius: 4px;
    padding: 4px 0px;
}

QMenu::item {
    padding: 5px 18px 5px 12px;
    color: #1F2329;
    font-size: 12px;
}

QMenu::item:selected {
    background-color: #EDF4FF;
    color: #1668DC;
}

QMenu::separator {
    height: 1px;
    background-color: #ECEEF2;
    margin: 4px 8px;
}

/* 分栏拖拽条与紧凑滚动条 */
QSplitter::handle {
    background-color: #ECEEF2;
}

QSplitter::handle:hover {
    background-color: #D4E3FA;
}

QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 0;
}

QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 0;
}

QScrollBar::handle {
    background-color: #DCDFE6;
    border-radius: 4px;
}

QScrollBar::handle:vertical {
    min-height: 24px;
}

QScrollBar::handle:horizontal {
    min-width: 24px;
}

QScrollBar::handle:hover {
    background-color: #C0C4CC;
}

QScrollBar::add-line, QScrollBar::sub-line {
    width: 0;
    height: 0;
}

QScrollBar::add-page, QScrollBar::sub-page {
    background: transparent;
}

QProgressBar {
    border: 1px solid #DCDFE6;
    border-radius: 4px;
    background-color: #F5F6F8;
    text-align: center;
    height: 14px;
    font-size: 11px;
}

QProgressBar::chunk {
    background-color: #1668DC;
    border-radius: 3px;
}

QScrollArea {
    background-color: transparent;
}

/* 审核工作台规则校验卡片 */
QFrame#RuleValidationCard {
    border-radius: 4px;
}
""".replace("__COMBO_ARROW__", (Path(__file__).resolve().parent / "assets" / "chevron-down.svg").as_posix())
