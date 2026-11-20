"""验证桌面粘贴和复制均保留正文与文字链接。"""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from PySide6.QtGui import QTextCursor
from PySide6.QtCore import QMimeData
from PySide6.QtWidgets import QApplication
from app import Composer, TextMessage
from rich_text import clean_html


class RichTextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def test_paste_and_copy_entire_message(self):
        original = QMimeData()
        original.setText('前言\n\n查看详情')
        original.setHtml('<p><b>前言</b></p><p><br></p><p><a href="https://example.com/?a=1&amp;b=2">查看详情</a></p>')
        composer = Composer()
        composer.insertFromMimeData(original)
        self.assertEqual(composer.message(), (original.text(), original.html()))
        label = TextMessage(*composer.message())
        button = label.create_copy_button()
        with patch('app.QApplication.clipboard') as clipboard:
            button.click()
            result, = clipboard.return_value.setMimeData.call_args.args
            self.assertEqual(result.text(), original.text())
            self.assertEqual(result.html(), original.html())
            self.assertEqual(button.text(), '已复制')

        composer.moveCursor(QTextCursor.End)
        composer.insertPlainText('补充')
        text, html = composer.message()
        self.assertTrue(text.endswith('补充'))
        self.assertIn('https://example.com/?a=1&amp;b=2', html)

    def test_plain_text_retains_whitespace_and_visible_url(self):
        content = '  前言\n\nhttps://example.com\n  '
        composer = Composer()
        composer.setPlainText(content)
        self.assertEqual(composer.message(), (content, ''))
        label = TextMessage(content, '')
        with patch('app.QApplication.clipboard') as clipboard:
            label.copy_message()
            result, = clipboard.return_value.setMimeData.call_args.args
            self.assertEqual(result.text(), content)
            self.assertFalse(result.hasHtml())

    def test_copy_only_selected_link_after_emoji(self):
        label = TextMessage('📷 查看详情 结尾', '📷 <a href="https://example.com">查看详情</a> 结尾')
        label.setSelection(3, 4)
        with patch('app.QApplication.clipboard') as clipboard:
            label.copy_selection()
            result, = clipboard.return_value.setMimeData.call_args.args
            self.assertEqual(result.text(), '查看详情')
            self.assertIn('href="https://example.com"', result.html())
            self.assertNotIn('结尾', result.html())

    def test_clipboard_html_keeps_only_text_formatting_and_web_link(self):
        source = (
            '<p onclick="ignored" style="color:#345678;background-image:url(https://example.com)">'
            '<img src="https://example.com/a"><script>ignored</script>'
            '<a href="java&#x09;script:ignored">说明</a><a href="https://example.com">详情</a></p>'
        )
        self.assertEqual(clean_html(source),
                         '<p style="color: #345678"><a>说明</a><a href="https://example.com">详情</a></p>')
