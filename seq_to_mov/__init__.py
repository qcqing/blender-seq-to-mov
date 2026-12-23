# -*- coding: utf-8 -*-
bl_info = {
    "name": "序列帧合成 MOV 工具 (Sequence to MOV)",
    "author": "Antigravity",
    "version": (1, 0, 0),
    "blender": (4, 0, 0),
    "location": "属性面板 > 输出属性 > 序列帧合成 MOV | 3D 视图侧边栏(N) > 序列转MOV",
    "description": "保持 Blender 逐帧渲染序列图，并在渲染完成后或手动指定文件夹一键合成专业 MOV 视频（ProRes 4444 XQ / 4444 / 422 HQ / H.264 / PNG），无需打开 AE",
    "doc_url": "https://github.com/qcqing/blender-seq-to-mov",
    "tracker_url": "https://github.com/qcqing/blender-seq-to-mov/issues",
    "category": "Render",
}

import os
import re
import sys
import time
import shutil
import tempfile
import threading
import subprocess
from collections import defaultdict

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    StringProperty,
)
from bpy.app.handlers import persistent


SUPPORTED_EXTS = {".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff", ".tga", ".bmp", ".webp"}
SEQ_REGEX = re.compile(r"^(.*?)(\d+)(\.[^.]+)$", re.IGNORECASE)

# 全局后台转码任务状态（线程安全由简单原子替换/锁保护）
_JOB_LOCK = threading.Lock()
_JOB = {
    "running": False,
    "process": None,
    "cancel_requested": False,
    "progress": 0.0,
    "current_frame": 0,
    "total_frames": 0,
    "status": "空闲",
    "output_path": "",
    "error": "",
    "start_time": 0.0,
    "elapsed": 0.0,
    "temp_files": [],
    "done_notify": False,
}

# 渲染生命周期跟踪（确保只在真正完成多帧逐帧渲染后触发自动合成）
_RENDER_STATE = {
    "active": False,
    "cancelled": False,
    "force_auto": False,
    "written_files": [],
}


# ---------------------------------------------------------------------------
# 工具函数：FFmpeg 查找、序列帧扫描、命令行构建
# ---------------------------------------------------------------------------

def get_addon_prefs():
    addon = bpy.context.preferences.addons.get(__package__)
    if addon:
        return addon.preferences
    return None


def find_ffmpeg_exe():
    """按优先级查找 FFmpeg：1) 用户自定义路径 -> 2) 插件内置 bin/ffmpeg.exe -> 3) 系统 PATH"""
    prefs = get_addon_prefs()
    if prefs and prefs.custom_ffmpeg_path:
        custom = bpy.path.abspath(prefs.custom_ffmpeg_path)
        if os.path.isfile(custom):
            return custom

    addon_dir = os.path.dirname(os.path.realpath(__file__))
    bundled = os.path.join(addon_dir, "bin", "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if os.path.isfile(bundled):
        return bundled

    in_path = shutil.which("ffmpeg")
    if in_path:
        return in_path

    return ""


def scan_image_sequence(folder_path, preferred_prefix=None, preferred_ext=None):
    """
    扫描文件夹中的图片序列，自动按 (前缀, 扩展名) 分组并返回帧数最多的主序列。
    返回 dict 或 None。
    """
    folder = bpy.path.abspath(folder_path)
    if not folder or not os.path.isdir(folder):
        return None

    groups = defaultdict(list)
    for name in os.listdir(folder):
        full = os.path.join(folder, name)
        if not os.path.isfile(full):
            continue
        m = SEQ_REGEX.match(name)
        if not m:
            continue
        prefix, num_str, ext = m.group(1), m.group(2), m.group(3)
        ext_low = ext.lower()
        if ext_low not in SUPPORTED_EXTS:
            continue
        groups[(prefix, ext_low)].append((int(num_str), len(num_str), name, ext))

    if not groups:
        return None

    chosen_key = None
    if preferred_prefix is not None and preferred_ext is not None:
        key = (preferred_prefix, preferred_ext.lower())
        if key in groups:
            chosen_key = key

    if chosen_key is None:
        chosen_key = max(groups.keys(), key=lambda k: len(groups[k]))

    items = sorted(groups[chosen_key], key=lambda x: x[0])
    prefix, ext_low = chosen_key
    real_ext = items[0][3]
    frame_nums = [it[0] for it in items]
    pad_lens = {it[1] for it in items}
    start_frame = frame_nums[0]
    end_frame = frame_nums[-1]
    count = len(items)

    # 判断是否连续且补零一致（连续可直接用 %0Nd，不连续自动用 concat）
    expected = list(range(start_frame, start_frame + count))
    is_contiguous = (frame_nums == expected) and (len(pad_lens) == 1)
    pad_len = items[0][1] if len(pad_lens) == 1 else 0

    return {
        "folder": folder,
        "prefix": prefix,
        "ext": real_ext,
        "ext_low": ext_low,
        "pad_len": pad_len,
        "start_frame": start_frame,
        "end_frame": end_frame,
        "count": count,
        "is_contiguous": is_contiguous,
        "filenames": [it[2] for it in items],
    }


def resolve_output_mov_path(seq_info, settings):
    """根据用户设置计算最终输出的 .mov 文件路径"""
    folder = os.path.normpath(seq_info["folder"])
    folder_name = os.path.basename(folder) or "output"

    if settings.output_mode == "SAME_PARENT":
        out_dir = os.path.dirname(folder) or folder
    elif settings.output_mode == "INSIDE_SEQ":
        out_dir = folder
    else:
        custom_dir = bpy.path.abspath(settings.custom_output_dir)
        out_dir = custom_dir if custom_dir else (os.path.dirname(folder) or folder)

    if settings.custom_filename.strip():
        fname = settings.custom_filename.strip()
    else:
        fname = folder_name

    if not fname.lower().endswith(".mov"):
        fname += ".mov"

    return os.path.join(out_dir, fname)


def get_effective_fps(scene, settings):
    if settings.fps_mode == "SCENE":
        return float(scene.render.fps) / float(scene.render.fps_base or 1.0)
    elif settings.fps_mode == "CUSTOM":
        return max(1.0, float(settings.custom_fps))
    else:
        return float(settings.fps_mode)


def build_ffmpeg_command(ffmpeg_exe, seq_info, output_mov, fps, codec_preset, keep_alpha):
    """
    构建 FFmpeg 命令行。
    返回 (cmd_list, cwd_dir, temp_files_list)
    """
    temp_files = []
    cwd_dir = seq_info["folder"]
    is_exr = (seq_info["ext_low"] == ".exr")

    cmd = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]

    if seq_info["is_contiguous"]:
        if is_exr:
            cmd += ["-apply_trc", "iec61966_2_1"]
        cmd += [
            "-framerate", f"{fps:g}",
            "-start_number", str(seq_info["start_frame"]),
            "-i", f"{seq_info['prefix']}%0{seq_info['pad_len']}d{seq_info['ext']}",
        ]
    else:
        # 不连续序列自动生成临时 UTF-8 concat 文件
        fd, list_path = tempfile.mkstemp(prefix="seq2mov_", suffix=".txt")
        frame_dur = 1.0 / float(fps)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for fn in seq_info["filenames"]:
                abs_p = os.path.join(seq_info["folder"], fn).replace("\\", "/").replace("'", "'\\''")
                f.write(f"file '{abs_p}'\n")
                f.write(f"duration {frame_dur:.10f}\n")
            # concat demuxer 规范要求最后一行重复一次最后一帧
            last_p = os.path.join(seq_info["folder"], seq_info["filenames"][-1]).replace("\\", "/").replace("'", "'\\''")
            f.write(f"file '{last_p}'\n")
        temp_files.append(list_path)
        if is_exr:
            cmd += ["-apply_trc", "iec61966_2_1"]
        cmd += ["-f", "concat", "-safe", "0", "-i", list_path]

    # 输出帧率锁定
    cmd += ["-r", f"{fps:g}"]

    # 编码预设参数（Rec.709 精准色彩标记，避免 AE/PR/剪映发灰偏色）
    if codec_preset == "PRORES_4444_XQ":
        pix_fmt = "yuva444p10le" if keep_alpha else "yuv444p10le"
        cmd += [
            "-c:v", "prores_ks",
            "-profile:v", "5",
            "-vendor", "apl0",
            "-pix_fmt", pix_fmt,
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-timecode", "00:00:00:00",
        ]
        if keep_alpha:
            cmd += ["-alpha_bits", "16"]

    elif codec_preset == "PRORES_4444":
        pix_fmt = "yuva444p10le" if keep_alpha else "yuv444p10le"
        cmd += [
            "-c:v", "prores_ks",
            "-profile:v", "4",
            "-vendor", "apl0",
            "-pix_fmt", pix_fmt,
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-timecode", "00:00:00:00",
        ]
        if keep_alpha:
            cmd += ["-alpha_bits", "16"]

    elif codec_preset == "PRORES_422_HQ":
        cmd += [
            "-c:v", "prores_ks",
            "-profile:v", "3",
            "-vendor", "apl0",
            "-pix_fmt", "yuv422p10le",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-timecode", "00:00:00:00",
        ]

    elif codec_preset == "PRORES_422":
        cmd += [
            "-c:v", "prores_ks",
            "-profile:v", "2",
            "-vendor", "apl0",
            "-pix_fmt", "yuv422p10le",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-timecode", "00:00:00:00",
        ]

    elif codec_preset == "PNG_MOV":
        pix_fmt = "rgba" if keep_alpha else "rgb24"
        cmd += [
            "-c:v", "png",
            "-pix_fmt", pix_fmt,
            "-timecode", "00:00:00:00",
        ]

    else:  # H264_MOV
        # H.264 要求宽高为偶数
        cmd += [
            "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v", "libx264",
            "-preset", "slow",
            "-crf", "16",
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-movflags", "+faststart",
        ]

    cmd += [output_mov]
    return cmd, cwd_dir, temp_files


def _cleanup_temp_files(temp_files):
    for p in temp_files:
        try:
            if p and os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass


def _tag_redraw_all():
    wm = getattr(bpy.context, "window_manager", None)
    if not wm:
        return
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type in {"VIEW_3D", "PROPERTIES"}:
                area.tag_redraw()


def _job_ui_timer():
    with _JOB_LOCK:
        running = _JOB["running"]
        done_notify = _JOB["done_notify"]
        if running:
            _JOB["elapsed"] = time.time() - _JOB["start_time"]
        if done_notify:
            _JOB["done_notify"] = False

    _tag_redraw_all()

    if done_notify:
        # 如果用户勾选了完成后自动打开输出目录
        scene = getattr(bpy.context, "scene", None)
        if scene and hasattr(scene, "seq2mov"):
            settings = scene.seq2mov
            with _JOB_LOCK:
                out_p = _JOB["output_path"]
                err = _JOB["error"]
            if not err and out_p and os.path.isfile(out_p) and settings.open_folder_on_finish:
                reveal_in_explorer(out_p)

    return 0.15 if running else None


def _run_ffmpeg_thread(cmd, cwd_dir, total_frames, output_mov, temp_files):
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    stderr_lines = []
    try:
        os.makedirs(os.path.dirname(output_mov), exist_ok=True)
        proc = subprocess.Popen(
            cmd,
            cwd=cwd_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        with _JOB_LOCK:
            _JOB["process"] = proc

        def _drain_stderr():
            for line in proc.stderr:
                stderr_lines.append(line.strip())

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_err.start()

        for line in proc.stdout:
            line = line.strip()
            if line.startswith("frame="):
                try:
                    cur = int(line.split("=", 1)[1].strip())
                    with _JOB_LOCK:
                        _JOB["current_frame"] = cur
                        if total_frames > 0:
                            _JOB["progress"] = min(0.99, cur / float(total_frames))
                        _JOB["status"] = f"正在合成：{cur}/{total_frames} 帧 ({_JOB['progress']*100:.0f}%)"
                except ValueError:
                    pass
            elif line == "progress=end":
                with _JOB_LOCK:
                    _JOB["current_frame"] = total_frames
                    _JOB["progress"] = 1.0

        ret = proc.wait()
        t_err.join(timeout=2.0)

        with _JOB_LOCK:
            cancelled = _JOB["cancel_requested"]
            _JOB["elapsed"] = time.time() - _JOB["start_time"]
            _JOB["process"] = None
            _JOB["running"] = False
            if cancelled:
                _JOB["status"] = "已取消合成"
                _JOB["error"] = ""
            elif ret == 0 and os.path.isfile(output_mov):
                size_mb = os.path.getsize(output_mov) / (1024 * 1024)
                _JOB["progress"] = 1.0
                _JOB["status"] = f"合成完成 ({size_mb:.1f} MB, 耗时 {_JOB['elapsed']:.1f}s)"
                _JOB["error"] = ""
                _JOB["done_notify"] = True
            else:
                err_msg = " | ".join([l for l in stderr_lines if l][-3:]) or f"FFmpeg 退出码 {ret}"
                _JOB["status"] = "合成失败"
                _JOB["error"] = err_msg
                _JOB["done_notify"] = True

    except Exception as e:
        with _JOB_LOCK:
            _JOB["process"] = None
            _JOB["running"] = False
            _JOB["status"] = "合成出错"
            _JOB["error"] = str(e)
            _JOB["done_notify"] = True
    finally:
        _cleanup_temp_files(temp_files)


def start_conversion(scene, folder_path, preferred_prefix=None, preferred_ext=None, custom_output_mov=None):
    """启动后台 FFmpeg 序列帧合成 MOV 任务，返回 (ok, message)"""
    with _JOB_LOCK:
        if _JOB["running"]:
            return False, "已有合成任务正在运行，请等待完成或先取消。"

    ffmpeg_exe = find_ffmpeg_exe()
    if not ffmpeg_exe:
        return False, "未找到 FFmpeg 可执行文件，请在插件偏好设置中指定 ffmpeg.exe 路径。"

    seq_info = scan_image_sequence(folder_path, preferred_prefix, preferred_ext)
    if not seq_info:
        return False, f"在目录中未检测到有效的编号序列帧图片：{folder_path}"

    settings = scene.seq2mov
    output_mov = custom_output_mov or resolve_output_mov_path(seq_info, settings)
    fps = get_effective_fps(scene, settings)

    cmd, cwd_dir, temp_files = build_ffmpeg_command(
        ffmpeg_exe=ffmpeg_exe,
        seq_info=seq_info,
        output_mov=output_mov,
        fps=fps,
        codec_preset=settings.codec_preset,
        keep_alpha=settings.keep_alpha,
    )

    with _JOB_LOCK:
        _JOB["running"] = True
        _JOB["process"] = None
        _JOB["cancel_requested"] = False
        _JOB["progress"] = 0.0
        _JOB["current_frame"] = 0
        _JOB["total_frames"] = seq_info["count"]
        _JOB["status"] = f"准备合成：{seq_info['count']} 帧 ({fps:g} fps)..."
        _JOB["output_path"] = output_mov
        _JOB["error"] = ""
        _JOB["start_time"] = time.time()
        _JOB["elapsed"] = 0.0
        _JOB["temp_files"] = temp_files
        _JOB["done_notify"] = False

    t = threading.Thread(
        target=_run_ffmpeg_thread,
        args=(cmd, cwd_dir, seq_info["count"], output_mov, temp_files),
        daemon=True,
    )
    t.start()

    if not bpy.app.timers.is_registered(_job_ui_timer):
        bpy.app.timers.register(_job_ui_timer, first_interval=0.1)

    return True, f"已开始后台合成 {seq_info['count']} 帧 → {output_mov}"


def reveal_in_explorer(path):
    """在系统文件管理器中打开并选中文件/文件夹"""
    path = os.path.normpath(bpy.path.abspath(path))
    if os.name == "nt":
        if os.path.isfile(path):
            subprocess.Popen(["explorer", f"/select,{path}"])
        elif os.path.isdir(path):
            subprocess.Popen(["explorer", path])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        target = os.path.dirname(path) if os.path.isfile(path) else path
        subprocess.Popen(["xdg-open", target])


# ---------------------------------------------------------------------------
# 渲染生命周期钩子：保证逐帧渲染完成后自动合成 MOV
# ---------------------------------------------------------------------------

@persistent
def _on_render_init(scene, depsgraph=None):
    _RENDER_STATE["active"] = True
    _RENDER_STATE["cancelled"] = False
    _RENDER_STATE["written_files"] = []


@persistent
def _on_render_write(scene, depsgraph=None):
    if not _RENDER_STATE["active"]:
        return
    try:
        fp = bpy.path.abspath(scene.render.frame_path(frame=scene.frame_current))
        if fp:
            _RENDER_STATE["written_files"].append(fp)
    except Exception:
        pass


@persistent
def _on_render_cancel(scene, depsgraph=None):
    _RENDER_STATE["cancelled"] = True
    _RENDER_STATE["active"] = False
    _RENDER_STATE["force_auto"] = False


@persistent
def _on_render_complete(scene, depsgraph=None):
    was_active = _RENDER_STATE["active"]
    was_cancelled = _RENDER_STATE["cancelled"]
    force_auto = _RENDER_STATE["force_auto"]
    written = list(_RENDER_STATE["written_files"])

    _RENDER_STATE["active"] = False
    _RENDER_STATE["cancelled"] = False
    _RENDER_STATE["force_auto"] = False
    _RENDER_STATE["written_files"] = []

    if not was_active or was_cancelled:
        return

    settings = getattr(scene, "seq2mov", None)
    if not settings:
        return

    if not (settings.auto_convert_after_render or force_auto):
        return

    # 至少渲染了 2 帧才视作动画序列（避免 F12 单帧测试误触发）
    if len(written) < 2:
        return

    first_file = written[0]
    seq_dir = os.path.dirname(first_file)
    base_name = os.path.basename(first_file)
    m = SEQ_REGEX.match(base_name)
    pref_prefix = m.group(1) if m else None
    pref_ext = m.group(3) if m else None

    # 如果渲染输出目录是合法的图片序列，延迟 0.2s 在主线程安全启动后台合成
    def _deferred_start():
        s = bpy.context.scene
        if s and hasattr(s, "seq2mov"):
            s.seq2mov.sequence_dir = seq_dir
            ok, msg = start_conversion(s, seq_dir, preferred_prefix=pref_prefix, preferred_ext=pref_ext)
            print("[SeqToMOV]", msg)
        return None

    bpy.app.timers.register(_deferred_start, first_interval=0.2)


# ---------------------------------------------------------------------------
# 属性组与插件偏好设置
# ---------------------------------------------------------------------------

def _on_seq_dir_update(self, context):
    info = scan_image_sequence(self.sequence_dir)
    if info:
        contig = "连续" if info["is_contiguous"] else "不连续(将自动按序拼接)"
        self.scan_summary = (
            f"检测到 {info['count']} 帧 ({info['prefix']}{str(info['start_frame']).zfill(info['pad_len'])}{info['ext']}"
            f" ~ {info['prefix']}{str(info['end_frame']).zfill(info['pad_len'])}{info['ext']}) | {contig}"
        )
    else:
        self.scan_summary = "未检测到编号序列帧（支持 PNG / EXR / JPG / TIF / TGA）"


class SeqToMovPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    custom_ffmpeg_path: StringProperty(
        name="自定义 FFmpeg 路径（留空则自动使用内置）",
        subtype="FILE_PATH",
        default="",
    )

    def draw(self, context):
        layout = self.layout
        exe = find_ffmpeg_exe()
        box = layout.box()
        if exe:
            box.label(text=f"FFmpeg 就绪：{exe}", icon="CHECKMARK")
        else:
            box.label(text="未找到 FFmpeg，请指定 ffmpeg.exe 路径", icon="ERROR")
        box.prop(self, "custom_ffmpeg_path")


class SeqToMovSettings(bpy.types.PropertyGroup):
    # --- 逐帧渲染联动设置 ---
    auto_convert_after_render: BoolProperty(
        name="动画逐帧渲染完成后自动合成 MOV",
        description="开启后，使用 Ctrl+F12 或下方按钮渲染动画序列帧，全部渲染完成后自动后台合成 MOV",
        default=True,
    )
    render_image_format: EnumProperty(
        name="逐帧图片格式",
        description="点击一键逐帧渲染时，如果输出格式不是图片序列，将自动切换为此图片格式以保障逐帧安全渲染",
        items=[
            ("PNG", "PNG（推荐，支持透明与16位）", "无损 PNG 序列帧"),
            ("OPEN_EXR", "OpenEXR（线性高动态范围）", "OpenEXR 序列帧"),
            ("TIFF", "TIFF", "TIFF 序列帧"),
            ("JPEG", "JPEG（体积小）", "JPG 序列帧"),
        ],
        default="PNG",
    )

    # --- 序列帧文件夹设置 ---
    sequence_dir: StringProperty(
        name="序列帧文件夹",
        description="选择包含编号图片序列（如 0000.png ~ 0390.png）的文件夹",
        subtype="DIR_PATH",
        default="",
        update=_on_seq_dir_update,
    )
    scan_summary: StringProperty(
        name="序列信息",
        default="请选择序列帧文件夹或点击扫描",
    )

    # --- 编码与帧率设置 ---
    codec_preset: EnumProperty(
        name="MOV 编码格式",
        description="选择输出的 MOV 编码预设（兼容 AE / PR / 达芬奇 / 剪映）",
        items=[
            ("PRORES_4444_XQ", "Apple ProRes 4444 XQ（最高画质/同AE）", "12bit 级 4:4:4 最高品质，支持 Alpha 透明通道"),
            ("PRORES_4444", "Apple ProRes 4444（高画质/支持透明）", "4:4:4 专业后期标准，支持 Alpha 透明通道"),
            ("PRORES_422_HQ", "Apple ProRes 422 HQ（剪辑标准）", "10bit 4:2:2 高质量，体积适中，不含透明"),
            ("PRORES_422", "Apple ProRes 422（轻量专业）", "10bit 4:2:2 标准画质，体积更小"),
            ("H264_MOV", "H.264 高清预览（.mov 体积小）", "高画质 CRF16，适合微信/客户快速审片"),
            ("PNG_MOV", "PNG 无损（.mov 支持透明）", "逐帧无损 PNG 封装，支持 Alpha 透明通道"),
        ],
        default="PRORES_4444_XQ",
    )
    keep_alpha: BoolProperty(
        name="保留 Alpha 透明通道",
        description="在 ProRes 4444 / 4444 XQ / PNG MOV 中保留透明背景（若画面无透明可取消以减小体积）",
        default=False,
    )
    fps_mode: EnumProperty(
        name="视频帧率",
        description="输出 MOV 的帧率",
        items=[
            ("30", "30 fps", "30 帧/秒"),
            ("60", "60 fps", "60 帧/秒"),
            ("25", "25 fps", "25 帧/秒"),
            ("24", "24 fps", "24 帧/秒"),
            ("SCENE", "跟随当前 Blender 场景帧率", "自动读取输出属性里的场景帧率"),
            ("CUSTOM", "自定义帧率", "手动输入帧率"),
        ],
        default="30",
    )
    custom_fps: FloatProperty(
        name="自定义 FPS",
        default=30.0,
        min=1.0,
        max=240.0,
        precision=2,
    )

    # --- 输出路径设置 ---
    output_mode: EnumProperty(
        name="输出位置",
        items=[
            ("SAME_PARENT", "序列帧文件夹的上一级目录（推荐）", "输出在与序列帧文件夹同级的位置，与 AE 习惯一致"),
            ("INSIDE_SEQ", "序列帧文件夹内部", "直接保存在序列帧文件夹里面"),
            ("CUSTOM", "自定义输出目录", "指定单独的输出文件夹"),
        ],
        default="SAME_PARENT",
    )
    custom_output_dir: StringProperty(
        name="自定义输出目录",
        subtype="DIR_PATH",
        default="",
    )
    custom_filename: StringProperty(
        name="文件名（留空则用文件夹名）",
        description="输出的 MOV 文件名，留空自动使用序列帧文件夹名",
        default="",
    )
    open_folder_on_finish: BoolProperty(
        name="合成完成后自动打开文件夹",
        default=True,
    )


# ---------------------------------------------------------------------------
# Operators（操作符）
# ---------------------------------------------------------------------------

class SEQ2MOV_OT_scan_folder(bpy.types.Operator):
    bl_idname = "seq2mov.scan_folder"
    bl_label = "刷新序列帧信息"
    bl_description = "重新扫描当前选择的序列帧文件夹"

    def execute(self, context):
        settings = context.scene.seq2mov
        _on_seq_dir_update(settings, context)
        self.report({"INFO"}, settings.scan_summary)
        return {"FINISHED"}


class SEQ2MOV_OT_use_scene_output_dir(bpy.types.Operator):
    bl_idname = "seq2mov.use_scene_output_dir"
    bl_label = "填入当前渲染输出目录"
    bl_description = "将当前 Blender 场景的渲染输出目录自动填入序列帧文件夹"

    def execute(self, context):
        raw = bpy.path.abspath(context.scene.render.filepath)
        folder = raw if os.path.isdir(raw) else os.path.dirname(raw)
        if not folder or not os.path.isdir(folder):
            self.report({"WARNING"}, f"当前场景渲染输出目录不存在：{raw}")
            return {"CANCELLED"}
        context.scene.seq2mov.sequence_dir = folder
        return {"FINISHED"}


class SEQ2MOV_OT_convert_now(bpy.types.Operator):
    bl_idname = "seq2mov.convert_now"
    bl_label = "一键合成 MOV"
    bl_description = "在后台将选定文件夹中的序列帧合成为 MOV 视频文件"

    def execute(self, context):
        settings = context.scene.seq2mov
        ok, msg = start_conversion(context.scene, settings.sequence_dir)
        self.report({"INFO" if ok else "ERROR"}, msg)
        return {"FINISHED"} if ok else {"CANCELLED"}


class SEQ2MOV_OT_cancel(bpy.types.Operator):
    bl_idname = "seq2mov.cancel"
    bl_label = "取消合成"
    bl_description = "立即中止当前后台 FFmpeg 合成任务"

    def execute(self, context):
        with _JOB_LOCK:
            proc = _JOB["process"]
            _JOB["cancel_requested"] = True
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        self.report({"INFO"}, "已请求取消合成任务")
        return {"FINISHED"}


class SEQ2MOV_OT_open_output(bpy.types.Operator):
    bl_idname = "seq2mov.open_output"
    bl_label = "打开输出文件夹"
    bl_description = "在资源管理器中定位已生成的 MOV 视频文件"

    def execute(self, context):
        with _JOB_LOCK:
            out_p = _JOB["output_path"]
        if out_p and (os.path.isfile(out_p) or os.path.isdir(os.path.dirname(out_p))):
            reveal_in_explorer(out_p if os.path.isfile(out_p) else os.path.dirname(out_p))
            return {"FINISHED"}
        settings = context.scene.seq2mov
        if settings.sequence_dir and os.path.isdir(bpy.path.abspath(settings.sequence_dir)):
            reveal_in_explorer(bpy.path.abspath(settings.sequence_dir))
            return {"FINISHED"}
        self.report({"WARNING"}, "暂无可打开的输出路径")
        return {"CANCELLED"}


class SEQ2MOV_OT_render_and_convert(bpy.types.Operator):
    bl_idname = "seq2mov.render_and_convert"
    bl_label = "逐帧渲染动画并自动合成 MOV"
    bl_description = "强制以图片序列帧格式逐帧渲染当前动画，渲染全部完成后自动在后台合成 MOV"

    def execute(self, context):
        scene = context.scene
        settings = scene.seq2mov
        img_set = scene.render.image_settings

        # 强制保障渲染时是逐帧图片序列，绝不使用直接视频流
        video_formats = {"FFMPEG", "AVI_JPEG", "AVI_RAW"}
        if img_set.file_format in video_formats:
            img_set.file_format = settings.render_image_format
            self.report({"INFO"}, f"已自动切回逐帧图片格式：{settings.render_image_format}")

        # 确保输出路径指向明确目录
        raw_out = bpy.path.abspath(scene.render.filepath)
        out_dir = raw_out if raw_out.endswith(("\\", "/")) or os.path.isdir(raw_out) else os.path.dirname(raw_out)
        if not out_dir:
            self.report({"ERROR"}, "请先在输出属性中设置一个渲染输出文件夹路径！")
            return {"CANCELLED"}
        os.makedirs(out_dir, exist_ok=True)

        _RENDER_STATE["force_auto"] = True
        bpy.ops.render.render("INVOKE_DEFAULT", animation=True)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI 面板（3D 视图侧边栏 + 输出属性面板共用绘制逻辑）
# ---------------------------------------------------------------------------

def _draw_panel_body(layout, context):
    scene = context.scene
    settings = scene.seq2mov

    # 1. 逐帧渲染联动区块
    box_r = layout.box()
    box_r.label(text="一、逐帧渲染 + 自动合成 MOV", icon="RENDER_ANIMATION")
    box_r.prop(settings, "auto_convert_after_render")
    row = box_r.row(align=True)
    row.prop(settings, "render_image_format", text="安全格式")
    cur_fmt = scene.render.image_settings.file_format
    if cur_fmt in {"FFMPEG", "AVI_JPEG", "AVI_RAW"}:
        box_r.label(text=f"提示：当前输出为 {cur_fmt}，点击下方将自动改为逐帧渲染", icon="INFO")
    else:
        box_r.label(text=f"当前逐帧格式：{cur_fmt}（安全逐帧渲染）", icon="CHECKMARK")
    box_r.operator("seq2mov.render_and_convert", icon="RENDER_ANIMATION")

    # 2. 手动序列帧合成 MOV 区块
    box_m = layout.box()
    box_m.label(text="二、序列帧文件夹一键合成 MOV", icon="SEQUENCE")
    row = box_m.row(align=True)
    row.prop(settings, "sequence_dir", text="")
    row.operator("seq2mov.scan_folder", text="", icon="FILE_REFRESH")
    row.operator("seq2mov.use_scene_output_dir", text="", icon="IMPORT")

    info_box = box_m.box()
    info_box.scale_y = 0.85
    info_box.label(text=settings.scan_summary, icon="IMAGE_DATA")

    # 编码与帧率参数
    col = box_m.column(align=True)
    col.prop(settings, "codec_preset")
    if settings.codec_preset in {"PRORES_4444_XQ", "PRORES_4444", "PNG_MOV"}:
        col.prop(settings, "keep_alpha")
    col.separator(factor=0.5)
    col.prop(settings, "fps_mode")
    if settings.fps_mode == "CUSTOM":
        col.prop(settings, "custom_fps")
    elif settings.fps_mode == "SCENE":
        eff_fps = get_effective_fps(scene, settings)
        col.label(text=f"当前场景帧率：{eff_fps:g} fps", icon="TIME")

    col.separator(factor=0.5)
    col.prop(settings, "output_mode")
    if settings.output_mode == "CUSTOM":
        col.prop(settings, "custom_output_dir")
    col.prop(settings, "custom_filename")
    col.prop(settings, "open_folder_on_finish")

    # 3. 执行按钮与进度状态
    with _JOB_LOCK:
        running = _JOB["running"]
        progress = _JOB["progress"]
        status = _JOB["status"]
        err = _JOB["error"]
        out_p = _JOB["output_path"]

    row_act = box_m.row(align=True)
    row_act.scale_y = 1.35
    if not running:
        row_act.operator("seq2mov.convert_now", icon="FILE_MOVIE")
    else:
        row_act.operator("seq2mov.cancel", icon="CANCEL")

    if status and status != "空闲":
        st_box = layout.box()
        if running:
            st_box.label(text=status, icon="SORTTIME")
            # 简易字符进度条
            filled = int(progress * 20)
            bar = "█" * filled + "░" * (20 - filled)
            st_box.label(text=f"[{bar}] {progress*100:.0f}%")
        elif err:
            st_box.label(text=status, icon="ERROR")
            st_box.label(text=err[:90])
        else:
            st_box.label(text=status, icon="CHECKMARK")
            if out_p:
                st_box.label(text=os.path.basename(out_p), icon="FILE_MOVIE")
                st_box.operator("seq2mov.open_output", icon="FILE_FOLDER")


class SEQ2MOV_PT_output_panel(bpy.types.Panel):
    bl_label = "序列帧合成 MOV"
    bl_idname = "SEQ2MOV_PT_output_panel"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "output"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        _draw_panel_body(self.layout, context)


class SEQ2MOV_PT_view3d_panel(bpy.types.Panel):
    bl_label = "序列帧合成 MOV"
    bl_idname = "SEQ2MOV_PT_view3d_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "序列转MOV"

    def draw(self, context):
        _draw_panel_body(self.layout, context)


# ---------------------------------------------------------------------------
# 注册与注销
# ---------------------------------------------------------------------------

CLASSES = (
    SeqToMovPreferences,
    SeqToMovSettings,
    SEQ2MOV_OT_scan_folder,
    SEQ2MOV_OT_use_scene_output_dir,
    SEQ2MOV_OT_convert_now,
    SEQ2MOV_OT_cancel,
    SEQ2MOV_OT_open_output,
    SEQ2MOV_OT_render_and_convert,
    SEQ2MOV_PT_output_panel,
    SEQ2MOV_PT_view3d_panel,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.seq2mov = bpy.props.PointerProperty(type=SeqToMovSettings)

    for handler_list, fn in (
        (bpy.app.handlers.render_init, _on_render_init),
        (bpy.app.handlers.render_write, _on_render_write),
        (bpy.app.handlers.render_cancel, _on_render_cancel),
        (bpy.app.handlers.render_complete, _on_render_complete),
    ):
        if fn not in handler_list:
            handler_list.append(fn)


def unregister():
    for handler_list, fn in (
        (bpy.app.handlers.render_init, _on_render_init),
        (bpy.app.handlers.render_write, _on_render_write),
        (bpy.app.handlers.render_cancel, _on_render_cancel),
        (bpy.app.handlers.render_complete, _on_render_complete),
    ):
        if fn in handler_list:
            handler_list.remove(fn)

    if hasattr(bpy.types.Scene, "seq2mov"):
        del bpy.types.Scene.seq2mov
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
