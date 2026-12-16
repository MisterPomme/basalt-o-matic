# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Basalt-O-Matic (onedir mode).

The result (dist/basalt-o-matic/) is then packaged into an AppImage
by build-appimage.sh.
"""

block_cipher = None

# Embedded icons (tray + logo) : copied into _internal/icons/
datas = [("icons", "icons")]

# huggingface_hub is imported lazily (downloader.py) : it must be declared
# explicitly. NO collect_submodules : it would pull in the optional
# integrations (cli, webhooks, inference/_mcp…) and their heavy dependencies
# (matplotlib, pydantic…).
hiddenimports = ["huggingface_hub"]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter", "unittest", "pytest",
        # optional / third-party dependencies of huggingface_hub, not used
        # by Basalt-O-Matic (pydantic has an internal fallback, cf.
        # huggingface_hub/utils/_runtime.py) :
        "matplotlib", "numpy", "contourpy", "scipy", "pandas", "PIL",
        "pydantic", "pydantic_core", "cryptography", "gi", "glib", "gtk",
        "fastai", "gradio", "torch", "mcp", "duckdb", "soundfile",
        "jinja2", "itsdangerous", "authlib", "fastapi", "jedi", "IPython",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="basalt-o-matic",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="basalt-o-matic",
)
