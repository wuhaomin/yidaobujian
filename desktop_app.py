import inspect
import json
import logging
import os
import platform
import re
import secrets
import subprocess
import sys
import time
import webbrowser
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread

import webview
from webview.dom import DOMEventHandler

from video_uniquifier import (
    APP_DIR, NO_WINDOW, VIDEO_EXTENSIONS, build_ffmpeg_command, get_binary,
    probe_video, run_ffmpeg_with_progress, sample_params,
)


VIDEO_FILTER = f"视频文件 ({';'.join('*' + ext for ext in sorted(VIDEO_EXTENSIONS))})"
REPOSITORY_URL = "https://github.com/wuhaomin/yidaobujian"
DEFAULT_OUTPUT = Path.home() / "Movies" / "Yidaobujian" if sys.platform == "darwin" else APP_DIR / "output_v4"
LOG = logging.getLogger("yidaobujian.diagnostics")
LOG_DIR = (
    Path.home() / "Library" / "Logs" / "Yidaobujian"
    if sys.platform == "darwin"
    else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Yidaobujian" / "logs"
)
LOG_PATH = LOG_DIR / "diagnostics.log"
LOG_BACKUPS = 2


def read_version():
    try:
        return Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class DiagnosticFormatter(logging.Formatter):
    def format(self, record):
        message = super().format(record)
        # Command exceptions can include every FFmpeg argument, including media paths.
        message = re.sub(r"Command \[.*?\] (returned|died|timed out)", r"Command \1", message)
        message = re.sub(r"""(['"])(?:[A-Za-z]:[\\/]|[/\\]{1,2}|file:)[^\r\n]*?\1""",
                         "[路径已隐藏]", message)
        message = re.sub(r"""(?m)(^|[\s=:([])(?:[A-Za-z]:[\\/]|\\\\|/[^/\s])[^\r\n]*""",
                         r"\1[路径已隐藏]", message)
        return message


def configure_diagnostics():
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(LOG_PATH, maxBytes=512 * 1024, backupCount=LOG_BACKUPS,
                                      encoding="utf-8")
        handler.setFormatter(DiagnosticFormatter("%(asctime)s %(levelname)s %(message)s"))
    except OSError:
        LOG.addHandler(logging.NullHandler())
        return None
    LOG.addHandler(handler)
    return handler


def log_failure(operation, reason, *paths):
    detail = error_text(reason) if isinstance(reason, Exception) else str(reason)
    for path in paths:
        value = str(path)
        if value:
            for spelling in {value, value.replace("\\", "/"), value.replace("\\", "\\\\")}:
                detail = re.sub(re.escape(spelling), "[路径已隐藏]", detail, flags=re.IGNORECASE)
            name = Path(value).name
            if Path(name).suffix.lower() in VIDEO_EXTENSIONS:
                detail = re.sub(re.escape(name), "[素材名已隐藏]", detail, flags=re.IGNORECASE)
    LOG.error("%s · %s", operation, detail.strip()[:6000] or "未返回错误详情")


def log_exceptions(operation):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except Exception as exc:
                log_failure(operation, exc)
                raise
        # pywebview discovers JS API parameters with inspect.getfullargspec.
        wrapped.__signature__ = inspect.signature(function)
        return wrapped
    return decorate


def read_wechat():
    config_dir = (
        Path.home() / "Library" / "Application Support" / "Yidaobujian"
        if sys.platform == "darwin" else APP_DIR
    )
    sources = (
        config_dir / "contact.local.json",
        Path(__file__).with_name("contact.bundled.json"),
    )
    for source in sources:
        try:
            data = json.loads(source.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("wechat"), str):
            return data["wechat"].strip()
    return ""


def video_display_info(meta):
    minutes, seconds = divmod(max(0, int(meta["duration"])), 60)
    return {"dur": f"{minutes:02d}:{seconds:02d}", "res": f"{meta['width']}×{meta['height']}"}


def describe_videos(paths):
    videos = []
    for raw_path in paths:
        path = Path(raw_path).resolve()
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            log_failure("添加素材", "不支持的文件类型")
            continue
        try:
            display_info = video_display_info(probe_video(path))
        except (OSError, subprocess.CalledProcessError, ValueError) as exc:
            log_failure("读取素材信息", exc, path)
            display_info = {"dur": "--:--", "res": "读取失败"}
        videos.append({"path": str(path), "name": path.name, **display_info})
    return videos


@dataclass
class FileRun:
    file_id: int
    source: Path
    progress: list[float]
    remaining: int
    started: float | None = None
    meta: dict | None = None
    probe_error: str = ""
    error: str = ""
    cancelled: bool = False
    lock: Lock = field(default_factory=Lock)


def error_text(exc):
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        return stderr.strip() or str(exc)
    return str(exc)


class Api:
    def __init__(self, log_handler=None):
        self._window = None
        self._log_handler = log_handler
        self._closed = Event()
        self._lock = Lock()
        self._stop_event = None
        self._futures = ()

    @log_exceptions("检测运行环境")
    def get_env_info(self) -> dict:
        info = {
            "ffmpeg_ok": False, "nvenc_ok": False, "libx264_ok": False,
            "default_output": str(DEFAULT_OUTPUT), "wechat": read_wechat(),
            "version": read_version(), "repository_url": REPOSITORY_URL,
        }
        try:
            ffmpeg = get_binary("ffmpeg")
            for binary in (ffmpeg, get_binary("ffprobe")):
                subprocess.run(
                    [binary, "-version"], capture_output=True, check=True, timeout=5, **NO_WINDOW
                )
        except (OSError, subprocess.SubprocessError) as exc:
            log_failure("检测 FFmpeg / FFprobe", exc)
            return info

        info["ffmpeg_ok"] = True
        encoders = [("libx264", "libx264_ok")]
        if sys.platform == "win32":
            encoders.append(("h264_nvenc", "nvenc_ok"))
        for encoder, flag in encoders:
            try:
                result = subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                     "color=size=1080x1920", "-frames:v", "1", "-c:v", encoder,
                     "-pix_fmt", "yuv420p", "-f", "null", "-"],
                    capture_output=True, timeout=5, **NO_WINDOW,
                )
                info[flag] = result.returncode == 0
                if not info[flag]:
                    log_failure(f"检测编码器 {encoder}",
                                result.stderr.decode("utf-8", errors="replace") or f"退出码 {result.returncode}")
            except (OSError, subprocess.SubprocessError) as exc:
                log_failure(f"检测编码器 {encoder}", exc)
                continue
        return info

    @log_exceptions("打开素材选择窗口")
    def pick_videos(self) -> list[dict]:
        paths = self._window.create_file_dialog(
            webview.FileDialog.OPEN, allow_multiple=True, file_types=(VIDEO_FILTER,)
        )
        return describe_videos(paths or ())

    @log_exceptions("读取素材预览")
    def get_preview(self, path: str, at: float = 0.0) -> str:
        """抽取素材的一帧并返回 data URL，供界面框选水印区域。"""
        source = Path(path).resolve()
        if source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("不支持的文件类型")
        try:
            offset = max(0.0, min(3600.0, float(at)))
        except (TypeError, ValueError):
            offset = 0.0
        with TemporaryDirectory(prefix=".yidaobujian-preview-") as scratch:
            target = Path(scratch) / "preview.jpg"
            command = [
                get_binary("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{offset:.3f}", "-i", str(source),
                "-frames:v", "1", "-vf", "scale=540:-2", "-q:v", "5", str(target),
            ]
            subprocess.run(command, capture_output=True, check=True, timeout=30, **NO_WINDOW)
            payload = target.read_bytes()
        return "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii")

    @log_exceptions("选择输出目录")
    def pick_output_dir(self) -> str:
        paths = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        return str(Path(paths[0]).resolve()) if paths else ""

    @log_exceptions("打开输出目录")
    def open_output_dir(self, path: str) -> None:
        if not path or not Path(path).is_dir():
            raise ValueError("输出目录不存在")
        directory = str(Path(path).resolve())
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/open", directory], check=True)
        else:
            os.startfile(directory)

    @log_exceptions("导出诊断日志")
    def export_diagnostics(self) -> bool:
        handler = self._log_handler
        if handler is None:
            raise OSError("无法写入本地诊断目录")
        paths = self._window.create_file_dialog(
            webview.FileDialog.SAVE, save_filename="Yidaobujian-diagnostics.txt",
        )
        if not paths:
            return False
        target = Path(paths if isinstance(paths, str) else paths[0])
        chunks = []
        handler.acquire()
        try:
            handler.flush()
            for index in range(LOG_BACKUPS, -1, -1):
                source = LOG_PATH.with_name(f"{LOG_PATH.name}.{index}") if index else LOG_PATH
                if source.resolve() == target.resolve():
                    raise ValueError("请选择日志目录以外的保存位置")
                if source.is_file():
                    chunks.append(source.read_text(encoding="utf-8", errors="replace"))
        finally:
            handler.release()
        target.write_text("".join(chunks), encoding="utf-8-sig")
        return True

    def report_ui_error(self, detail: str) -> None:
        log_failure("界面操作", detail)

    @log_exceptions("打开 GitHub 仓库")
    def open_repository(self) -> None:
        if not webbrowser.open(REPOSITORY_URL):
            raise OSError("无法打开默认浏览器")

    @log_exceptions("启动批处理")
    def start_batch(self, payload: dict) -> dict:
        try:
            files = [(file["id"], Path(file["path"]).resolve()) for file in payload["files"]]
            variants, workers = int(payload["variants"]), int(payload["workers"])
            encoder = payload["encoder"]
            if not files or not 1 <= variants <= 50 or not 1 <= workers <= 16:
                raise ValueError("请检查素材、裂变数量和并发数")
            if encoder not in {"libx264", "h264_nvenc"}:
                raise ValueError("未知编码器")

            output_dir = Path(payload["outputDir"].strip() or DEFAULT_OUTPUT).resolve()
            source_paths = {path for _, path in files}
            if len({path.stem.casefold() for _, path in files}) != len(files):
                raise ValueError("队列中有同名素材，请分批处理以避免输出互相覆盖")
            for _, source in files:
                for variant in range(1, variants + 1):
                    if self._output_path(output_dir, source, variant).resolve() in source_paths:
                        raise ValueError("输出文件会覆盖源视频，请选择其他输出目录")

            options = dict(payload["options"])
            options.update(force_9_16=bool(payload["force916"]), allow_hflip=bool(payload["allowHflip"]))
            # 去水印区域：只接受比例数值，越界或类型不对就整段丢弃（等价于不启用）
            region = options.get("wm_region")
            if isinstance(region, dict):
                try:
                    cleaned = {key: float(region[key]) for key in ("x", "y", "w", "h")}
                except (KeyError, TypeError, ValueError):
                    cleaned = None
                if cleaned and all(0.0 <= value <= 1.0 for value in cleaned.values()):
                    options["wm_region"] = cleaned
                else:
                    options.pop("wm_region", None)
            else:
                options.pop("wm_region", None)
            for binary in ("ffmpeg", "ffprobe"):
                get_binary(binary)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            log_failure("启动批处理", exc)
            return {"ok": False, "error": str(exc)}

        with self._lock:
            if self._stop_event is not None or self._closed.is_set():
                log_failure("启动批处理", "已有批处理运行或窗口正在关闭")
                return {"ok": False, "error": "当前无法启动新任务"}
            self._stop_event = Event()
            thread = Thread(
                target=self._run_batch,
                args=(files, output_dir, variants, workers, encoder, options, self._stop_event),
                daemon=True,
            )
            try:
                thread.start()
            except RuntimeError:
                self._stop_event = None
                raise
        return {"ok": True}

    @log_exceptions("停止批处理")
    def stop_batch(self) -> None:
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
                for future in self._futures:
                    future.cancel()

    @staticmethod
    def _output_path(output_dir, source, variant):
        return output_dir / f"{source.stem}_u{variant:02d}.mp4"

    def _emit(self, method, *args):
        if not self._closed.is_set():
            try:
                arguments = ", ".join(json.dumps(arg) for arg in args)
                self._window.evaluate_js(f"window.YidaobujianUI.{method}({arguments})")
            except Exception as exc:
                log_failure(f"界面回调失败 ({method})", exc)

    def _run_variant(self, run, index, output_dir, encoder, options, stop_event):
        if stop_event.is_set():
            return "cancelled", ""
        with run.lock:
            if stop_event.is_set():
                return "cancelled", ""
            if run.started is None:
                run.started = time.monotonic()
                self._emit("onFileProgress", run.file_id, 0)
                try:
                    run.meta = probe_video(run.source)
                except (OSError, subprocess.CalledProcessError, ValueError) as exc:
                    run.probe_error = error_text(exc)
                else:
                    self._emit("onFileProgress", run.file_id, 0, video_display_info(run.meta))
            if run.probe_error:
                return "failed", run.probe_error

        if stop_event.is_set():
            return "cancelled", ""
        output = self._output_path(output_dir, run.source, index + 1)
        params = sample_params(run.meta, secrets.randbits(64), options)

        def report(pct):
            with run.lock:
                run.progress[index] = pct
                average = sum(run.progress) / len(run.progress)
                self._emit("onFileProgress", run.file_id, average)

        # Publish only a completed MP4, including when overwriting a prior variant.
        with TemporaryDirectory(prefix=".yidaobujian-", dir=output_dir) as scratch:
            temporary = Path(scratch) / output.name
            command = build_ffmpeg_command(run.source, temporary, run.meta, params, encoder)
            result = run_ffmpeg_with_progress(command, params["out_dur"], report, stop_event)
            if result["status"] == "cancelled" or stop_event.is_set():
                return "cancelled", ""
            if result["status"] == "failed":
                return "failed", result["error"]
            temporary.replace(output)

        return "done", ""

    def _run_batch(self, files, output_dir, variants, workers, encoder, options, stop_event):
        results = Counter()
        remaining = {
            file_id: FileRun(file_id, path, [0.0] * variants, variants) for file_id, path in files
        }

        def finish(file_id, status, elapsed="", error=""):
            results[status] += 1
            remaining.pop(file_id)
            self._emit("onFileDone", file_id, status, elapsed, error)

        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            with ThreadPoolExecutor(max_workers=workers) as executor:
                with self._lock:
                    futures = {}
                    if not stop_event.is_set():
                        futures = {
                            executor.submit(
                                self._run_variant, run, index, output_dir, encoder, options, stop_event,
                            ): (run, index) for run in remaining.values() for index in range(variants)
                        }
                    self._futures = tuple(futures)
                for future in as_completed(futures):
                    run, index = futures[future]
                    if future.cancelled():
                        status, error = "cancelled", ""
                    else:
                        try:
                            status, error = future.result()
                        except Exception as exc:
                            status, error = "failed", error_text(exc)

                    run.remaining -= 1
                    if status == "failed":
                        log_failure(f"处理素材 #{run.file_id} / 版本 {index + 1} ({encoder})",
                                    error, run.source, output_dir,
                                    self._output_path(output_dir, run.source, index + 1))
                        if not run.error:
                            run.error = error or "处理失败，未返回错误详情"
                    run.cancelled |= status == "cancelled"
                    if run.remaining == 0:
                        if run.error:
                            finish(run.file_id, "failed", error=run.error)
                        elif run.cancelled:
                            finish(run.file_id, "cancelled")
                        else:
                            elapsed = time.monotonic() - run.started
                            finish(run.file_id, "done", f"{elapsed:.1f}s")
        except Exception as exc:
            log_failure("执行批处理", exc, output_dir)
            for file_id in list(remaining):
                finish(file_id, "failed", error=str(exc))
        finally:
            for file_id in list(remaining):
                finish(file_id, "cancelled")
            with self._lock:
                self._futures = ()
                self._stop_event = None
            self._emit("onBatchDone", {
                "done": results["done"], "failed": results["failed"],
                "cancelled": results["cancelled"], "variants": variants,
            })

    @log_exceptions("注册素材拖放")
    def _register_drop(self):
        @log_exceptions("拖入素材")
        def on_drop(event):
            files = event.get("dataTransfer", {}).get("files", ())
            paths = [file["pywebviewFullPath"] for file in files if file.get("pywebviewFullPath")]
            if files and not paths:
                log_failure("拖入素材", "系统未提供拖入文件的位置")
            self._emit("onVideosPicked", describe_videos(paths))

        self._window.dom.get_element("#queueList").events.drop += DOMEventHandler(
            on_drop, prevent_default=True
        )

    def _on_close(self):
        self._closed.set()
        self.stop_batch()


def main():
    handler = configure_diagnostics()
    LOG.info("启动一刀不剪 %s · %s %s · %s",
             read_version() or "未知版本", platform.system(), platform.release(), platform.machine())
    launch(handler)


@log_exceptions("启动窗口")
def launch(handler):
    api = Api(handler)
    html_path = Path(__file__).with_name("yidaobujian_v4_ui_final.html")
    version = read_version()
    title = f"一刀不剪 v{version}" if version else "一刀不剪"
    api._window = webview.create_window(
        title, url=str(html_path), js_api=api, width=1080, height=740,
        min_size=(920, 660), background_color="#0E0E10",
    )
    api._window.events.loaded += api._register_drop
    api._window.events.closing += api._on_close
    icon_path = html_path.parent / "assets" / "app-icon.ico"
    if sys.platform == "win32":
        webview.start(gui="edgechromium", debug=False, icon=str(icon_path))
    else:
        webview.start(debug=False)


if __name__ == "__main__":
    main()
