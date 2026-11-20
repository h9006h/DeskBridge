"""打包 Mac 应用或离线 Windows x64 便携目录，依赖下载缓存明确传入。"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / 'release'
BUILD = ROOT / 'build'


def windows():
    cache = BUILD / 'downloads'
    runtime_zip = cache / 'python-windows.zip'
    expected = '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38'
    if hashlib.sha256(runtime_zip.read_bytes()).hexdigest() != expected:
        raise RuntimeError('Python 3.13.17 官方运行时校验失败')
    folder = RELEASE / '随传-Windows-x64'
    folder.mkdir(parents=True, exist_ok=True)
    runtime = folder / 'runtime'
    runtime.mkdir(exist_ok=True)
    with zipfile.ZipFile(runtime_zip) as z:
        z.extractall(runtime)
    site = runtime / 'Lib/site-packages'
    site.mkdir(parents=True, exist_ok=True)
    for wheel in (cache / 'windows-wheels').glob('*.whl'):
        with zipfile.ZipFile(wheel) as z:
            z.extractall(site)
    (runtime / 'python313._pth').write_text('python313.zip\n.\nLib/site-packages\n../app\nimport site\n')
    app = folder / 'app'
    app.mkdir(exist_ok=True)
    for name in ('app.py', 'transport.py', 'rich_text.py', 'icon.svg'):
        shutil.copy2(ROOT / 'desktop' / name, app / name)
    with zipfile.ZipFile(cache / 'adb-windows.zip') as z:
        for name in ('adb.exe', 'AdbWinApi.dll', 'AdbWinUsbApi.dll', 'NOTICE.txt', 'source.properties'):
            (folder / 'platform-tools').mkdir(exist_ok=True)
            (folder / 'platform-tools' / name).write_bytes(z.read('platform-tools/' + name))
    # find_adb 会查找运行时父目录；便携包通过入口显式提供 SDK 目录。
    launcher = '@echo off\r\nset "ANDROID_HOME=%~dp0"\r\n"%~dp0runtime\\python.exe" "%~dp0app\\app.py"\r\nif errorlevel 1 pause\r\n'
    (folder / '启动随传.cmd').write_bytes(launcher.encode('utf-8'))
    (folder / '启动随传.vbs').write_text('Set shell = CreateObject("WScript.Shell")\nSet fs = CreateObject("Scripting.FileSystemObject")\nroot = fs.GetParentFolderName(WScript.ScriptFullName)\nshell.Environment("PROCESS")("ANDROID_HOME") = root\nshell.Run Chr(34) & root & "\\runtime\\pythonw.exe" & Chr(34) & " " & Chr(34) & root & "\\app\\app.py" & Chr(34), 1, False\n', encoding='utf-16')
    shutil.copy2(ROOT / '使用说明.txt', folder)
    shutil.make_archive(str(RELEASE / '随传-Windows-x64'), 'zip', RELEASE, folder.name)


def mac():
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer
    from PySide6.QtWidgets import QApplication
    application = QApplication.instance() or QApplication([])
    iconset = BUILD / 'icon.iconset'
    iconset.mkdir(parents=True, exist_ok=True)
    renderer = QSvgRenderer(str(ROOT / 'desktop/icon.svg'))
    for size in (16,32,128,256,512):
        for scale in (1,2):
            image = QImage(QSize(size*scale,size*scale), QImage.Format_ARGB32)
            image.fill(Qt.transparent)
            painter = QPainter(image); renderer.render(painter); painter.end()
            image.save(str(iconset / f'icon_{size}x{size}{"@2x" if scale==2 else ""}.png'))
    icon = BUILD / 'icon.icns'
    subprocess.run(['iconutil','-c','icns',str(iconset),'-o',str(icon)],check=True)
    sdk = Path.home() / 'Library/Android/sdk/platform-tools'
    subprocess.run([sys.executable,'-m','PyInstaller','--noconfirm','--windowed','--name','随传',
        '--distpath',str(RELEASE),'--workpath',str(BUILD/'pyinstaller'),'--specpath',str(BUILD),
        '--icon',str(icon),'--osx-bundle-identifier','cn.local.deskbridge.desktop',
        '--add-binary',str(sdk/'adb')+':platform-tools',
        '--add-data',str(sdk/'NOTICE.txt')+':platform-tools',
        '--add-data',str(ROOT/'desktop/icon.svg')+':.',str(ROOT/'desktop/app.py')],check=True)
    subprocess.run(['ditto','-c','-k','--sequesterRsrc','--keepParent',str(RELEASE/'随传.app'),str(RELEASE/'随传-macOS-Apple芯片.zip')],check=True)


if __name__ == '__main__':
    parser=argparse.ArgumentParser();parser.add_argument('target',choices=['mac','windows']);args=parser.parse_args()
    RELEASE.mkdir(exist_ok=True)
    mac() if args.target=='mac' else windows()
