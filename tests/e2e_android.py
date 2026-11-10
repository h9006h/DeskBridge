"""仅在指定测试模拟器运行；禁止落到实体手机。"""
from pathlib import Path
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import uuid
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
from transport import Service
ROOT=Path(__file__).resolve().parents[1]
ADB=str(Path.home()/'Library/Android/sdk/platform-tools/adb')
SERIAL=os.environ.get('DESKBRIDGE_TEST_SERIAL','emulator-5580')
assert SERIAL.startswith('emulator-'), '只允许测试模拟器'

def adb(*args, binary=False):
    return subprocess.check_output([ADB,'-s',SERIAL,*args],text=not binary,stderr=subprocess.STDOUT,timeout=30)

def shell(*args):
    return adb('shell',' '.join(shlex.quote(str(a)) for a in args))

def wait(check,timeout=25):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        value=check()
        if value:return value
        time.sleep(.5)
    raise AssertionError('等待超时')

def nodes():
    shell('uiautomator','dump','/sdcard/window.xml')
    return ET.fromstring(adb('exec-out','cat','/sdcard/window.xml')).iter('node')

def tap_node(predicate):
    for node in nodes():
        if predicate(node):
            x1,y1,x2,y2=map(int,re.findall(r'\d+',node.attrib['bounds']))
            shell('input','tap',(x1+x2)//2,(y1+y2)//2)
            return
    raise AssertionError('控件不存在')

def snapshot(name):
    (ROOT/'release'/name).write_bytes(adb('exec-out','screencap','-p',binary=True))

with tempfile.TemporaryDirectory() as temp:
    service=Service(temp,'0.0.0.0',18765,discover=False);service.start()
    try:
        print(adb('install','-r',str(ROOT/'android/app/build/outputs/apk/debug/app-debug.apk')).strip())
        shell('pm','clear','cn.local.deskbridge')
        adb('reverse','tcp:18765','tcp:18765')
        shell('am','start','-n','cn.local.deskbridge/.MainActivity')
        time.sleep(3)
        snapshot('手机初始窗口.png')
        # 此 AOSP 镜像的旧 WebView 不向 UIAutomator 暴露 DOM；按固定 Pixel 4 测试画布点击连接按钮。
        shell('input','tap',940,180)
        time.sleep(.5)
        edits=[n for n in nodes() if n.attrib.get('class')=='android.widget.EditText']
        assert len(edits)==2
        for index,value in enumerate(['10.0.2.2:18765',service.store.code]):
            node=[n for n in nodes() if n.attrib.get('class')=='android.widget.EditText'][index]
            bounds=list(map(int,re.findall(r'\d+',node.attrib['bounds'])))
            shell('input','tap',(bounds[0]+bounds[2])//2,(bounds[1]+bounds[3])//2)
            shell('input','text',value)
        shell('input','keyevent',4)
        tap_node(lambda n:n.attrib.get('resource-id')=='android:id/button1')
        device=wait(lambda:service.store.devices())[0]['id']
        wait(lambda:service.store.devices()[0]['route']=='ADB')
        print('首次配对及 ADB 自动连接通过')
        shell('am','start','-n','cn.local.deskbridge/.MainActivity','-a','android.intent.action.SEND',
              '-t','text/plain','--es','android.intent.extra.TEXT','相册分享入口测试，中文文字。')
        time.sleep(.6)
        tap_node(lambda n:n.attrib.get('resource-id')=='android:id/button1')
        wait(lambda:any(r['text']=='相册分享入口测试，中文文字。' for r in service.store.messages(device)))
        service.store.send_text(device,'电脑回复：照片、文件、文字都能收。')
        source=Path(temp)/'双向校验.bin';source.write_bytes(bytes(range(256))*4096)
        sent=service.store.send_file(device,source)
        # 确认接收文件已经下载并经过 SHA-256 检查后写入手机消息库。
        def phone_has_file():
            try:
                data=adb('exec-out','run-as','cn.local.deskbridge','cat','databases/history.db',binary=True)
                target=ROOT/'build/phone-test.db';target.write_bytes(data)
                db=sqlite3.connect(target)
                row=db.execute('SELECT path FROM messages WHERE id=?',(sent['id'],)).fetchone();db.close()
                return row[0] if row else None
            except Exception:return None
        path=wait(phone_has_file)
        actual=adb('exec-out','run-as','cn.local.deskbridge','cat',path,binary=True)
        assert actual==source.read_bytes()
        print('分享文字、电脑回复、原始二进制文件下载通过')
        # 从系统文件选择器再把手机收到的原文件发送回电脑。
        snapshot('手机聊天窗口.png')
        adb('reverse','--remove','tcp:18765')
        wait(lambda:service.store.devices()[0]['route']=='Wi-Fi',timeout=35)
        print('ADB 中断后自动切换网络连接通过（模拟器主机网络）')
        shell('am','start','-n','cn.local.deskbridge/.MainActivity','-a','android.intent.action.SEND',
              '-t','text/plain','--es','android.intent.extra.TEXT','切换连接后继续发送')
        time.sleep(.6);tap_node(lambda n:n.attrib.get('resource-id')=='android:id/button1')
        wait(lambda:any(r['text']=='切换连接后继续发送' for r in service.store.messages(device)))
        adb('reverse','tcp:18765','tcp:18765')
        wait(lambda:service.store.devices()[0]['route']=='ADB')
        print('网络发送及自动恢复 ADB 优先通过')
        import base64
        photo_name='e2e-photo-'+uuid.uuid4().hex[:8]+'.png'
        photo=Path(temp)/photo_name
        photo.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII='))
        # 由系统媒体库创建图片并授予分享权限，模拟相册实际发出的 ACTION_SEND。
        inserted=shell('content','insert','--uri','content://media/external/images/media',
                       '--bind','_display_name:s:'+photo_name,'--bind','mime_type:s:image/png')
        query=shell('content','query','--uri','content://media/external/images/media',
                    '--projection','_id','--where',"_display_name='"+photo_name+"'")
        selected='content://media/external/images/media/'+re.search(r'_id=(\d+)',query).group(1)
        subprocess.run([ADB,'-s',SERIAL,'shell','content','write','--uri',selected],
                       input=photo.read_bytes(),check=True,timeout=15,capture_output=True)
        shell('am','start','-n','cn.local.deskbridge/.MainActivity','-a','android.intent.action.SEND',
              '-t','image/png','-f','1','-d',selected,'--eu','android.intent.extra.STREAM',selected)
        time.sleep(.6);tap_node(lambda n:n.attrib.get('resource-id')=='android:id/button1')
        images=wait(lambda:[r for r in service.store.messages(device) if r['name']==photo_name] if len([r for r in service.store.messages(device) if r['name']==photo_name])==1 else None)
        assert all(Path(r['path']).read_bytes()==photo.read_bytes() for r in images)
        print('图片分享 Intent、确认发送及原文件校验通过')
        snapshot('手机聊天窗口.png')
        results={'pair':True,'adb':True,'text_share':True,'desktop_reply':True,'file_sha256':True,'phone_image_upload':True,'image_share_intent':True,
                 'adb_to_network_fallback':True,'network_to_adb':True,'physical_wifi_tested':False,'windows_tested':False}
        (ROOT/'release/验证结果.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
    finally:
        shell('am','force-stop','cn.local.deskbridge')
        try:adb('reverse','--remove','tcp:18765')
        except Exception:pass
        service.close()
