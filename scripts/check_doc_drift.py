#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_doc_drift.py —— CLAUDE.md 的 DOC-STATE 与 sdkconfig 一致性校验

为什么需要：
    `CLAUDE.md` 顶部有一行 `<!-- DOC-STATE: CHIP=... -->`，它声明"这些值来自源码"。
    但此前**没有任何脚本校验它** ⇒ 代码改了、这行不动，会静默过期（与 em 的 R2 同类）。

本版只做能可靠自动判定的部分，其余明确标"未校验"，不假装：

    CHIP        DOC-STATE 的 `ESP32-S3(N16R8)` ↔ sdkconfig `CONFIG_IDF_TARGET="esp32s3"`（归一化后比对）
    FLASH       仅报告 sdkconfig 实际值；DOC-STATE 未记录 ⇒ WARN（不 FAIL，加字段是文档决策）
    PSRAM       同上（`CONFIG_SPIRAM` + `CONFIG_SPIRAM_MODE_OCT`）
    DOC-PINS    CLAUDE.md 的 `<!-- DOC-PINS: ... -->` ↔ 从站源码（驱动里的 hi2cN + pin_config.h 宏）
                覆盖 OLED / MPU6050 / SHT30 三条 I2C 的总线与引脚（SHT 只校验总线，其引脚写死在 sht30.c）
                真值目录默认 `../SoundDog/firmware/soundDog`，可用环境变量 `SOUNDDOG_DIR` 覆盖；
                目录不存在 ⇒ SKIP（不 FAIL，避免他人 clone 本仓后误报）
    其余字段    RTOS / BUILD / TASKS / HSE / MIN_STACK —— 本版**不校验**，显式列出避免误解为已覆盖

用法：
    python scripts/check_doc_drift.py           # 报告，恒返回 0
    python scripts/check_doc_drift.py --fail    # CHIP 或 DOC-PINS 不一致时返回 1（供 pre-commit）
"""
from __future__ import annotations

import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOC = os.path.join(ROOT, 'CLAUDE.md')
SDK = os.path.join(ROOT, 'sdkconfig')

# 从站源码（引脚/总线的真值所在）。可用环境变量 SOUNDDOG_DIR 覆盖。
SOUNDDOG = os.environ.get('SOUNDDOG_DIR') or os.path.join(
    os.path.dirname(ROOT), 'SoundDog', 'firmware', 'soundDog')

# 设备 → (驱动文件, 是否可由 pin_config.h 推导引脚)
DRIVERS = {
    'OLED': ('BSP/oled_drv.c', True),
    'MPU': ('BSP/mpu6050.c', True),
    'SHT': ('BSP/sht30.c', False),   # 引脚在 sht30.c 内写死，只校验总线
}
PIN_PREFIX = {'OLED': 'OLED_I2C', 'MPU': 'MPU_I2C'}

# ---- 第②层：file::symbol 引用有效性 ----
SKIP_DIRS = {'.git', 'build', 'node_modules', '__pycache__', '.workbuddy', 'data'}
# ⚠️ 索引**必须包含** managed_components / .reference / Middlewares：
#    文档引用的库实现（mbc_serial_master.c 等）就在那里，排除它们会导致"找不到源文件"误报。
CODE_EXT = ('.c', '.h', '.py', '.sh')
REF_RE = re.compile(r'([A-Za-z0-9_\-]+\.(?:c|h|py|sh))::([A-Za-z_]\w*)')
LEGACY_RE = re.compile(r'[A-Za-z0-9_\-]+\.(?:c|h|py|sh):\d+')
MEM_DIR = os.path.join(ROOT, '.workbuddy', 'memory')


def read(p):
    with open(p, encoding='utf-8', errors='replace') as f:
        return f.read()


def norm_chip(s: str) -> str:
    """把 ESP32-S3 / esp32s3 / ESP32S3(N16R8) 统一成 esp32s3。"""
    s = s.lower()
    m = re.search(r'esp32-?s3|esp32-?s2|esp32-?c3|esp32-?c6|esp32', s)
    return m.group(0).replace('-', '') if m else s.strip()


def sdk_get(text: str, key: str):
    m = re.search(rf'^{re.escape(key)}=(.*)$', text, re.M)
    if not m:
        return None
    return m.group(1).strip().strip('"')


def _macro(text: str, name: str):
    m = re.search(rf'#define\s+{name}\s+(\S+)', text)
    return m.group(1) if m else None


def _port_pin(cfg: str, prefix: str):
    """由 pin_config.h 的端口/引脚宏推出 'PB6,PB7' 形式；推不出返回 None。"""
    def one(port, pin):
        a, b = _macro(cfg, port), _macro(cfg, pin)
        if not a or not b:
            return None
        if not (a.startswith('GPIO') and b.startswith('GPIO_PIN_')):
            return None
        return f'P{a[4]}{b.rsplit("_", 1)[1]}'
    s = one(prefix + '_SCL_PORT', prefix + '_SCL_PIN')
    d = one(prefix + '_SDA_PORT', prefix + '_SDA_PIN')
    return f'{s},{d}' if s and d else None


def check_pins(doc: str):
    """DOC-PINS 声明 ↔ 从站源码（驱动句柄 hi2cN + pin_config.h 宏）。"""
    problems, warns = [], []
    m = re.search(r'<!--\s*DOC-PINS:(.*?)-->', doc, re.S)
    if not m:
        return problems, ['CLAUDE.md 无 DOC-PINS 行（引脚未纳入校验）']
    if not os.path.isdir(SOUNDDOG):
        return problems, [f'未找到从站源码 {SOUNDDOG}（引脚校验跳过）']

    declared = {}
    for part in m.group(1).split('|'):
        mm = re.match(r'\s*(\w+)\s*=\s*(I2C\d)\s*:\s*([\w,]+)\s*', part)
        if mm:
            declared[mm.group(1)] = (mm.group(2), mm.group(3).replace(' ', ''))

    cfg_path = os.path.join(SOUNDDOG, 'Inc', 'pin_config.h')
    cfg = read(cfg_path) if os.path.exists(cfg_path) else ''

    print('[DOC-PINS]（CLAUDE.md 声明 ↔ 从站源码）')
    for dev, (decl_bus, decl_pins) in declared.items():
        rel, can_pin = DRIVERS.get(dev, (None, False))
        src_path = os.path.join(SOUNDDOG, rel) if rel else None
        if not src_path or not os.path.exists(src_path):
            warns.append(f'{dev}: 缺驱动 {rel}，跳过')
            continue
        hits = sorted(set(re.findall(r'hi2c(\d)', read(src_path))))
        if len(hits) == 1:
            src_bus = 'I2C' + hits[0]
            ok = (src_bus == decl_bus)
            print(f'   {dev:4s} 总线 doc={decl_bus} src={src_bus} {"✅" if ok else "❌"}')
            if not ok:
                problems.append(f'{dev} 总线不一致: CLAUDE.md={decl_bus} ／ {rel} 实际 {src_bus}')
        else:
            warns.append(f'{dev}: {rel} 中 hi2cN 命中 {hits}，无法唯一判定')

        if can_pin:
            src_pins = _port_pin(cfg, PIN_PREFIX.get(dev, ''))
            if src_pins:
                ok = (src_pins == decl_pins)
                print(f'   {dev:4s} 引脚 doc={decl_pins} src={src_pins} {"✅" if ok else "❌"}')
                if not ok:
                    problems.append(f'{dev} 引脚不一致: CLAUDE.md={decl_pins} ／ pin_config.h 推导={src_pins}')
            else:
                warns.append(f'{dev}: pin_config.h 推不出引脚，仅校验总线')
    return problems, warns


def _index_code_files():
    """basename → [绝对路径]；只索引代码/脚本，跳过库与产物目录。"""
    idx = {}
    for base in (ROOT, SOUNDDOG):
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                if fn.endswith(CODE_EXT):
                    idx.setdefault(fn, []).append(os.path.join(dirpath, fn))
    return idx


def _scan_refs(paths):
    """返回 [(来源, 文件, 符号, 行号)]。"""
    out = []
    for p in paths:
        if not os.path.exists(p):
            continue
        for i, line in enumerate(read(p).splitlines(), 1):
            for fn, sym in REF_RE.findall(line):
                out.append((os.path.relpath(p, ROOT), fn, sym, i))
    return out


def _doc_targets():
    """需要 FAIL 的文档：CLAUDE.md + docs/**.md（当前权威文件）。"""
    t = [DOC]
    d = os.path.join(ROOT, 'docs')
    for dirpath, dirnames, filenames in os.walk(d):
        dirnames[:] = [x for x in dirnames if x not in SKIP_DIRS]
        t += [os.path.join(dirpath, f) for f in filenames if f.endswith('.md')]
    return t


def _mem_targets():
    """历史日记：只 WARN 不 FAIL（允许过期）。"""
    if not os.path.isdir(MEM_DIR):
        return []
    return [os.path.join(MEM_DIR, f) for f in sorted(os.listdir(MEM_DIR)) if f.endswith('.md')]


def check_refs():
    """第②层：文档里的 file::symbol 是否还能在源码中找到该符号。"""
    problems, warns = [], []
    idx = _index_code_files()

    def verify(refs, blocking):
        bad = []
        for src, fn, sym, ln in refs:
            cands = idx.get(fn, [])
            if not cands:
                bad.append(f'{src}:{ln} → 找不到源文件 {fn}')
                continue
            hit = any(re.search(rf'\b{re.escape(sym)}\b', read(c)) for c in cands)
            if not hit:
                bad.append(f'{src}:{ln} → {fn} 中无符号 {sym}')
        for b in bad:
            (problems if blocking else warns).append(b)
        return bad

    cur = _scan_refs(_doc_targets())
    old = _scan_refs(_mem_targets())
    bad_cur = verify(cur, True)
    verify(old, False)

    legacy = 0
    for p in _doc_targets():
        if os.path.exists(p):
            legacy += len(LEGACY_RE.findall(read(p)))

    print('[REFS]（第②层 file::symbol 引用有效性）')
    print(f'   当前文档 file::symbol 引用: {len(cur)} 处，失效 {len(bad_cur)} 处')
    print(f'   历史日记引用（仅提醒）   : {len(old)} 处')
    if legacy:
        warns.append(f'仍有 {legacy} 处 file:行号 旧式引用（行号会漂，建议改 file::symbol）')
    return problems, warns


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--fail', action='store_true')
    args = ap.parse_args()

    for p in (DOC, SDK):
        if not os.path.exists(p):
            print(f'[SKIP] 缺文件: {os.path.basename(p)}（无法校验）')
            return 0

    doc = read(DOC)
    m = re.search(r'<!--\s*DOC-STATE:(.*?)-->', doc, re.S)
    if not m:
        print('[SKIP] CLAUDE.md 无 DOC-STATE 行')
        return 0
    state = ' '.join(m.group(1).split())

    def field(k):
        mm = re.search(rf'(?:^|[,\s]){re.escape(k)}=([^,]*)', state)
        return mm.group(1).strip() if mm else None

    sdk = read(SDK)
    problems, warns = [], []

    # ---- CHIP ----
    doc_chip = field('CHIP')
    sdk_chip = sdk_get(sdk, 'CONFIG_IDF_TARGET')
    print('[CHIP]')
    print(f'   DOC-STATE : {doc_chip}')
    print(f'   sdkconfig : {sdk_chip}')
    if doc_chip and sdk_chip:
        a, b = norm_chip(doc_chip), norm_chip(sdk_chip)
        ok = (a == b)
        print(f'   归一化    : {a} vs {b}  →  {"✅ 一致" if ok else "❌ 不一致"}')
        if not ok:
            problems.append(f'CHIP 不一致: DOC-STATE={doc_chip} / sdkconfig={sdk_chip}')
    else:
        warns.append('CHIP 缺任一侧，跳过')

    # ---- FLASH / PSRAM（只报告，不 FAIL）----
    print('[FLASH / PSRAM]（DOC-STATE 未记录 ⇒ 仅提示）')
    flash = sdk_get(sdk, 'CONFIG_ESPTOOLPY_FLASHSIZE')
    spiram = sdk_get(sdk, 'CONFIG_SPIRAM')
    mode = sdk_get(sdk, 'CONFIG_SPIRAM_MODE_OCT')
    print(f'   sdkconfig : FLASH={flash}  SPIRAM={spiram}  OCT={mode}')
    print(f'   DOC-STATE : FLASH={field("FLASH")}  PSRAM={field("PSRAM")}')
    if field('FLASH') is None or field('PSRAM') is None:
        warns.append(f'DOC-STATE 未记录 FLASH/PSRAM（实际 FLASH={flash}, PSRAM={spiram}/OCT={mode}）—— 建议补充')

    # ---- 其余字段：显式声明未校验 ----
    print('[其他字段] 本版不校验（避免误以为已覆盖）')
    for k in ('RTOS', 'BUILD', 'TASKS', 'HSE', 'MIN_STACK'):
        print(f'   {k:10s} = {field(k)}')

    # ---- DOC-PINS：从站三条 I2C 的总线/引脚 ----
    p2, w2 = check_pins(doc)
    problems += p2
    warns += w2

    # ---- 第②层：file::symbol 引用有效性 ----
    p3, w3 = check_refs()
    problems += p3
    warns += w3

    print()
    for w in warns:
        print(f'  ⚠️  {w}')
    for p in problems:
        print(f'  ❌  {p}')
    if problems:
        print(f'===== {len(problems)} 项不一致 =====')
        return 1 if args.fail else 0
    print('===== ✅ CHIP 一致（其余字段未纳入自动校验）=====')
    return 0


if __name__ == '__main__':
    sys.exit(main())
