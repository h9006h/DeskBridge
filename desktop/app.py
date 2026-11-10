import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import time
import tempfile
import subprocess
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, QTimer, QUrl, Signal, QObject, QMimeData
from PySide6.QtGui import QDesktopServices, QPixmap, QFont, QDrag
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
    QLabel, QPushButton, QListWidget, QListWidgetItem, QTextEdit, QScrollArea, QFileDialog,
    QMessageBox, QDialog, QFrame, QSplitter, QMenu)
from transport import Service, data_dir, addresses


class Events(QObject):
    done = Signal(str)


class Composer(QTextEdit):
    send = Signal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers() & Qt.ShiftModifier:
            self.send.emit()
        else:
            super().keyPressEvent(event)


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
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.events = Events()
        self.events.done.connect(self.finished)
        self.setWindowTitle('随传')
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
        logo = QLabel('⇄')
        logo.setObjectName('logo')
        logo.setAlignment(Qt.AlignCenter)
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
        self.devices.currentRowChanged.connect(self.select_device)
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
        self.title = QLabel('手机')
        self.title.setObjectName('chatTitle')
        self.title.setTextFormat(Qt.PlainText)
        hl.addWidget(self.title)
        hl.addStretch()
        self.status = QLabel('')
        self.status.setObjectName('status')
        hl.addWidget(self.status)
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
        dialog.exec()

    def refresh(self):
        # QDrag 在本地事件循环中等待外部窗口；期间不能删除正在拖动的气泡。
        if self.property('fileDragActive'):
            return
        rows = self.store.devices()
        identity = [(r['id'], r['name']) for r in rows]
        if identity != self.device_rows:
            self.device_rows = identity
            self.devices.blockSignals(True)
            self.devices.clear()
            for row in rows:
                item = QListWidgetItem('▣   ' + row['name'])
                item.setSizeHint(__import__('PySide6.QtCore', fromlist=['QSize']).QSize(200, 70))
                self.devices.addItem(item)
            index = next((i for i, r in enumerate(rows) if r['id'] == self.device), 0 if rows else -1)
            self.devices.setCurrentRow(index)
            self.devices.blockSignals(False)
            self.select_device(index)
        self.input.setEnabled(bool(self.device))
        self.send.setEnabled(bool(self.device))
        row = next((r for r in rows if r['id'] == self.device), None)
        self.status.setText('●' if row and time.time() - row['seen'] < 12 else '')
        self.status.setToolTip(row['route'] if row else '')
        if self.device:
            messages = self.store.messages(self.device, 0, 100000)
            signature = (self.device, len(messages), messages[-1]['seq'] if messages else 0)
            if signature != self.last:
                self.last = signature
                self.render_messages(messages)

    def select_device(self, index):
        if 0 <= index < len(self.device_rows):
            self.device, name = self.device_rows[index]
            self.title.setText(name)
            self.last = None
        else:
            self.device = None
            self.title.setText('手机')
        self.input.setEnabled(bool(self.device))

    def render_messages(self, messages):
        bar = self.scroll.verticalScrollBar()
        at_bottom = bar.maximum() - bar.value() < 80
        old_value = bar.value()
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
            if message['kind'] == 'text':
                text = QLabel(message['text'])
                text.setTextFormat(Qt.PlainText)
                text.setWordWrap(True)
                text.setTextInteractionFlags(Qt.TextSelectableByMouse)
                bl.addWidget(text)
            else:
                path = message['path']
                if message['mime'].startswith('image/') and Path(path).is_file():
                    # QImageReader 在解码前缩放，避免大照片直接耗尽桌面内存。
                    from PySide6.QtGui import QImageReader
                    from PySide6.QtCore import QSize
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
                line.addWidget(bubble)
                line.addWidget(avatar, 0, Qt.AlignTop)
            else:
                line.addWidget(avatar, 0, Qt.AlignTop)
                line.addWidget(bubble)
                line.addStretch()
            self.messages_layout.addWidget(row)
        QTimer.singleShot(0, lambda: bar.setValue(bar.maximum() if at_bottom else old_value))

    def send_text(self):
        text = self.input.toPlainText()
        if self.device and text.strip():
            try:
                self.store.send_text(self.device, text)
                self.input.clear()
                self.refresh()
            except Exception as error:
                QMessageBox.warning(self, '发送失败', str(error))

    def choose_files(self, image):
        if not self.device:
            self.pair_dialog()
            return
        paths, _ = QFileDialog.getOpenFileNames(self, '选择图片' if image else '选择文件', '',
                                                '图片 (*.jpg *.jpeg *.png *.webp *.gif *.heic);;所有文件 (*)' if image else '所有文件 (*)')
        device = self.device
        if paths:
            self.send.setEnabled(False)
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
        QWidget#rail { background:#e6e9ed; } QLabel#logo { background:#08a66c; color:white; border-radius:12px; font-size:32px; min-height:44px; }
        QWidget#sidebar { background:#f8f9fb; border-right:1px solid #e2e5e9; } QLabel#brand {font-size:23px;font-weight:600;margin-bottom:16px;}
        QPushButton { border:0; border-radius:6px; padding:10px 15px; background:#ebeff2; }
        QPushButton:hover {background:#dfe5e9;} QPushButton:disabled {color:#a3a9ad;}
        QPushButton#pairButton {background:#e2f2ea;color:#078b5b;margin-bottom:18px;}
        QListWidget {border:0;background:transparent;outline:0;} QListWidget::item {border-radius:8px;padding-left:6px;}
        QListWidget::item:selected {background:#e6eaf0;color:#202932;} QWidget#header {background:#fafbfc;border-bottom:1px solid #e3e6e9;}
        QLabel#chatTitle {font-size:19px;font-weight:600;} QLabel#status {font-size:12px;color:#089362;}
        QScrollArea,QWidget#chat {background:#f1f3f5;} QWidget#composer {background:white;border-top:1px solid #e3e6e9;}
        QTextEdit {border:0;background:white;font-size:16px;} QPushButton#toolButton {background:white;padding:5px 10px;}
        QPushButton#sendButton {background:#08a66c;color:white;min-width:70px;} QPushButton#sendButton:hover {background:#07915e;}
        QFrame#bubbleOut {background:#b6ef8c;border-radius:8px;} QFrame#bubbleIn {background:white;border-radius:8px;}
        QLabel#avatarOut {background:#dcebe3;border-radius:9px;color:#087a52;} QLabel#avatarIn {background:#dde6f4;border-radius:9px;color:#4c6e9b;}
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
