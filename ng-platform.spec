# -*- mode: python ; coding: utf-8 -*-
# NG-AI-Platform 桌面版打包配置（PyInstaller，mac + Windows 通用）
#
# 用法:
#   mac:     .venv/bin/pyinstaller ng-platform.spec --noconfirm
#   Windows: .venv\Scripts\pyinstaller ng-platform.spec --noconfirm
#
# 产物:
#   mac:     dist/NG-AI-Platform.app
#   Windows: dist/NG-AI-Platform.exe
#
# 注意: 打包必须在目标平台本身进行（PyInstaller 不支持跨平台）。

import json
import os
import platform
import re
import sys
from pathlib import Path

# ---- 平台判断 ----
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"

ROOT = Path(SPECPATH)

# 资源根（相对 __file__ 解析）：入口在 _MEIPASS 下，templates.json 等在 app/agents/
# 打包时按项目原结构打进去，运行时代码用 Path(__file__).parent 解析到 _MEIPASS 内。

# 税务知识库走**独立补丁**（案例库/法规库各一个，与安装包并列挂官网），
# 安装包里**不再内嵌内容包**——加法规只需发新补丁，安装包不动。
# 但**试用密钥要内嵌**（体积 32 字节）：没有它，未激活的客户解不开补丁。
_TAX_KEY = ROOT / "data" / "trial_pack.key"
_ALLOW_NO_TAX = os.environ.get("NG_ALLOW_NO_TAX_PACK") == "1"

_datas = [
    # 前端 dist（后端托管，含 index.html + assets）
    (str(ROOT / "frontend" / "dist"), "frontend/dist"),
    # 后端数据文件
    (str(ROOT / "app" / "agents" / "templates.json"), "app/agents"),
    # 迁移与 schema（JSONL 模式不跑，但保留完整性）
    (str(ROOT / "migrations"), "migrations"),
    (str(ROOT / "schema.sql"), "."),
]

# 缺文件就**报错**，别悄悄打出一个没有税务库的包（换机器/CI 重建时最容易踩）
if not _TAX_KEY.is_file() and not _ALLOW_NO_TAX:
    raise SystemExit(
        "[spec] ✗ 缺少 data/trial_pack.key（内置试用密钥）。\n"
        "       生成：cp ~/.secrets/ng-license/pack.key data/trial_pack.key\n"
        "       确要打不含税务版的包：NG_ALLOW_NO_TAX_PACK=1 pyinstaller ..."
    )
if _TAX_KEY.is_file():
    _datas.append((str(_TAX_KEY), "."))

# 私人收款码（税务版收费模式：扫码转账 → 人工签发授权串）。
# 属于发行方个人信息，随安装包走、**不进内容热更**（不放进 ui/）。
_PAY_QR = ROOT / "data" / "pay_qr.png"
if _PAY_QR.is_file():
    _datas.append((str(_PAY_QR), "."))
else:
    # 纯 ASCII：Windows CI 默认 stdout 是 cp1252，中文/符号会 UnicodeEncodeError
    print("[spec] WARNING: missing data/pay_qr.png - payment panel will show QR not configured")

# shell.json —— 外壳能力标记（代码补丁的兼容闸门）。
# 从 ng_boot 读 PAYLOAD_API、从 app/version.py 读版本，保证与代码同源、不手工维护。
_ngboot_src = (ROOT / "ng_boot.py").read_text(encoding="utf-8")
_payload_api = int(re.search(r"PAYLOAD_API\s*=\s*(\d+)", _ngboot_src).group(1))
_app_ver = re.search(r'VERSION\s*=\s*"([^"]+)"',
                     (ROOT / "app" / "version.py").read_text(encoding="utf-8")).group(1)
_shell_json = ROOT / ".build" / "shell.json"
_shell_json.parent.mkdir(parents=True, exist_ok=True)
_shell_json.write_text(json.dumps({"shell_version": _app_ver, "payload_api": _payload_api}),
                       encoding="utf-8")
_datas.append((str(_shell_json), "."))


a = Analysis(
    [str(ROOT / "scripts" / "desktop_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=_datas,
    hiddenimports=[
        # FastAPI/uvicorn 全家（字符串 import 抓不到的）
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
        # app 包（uvicorn.run("app.main:app") 字符串导入，PyInstaller 抓不到）
        "app.main",
        "app.domain.events",
        "app.domain.task",
        "app.security.auth",
        "app.security.permission",
        "app.security.approval_gate",
        "app.storage.event_log",
        "app.storage.projection",
        "app.storage.user_store",
        "app.services.llm",
        "app.services.requirement_parser",
        "app.services.team_matcher",
        "app.agents.builtin",
        "app.adapters.openclaw",
        "app.adapters.claude_sdk",
        "app.workers.auto_start",
        "app.workers.heartbeat",
        "app.workers.deadline",
        "app.workers.blocker",
        "app.workers.report",
        "app.workers.transfer_escalation",
        "app.workers.auto_agent",
        # 代码补丁（懒加载 + 顶层加载器，静态分析抓不到）
        "app.services.code_update",
        "ng_boot",
        "ng_crypto",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 打包版零依赖：不需要 PostgreSQL 相关（JSONL 模式全功能）
    excludes=["psycopg", "pgvector", "sqlalchemy.dialects.postgresql"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

# Windows 用 onefile 单文件（分发最简：一个 .exe，直接压缩或上传）
# mac 保持 on-dir 的 .app（图标/签名链依赖此结构）
if IS_WIN:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="NG-AI-Platform",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        # Windows 无黑窗启动
        console=False,
        disable_windowed_traceback=False,
        icon="app/static/icon.ico" if (ROOT / "app" / "static" / "icon.ico").exists() else None,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="NG-AI-Platform",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="NG-AI-Platform",
    )
    app = BUNDLE(
        coll,
        name="NG-AI-Platform.app",
        icon="app/static/icon.icns" if (ROOT / "app" / "static" / "icon.icns").exists() else None,
        bundle_identifier="com.ngplatform.app",
    )
