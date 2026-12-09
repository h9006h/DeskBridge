from html import escape
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import time
import tempfile
import subprocess
import sqlite3
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, QTimer, QUrl, Signal, QObject, QMimeData, QSize
from PySide6.QtGui import QDesktopServices, QPixmap, QFont, QDrag, QTextCursor, QTextDocument, QTextDocumentFragment, QIcon
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
    QLabel, QPushButton, QListWidget, QListWidgetItem, QTextEdit, QScrollArea, QFileDialog,
    QMessageBox, QDialog, QFrame, QSplitter, QMenu, QInputDialog, QSizePolicy)
from transport import DEVICE_ONLINE_SECONDS, Service, data_dir, addresses
from rich_text import clean_html


class Events(QObject):
    done = Signal(str)


class Composer(QTextEdit):
    send = Signal()

    def __init__(self):
        super().__init__()
        self.pasted_message = None
        self.document().contentsChanged.connect(self.clear_pasted_message)

    def clear_pasted_message(self):
        self.pasted_message = None

    def insertFromMimeData(self, source):
        if source.hasHtml():
            fragment = clean_html(source.html())
            if fragment:
                empty = self.document().isEmpty()
                self.insertHtml(fragment)
                if empty:
                    text = source.text()
                    self.pasted_message = (text if text.strip() else self.toPlainText(), fragment)
                return
        if source.hasText():
            self.insertPlainText(source.text())

    def message(self):
        if self.pasted_message:
            return self.pasted_message
        document = self.document()
        text = self.toPlainText()
        plain = QTextDocument(text)
        plain.setDefaultFont(document.defaultFont())
        html = document.toHtml()
        return text, clean_html(html) if html != plain.toHtml() else ''

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers() & Qt.ShiftModifier:
            self.send.emit()
        else:
            super().keyPressEvent(event)


class TextMessage(QLabel):
    def __init__(self, text, html):
        super().__init__()
        self.message_text = text
        self.message_html = clean_html(html)
        self.setTextFormat(Qt.RichText if self.message_html else Qt.PlainText)
        self.setText(self.message_html or text)
        self.setWordWrap(True)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)

    def copy_message(self):
        self.copy_to_clipboard(self.message_text, self.message_html)

    def create_copy_button(self):
        button = QPushButton('复制')
        button.setObjectName('copyMessage')
        button.setAccessibleName('复制整条消息')
        timer = QTimer(button)
        timer.setSingleShot(True)
        timer.setInterval(1500)
        timer.timeout.connect(lambda: button.setText('复制'))

        def copy():
            self.copy_message()
            button.setText('已复制')
            timer.start()

        button.clicked.connect(copy)
        return button

    def copy_selection(self):
        selected = self.selectedText()
        html = ''
        if self.message_html:
            document = QTextDocument()
            document.setHtml(self.message_html)
            cursor = QTextCursor(document)
            start = self.selectionStart()
            # Qt 的光标位置按 UTF-16 单元计数，表情可能占两个单元。
            end = start + len(selected.encode('utf-16-le')) // 2
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.KeepAnchor)
            html = clean_html(QTextDocumentFragment(cursor).toHtml())
        self.copy_to_clipboard(selected.replace('\u2029', '\n').replace('\u2028', '\n'), html)

    @staticmethod
    def copy_to_clipboard(text, html):
        mime = QMimeData()
        mime.setText(text)
        if html:
            mime.setHtml(html)
        QApplication.clipboard().setMimeData(mime)

    def contextMenuEvent(self, event):
        window = self.window()
        menu = QMenu(self)
        menu.addAction('复制整条消息', self.copy_message)
        if self.hasSelectedText():
            menu.addAction('复制选中文字', self.copy_selection)
        window.setProperty('textMenuActive', True)
        try:
            menu.exec(event.globalPos())
        finally:
            menu.deleteLater()
            window.setProperty('textMenuActive', False)
            event.accept()


def reveal_file(path):
    path = Path(path).resolve()
    if not path.is_file():
        raise FileNotFoundError('本地文件已不存在，请重新发送。')
    if sys.platform == 'darwin':
        subprocess.run(['/usr/bin/open', '-R', str(path)], check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif sys.platform == 'win32':
        _reveal_windows_file(path)
    elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))):
        raise OSError('文件管理器未能打开')


def _reveal_windows_file(path):
    # 使用 Shell API，避免 Explorer 命令行在中文、空格和逗号路径上的转义歧义。
    import ctypes
    from ctypes import wintypes
    ole = ctypes.WinDLL('ole32')
    shell = ctypes.WinDLL('shell32')
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole.CoInitializeEx.restype = ctypes.c_long
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    shell.SHParseDisplayName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p,
                                        ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    shell.SHParseDisplayName.restype = ctypes.c_long
    shell.SHOpenFolderAndSelectItems.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                               ctypes.c_void_p, wintypes.DWORD]
    shell.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    initialized = ole.CoInitializeEx(None, 2)
    if initialized < 0 and initialized != -2147417850:  # 已由 Qt 选择其他 COM 模式时复用。
        raise OSError('无法初始化文件管理器')
    pidl = ctypes.c_void_p()
    try:
        parsed = shell.SHParseDisplayName(str(path), None, ctypes.byref(pidl), 0, None)
        if parsed < 0:
            raise OSError('无法定位文件')
        if shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0) < 0:
            raise OSError('无法在文件资源管理器中显示')
    finally:
        if pidl.value:
            ole.CoTaskMemFree(pidl)
        if initialized >= 0:
            ole.CoUninitialize()


class FileDragMixin:
    def setup_file_drag(self, path):
        self.file_path = Path(path)
        self._press_position = None
        self._dragged = False
        self.setCursor(Qt.OpenHandCursor)

    def mousePressEvent(self, event):
        self._dragged = False
        self._press_position = event.position().toPoint() if event.button() == Qt.LeftButton else None
        if self._press_position is not None:
            self.window().setProperty('fileDragActive', True)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_position is None or not event.buttons() & Qt.LeftButton:
            super().mouseMoveEvent(event)
            return
        distance = (event.position().toPoint() - self._press_position).manhattanLength()
        if distance < QApplication.startDragDistance():
            return
        self._press_position = None
        if not self.file_path.is_file():
            self._dragged = True
            if isinstance(self, QPushButton):
                self.setDown(False)
            logging.getLogger('deskbridge').warning('拖出失败：本地原文件已不存在')
            QMessageBox.warning(self, '无法拖出', '本地文件已不存在，请重新发送。')
            self.window().setProperty('fileDragActive', False)
            return
        self._dragged = True
        if isinstance(self, QPushButton):
            self.setDown(False)
        mime = QMimeData()
        # 提供系统文件 URL，目标窗口取得原文件；缩略图仅作为拖动时的视觉预览。
        mime.setUrls([QUrl.fromLocalFile(str(self.file_path.resolve()))])
        drag = QDrag(self)
        drag.setMimeData(mime)
        preview = self.grab().scaled(180, 140, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        drag.setPixmap(preview)
        drag.setHotSpot(preview.rect().center())
        window = self.window()
        window.setProperty('fileDragActive', True)
        try:
            result = drag.exec(Qt.CopyAction, Qt.CopyAction)
            logging.getLogger('deskbridge').info('文件拖出结束：%s', result.name)
        finally:
            window.setProperty('fileDragActive', False)
            drag.deleteLater()

    def mouseReleaseEvent(self, event):
        self._press_position = None
        self.window().setProperty('fileDragActive', False)
        if self._dragged:
            self._dragged = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        window = self.window()
        previous = bool(window.property('fileDragActive'))
        window.setProperty('fileDragActive', True)
        menu = QMenu(self)
        title = ('在访达中显示' if sys.platform == 'darwin' else
                 '在文件资源管理器中显示' if sys.platform == 'win32' else '打开所在文件夹')
        action = menu.addAction(title)
        try:
            if menu.exec(event.globalPos()) == action:
                reveal_file(self.file_path)
        except (OSError, subprocess.SubprocessError) as error:
            logging.getLogger('deskbridge').warning('打开文件位置失败：%s', type(error).__name__)
            message = str(error) if isinstance(error, FileNotFoundError) else '无法打开文件所在位置，请稍后重试。'
            QMessageBox.warning(self, '无法打开位置', message)
        finally:
            menu.deleteLater()
            window.setProperty('fileDragActive', previous)
            event.accept()


class FilePicture(FileDragMixin, QLabel):
    def __init__(self, path):
        super().__init__()
        self.setup_file_drag(path)


class FileButton(FileDragMixin, QPushButton):
    def __init__(self, title, path):
        super().__init__(title)
        self.setup_file_drag(path)


class Window(QMainWindow):
    def __init__(self, service):
        super().__init__()
        self.service = service
        self.store = service.store
        self.device = None
        self.last = None
        self.device_rows = []
        self.drafts = {}
        self.last_connection = 0
        self.pairing_dialog = None
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.events = Events()
        self.events.done.connect(self.finished)
        self.setWindowTitle('随传')
        icon = QIcon(str(Path(__file__).with_name('icon.svg')))
        self.setWindowIcon(icon)
        self.resize(1060, 760)
        self.setMinimumSize(750, 540)
        root = QWidget()
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        rail = QWidget()
        rail.setObjectName('rail')
        rail.setFixedWidth(68)
        rl = QVBoxLayout(rail)
        rl.setContentsMargins(12, 24, 12, 24)
        logo = QLabel()
        logo.setObjectName('logo')
        logo.setPixmap(icon.pixmap(QSize(44, 44), logo.devicePixelRatioF()))
        rl.addWidget(logo)
        rl.addStretch()
        folder = QPushButton('▱')
        folder.setAccessibleName('接收文件夹')
        folder.setToolTip('接收文件夹')
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.files))))
        rl.addWidget(folder)
        layout.addWidget(rail)
        side = QWidget()
        side.setObjectName('sidebar')
        side.setFixedWidth(242)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(16, 24, 16, 16)
        brand = QLabel('随传')
        brand.setObjectName('brand')
        sl.addWidget(brand)
        pair = QPushButton('连接手机')
        pair.setObjectName('pairButton')
        pair.clicked.connect(self.pair_dialog)
        sl.addWidget(pair)
        self.devices = QListWidget()
        self.devices.currentRowChanged.connect(self.refresh)
        self.devices.setContextMenuPolicy(Qt.CustomContextMenu)
        self.devices.customContextMenuRequested.connect(self.device_menu)
        sl.addWidget(self.devices)
        layout.addWidget(side)
        main = QWidget()
        ml = QVBoxLayout(main)
        ml.setSpacing(0)
        ml.setContentsMargins(0, 0, 0, 0)
        header = QWidget()
        header.setObjectName('header')
        hl = QHBoxLayout(header)
        hl.setContentsMargins(26, 21, 26, 21)
        self.title = QLabel('待连接手机')
        self.title.setObjectName('chatTitle')
        self.title.setTextFormat(Qt.PlainText)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        hl.addWidget(self.title, 1)
        self.status = QLabel('')
        self.status.setObjectName('status')
        hl.addWidget(self.status)
        self.rename = QPushButton('重命名')
        self.rename.setObjectName('renameButton')
        self.rename.setEnabled(False)
        self.rename.clicked.connect(self.rename_current_device)
        hl.addWidget(self.rename)
        ml.addWidget(header)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.chat = QWidget()
        self.chat.setObjectName('chat')
        self.messages_layout = QVBoxLayout(self.chat)
        self.messages_layout.setContentsMargins(26, 24, 26, 24)
        self.messages_layout.setSpacing(18)
        self.messages_layout.addStretch()
        self.scroll.setWidget(self.chat)
        ml.addWidget(self.scroll, 1)
        composer = QWidget()
        composer.setObjectName('composer')
        cl = QVBoxLayout(composer)
        cl.setContentsMargins(24, 12, 24, 18)
        tools = QHBoxLayout()
        for title, image in [('图片', True), ('文件', False)]:
            button = QPushButton(title)
            button.setObjectName('toolButton')
            button.clicked.connect(lambda _, im=image: self.choose_files(im))
            tools.addWidget(button)
        tools.addStretch()
        cl.addLayout(tools)
        self.input = Composer()
        self.input.setFixedHeight(88)
        self.input.send.connect(self.send_text)
        cl.addWidget(self.input)
        bottom = QHBoxLayout()
        self.latest = QPushButton('跳到最新')
        self.latest.setEnabled(False)
        self.latest.clicked.connect(self.jump_to_latest)
        bottom.addWidget(self.latest)
        bottom.addStretch()
        self.send = QPushButton('发送')
        self.send.setObjectName('sendButton')
        self.send.clicked.connect(self.send_text)
        bottom.addWidget(self.send)
        cl.addLayout(bottom)
        ml.addWidget(composer)
        layout.addWidget(main, 1)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.refresh()

    def pair_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('连接手机')
        dialog.setMinimumWidth(410)
        box = QVBoxLayout(dialog)
        box.setContentsMargins(30, 26, 30, 26)
        box.setSpacing(20)
        code = QLabel(self.store.code)
        code.setAlignment(Qt.AlignCenter)
        code.setStyleSheet('font-size:40px; font-weight:600; letter-spacing:10px; color:#079365;')
        code.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(code)
        for address in addresses():
            label = QLabel(f'{address}:{self.service.port}')
            label.setAlignment(Qt.AlignCenter)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            box.addWidget(label)
        adb = QLabel(self.service.adb_status)
        adb.setAlignment(Qt.AlignCenter)
        box.addWidget(adb)
        close = QPushButton('完成')
        close.clicked.connect(dialog.accept)
        box.addWidget(close)
        self.pairing_dialog = (dialog, time.monotonic())
        dialog.exec()
        self.pairing_dialog = None
        dialog.deleteLater()

    def device_menu(self, position):
        index = self.devices.indexAt(position).row()
        if index < 0:
            return
        device = self.device_rows[index]
        menu = QMenu(self.devices)
        action = menu.addAction('重命名')
        chosen = menu.exec(self.devices.viewport().mapToGlobal(position))
        menu.deleteLater()
        if chosen == action:
            self.rename_device(*device)

    def rename_current_device(self):
        index = self.devices.currentRow()
        if index >= 0:
            self.rename_device(*self.device_rows[index])

    def rename_device(self, device, name):
        dialog = QInputDialog(self)
        dialog.setWindowTitle('重命名手机')
        dialog.setLabelText('输入显示名称，留空恢复手机名称。')
        dialog.setTextValue(name)
        dialog.setOkButtonText('保存')
        dialog.setCancelButtonText('取消')
        accepted = dialog.exec() == QDialog.Accepted
        alias = dialog.textValue()
        dialog.deleteLater()
        if not accepted:
            return
        try:
            self.store.set_device_alias(device, alias)
        except ValueError as error:
            QMessageBox.warning(self, '无法重命名', str(error))
        except sqlite3.Error:
            QMessageBox.warning(self, '无法重命名', '名称暂时无法保存，请重试。')
        else:
            self.refresh()

    def refresh(self, selected_index=None):
        # QDrag 在本地事件循环中等待外部窗口；期间不能删除正在拖动的气泡。
        if self.property('fileDragActive') or self.property('textMenuActive'):
            return
        rows = self.store.devices()
        newest = max(rows, key=lambda row: row['connected_at'], default=None)
        target = self.device
        if selected_index is not None and 0 <= selected_index < len(self.device_rows):
            target = self.device_rows[selected_index][0]
        if newest and newest['connected_at'] > self.last_connection:
            self.last_connection = newest['connected_at']
            target = newest['id']
        if self.pairing_dialog:
            dialog, opened_at = self.pairing_dialog
            paired = max(rows, key=lambda row: row['paired_at'], default=None)
            if paired and paired['paired_at'] > opened_at:
                target = paired['id']
                dialog.accept()

        identity = [(r['id'], r['name']) for r in rows]
        self.devices.blockSignals(True)
        if identity != self.device_rows:
            self.device_rows = identity
            self.devices.clear()
            for row in rows:
                item = QListWidgetItem('▣   ' + row['name'])
                item.setToolTip(f"<span>{escape(row['name'])}</span>")
                item.setSizeHint(QSize(200, 70))
                self.devices.addItem(item)
        index = next((i for i, r in enumerate(rows) if r['id'] == target), 0 if rows else -1)
        self.devices.setCurrentRow(index)
        self.devices.blockSignals(False)
        self.select_device(index)
        row = next((r for r in rows if r['id'] == self.device), None)
        online = row and time.time() - row['seen'] < DEVICE_ONLINE_SECONDS
        self.status.setText('●' if online else '离线' if row else '')
        self.status.setToolTip(row['route'] if row else '')
        self.send.setText('发送' if online else '加入待发送')
        messages = self.store.recent_messages(self.device or '')
        signature = (self.device, len(messages), messages[-1]['seq'] if messages else 0)
        if signature != self.last:
            switched = self.last is None
            self.last = signature
            self.render_messages(messages, switched)

    def select_device(self, index):
        if 0 <= index < len(self.device_rows):
            device, name = self.device_rows[index]
        else:
            device, name = None, '待连接手机'
        if device != self.device:
            self.last = None
            if self.input.document().isEmpty():
                self.drafts.pop(self.device, None)
            else:
                self.drafts[self.device] = (QTextDocumentFragment(self.input.document()), self.input.pasted_message)
            self.input.clear()
            draft = self.drafts.get(device)
            if draft:
                fragment, pasted_message = draft
                self.input.textCursor().insertFragment(fragment)
                self.input.pasted_message = pasted_message
        self.device = device
        self.title.setText(name)
        self.title.setToolTip(f'<span>{escape(name)}</span>' if device else '')
        self.rename.setEnabled(bool(self.device))

    def jump_to_latest(self):
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def render_messages(self, messages, switched):
        bar = self.scroll.verticalScrollBar()
        at_bottom = switched or bar.maximum() - bar.value() < 80
        old_value = bar.value()
        self.latest.setEnabled(bool(messages))
        while self.messages_layout.count():
            item = self.messages_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.messages_layout.addStretch()
        for message in messages[-300:]:
            out = message['direction'] == 'out'
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(12)
            avatar = QLabel('电' if out else '手')
            avatar.setObjectName('avatarOut' if out else 'avatarIn')
            avatar.setAlignment(Qt.AlignCenter)
            avatar.setFixedSize(36, 36)
            bubble = QFrame()
            bubble.setObjectName('bubbleOut' if out else 'bubbleIn')
            bubble.setMaximumWidth(430)
            bl = QVBoxLayout(bubble)
            bl.setContentsMargins(14, 11, 14, 11)
            copy_button = None
            if message['kind'] == 'text':
                text = TextMessage(message['text'], message.get('html', ''))
                bl.addWidget(text)
                copy_button = text.create_copy_button()
            else:
                path = message['path']
                if message['mime'].startswith('image/') and Path(path).is_file():
                    # QImageReader 在解码前缩放，避免大照片直接耗尽桌面内存。
                    from PySide6.QtGui import QImageReader
                    reader = QImageReader(path)
                    size = reader.size()
                    if size.isValid():
                        reader.setScaledSize(size.scaled(QSize(300, 240), Qt.KeepAspectRatio))
                    pixmap = QPixmap.fromImage(reader.read())
                    if not pixmap.isNull():
                        picture = FilePicture(path)
                        picture.setPixmap(pixmap)
                        bl.addWidget(picture)
                file = FileButton(message['name'] + '\n' + format_size(message['size']), path)
                file.setObjectName('fileButton')
                file.clicked.connect(lambda _, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(p)))
                bl.addWidget(file)
            if out:
                line.addStretch()
                if copy_button:
                    line.addWidget(copy_button, 0, Qt.AlignTop)
            else:
                line.addWidget(avatar, 0, Qt.AlignTop)
            line.addWidget(bubble)
            if out:
                line.addWidget(avatar, 0, Qt.AlignTop)
            else:
                if copy_button:
                    line.addWidget(copy_button, 0, Qt.AlignTop)
                line.addStretch()
            self.messages_layout.addWidget(row)
        if at_bottom:
            QTimer.singleShot(0, self.jump_to_latest)
        else:
            QTimer.singleShot(0, lambda: bar.setValue(old_value))

    def send_text(self):
        if self.input.toPlainText().strip():
            try:
                self.store.send_text(self.device or '', *self.input.message())
                self.input.clear()
                self.refresh()
            except Exception as error:
                QMessageBox.warning(self, '发送失败', str(error))

    def choose_files(self, image):
        device = self.device or ''
        paths, _ = QFileDialog.getOpenFileNames(self, '选择图片' if image else '选择文件', '',
                                                '图片 (*.jpg *.jpeg *.png *.webp *.gif *.heic);;所有文件 (*)' if image else '所有文件 (*)')
        if paths:
            self.pool.submit(self.copy_files, device, paths)

    def copy_files(self, device, paths):
        try:
            for path in paths:
                self.store.send_file(device, path)
            self.events.done.emit('')
        except Exception as error:
            self.events.done.emit(str(error))

    def finished(self, error):
        if error:
            QMessageBox.warning(self, '发送失败', error)
        self.refresh()

    def closeEvent(self, event):
        self.timer.stop()
        self.service.close()
        self.pool.shutdown(wait=False)
        event.accept()


def format_size(size):
    return f'{size / 1048576:.1f} MB' if size >= 1048576 else f'{size / 1024:.1f} KB'


STYLE = '''
        QMainWindow,QDialog { background:#f5f6f8; } QWidget { color:#202932; font-size:14px; }
        QInputDialog QLabel {background:transparent;color:#202932;}
        QInputDialog QLineEdit {background:#ffffff;color:#202932;border:1px solid #a8b3be;
            border-radius:4px;padding:8px;selection-background-color:#245b9e;selection-color:#ffffff;}
        QInputDialog QLineEdit:focus {border:1px solid #078b5b;}
        QWidget#rail { background:#e6e9ed; }
        QWidget#sidebar { background:#f8f9fb; border-right:1px solid #e2e5e9; } QLabel#brand {font-size:23px;font-weight:600;margin-bottom:16px;}
        QPushButton { border:0; border-radius:6px; padding:10px 15px; background:#ebeff2; }
        QPushButton:hover {background:#dfe5e9;} QPushButton:disabled {color:#a3a9ad;}
        QPushButton#pairButton {background:#e2f2ea;color:#078b5b;margin-bottom:18px;}
        QListWidget {border:0;background:transparent;outline:0;} QListWidget::item {border-radius:8px;padding-left:6px;}
        QListWidget::item:selected {background:#e6eaf0;color:#202932;} QWidget#header {background:#fafbfc;border-bottom:1px solid #e3e6e9;}
        QLabel#chatTitle {font-size:19px;font-weight:600;} QLabel#status {font-size:12px;color:#089362;}
        QPushButton#renameButton {padding:6px 10px;} QPushButton#renameButton:focus {border:1px solid #57846f;padding:5px 9px;}
        QScrollArea,QWidget#chat {background:#f1f3f5;} QWidget#composer {background:white;border-top:1px solid #e3e6e9;}
        QTextEdit {border:0;background:white;font-size:16px;} QPushButton#toolButton {background:white;padding:5px 10px;}
        QPushButton#sendButton {background:#08a66c;color:white;min-width:70px;} QPushButton#sendButton:hover {background:#07915e;}
        QFrame#bubbleOut {background:#b6ef8c;border-radius:8px;} QFrame#bubbleIn {background:white;border-radius:8px;}
        QLabel#avatarOut {background:#dcebe3;border-radius:9px;color:#087a52;} QLabel#avatarIn {background:#dde6f4;border-radius:9px;color:#4c6e9b;}
        QPushButton#copyMessage {color:#43515e;font-size:13px;min-width:50px;padding:6px;}
        QPushButton#copyMessage:focus {border:1px solid #57846f;padding:5px;}
        QPushButton#fileButton {background:transparent;text-align:left;padding:4px;}
        QScrollBar:vertical {width:7px;background:transparent;} QScrollBar::handle:vertical {background:#cdd2d7;border-radius:3px;min-height:32px;}
        QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0px;}
    '''


def main():
    app = QApplication(sys.argv)
    app.setApplicationName('随传')
    app.setFont(QFont('Microsoft YaHei' if sys.platform == 'win32' else 'PingFang SC', 12))
    smoke = '--smoke-test' in sys.argv
    temporary = tempfile.TemporaryDirectory() if smoke else None
    folder = Path(temporary.name) if smoke else data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(folder / 'diagnostic.log', maxBytes=1024*1024, backupCount=2, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, handlers=[handler], format='%(asctime)s %(levelname)s %(message)s')
    try:
        service = Service(folder, host='127.0.0.1', port=0, discover=False) if smoke else Service(folder)
        service.start()
    except OSError as error:
        QMessageBox.critical(None, '无法启动', f'接收端口被占用，请检查是否已经打开随传。\n{error}')
        return 1
    app.setStyleSheet(STYLE)
    window = Window(service)
    window.show()
    if smoke:
        QTimer.singleShot(1000, window.close)
    result = app.exec()
    logging.shutdown()
    if temporary:
        temporary.cleanup()
    return result


if __name__ == '__main__':
    sys.exit(main())
