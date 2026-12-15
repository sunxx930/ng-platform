#!/usr/bin/env python3
"""往 PyInstaller onefile exe 的 CArchive 追加 DATA 条目。

为什么需要：CI（公开仓库）打 Windows 包时不带不入库的 data/trial_pack.key 与
data/pay_qr.png（spec 里用 NG_ALLOW_NO_TAX_PACK=1 跳过）。发行方拿到 CI 产出的
裸 exe 后，用本脚本在**本机**把这两个文件塞进 exe，效果与 spec 的 datas 一致
（运行时由 bootloader 解压到 _MEIPASS 根目录，`license._trial_key()` 与
`billing.qr_path()` 都能按原逻辑找到）。

做法：bootloader 前缀与既有条目的数据/TOC 字节全部原样保留，只在 TOC 之前
追加新条目的数据块，再把新条目的 TOC 项接在原 TOC 后面，改写文件末尾的 cookie。
（PyInstaller 的 CArchive 解析完全由 TOC + cookie 驱动，条目顺序无关。）

用法:
  .venv/bin/python scripts/inject_exe_data.py \\
      --exe dist-win/NG-AI-Platform.exe \\
      --add trial_pack.key=data/trial_pack.key \\
      --add pay_qr.png=data/pay_qr.png \\
      --out dist-win/NG-AI-Platform.exe
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import zlib
from pathlib import Path

_MAGIC = b'MEI\014\013\012\013\016'
_COOKIE_FMT = '!8sIIII64s'
_COOKIE_LEN = struct.calcsize(_COOKIE_FMT)
_TOC_FMT = '!IIIIBc'
_TOC_LEN = struct.calcsize(_TOC_FMT)


def _toc_entry(name: str, offset: int, clen: int, ulen: int, compress: bool,
               typecode: str) -> bytes:
    nb = name.encode('utf-8')
    name_length = len(nb) + 1
    entry_length = _TOC_LEN + name_length
    if entry_length % 16:
        name_length += 16 - (entry_length % 16)
    return struct.pack(
        _TOC_FMT + f'{name_length}s',
        _TOC_LEN + name_length, offset, clen, ulen, int(compress),
        typecode.encode('ascii'), nb,
    )


def _parse_toc(data: bytes) -> list[tuple]:
    out = []
    cur = 0
    while cur < len(data):
        elen, off, clen, ulen, comp, tc = struct.unpack(
            _TOC_FMT, data[cur:cur + _TOC_LEN])
        nb = data[cur + _TOC_LEN:cur + elen].rstrip(b'\0')
        out.append((nb.decode('utf-8'), off, clen, ulen, comp, tc.decode('ascii')))
        cur += elen
    return out


def inject(exe_path: Path, adds: list[tuple[str, Path]], out_path: Path) -> None:
    blob = exe_path.read_bytes()
    if len(blob) < _COOKIE_LEN:
        raise SystemExit('exe 太小，不是 PyInstaller 归档')
    cookie_off = len(blob) - _COOKIE_LEN
    (magic, archive_len, toc_off, toc_len, pyvers, pylib) = struct.unpack(
        _COOKIE_FMT, blob[cookie_off:])
    if magic != _MAGIC:
        raise SystemExit('末尾没有 PyInstaller cookie（不是 onefile exe？）')
    archive_start = len(blob) - archive_len
    if archive_start < 0:
        raise SystemExit('cookie 里的 archive_length 不合法')
    raw = blob[archive_start:archive_start + archive_len]
    old_data = raw[:toc_off]
    old_toc_bytes = raw[toc_off:toc_off + toc_len]
    existing = {e[0] for e in _parse_toc(old_toc_bytes)}

    data = bytearray(old_data)
    toc_bytes = bytearray(old_toc_bytes)
    for name, src in adds:
        name = name.replace('/', '\\')
        if name in existing:
            raise SystemExit(f'归档里已有同名条目: {name}')
        payload = src.read_bytes()
        comp = zlib.compress(payload, 9)
        off = len(data)
        data += comp
        toc_bytes += _toc_entry(name, off, len(comp), len(payload), True, 'x')
        print(f'  + {name}: {len(payload)} 字节（压缩后 {len(comp)}）')
        existing.add(name)

    new_toc_off = len(data)
    new_toc_len = len(toc_bytes)
    new_raw = bytes(data) + bytes(toc_bytes)
    cookie = struct.pack(
        _COOKIE_FMT, _MAGIC, len(new_raw) + _COOKIE_LEN, new_toc_off,
        new_toc_len, pyvers, pylib)
    out_blob = blob[:archive_start] + new_raw + cookie
    out_path.write_bytes(out_blob)
    print(f'  ✓ {out_path}  {len(blob)} → {len(out_blob)} 字节')


def verify(before: Path, after: Path, adds: list[tuple[str, Path]]) -> None:
    """用 PyInstaller 自己的 reader 校验：老条目解出内容一致 + 新条目可读。"""
    from PyInstaller.archive.readers import CArchiveReader

    r0 = CArchiveReader(str(before))
    r1 = CArchiveReader(str(after))
    if set(r0.toc) - set(r1.toc):
        raise SystemExit('校验失败：有老条目丢失')
    for name in r0.toc:
        h0 = hashlib.sha256(r0.extract(name)).hexdigest()
        h1 = hashlib.sha256(r1.extract(name)).hexdigest()
        if h0 != h1:
            raise SystemExit(f'校验失败：老条目内容变了 {name}')
    if r0.options != r1.options:
        raise SystemExit('校验失败：OPTIONS 变了')
    for name, src in adds:
        key = name.replace('/', '\\')
        if r1.toc.get(key) is None:
            raise SystemExit(f'校验失败：新条目不在 TOC 里 {key}')
        if r1.extract(key) != src.read_bytes():
            raise SystemExit(f'校验失败：新条目内容不一致 {key}')
    print(f'  ✓ 校验通过：{len(r0.toc)} 个老条目逐一比对一致 + {len(adds)} 个新条目')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--exe', required=True)
    ap.add_argument('--add', action='append', default=[],
                    metavar='NAME=PATH', help='归档内名字=本地文件（可多次）')
    ap.add_argument('--out', required=True)
    a = ap.parse_args()

    adds: list[tuple[str, Path]] = []
    for spec in a.add:
        if '=' not in spec:
            raise SystemExit(f'--add 格式应为 NAME=PATH: {spec}')
        name, p = spec.split('=', 1)
        path = Path(p)
        if not path.is_file():
            raise SystemExit(f'找不到文件: {path}')
        adds.append((name, path))
    if not adds:
        raise SystemExit('至少要有一个 --add')
    exe = Path(a.exe)
    out = Path(a.out)
    tmp = out.with_suffix(out.suffix + '.injecting')
    inject(exe, adds, tmp)
    verify(exe, tmp, adds)
    os.replace(tmp, out)
    print(f'  ✓ 完成: {out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
