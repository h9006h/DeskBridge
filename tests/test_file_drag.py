"""隔离窗口中验证拖出的原文件、点击行为和拖动期间刷新，不操作真实 AI 窗口。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication
from app import FileButton, FilePicture, Window
from transport import Service


def event(kind, x, y, button, buttons):
    return QMouseEvent(kind, QPointF(x, y), QPointF(x, y), button, buttons, Qt.NoModifier)


def press(widget):
    widget.mousePressEvent(event(QEvent.MouseButtonPress, 10, 10, Qt.LeftButton, Qt.LeftButton))


def move(widget, distance):
    widget.mouseMoveEvent(event(QEvent.MouseMove, 10 + distance, 10, Qt.NoButton, Qt.LeftButton))


def release(widget):
    widget.mouseReleaseEvent(event(QEvent.MouseButtonRelease, 10, 10, Qt.LeftButton, Qt.NoButton))


class FileDragTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original = Path(self.temp.name) / '原图 空格#.png'
        self.original.write_bytes(bytes(range(256)) * 16)

    def tearDown(self):
        self.temp.cleanup()

    def test_both_controls_drag_original_with_copy_only(self):
        for widget in (FilePicture(self.original), FileButton('原图', self.original)):
            with self.subTest(control=type(widget).__name__), patch('app.QDrag') as factory:
                widget.resize(140, 50)
                clicks = []
                if isinstance(widget, FileButton):
                    widget.clicked.connect(lambda: clicks.append(True))
                drag = factory.return_value
                drag.exec.return_value = Qt.CopyAction
                press(widget)
                move(widget, QApplication.startDragDistance() + 10)
                release(widget)
                mime = drag.setMimeData.call_args.args[0]
                self.assertEqual(len(mime.urls()), 1)
                self.assertEqual(mime.urls()[0].toLocalFile(), str(self.original.resolve()))
                self.assertTrue(mime.hasFormat('text/uri-list'))
                self.assertFalse(mime.hasImage())
                self.assertEqual(Path(mime.urls()[0].toLocalFile()).read_bytes(), bytes(range(256))*16)
                drag.exec.assert_called_once_with(Qt.CopyAction, Qt.CopyAction)
                self.assertFalse(widget.property('fileDragActive'))
                self.assertEqual(clicks, [])
                widget.close()

    def test_small_move_keeps_normal_click(self):
        widget = FileButton('原图', self.original)
        widget.resize(140, 50)
        clicks = []
        widget.clicked.connect(lambda: clicks.append(True))
        with patch('app.QDrag') as factory:
            press(widget)
            move(widget, max(0, QApplication.startDragDistance()-1))
            release(widget)
            factory.assert_not_called()
        self.assertEqual(clicks, [True])
        widget.close()

    def test_missing_original_reports_error_without_drag(self):
        widget = FilePicture(self.original)
        self.original.unlink()
        with patch('app.QDrag') as factory, patch('app.QMessageBox.warning') as warning:
            press(widget)
            move(widget, QApplication.startDragDistance()+10)
            factory.assert_not_called()
            warning.assert_called_once()
        widget.close()

    def test_refresh_waits_until_native_drag_returns(self):
        service = Service(Path(self.temp.name)/'store', '127.0.0.1', 0, discover=False)
        service.start()
        device = str(uuid.uuid4())
        service.store.pair('test', {'device':device, 'name':'测试手机', 'code':service.store.code})
        service.store.send_file(device, self.original)
        window = Window(service)
        try:
            picture = window.findChild(FilePicture)
            # 测试文件不是解码后的图片，所以使用实际聊天中的文件按钮。
            button = window.findChild(FileButton)
            self.assertIsNotNone(button)
            old = window.last
            def during_drag(*_):
                service.store.send_text(device, '拖动时到达的新消息')
                window.refresh()
                self.assertEqual(window.last, old)
                self.assertTrue(window.property('fileDragActive'))
                return Qt.IgnoreAction
            with patch('app.QDrag') as factory:
                factory.return_value.exec.side_effect = during_drag
                press(button)
                move(button, QApplication.startDragDistance()+10)
            self.assertFalse(window.property('fileDragActive'))
            window.refresh()
            self.assertNotEqual(window.last, old)
        finally:
            window.close()
            service.store.db.close()


if __name__ == '__main__':
    unittest.main()
