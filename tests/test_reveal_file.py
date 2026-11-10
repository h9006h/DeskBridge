"""验证定位菜单及平台分发；不打开用户的文件管理器。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from PySide6.QtWidgets import QApplication
from app import FileButton, FilePicture, reveal_file


class RevealFileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / '原图 空格,编号#.png'
        self.path.write_bytes(b'original')

    def tearDown(self):
        self.temp.cleanup()

    def test_mac_passes_original_path_as_one_argument(self):
        with patch('app.sys.platform','darwin'), patch('app.subprocess.run') as run:
            reveal_file(self.path)
            self.assertEqual(run.call_args.args[0], ['/usr/bin/open','-R',str(self.path.resolve())])
            self.assertTrue(run.call_args.kwargs['check'])
            self.assertNotIn('shell',run.call_args.kwargs)

    def test_windows_uses_shell_selection_api(self):
        with patch('app.sys.platform','win32'), patch('app._reveal_windows_file') as reveal:
            reveal_file(self.path)
            reveal.assert_called_once_with(self.path.resolve())

    def test_missing_file_is_not_launched(self):
        self.path.unlink()
        with patch('app.subprocess.run') as run, self.assertRaises(FileNotFoundError):
            reveal_file(self.path)
        run.assert_not_called()

    def test_both_controls_show_localized_menu_and_select_original(self):
        for platform,title in [('darwin','在访达中显示'),('win32','在文件资源管理器中显示')]:
            for widget in (FilePicture(self.path),FileButton('原图',self.path)):
                with self.subTest(platform=platform,control=type(widget).__name__), \
                     patch('app.sys.platform',platform),patch('app.QMenu') as factory,patch('app.reveal_file') as reveal:
                    menu=factory.return_value
                    def choose(*_):
                        self.assertTrue(widget.window().property('fileDragActive'))
                        return menu.addAction.return_value
                    menu.exec.side_effect=choose
                    event=MagicMock()
                    widget.contextMenuEvent(event)
                    menu.addAction.assert_called_once_with(title)
                    reveal.assert_called_once_with(self.path)
                    self.assertFalse(widget.window().property('fileDragActive'))
                    event.accept.assert_called_once()
                    widget.close()

    def test_cancel_or_failure_restores_refresh(self):
        widget=FilePicture(self.path)
        with patch('app.QMenu') as factory,patch('app.reveal_file') as reveal:
            factory.return_value.exec.return_value=None
            widget.contextMenuEvent(MagicMock())
            reveal.assert_not_called()
            self.assertFalse(widget.property('fileDragActive'))
        with patch('app.QMenu') as factory,patch('app.reveal_file',side_effect=FileNotFoundError('文件已不存在')), \
             patch('app.QMessageBox.warning') as warning:
            factory.return_value.exec.return_value=factory.return_value.addAction.return_value
            widget.contextMenuEvent(MagicMock())
            warning.assert_called_once()
            self.assertFalse(widget.property('fileDragActive'))
        widget.close()


if __name__ == '__main__':
    unittest.main()
