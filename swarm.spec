# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 명세: Windows용 Swarm 앱(onefile).
# 빌드: pyinstaller swarm.spec  ->  산출물: dist/Swarm.exe
#
# frozen 상태의 swarm_ui는 아래 파일들을 sys._MEIPASS(번들 루트)에서 읽으므로
# datas로 번들 루트 '.'에 그대로 넣는다.
# webview는 swarm_win._run_app() 안에서만 import되므로 hiddenimports에 명시한다.

APP_NAME = 'Swarm'

BUNDLED_FILES = [
    'swarm.py',
    'swarm_ui.py',
    'swarm_ui.html',
    'accounts.py',
    'quota.py',
    'selfcheck.py',
]

HIDDEN_IMPORTS = [
    'swarm',
    'swarm_ui',
    'accounts',
    'quota',
    'selfcheck',
    'webview',
]

a = Analysis(
    ['swarm_win.py'],
    pathex=['.'],
    binaries=[],
    datas=[(f, '.') for f in BUNDLED_FILES],
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

# onefile: a.binaries/a.datas를 EXE에 직접 넣는다(COLLECT 없음).
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
)
