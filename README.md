# Blender 序列帧合成 MOV 工具 (Sequence to MOV)

一个专为影视与 3D 动画工作流打造的 Blender 插件：在 **严格保持 Blender 逐帧图片序列渲染** 的前提下，自动或一键将序列帧合成为专业 `.mov` 视频文件（**Apple ProRes 4444 XQ / 4444 / 422 HQ / 422 / H.264 / PNG 无损**），无需再打开 After Effects (AE) 导片。

---

## 核心特性

- **安全逐帧渲染 + 自动合成 MOV**
  - 渲染动画时自动检查输出格式，若被误设为视频流（`FFMPEG / AVI`），自动切回安全的图片序列格式（`PNG / OpenEXR / TIFF / JPEG`），防止中途崩溃导致整段渲染白费。
  - 监听渲染完成事件：仅在多帧动画**完整渲染结束**（非取消、非 `F12` 单帧预览）后，后台自动将刚渲染出的序列帧合成为 `.mov`。
- **已有序列帧文件夹一键转 MOV（替代 AE）**
  - 支持 `PNG / EXR / JPG / TIF / TGA / BMP / WEBP`，自动识别起始帧（如 `0000`、`0001`、`1001`）、补零位数以及连续/跳帧序列。
  - 支持 Windows 中文路径，后台多线程运行不卡死 Blender 界面，带实时进度显示与一键定位输出文件。
- **内置 6 种常用 MOV 专业编码预设（Rec.709 精准色彩标记，兼容 AE / PR / 达芬奇 / 剪映）**

| 编码预设 | 色彩采样 / 位深 | 支持 Alpha 透明通道 | 适用场景 |
| :--- | :---: | :---: | :--- |
| **Apple ProRes 4444 XQ** | 4:4:4 · 12-bit 级 (`ap4x`) | ✅ 可选 | 最高画质母版，与 AE 导出标准一致 |
| **Apple ProRes 4444** | 4:4:4 · 10-bit (`ap4h`) | ✅ 可选 | 专业后期合成，体积更均衡 |
| **Apple ProRes 422 HQ** | 4:2:2 · 10-bit (`apch`) | ❌ | 影视剪辑标准高质量 |
| **Apple ProRes 422** | 4:2:2 · 10-bit (`apcn`) | ❌ | 轻量专业剪辑 |
| **H.264 高清预览 (.mov)** | 4:2:0 · CRF 16 | ❌ | 体积小、画质清晰，适合微信/客户审片 |
| **PNG 无损 (.mov)** | RGB / RGBA 无损 | ✅ 可选 | 逐帧无损封装 |

---

## 快速安装（推荐：零依赖离线包）

适用于 **Blender 4.0 ~ 5.x（Windows 64 位）**，安装包内已自带便携版 `ffmpeg.exe`，无需安装 Python、FFmpeg 或 AE。

1. 前往本仓库右侧的 **[Releases](https://github.com/qcqing/blender-seq-to-mov/releases)** 页面，下载最新版的 **`seq_to_mov_v1.0.0.zip`**。
2. 打开 Blender，进入 **`编辑 (Edit)` → `偏好设置 (Preferences)` → `插件 (Add-ons)`**。
3. 点击右上角 **`∨`** → **`从磁盘安装... (Install from Disk...)`**，选中下载好的 `seq_to_mov_v1.0.0.zip`（或直接把 `.zip` 拖进 Blender 窗口）。
4. 勾选启用 **`渲染: 序列帧合成 MOV 工具 (Sequence to MOV)`**，并保存用户偏好设置即可。

> **macOS / Linux 用户**：同样可安装该插件，在插件偏好设置中填写本机 `ffmpeg` 路径（或通过 `brew install ffmpeg` / `apt install ffmpeg` 安装后自动识别）即可使用。

---

## 使用入口

安装启用后，可在以下两处直接使用：

1. **3D 视图右侧 N 面板 → `序列转MOV` 标签页**（推荐，随手选择任意历史序列帧文件夹一键合成）
2. **右侧属性面板 → `输出属性（打印机图标）` → 最下方 `序列帧合成 MOV` 面板**（配合动画渲染设置使用）

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。离线安装包中附带的 FFmpeg 静态二进制遵循 FFmpeg 官方 GPLv3 许可。
