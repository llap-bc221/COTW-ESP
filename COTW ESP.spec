# -*- mode: python ; coding: utf-8 -*-

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('cotw/species_hash_names.tsv', 'cotw'),
        ('cotw/fur_variants.tsv', 'cotw'),
        ('cotw/scoring_ranges.tsv', 'cotw'),
        ('cotw/assets/markers', 'cotw/assets/markers'),
        ('cotw/_legacy/antler_data.pyc', 'cotw/_legacy'),
        ('cotw/_legacy/antler_database.pyc', 'cotw/_legacy'),
        ('cotw/_legacy/antler_score_table.pyc', 'cotw/_legacy'),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='COTW-ESP 实时雷达 2.5fix',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
