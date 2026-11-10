"""离屏验证桌面组件渲染，不接触真实设备和用户数据。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
import sys
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
from PySide6.QtGui import QImage, QColor
from app import Window
from transport import Service
import uuid
root=Path(__file__).resolve().parents[1]
app=QApplication([])
# 使用与正式入口相同的主题，随后从 app.main 共享样式常量。
from app import STYLE
app.setStyleSheet(STYLE)
with tempfile.TemporaryDirectory() as temp:
    service=Service(temp,'127.0.0.1',0,discover=False);service.start()
    device=str(uuid.uuid4())
    service.store.pair('local',{'device':device,'name':'我的手机','code':service.store.code})
    service.store.insert(device,'in',str(uuid.uuid4()),'text',text='照片和文字，都放在这里。')
    service.store.send_text(device,'收到，可以直接复制文字。')
    image=QImage(400,240,QImage.Format_RGB32);image.fill(QColor('#b5d9cf'));image.save(temp+'/图片.png')
    service.store.send_file(device,temp+'/图片.png')
    window=Window(service);window.show();app.processEvents()
    (root/'release').mkdir(exist_ok=True)
    def capture():
        window.grab().save(str(root/'release/电脑窗口.png'))
        window.close();app.quit()
    QTimer.singleShot(500,capture)
    app.exec()
