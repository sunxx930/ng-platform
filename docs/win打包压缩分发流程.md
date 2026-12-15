# NG-AI-Platform Windows 打包 + 压缩分发流程（单文件版）

> Windows 版 = **onefile 单文件 exe**，分发最简。
> 打包必须在 **Windows 本机**执行（PyInstaller 不跨平台）。Windows 版不做代码签名（无该要求）。

## 方案 A：一键出包（推荐，拿去任何 Windows 电脑即可）
1. **装 Python 3.12**（最省事）：
   ```
   winget install Python.Python.3.12
   ```
   （没 winget 就 python.org 下 3.12，勾 **Add to PATH**）
2. **解压** `NG-AI-Platform-win构建包.zip`（桌面这份已含一键脚本）
3. **双击 `build_and_zip.cmd`** → 自动装依赖 → PyInstaller 出单文件 exe → 自动压成 **`NG-AI-Platform-win.zip`**（解压目录下）

产物直接拿去分发。

## 方案 B：分步（要手动压 zip 时）

1. **打包**：把项目拷到 Windows，双击 `scripts/build_windows.bat`
   → 自动装依赖 + 跑 `pyinstaller ng-platform.spec --noconfirm`
   → 产物就一个：**`dist\NG-AI-Platform.exe`**

   > 只在你改了**前端源码**时，先跑 `cd frontend && npm install && npm run build` 刷新 dist 再打包。

2. **验证**：双击 `dist\NG-AI-Platform.exe` → 浏览器自动开 `http://127.0.0.1:8001`。

3. **压缩/分发**（可选）：
   - 右键 `NG-AI-Platform.exe` → 发送到 → 压缩(zipped)文件夹；或 PowerShell `Compress-Archive -Path dist\NG-AI-Platform.exe -DestinationPath dist\NG-AI-Platform-win.zip`
   - 直接传 exe 也行，看下载平台是否允许 exe
   - 上传官网/网盘；用户解压后双击 exe 即可

## 用户侧
- 解压 → 双击 `NG-AI-Platform.exe`，无命令行门槛
- Windows 弹 SmartScreen →「更多信息 → 仍要运行」（未签名，正常）
- 个别杀软误报 → 加白名单

## 方案 C：GitHub Actions 出包（发行方本机无 Windows 时，仓库公开免费）
1. 仓库 Actions → **build-windows** → Run workflow（或 `gh workflow run build-windows.yml`）。
   CI 用 `NG_ALLOW_NO_TAX_PACK=1` 打**裸 exe**（试用密钥 `data/trial_pack.key`、
   收款码 `data/pay_qr.png` 不入库，不放 CI）；会自动校验依赖已打进 exe 并做启动冒烟。
2. 下载产物 `NG-AI-Platform-win`（`NG-AI-Platform-win.zip` 内是裸 exe）。
3. **本机后注入**两个内置文件（等效 spec 的 datas，运行时会解压到 `_MEIPASS` 根）：
   ```
   unzip NG-AI-Platform-win.zip -d /tmp/winbuild
   .venv/bin/python scripts/inject_exe_data.py \
     --exe /tmp/winbuild/NG-AI-Platform.exe \
     --add trial_pack.key=data/trial_pack.key \
     --add pay_qr.png=data/pay_qr.png \
     --out /tmp/winbuild/NG-AI-Platform.exe
   ```
   脚本会用 PyInstaller 自己的 archive reader 逐条校验老条目未变、新条目可读。
4. 重新压缩为 `NG-AI-Platform-win.zip`（zip 内只放 `NG-AI-Platform.exe`）上传 OSS/Release。

## 注意
- exe 图标：`app/static/icon.ico` 存在即自动用（现已是正式 logo 白底青鲸版）
- **无黑窗口**（spec Windows 分支 `console=False`，已改）；调试要打印时临时改回 `True` 重打即可
- onefile 特性：单文件启动时会自解压到临时目录（首启稍慢 1–2 秒），换取分发简单；杀软对单文件偶有更敏感，误报加白名单即可
