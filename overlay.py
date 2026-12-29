from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)


class OverlaySignals(QObject):
    show_status = pyqtSignal(str, dict)
    show_suggestion = pyqtSignal(str, str, str, dict)
    show_error = pyqtSignal(str, dict)
    quit_requested = pyqtSignal()


class NexusOverlay(QWidget):
    CARD_WIDTH = 420
    MAX_CARD_HEIGHT = 380
    MIN_CARD_HEIGHT = 96

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedWidth(self.CARD_WIDTH)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        card = QFrame()
        card.setObjectName("card")
        card.setStyleSheet(
            """
            QFrame#card {
                background-color: rgba(24, 24, 30, 244);
                border: 1px solid rgba(130, 140, 255, 120);
                border-radius: 12px;
            }
            QLabel#badge {
                color: #9aa5ff;
                font-size: 11px;
                font-weight: 700;
            }
            QLabel#app {
                color: #e4e6eb;
                font-size: 13px;
                font-weight: 700;
            }
            QLabel#doing {
                color: #7ee787;
                font-size: 13px;
                font-weight: 600;
            }
            QLabel#suggestion {
                color: #f0f2f5;
                font-size: 12.5px;
                padding-top: 4px;
            }
            QPushButton#closeBtn {
                color: #b0b3b8;
                background: transparent;
                border: none;
                font-size: 15px;
                font-weight: bold;
                padding: 0 4px;
            }
            QPushButton#closeBtn:hover {
                color: #ffffff;
            }
            QScrollArea {
                background: transparent;
                border: none;
            }
            QWidget#scrollContent {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 2px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(154, 165, 255, 140);
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0;
            }
            """
        )

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 10, 10, 12)
        card_layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 4, 0)
        self.badge_label = QLabel("AGN#1")
        self.badge_label.setObjectName("badge")
        header.addWidget(self.badge_label)
        header.addStretch()

        close_btn = QPushButton("×")
        close_btn.setObjectName("closeBtn")
        close_btn.clicked.connect(self.hide)
        header.addWidget(close_btn)
        card_layout.addLayout(header)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.scroll_content = QWidget()
        self.scroll_content.setObjectName("scrollContent")
        body_layout = QVBoxLayout(self.scroll_content)
        body_layout.setContentsMargins(0, 0, 6, 0)
        body_layout.setSpacing(5)

        self.app_label = QLabel("")
        self.app_label.setObjectName("app")
        self.app_label.setWordWrap(True)
        self.app_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body_layout.addWidget(self.app_label)

        self.doing_label = QLabel("")
        self.doing_label.setObjectName("doing")
        self.doing_label.setWordWrap(True)
        self.doing_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body_layout.addWidget(self.doing_label)

        self.suggestion_label = QLabel("")
        self.suggestion_label.setObjectName("suggestion")
        self.suggestion_label.setWordWrap(True)
        self.suggestion_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body_layout.addWidget(self.suggestion_label)

        body_layout.addStretch()
        self.scroll_area.setWidget(self.scroll_content)
        card_layout.addWidget(self.scroll_area)

        outer.addWidget(card)

    def _calculate_needed_height(self) -> int:
        content_width = self.CARD_WIDTH - 42
        total = 54

        for lbl in (self.app_label, self.doing_label, self.suggestion_label):
            if lbl.text().strip():
                lbl.setVisible(True)
                total += lbl.heightForWidth(content_width) + 8
            else:
                lbl.setVisible(False)

        return max(self.MIN_CARD_HEIGHT, min(total, self.MAX_CARD_HEIGHT))

    def _position_on_monitor(self, monitor: dict) -> None:
        needed_h = self._calculate_needed_height()
        self.resize(self.CARD_WIDTH, needed_h)
        self.scroll_area.verticalScrollBar().setValue(0)

        cursor_pos = QCursor.pos()
        screen = QApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        geo = screen.availableGeometry()

        offset = 16
        x = cursor_pos.x() + offset
        y = cursor_pos.y() + offset

        if x + self.width() > geo.right():
            x = cursor_pos.x() - self.width() - offset
        if y + self.height() > geo.bottom():
            y = cursor_pos.y() - self.height() - offset

        x = max(geo.left(), min(x, geo.right() - self.width()))
        y = max(geo.top(), min(y, geo.bottom() - self.height()))
        self.move(x, y)

    def display_status(self, message: str, monitor: dict) -> None:
        self._hide_timer.stop()
        self.app_label.setText(message)
        self.doing_label.setText("")
        self.suggestion_label.setText("")
        self._position_on_monitor(monitor)
        self.show()

    def display_suggestion(
        self, app_name: str, doing: str, suggestion: str, monitor: dict
    ) -> None:
        self._hide_timer.stop()
        self.app_label.setText(app_name)
        self.doing_label.setText(doing)
        self.suggestion_label.setText(suggestion)
        self._position_on_monitor(monitor)
        self.show()
        self._hide_timer.start(60000)

    def display_error(self, message: str, monitor: dict) -> None:
        self._hide_timer.stop()
        self.app_label.setText("Couldn't analyze right now")
        self.doing_label.setText("")
        self.suggestion_label.setText(message)
        self._position_on_monitor(monitor)
        self.show()
        self._hide_timer.start(7000)