from __future__ import annotations

import base64
import asyncio
import io
import json
import logging
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
import shutil
import subprocess
import struct
import tempfile
import zipfile
import socket

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask


ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT / "settings.json"
CAPTURES_DIR = ROOT / "captures"
THUMBS_DIR = CAPTURES_DIR / "thumbnails"
FRONTEND_DIST = ROOT / "frontend" / "dist"


# Tiny embedded JPEG (1x1 white pixel)
FRAME_JPEG = base64.b64decode(
    b"/9j/4AAQSkZJRgABAQAAAQABAAD/2wCEAAkGBxAQEBAQEA8QDw8PDw8QEA8PDw8QFREWFhURFRUYHSggGBolGxUVITEhJSkrLi4uFx8zODMsNygtLisBCgoKDg0OGhAQGi0fHyUtLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLS0tLf/AABEIAAEAAQMBIgACEQEDEQH/xAAXAAEBAQEAAAAAAAAAAAAAAAAAAQID/8QAFhEBAQEAAAAAAAAAAAAAAAAAAAER/9oADAMBAAIQAxAAAAH5A//EABgQAQEAAwAAAAAAAAAAAAAAAAEAERAh/9oACAEBAAEFAgk7f//EABYRAQEBAAAAAAAAAAAAAAAAAAABEf/aAAgBAwEBPwGn/8QAFhEBAQEAAAAAAAAAAAAAAAAAAAER/9oACAECAQE/AYf/xAAaEAADAQEBAQAAAAAAAAAAAAABAhEAMUFh/9oACAEBAAY/AtmQqW7/xAAaEAEAAwEBAQAAAAAAAAAAAAABABEhMUFx/9oACAEBAAE/IZDth/Ut8jZQx3p8v//aAAwDAQACAAMAAAAQ8//EABYRAQEBAAAAAAAAAAAAAAAAAAARAf/aAAgBAwEBPxBf/8QAFhEBAQEAAAAAAAAAAAAAAAAAABEB/9oACAECAQE/EHf/xAAaEAEAAgMBAAAAAAAAAAAAAAABABEhMUFh/9oACAEBAAE/EGU7Na0x4fFQ9GrN9f/Z"
)


DEFAULT_CONFIG: dict[str, Any] = {
    "fps": 24,
    "timecodeMode": "recordRun",
    "timecodeFrames": 0,
    "shutter": "1/48",
    "iso": 800,
    "wb": "Daylight",
    "resolution": "1080p",
    "recordResolution": "1080p",
    "codec": "H.264 (HW)",
    "denoise": "Fast",
    "anamorphic": "1.0x",
    "shutterMode": "180",
    "metering": "Matrix",
    "flicker": "Off",
    "sharpness": 1.0,
    "contrast": 1.0,
    "saturation": 1.0,
    "bitrate": 25,
    "kelvin": 5600,
    "audioGain": 50,
    "audioEnabled": False,
    "audioDevice": "plughw:1,0",
    "audioFormat": "AAC",
    "lowCut": True,
    "lowCutHz": 100,
    "humFilter": "Off",
    "humHarmonics": True,
    "tint": "0",
    "container": "MP4",
    "previewMode": "control",
    "peaking": False,
    "peakingMono": False,
    "focusZoom": False,
    "zebras": False,
    "falseColor": False,
    "overlayQuality": "medium",
    "histogram": True,
    "grid": False,
    "autoHotspot": True,
    "hotspotSSID": "",
    "hotspotPassword": "",
    "streamEnabled": False,
    "streamAudio": True,
    "streamPath": "picam",
    "streamResolution": "1080p",
    "streamFps": 30,
    "streamBitrate": 8000,
    "streamPreset": "balanced",
    "streamMode": "hw-v2",
    "streamAudioCodec": "opus",
}


def normalize_settings(input_settings: dict[str, Any]) -> dict[str, Any]:
    s = DEFAULT_CONFIG.copy()
    s.update(input_settings or {})

    # Pi4 guardrails
    res = str(s.get("resolution", "720p")).strip().lower()
    rec_res = str(s.get("recordResolution", "1080p")).strip().lower()
    if res not in {"720p", "1080p"}:
        res = "720p"
    if rec_res not in {"720p", "1080p"}:
        rec_res = "1080p"
    s["resolution"] = res
    s["recordResolution"] = rec_res

    try:
        fps = int(round(float(s.get("fps", 24)) or 24))
    except Exception:
        fps = 24
    allowed = [24, 25, 30] if rec_res == "1080p" else [24, 25, 30, 50, 60]
    if fps not in allowed:
        fps = (
            max(v for v in allowed if v <= fps)
            if any(v <= fps for v in allowed)
            else allowed[0]
        )
    s["fps"] = fps

    wb = str(s.get("wb", "Auto")).strip().title()
    allowed_wb = {
        "Auto",
        "Daylight",
        "Cloudy",
        "Tungsten",
        "Fluorescent",
        "Incandescent",
        "Manual",
    }
    if wb not in allowed_wb:
        wb = "Auto"
    s["wb"] = wb

    try:
        s["kelvin"] = int(max(2500, min(10000, int(s.get("kelvin", 5600) or 5600))))
    except Exception:
        s["kelvin"] = 5600

    try:
        s["iso"] = int(max(100, min(3200, int(s.get("iso", 800) or 800))))
    except Exception:
        s["iso"] = 800

    s["shutterMode"] = str(s.get("shutterMode", "180")).strip().lower()
    if s["shutterMode"] not in {"180", "manual", "angle"}:
        s["shutterMode"] = "180"

    s["focusZoom"] = bool(s.get("focusZoom", False))

    s["audioEnabled"] = bool(s.get("audioEnabled", False))

    try:
        s["audioGain"] = int(max(0, min(100, int(s.get("audioGain", 50) or 50))))
    except Exception:
        s["audioGain"] = 50

    audio_device = str(s.get("audioDevice", "default") or "default").strip()
    s["audioDevice"] = audio_device or "default"

    audio_format = str(s.get("audioFormat", "AAC")).strip().upper()
    if audio_format not in {"AAC", "32-BIT FLOAT"}:
        audio_format = "AAC"
    s["audioFormat"] = "32-bit Float" if audio_format == "32-BIT FLOAT" else "AAC"
    s["lowCut"] = bool(s.get("lowCut", True))
    try:
        low_cut_hz = int(s.get("lowCutHz", 100) or 100)
    except Exception:
        low_cut_hz = 100
    if low_cut_hz not in {80, 100, 120}:
        low_cut_hz = 100
    s["lowCutHz"] = low_cut_hz
    hum_filter = str(s.get("humFilter", "Off") or "Off").strip()
    if hum_filter not in {"Off", "50Hz", "60Hz"}:
        hum_filter = "Off"
    s["humFilter"] = hum_filter
    s["humHarmonics"] = bool(s.get("humHarmonics", True))

    container = str(s.get("container", "MP4")).strip().upper()
    if container not in {"MP4", "MKV"}:
        container = "MP4"
    if s["audioFormat"] == "32-bit Float" and container == "MP4":
        container = "MKV"
    s["container"] = container

    oq = str(s.get("overlayQuality", "medium")).strip().lower()
    if oq not in {"low", "medium", "high"}:
        oq = "medium"
    s["overlayQuality"] = oq

    s["streamEnabled"] = bool(s.get("streamEnabled", False))
    s["streamAudio"] = bool(s.get("streamAudio", True))
    stream_path = str(s.get("streamPath", "picam") or "picam").strip().strip("/")
    if not stream_path:
        stream_path = "picam"
    s["streamPath"] = stream_path

    stream_res = str(s.get("streamResolution", "1080p")).strip().lower()
    if stream_res not in {"720p", "1080p"}:
        stream_res = "1080p"
    s["streamResolution"] = stream_res

    try:
        stream_fps = int(round(float(s.get("streamFps", 30)) or 30))
    except Exception:
        stream_fps = 30
    if stream_fps not in {15, 24, 25, 30}:
        stream_fps = 30
    s["streamFps"] = stream_fps

    try:
        stream_bitrate = int(round(float(s.get("streamBitrate", 8000)) or 8000))
    except Exception:
        stream_bitrate = 8000
    s["streamBitrate"] = max(1000, min(20000, stream_bitrate))

    stream_preset = str(s.get("streamPreset", "balanced") or "balanced").strip().lower()
    if stream_preset not in {"low-latency", "balanced", "quality"}:
        stream_preset = "balanced"
    s["streamPreset"] = stream_preset

    stream_mode = str(s.get("streamMode", "hw-v2") or "hw-v2").strip().lower()
    if stream_mode not in {"hw-v2", "obs-srt", "obs-srt-branch", "obs-rtmp"}:
        stream_mode = "hw-v2"
    s["streamMode"] = stream_mode

    stream_audio_codec = (
        str(s.get("streamAudioCodec", "opus") or "opus").strip().lower()
    )
    if stream_audio_codec not in {"opus", "aac"}:
        stream_audio_codec = "opus"
    s["streamAudioCodec"] = stream_audio_codec

    return s


app = FastAPI(title="PiCam V3 MVP Backend")
state_lock = threading.Lock()
is_recording = False
settings_cache = DEFAULT_CONFIG.copy()
record_started_at: float | None = None
record_started_fps: int = 24
record_last_path: Path | None = None
last_wifi_client_profile: str = ""
shutdown_flag = threading.Event()
frame_lock = threading.Lock()
latest_frame: bytes = FRAME_JPEG
latest_histogram: list[int] = [0] * 256
hist_lock = threading.Lock()


class AudioLevelWorker:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.proc: subprocess.Popen | None = None
        self.level_lock = threading.Lock()
        self.levels: list[float] = [0.0, 0.0]
        self.current_device = ""
        self.last_error = ""
        self.capturing = False

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.pause_event.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self._stop_proc()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.2)

    def pause(self) -> None:
        self.pause_event.set()
        self._stop_proc()
        with self.level_lock:
            self.levels = [0.0, 0.0]

    def resume(self) -> None:
        self.pause_event.clear()

    def get_levels(self) -> list[float]:
        with self.level_lock:
            return [float(self.levels[0]), float(self.levels[1])]

    def get_status(self, enabled: bool) -> dict[str, Any]:
        with self.level_lock:
            levels = [float(self.levels[0]), float(self.levels[1])]
            device = str(self.current_device)
            last_error = str(self.last_error)
            capturing = bool(self.capturing)
        max_level = max(levels) if levels else 0.0
        return {
            "enabled": bool(enabled),
            "paused": bool(self.pause_event.is_set()),
            "capturing": capturing,
            "device": device,
            "signalPresent": max_level > 0.004,
            "lastError": last_error,
        }

    def _stop_proc(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=0.6)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _start_proc(self, device: str) -> subprocess.Popen | None:
        if os.name == "nt":
            return None
        channels = _input_channels_for_device(device)
        try:
            return subprocess.Popen(
                [
                    "arecord",
                    "-q",
                    "-D",
                    device,
                    "-f",
                    "S16_LE",
                    "-c",
                    str(channels),
                    "-r",
                    "48000",
                    "-t",
                    "raw",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=False,
            )
        except Exception as exc:
            with self.level_lock:
                self.last_error = f"arecord start failed: {exc}"
            return None

    def _run(self) -> None:
        current_device = ""
        frame_bytes = 4096
        while not self.stop_event.is_set() and not shutdown_flag.is_set():
            with state_lock:
                cfg = dict(settings_cache)
                enabled = bool(cfg.get("audioEnabled", False))
                device = str(cfg.get("audioDevice", "default") or "default")

            if self.pause_event.is_set() or (not enabled):
                self._stop_proc()
                with self.level_lock:
                    self.levels = [0.0, 0.0]
                    self.capturing = False
                    self.current_device = ""
                time.sleep(0.2)
                continue

            if self.proc is None or current_device != device:
                self._stop_proc()
                self.proc = self._start_proc(device)
                current_device = device
                if self.proc is None or self.proc.stdout is None:
                    with self.level_lock:
                        self.levels = [0.0, 0.0]
                        self.capturing = False
                        self.current_device = ""
                    time.sleep(0.5)
                    continue
                with self.level_lock:
                    self.current_device = device
                    self.capturing = True
                    self.last_error = ""

            assert self.proc is not None
            if self.proc.stdout is None:
                time.sleep(0.1)
                continue

            chunk = self.proc.stdout.read(frame_bytes)
            if not chunk:
                self._stop_proc()
                with self.level_lock:
                    self.levels = [0.0, 0.0]
                    self.capturing = False
                time.sleep(0.12)
                continue

            try:
                if not isinstance(chunk, (bytes, bytearray)):
                    continue
                data = bytes(chunk)
                sample_count = len(data) // 2
                if sample_count < 4:
                    continue
                samples = struct.unpack(
                    "<" + "h" * sample_count, data[: sample_count * 2]
                )
                channels = _input_channels_for_device(current_device)
                left_sq = 0.0
                right_sq = 0.0
                if channels <= 1:
                    frames = sample_count
                    if frames <= 0:
                        continue
                    for i in range(frames):
                        v = float(samples[i])
                        left_sq += v * v
                    l_rms = math.sqrt(left_sq / frames) / 32768.0
                    r_rms = l_rms
                else:
                    frames = sample_count // 2
                    if frames <= 0:
                        continue
                    for i in range(frames):
                        l = float(samples[i * 2])
                        r = float(samples[i * 2 + 1])
                        left_sq += l * l
                        right_sq += r * r
                    l_rms = math.sqrt(left_sq / frames) / 32768.0
                    r_rms = math.sqrt(right_sq / frames) / 32768.0
                l_peak = min(1.0, max(0.0, l_rms * 3.2))
                r_peak = min(1.0, max(0.0, r_rms * 3.2))
                with self.level_lock:
                    self.levels = [l_peak, r_peak]
            except Exception:
                with self.level_lock:
                    self.levels = [0.0, 0.0]
                    self.last_error = "audio level parse error"

        self._stop_proc()
        with self.level_lock:
            self.levels = [0.0, 0.0]
            self.capturing = False
            self.current_device = ""


class AudioRecordSession:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.path: Path | None = None

    def start(self, settings: dict[str, Any], target_video_path: Path) -> Path | None:
        if os.name == "nt":
            return None
        if not bool(settings.get("audioEnabled", False)):
            return None
        device = (
            str(settings.get("audioDevice", "default") or "default").strip()
            or "default"
        )
        channels = _input_channels_for_device(device)
        fmt = str(settings.get("audioFormat", "AAC") or "AAC").strip().lower()
        sample_fmt = "FLOAT_LE" if fmt == "32-bit float" else "S16_LE"
        out = target_video_path.with_suffix(".audio.wav")
        try:
            self.proc = subprocess.Popen(
                [
                    "arecord",
                    "-q",
                    "-D",
                    device,
                    "-f",
                    sample_fmt,
                    "-c",
                    str(channels),
                    "-r",
                    "48000",
                    "-t",
                    "wav",
                    str(out),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=False,
            )
            self.path = out
            return out
        except Exception as exc:
            print(f"Audio record: start failed ({exc})")
            self.proc = None
            self.path = None
            return None

    def stop(self) -> Path | None:
        out = self.path
        proc = self.proc
        self.proc = None
        self.path = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return out


audio_level_worker = AudioLevelWorker()
audio_record_session = AudioRecordSession()


class StreamPublisher:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.last_error = ""
        self.audio_requested = False
        self.audio_active = False
        self.audio_reason = ""

    def is_active(self) -> bool:
        with self.lock:
            if self.proc is None:
                return False
            if self.proc.poll() is None:
                return True
            err_text = ""
            try:
                if self.proc.stderr is not None:
                    err_text = (self.proc.stderr.read() or "").strip()
            except Exception:
                err_text = ""
            self.last_error = err_text or "stream publisher exited"
            self.proc = None
            self.audio_active = False
            return False

    def get_audio_state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "requested": bool(self.audio_requested),
                "active": bool(self.audio_active),
                "reason": str(self.audio_reason),
            }

    def get_last_error(self) -> str:
        with self.lock:
            return str(self.last_error)

    def start(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return True, ""

            path = (
                str(cfg.get("streamPath", "picam") or "picam").strip().strip("/")
                or "picam"
            )
            requested_audio = bool(cfg.get("streamAudio", True)) and bool(
                cfg.get("audioEnabled", False)
            )
            stream_audio = requested_audio
            stream_res = (
                str(cfg.get("streamResolution", "1080p") or "1080p").strip().lower()
            )
            stream_fps = int(cfg.get("streamFps", 30) or 30)
            stream_bitrate = int(cfg.get("streamBitrate", 8000) or 8000)
            stream_preset = (
                str(cfg.get("streamPreset", "balanced") or "balanced").strip().lower()
            )
            stream_mode = str(cfg.get("streamMode", "hw-v2") or "hw-v2").strip().lower()
            stream_audio_codec = (
                str(cfg.get("streamAudioCodec", "opus") or "opus").strip().lower()
            )
            audio_device = (
                str(cfg.get("audioDevice", "default") or "default").strip() or "default"
            )
            input_channels = _input_channels_for_device(audio_device)
            self.audio_requested = bool(requested_audio)
            self.audio_active = False
            self.audio_reason = ""

            if requested_audio and is_recording:
                stream_audio = False
                self.audio_reason = (
                    "stream audio disabled while recording to protect recording audio"
                )
            out_url = f"rtsp://127.0.0.1:8554/{path}"
            out_format = "rtsp"
            if stream_mode == "obs-srt":
                out_url = f"srt://127.0.0.1:8890?streamid=publish:{path}&pkt_size=1316&latency=120"
                out_format = "mpegts"
            if stream_mode == "obs-rtmp":
                out_url = f"rtmp://127.0.0.1:1935/{path}"
                out_format = "flv"
            if stream_mode == "obs-srt-branch":
                out_url = f"srt://127.0.0.1:8890?streamid=publish:{path}&pkt_size=1316&latency=120"

                if not stream_audio:
                    self.last_error = "obs-srt-branch requires streamAudio=true"
                    return False, self.last_error

                cmd = [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-fflags",
                    "nobuffer",
                    "-flags",
                    "low_delay",
                    "-thread_queue_size",
                    "512",
                    "-f",
                    "mjpeg",
                    "-i",
                    "http://127.0.0.1:8080/stream",
                    "-thread_queue_size",
                    "512",
                    "-ac",
                    str(input_channels),
                    "-f",
                    "alsa",
                    "-i",
                    audio_device,
                    "-filter_complex",
                    "[1:a]volume=4.0[a_stream]",
                    "-map",
                    "0:v:0",
                    "-map",
                    "[a_stream]",
                    "-c:v",
                    "h264_v4l2m2m",
                    "-pix_fmt",
                    "yuv420p",
                    "-r",
                    str(stream_fps),
                    "-b:v",
                    f"{stream_bitrate}k",
                    "-maxrate",
                    f"{stream_bitrate}k",
                    "-bufsize",
                    f"{stream_bitrate * 2}k",
                    "-g",
                    str(max(15, stream_fps)),
                    "-c:a",
                    "mp2",
                    "-b:a",
                    "192k",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-muxdelay",
                    "0",
                    "-muxpreload",
                    "0",
                    "-mpegts_flags",
                    "+resend_headers+pat_pmt_at_frames",
                    "-f",
                    "mpegts",
                    out_url,
                ]

                try:
                    self.proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    time.sleep(0.8)
                    if self.proc.poll() is not None:
                        err_text = ""
                        try:
                            if self.proc.stderr is not None:
                                err_text = (self.proc.stderr.read() or "").strip()
                        except Exception:
                            err_text = ""
                        self.proc = None
                        self.audio_active = False
                        self.last_error = (
                            err_text or "stream publisher exited immediately"
                        )
                        return False, self.last_error
                    self.last_error = ""
                    self.audio_active = bool(stream_audio)
                    return True, ""
                except Exception as exc:
                    self.proc = None
                    self.audio_active = False
                    self.last_error = str(exc)
                    return False, str(exc)

            size = "1920:1080" if stream_res == "1080p" else "1280:720"
            x264_preset = "veryfast"
            if stream_preset == "quality":
                x264_preset = "medium"
            elif stream_preset == "low-latency":
                x264_preset = "superfast"

            use_hw_encoder = stream_mode in {"hw-v2", "obs-srt"}

            def _build_cmd(include_audio: bool) -> list[str]:
                cmd_local = [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-fflags",
                    "nobuffer",
                    "-flags",
                    "low_delay",
                    "-thread_queue_size",
                    "512",
                    "-f",
                    "mjpeg",
                    "-i",
                    "http://127.0.0.1:8080/stream",
                ]

                if include_audio:
                    cmd_local.extend(
                        [
                            "-thread_queue_size",
                            "512",
                            "-ac",
                            str(input_channels),
                            "-ar",
                            "48000",
                            "-f",
                            "alsa",
                            "-i",
                            audio_device,
                        ]
                    )

                cmd_local.extend(
                    [
                        "-c:v",
                        "h264_v4l2m2m" if use_hw_encoder else "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-vf",
                        f"scale={size}",
                        "-r",
                        str(stream_fps),
                        "-b:v",
                        f"{stream_bitrate}k",
                        "-maxrate",
                        f"{stream_bitrate}k",
                        "-bufsize",
                        f"{stream_bitrate * 2}k",
                        "-g",
                        str(max(15, stream_fps)),
                    ]
                )
                if not use_hw_encoder:
                    cmd_local.extend(["-preset", x264_preset, "-tune", "zerolatency"])

                if include_audio:
                    if (
                        stream_mode in {"obs-srt", "obs-rtmp"}
                        or stream_audio_codec == "aac"
                    ):
                        cmd_local.extend(
                            [
                                "-af",
                                "aresample=async=1:first_pts=0",
                                "-c:a",
                                "aac",
                                "-b:a",
                                "128k",
                                "-ar",
                                "48000",
                                "-ac",
                                "2",
                            ]
                        )
                    else:
                        cmd_local.extend(
                            [
                                "-af",
                                "aresample=async=1:first_pts=0",
                                "-c:a",
                                "libopus",
                                "-b:a",
                                "96k",
                                "-ar",
                                "48000",
                                "-ac",
                                "2",
                            ]
                        )
                else:
                    cmd_local.extend(["-an"])

                if stream_mode == "obs-rtmp":
                    cmd_local.extend(["-flvflags", "no_duration_filesize"])

                cmd_local.extend(["-f", out_format, out_url])
                return cmd_local

            cmd = _build_cmd(stream_audio)

            def _spawn(command: list[str]) -> tuple[bool, str]:
                try:
                    self.proc = subprocess.Popen(
                        command,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    time.sleep(0.6)
                    if self.proc.poll() is not None:
                        err_text = ""
                        try:
                            if self.proc.stderr is not None:
                                err_text = (self.proc.stderr.read() or "").strip()
                        except Exception:
                            err_text = ""
                        self.proc = None
                        return False, err_text or "stream publisher exited immediately"
                    return True, ""
                except Exception as exc:
                    self.proc = None
                    return False, str(exc)

            ok, err = _spawn(cmd)
            if (not ok) and stream_audio:
                busy_hint = err.lower()
                if (
                    "device or resource busy" in busy_hint
                    or "resource busy" in busy_hint
                    or "cannot open audio device" in busy_hint
                ):
                    fallback_cmd = _build_cmd(False)
                    ok2, err2 = _spawn(fallback_cmd)
                    if ok2:
                        self.audio_reason = (
                            "stream audio disabled because capture device is busy"
                        )
                        self.audio_active = False
                        self.last_error = ""
                        return True, ""
                    err = err2

            if ok:
                self.last_error = ""
                self.audio_active = bool(stream_audio)
                return True, ""
            self.audio_active = False
            self.last_error = err
            return False, err

    def stop(self) -> None:
        with self.lock:
            proc = self.proc
            self.proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        with self.lock:
            self.audio_active = False


stream_publisher = StreamPublisher()


def _sync_audio_level_worker() -> None:
    # Keep meter capture stopped while recording or while stream publisher is using audio.
    suppress = bool(is_recording) or stream_publisher.is_active()
    if suppress:
        audio_level_worker.pause()
    else:
        audio_level_worker.resume()


def _input_channels_for_device(device: str) -> int:
    d = str(device or "").strip().lower()
    # dsnoop virtual input configured as mono in ~/.asoundrc
    if d == "picam_in":
        return 1
    return 2


def _overlay_enabled(settings: dict[str, Any]) -> bool:
    return bool(
        settings.get("peaking") or settings.get("zebras") or settings.get("falseColor")
    )


def _apply_overlays_rgb(frame_rgb, settings: dict[str, Any], tick: int):
    import numpy as np  # type: ignore

    out = frame_rgb.copy()
    rgb = out.astype(np.float32)
    luma = (
        (0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2])
        .clip(0, 255)
        .astype(np.uint8)
    )

    if settings.get("falseColor"):
        fc = np.zeros_like(out)
        fc[luma >= 245] = (255, 0, 0)
        fc[(luma >= 180) & (luma < 245)] = (255, 255, 0)
        fc[(luma >= 100) & (luma < 180)] = (0, 255, 0)
        fc[(luma >= 45) & (luma < 100)] = (255, 0, 255)
        fc[luma < 45] = (20, 20, 80)
        out = fc

    if settings.get("zebras"):
        yy, xx = np.indices(luma.shape)
        stripe = ((xx + yy + tick * 3) % 18) < 9
        high = luma >= 235
        mask = high & stripe
        out[mask] = (255, 255, 255)

    if settings.get("peaking"):
        if settings.get("peakingMono"):
            g = luma
            out = np.stack([g, g, g], axis=-1)
        gx = np.abs(np.diff(luma.astype(np.int16), axis=1, prepend=luma[:, :1]))
        gy = np.abs(np.diff(luma.astype(np.int16), axis=0, prepend=luma[:1, :]))
        mag = gx + gy
        edge = mag > 28
        # Thicken peaking traces cheaply for visibility.
        edge = (
            edge
            | np.roll(edge, 1, axis=0)
            | np.roll(edge, -1, axis=0)
            | np.roll(edge, 1, axis=1)
            | np.roll(edge, -1, axis=1)
            | np.roll(edge, 2, axis=0)
            | np.roll(edge, -2, axis=0)
            | np.roll(edge, 2, axis=1)
            | np.roll(edge, -2, axis=1)
        )
        # Color by confidence: stronger edges go yellow.
        strong = mag > 52
        out[edge] = (255, 32, 32)
        out[strong] = (255, 220, 40)

    return out


class RecorderBackend:
    def start(self, settings: dict[str, Any]) -> Path:
        raise NotImplementedError

    def stop(
        self, path: Path | None, preview_settings: dict[str, Any] | None = None
    ) -> None:
        raise NotImplementedError


class PlaceholderRecorderBackend(RecorderBackend):
    def start(self, settings: dict[str, Any]) -> Path:
        container = str(settings.get("container", "MP4")).lower()
        if container not in {"mp4", "mkv"}:
            container = "mp4"
        fname = make_record_filename(container)
        return CAPTURES_DIR / fname

    def stop(
        self, path: Path | None, preview_settings: dict[str, Any] | None = None
    ) -> None:
        if path is None:
            return
        finalize_placeholder_record(path)


class Picamera2RecorderBackend(RecorderBackend):
    def __init__(self) -> None:
        self.output_path: Path | None = None
        self.audio_path: Path | None = None
        self.fallback = PlaceholderRecorderBackend()
        self.using_fallback = False

    def start(self, settings: dict[str, Any]) -> Path:
        self.using_fallback = False

        container = str(settings.get("container", "MP4")).lower()
        if container not in {"mp4", "mkv"}:
            container = "mp4"
        target = CAPTURES_DIR / make_record_filename(container)

        try:
            from picamera2.encoders import H264Encoder  # type: ignore
            from picamera2.outputs import FfmpegOutput  # type: ignore

            rec_res = str(settings.get("recordResolution", "1080p")).strip().lower()
            if rec_res == "720p":
                size = (1280, 720)
            else:
                size = (1920, 1080)

            bitrate_mbps = int(settings.get("bitrate", 25) or 25)
            bitrate = max(4, bitrate_mbps) * 1_000_000

            if not camera_worker.apply_record_settings(settings):
                print(
                    "Recorder backend: apply_record_settings skipped/failed; using current camera mode"
                )

            encoder = H264Encoder(bitrate=bitrate)
            output = FfmpegOutput(str(target))
            if not camera_worker.start_recording(encoder, output):
                raise RuntimeError("camera worker recording start failed")
            # Recording sidecar needs exclusive access to capture device.
            audio_level_worker.pause()
            self.audio_path = audio_record_session.start(settings, target)
            self.output_path = target
            print(
                f"Recorder backend: picamera2 recording started ({size[0]}x{size[1]})"
            )
            return target
        except Exception as exc:
            print(
                f"Recorder backend: picamera2 start failed, fallback placeholder ({exc})"
            )
            self.using_fallback = True
            self.output_path = self.fallback.start(settings)
            return self.output_path

    def stop(
        self, path: Path | None, preview_settings: dict[str, Any] | None = None
    ) -> None:
        if self.using_fallback:
            self.fallback.stop(path, preview_settings)
            self.using_fallback = False
            return

        try:
            camera_worker.stop_recording()
            audio_path = audio_record_session.stop()
            if preview_settings is not None:
                camera_worker.apply_preview_settings(preview_settings)
            out = path or self.output_path
            if out is not None and audio_path is not None and audio_path.exists():
                mux_audio_with_video_format(out, audio_path, preview_settings or {})
            if out is not None:
                # Temporary thumbnail behavior until real frame extraction is added.
                thumb = THUMBS_DIR / f"{out.stem}.jpg"
                THUMBS_DIR.mkdir(parents=True, exist_ok=True)
                with frame_lock:
                    thumb.write_bytes(latest_frame)
            print("Recorder backend: picamera2 recording stopped")
        except Exception as exc:
            print(f"Recorder backend: stop failed ({exc})")
        finally:
            _sync_audio_level_worker()
            self.output_path = None
            self.audio_path = None


class CameraFrameWorker:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.mode = "placeholder"
        self.picam2 = None
        self.cam_lock = threading.Lock()
        self.record_lock = threading.Lock()
        self.recording_active = False

    @staticmethod
    def _size_from_res(res: str) -> tuple[int, int]:
        return (1280, 720) if str(res).strip().lower() == "720p" else (1920, 1080)

    @staticmethod
    def _fps_value(settings: dict[str, Any]) -> int:
        try:
            fps = int(round(float(settings.get("fps", 24)) or 24))
        except Exception:
            fps = 24
        if fps <= 0:
            fps = 24
        return fps

    @staticmethod
    def _shutter_us(settings: dict[str, Any], fps: int) -> int | None:
        shutter_mode = str(settings.get("shutterMode", "")).strip().lower()
        shutter_raw = str(settings.get("shutter", "")).strip()

        # Angle-based mode (future-friendly): shutter stores degrees (e.g. "180").
        if shutter_mode in {"angle", "angles", "deg", "degree", "degrees"}:
            try:
                angle = float(shutter_raw)
                if angle > 0 and fps > 0:
                    return int((angle / 360.0) * (1_000_000.0 / float(fps)))
            except Exception:
                pass

        # Existing mode: fraction string like "1/48".
        if "/" in shutter_raw:
            parts = shutter_raw.split("/", 1)
            try:
                num = float(parts[0])
                den = float(parts[1])
                if den > 0:
                    return int((num / den) * 1_000_000.0)
            except Exception:
                return None

        # Fallback: if shutter is a plain number, treat it as angle degrees.
        try:
            angle = float(shutter_raw)
            if angle > 0 and fps > 0:
                return int((angle / 360.0) * (1_000_000.0 / float(fps)))
        except Exception:
            return None
        return None

    @staticmethod
    def _iso_to_gain(iso: Any) -> float | None:
        try:
            iso_val = float(iso)
            # Approx baseline: ISO100 ~= gain 1.0
            gain = max(1.0, iso_val / 100.0)
            return min(gain, 16.0)
        except Exception:
            return None

    def _apply_controls_locked(self, settings: dict[str, Any], fps: int) -> None:
        if self.picam2 is None:
            return

        iso_gain = self._iso_to_gain(settings.get("iso", 800))
        shutter_us = self._shutter_us(settings, fps)
        wb = str(settings.get("wb", "auto"))
        kelvin = int(settings.get("kelvin", 5600) or 5600)
        tint_raw = str(settings.get("tint", "0")).replace("+", "").strip()
        metering = str(settings.get("metering", "Matrix")).strip().lower()
        flicker = str(settings.get("flicker", "Off")).strip().lower()

        try:
            tint_val = float(tint_raw)
        except Exception:
            tint_val = 0.0
        tint_val = max(-50.0, min(50.0, tint_val))
        tint_gain = 1.0 + (tint_val / 100.0)
        tint_gain = max(0.6, min(1.5, tint_gain))

        # Apply manual exposure controls.
        exposure_ctrl: dict[str, Any] = {}
        if iso_gain is not None:
            exposure_ctrl["AnalogueGain"] = iso_gain
        if shutter_us is not None:
            exposure_ctrl["ExposureTime"] = max(50, shutter_us)
        if exposure_ctrl:
            try:
                self.picam2.set_controls(exposure_ctrl)
            except Exception as exc:
                print(f"Camera worker: exposure controls skipped ({exc})")

        wb_key = wb.strip().lower()
        wb_presets = {
            "daylight": 5600,
            "cloudy": 6500,
            "tungsten": 3200,
            "incandescent": 3200,
            "fluorescent": 4300,
        }
        try:
            if wb_key == "auto":
                self.picam2.set_controls({"AwbEnable": True})
            elif wb_key == "manual":
                self.picam2.set_controls(
                    {
                        "AwbEnable": False,
                        "ColourTemperature": max(2500, min(10000, kelvin)),
                        "ColourGains": (tint_gain, tint_gain),
                    }
                )
            elif wb_key in wb_presets:
                self.picam2.set_controls(
                    {
                        "AwbEnable": False,
                        "ColourTemperature": wb_presets[wb_key],
                        "ColourGains": (tint_gain, tint_gain),
                    }
                )
            else:
                self.picam2.set_controls({"AwbEnable": True})
        except Exception as exc:
            print(f"Camera worker: wb controls skipped ({exc})")

        # Metering and flicker are best-effort and may vary by libcamera build.
        try:
            from libcamera import controls  # type: ignore

            ctrl: dict[str, Any] = {}
            metering_map = {
                "matrix": controls.AeMeteringModeEnum.Matrix,
                "centreweighted": controls.AeMeteringModeEnum.CentreWeighted,
                "centerweighted": controls.AeMeteringModeEnum.CentreWeighted,
                "spot": controls.AeMeteringModeEnum.Spot,
            }
            m_val = metering_map.get(metering)
            if m_val is not None:
                ctrl["AeMeteringMode"] = m_val

            if flicker == "50hz":
                ctrl["AeFlickerMode"] = controls.AeFlickerModeEnum.FlickerManual
                ctrl["AeFlickerPeriod"] = 10000
            elif flicker == "60hz":
                ctrl["AeFlickerMode"] = controls.AeFlickerModeEnum.FlickerManual
                ctrl["AeFlickerPeriod"] = 8333
            else:
                ctrl["AeFlickerMode"] = controls.AeFlickerModeEnum.FlickerOff

            if ctrl:
                self.picam2.set_controls(ctrl)
        except Exception:
            pass

    def _reconfigure_locked(self, size: tuple[int, int], fps: int) -> bool:
        if self.picam2 is None:
            return False
        try:
            cfg = self.picam2.create_preview_configuration(
                main={"size": size}, controls={"FrameRate": float(fps)}
            )
            self.picam2.stop()
            self.picam2.configure(cfg)
            self.picam2.start()
            return True
        except Exception as exc:
            print(f"Camera worker: reconfigure failed ({exc})")
            return False

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.stop_recording()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.2)
        if self.picam2 is not None:
            try:
                self.picam2.stop()
            except Exception:
                pass
            self.picam2 = None

    def _run(self) -> None:
        global latest_frame, latest_histogram
        if os.name != "nt":
            try:
                from picamera2 import Picamera2  # type: ignore
                import numpy as np  # type: ignore
                from PIL import Image  # type: ignore

                picam2 = Picamera2()
                config = picam2.create_preview_configuration(main={"size": (1280, 720)})
                picam2.configure(config)
                picam2.start()
                self.picam2 = picam2
                self.mode = "picamera2"
                print("Camera worker: picamera2 preview active (1280x720)")
                hist_counter = 0
                tick = 0
                last_overlay_frame = None
                while not self.stop_event.is_set() and not shutdown_flag.is_set():
                    tick += 1
                    arr = None
                    with state_lock:
                        local_settings = dict(settings_cache)
                    use_overlay = _overlay_enabled(local_settings)
                    heavy_overlay = bool(
                        local_settings.get("falseColor") or local_settings.get("zebras")
                    )
                    overlay_quality = str(
                        local_settings.get("overlayQuality", "medium")
                    ).lower()
                    if overlay_quality == "low":
                        overlay_interval = 5 if heavy_overlay else 3
                        heavy_downscale = 3
                        jpeg_quality = 76
                    elif overlay_quality == "high":
                        overlay_interval = 2 if heavy_overlay else 1
                        heavy_downscale = 1
                        jpeg_quality = 88
                    else:
                        overlay_interval = 3 if heavy_overlay else 2
                        heavy_downscale = 2
                        jpeg_quality = 82

                    if use_overlay:
                        if (
                            tick % overlay_interval
                        ) != 0 and last_overlay_frame is not None:
                            frame = last_overlay_frame
                        else:
                            try:
                                with self.cam_lock:
                                    arr = picam2.capture_array("main")
                                rgb = arr[..., :3] if arr.ndim == 3 else arr
                                if heavy_overlay and heavy_downscale > 1:
                                    rgb_small = rgb[
                                        ::heavy_downscale, ::heavy_downscale
                                    ]
                                    out_small = _apply_overlays_rgb(
                                        rgb_small, local_settings, tick
                                    )
                                    out = np.repeat(
                                        np.repeat(out_small, heavy_downscale, axis=0),
                                        heavy_downscale,
                                        axis=1,
                                    )
                                    out = out[: rgb.shape[0], : rgb.shape[1]]
                                else:
                                    out = _apply_overlays_rgb(rgb, local_settings, tick)
                                buf = io.BytesIO()
                                Image.fromarray(out).save(
                                    buf, format="JPEG", quality=jpeg_quality
                                )
                                frame = buf.getvalue()
                                last_overlay_frame = frame
                            except Exception:
                                buf = io.BytesIO()
                                with self.cam_lock:
                                    picam2.capture_file(buf, format="jpeg")
                                frame = buf.getvalue()
                    else:
                        buf = io.BytesIO()
                        with self.cam_lock:
                            picam2.capture_file(buf, format="jpeg")
                        frame = buf.getvalue()
                        last_overlay_frame = None

                    if frame:
                        with frame_lock:
                            latest_frame = frame

                    hist_counter += 1
                    if hist_counter % 4 == 0:
                        try:
                            if arr is None:
                                with self.cam_lock:
                                    arr = picam2.capture_array("main")
                            # Downsample for speed, then compute luma histogram.
                            arr_ds = arr[::4, ::4]
                            if arr_ds.ndim == 3 and arr_ds.shape[2] >= 3:
                                rgb = arr_ds[..., :3].astype(np.float32)
                                luma = (
                                    (
                                        0.2126 * rgb[..., 0]
                                        + 0.7152 * rgb[..., 1]
                                        + 0.0722 * rgb[..., 2]
                                    )
                                    .clip(0, 255)
                                    .astype(np.uint8)
                                )
                            else:
                                luma = arr_ds.astype(np.uint8)
                            bins = np.bincount(luma.reshape(-1), minlength=256)[:256]
                            with hist_lock:
                                latest_histogram = bins.astype(int).tolist()
                        except Exception:
                            pass
                    time.sleep(1.0 / 15.0)
                picam2.stop()
                self.picam2 = None
                return
            except Exception as exc:
                self.picam2 = None
                print(
                    f"Camera worker: picamera2 unavailable, using placeholder frames ({exc})"
                )

        self.mode = "placeholder"
        print("Camera worker: placeholder frame mode")
        while not self.stop_event.is_set() and not shutdown_flag.is_set():
            with frame_lock:
                latest_frame = FRAME_JPEG
            with hist_lock:
                latest_histogram = [0] * 256
            time.sleep(0.2)

    def apply_preview_settings(self, settings: dict[str, Any]) -> bool:
        if self.picam2 is None:
            return False
        if self.recording_active:
            return False
        size = self._size_from_res(str(settings.get("resolution", "720p")))
        fps = self._fps_value(settings)
        with self.cam_lock:
            ok = self._reconfigure_locked(size, fps)
            if ok:
                self._apply_controls_locked(settings, fps)
            return ok

    def apply_record_settings(self, settings: dict[str, Any]) -> bool:
        if self.picam2 is None:
            return False
        if self.recording_active:
            return False
        size = self._size_from_res(str(settings.get("recordResolution", "1080p")))
        fps = self._fps_value(settings)
        with self.cam_lock:
            ok = self._reconfigure_locked(size, fps)
            if ok:
                self._apply_controls_locked(settings, fps)
            return ok

    def start_recording(self, encoder, output) -> bool:
        with self.record_lock:
            if self.picam2 is None:
                return False
            last_err = None
            for _ in range(8):
                try:
                    with self.cam_lock:
                        self.picam2.start_recording(encoder, output)
                    self.recording_active = True
                    return True
                except Exception as exc:
                    last_err = exc
                    time.sleep(0.2)
            print(f"Camera worker: start_recording failed ({last_err})")
            return False

    def stop_recording(self) -> None:
        with self.record_lock:
            if self.picam2 is None or not self.recording_active:
                return
            try:
                with self.cam_lock:
                    self.picam2.stop_recording()
            except Exception as exc:
                print(f"Camera worker: stop_recording failed ({exc})")
            finally:
                self.recording_active = False

    def status(self) -> dict[str, Any]:
        running = self.thread is not None and self.thread.is_alive()
        rec_mode = recorder_backend.__class__.__name__.replace(
            "RecorderBackend", ""
        ).lower()
        return {
            "mode": self.mode,
            "running": running,
            "recording": is_recording,
            "recorder": rec_mode,
            "recorderReason": recorder_backend_reason,
            "hostOs": os.name,
        }


camera_worker = CameraFrameWorker()
recorder_backend: RecorderBackend = PlaceholderRecorderBackend()
recorder_backend_reason = "placeholder default"


def select_recorder_backend() -> RecorderBackend:
    global recorder_backend_reason
    if os.name == "nt":
        recorder_backend_reason = "windows host uses placeholder backend"
        return PlaceholderRecorderBackend()
    try:
        import picamera2  # type: ignore  # noqa: F401

        recorder_backend_reason = "picamera2 import ok"
        print("Recorder backend selected: picamera2")
        return Picamera2RecorderBackend()
    except Exception as exc:
        recorder_backend_reason = f"picamera2 import failed: {exc}"
        print("Recorder backend selected: placeholder")
        return PlaceholderRecorderBackend()


NOISY_PATHS = (
    "/api/stats",
    "/api/audio",
    "/stream",
    "/api/camera/status",
    "/frame.jpg",
)


class AccessLogPathFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for path in NOISY_PATHS:
            if f'"GET {path}' in msg:
                return False
        return True


def load_settings() -> dict[str, Any]:
    if not SETTINGS_PATH.exists():
        return DEFAULT_CONFIG.copy()
    try:
        with SETTINGS_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_settings(data)
    except Exception:
        return DEFAULT_CONFIG.copy()


def save_settings(cfg: dict[str, Any]) -> None:
    with SETTINGS_PATH.open("w", encoding="utf-8") as f:
        json.dump(normalize_settings(cfg), f, indent=2)


def list_captures() -> list[dict[str, Any]]:
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    for p in sorted(
        CAPTURES_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True
    ):
        if not p.is_file():
            continue
        ext = p.suffix.lower().lstrip(".")
        if ext not in {"mp4", "mkv", "mov"}:
            continue
        thumb = THUMBS_DIR / f"{p.stem}.jpg"
        out.append(
            {
                "name": p.name,
                "size": p.stat().st_size,
                "date": datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
                "thumbnail": f"/captures/thumbnails/{thumb.name}"
                if thumb.exists()
                else "",
                "extension": ext,
            }
        )
    return out


def read_cpu_temp_c() -> float:
    # Raspberry Pi default thermal path.
    candidates = [
        "/sys/class/thermal/thermal_zone0/temp",
        "/sys/class/hwmon/hwmon0/temp1_input",
    ]
    for p in candidates:
        try:
            raw = Path(p).read_text(encoding="utf-8").strip()
            val = float(raw)
            # Most Linux thermal files are milli-degrees C.
            if val > 1000:
                val = val / 1000.0
            if 0.0 <= val <= 150.0:
                return val
        except Exception:
            continue
    return 0.0


def read_memory_free_gb() -> float:
    try:
        with Path("/proc/meminfo").open("r", encoding="utf-8") as f:
            lines = f.readlines()
        info = {}
        for line in lines:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            info[k.strip()] = v.strip()
        # Prefer MemAvailable for realistic free memory.
        kb_str = info.get("MemAvailable", "0 kB").split()[0]
        kb = float(kb_str)
        return kb / (1024.0 * 1024.0)
    except Exception:
        return 0.0


def read_disk_bytes() -> tuple[int, int]:
    try:
        usage = shutil.disk_usage(str(ROOT))
        return int(usage.free), int(usage.total)
    except Exception:
        return 0, 0


def _run_vcgencmd(args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["vcgencmd", *args],
            capture_output=True,
            text=True,
            timeout=0.8,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def read_voltage_v() -> float:
    out = _run_vcgencmd(["measure_volts"])  # e.g. volt=0.8700V
    if not out:
        return 0.0
    try:
        if "=" in out:
            out = out.split("=", 1)[1]
        out = out.strip().rstrip("Vv")
        return float(out)
    except Exception:
        return 0.0


def read_throttled_flag() -> bool:
    out = _run_vcgencmd(["get_throttled"])  # e.g. throttled=0x50005
    if not out:
        return False
    try:
        raw = out.split("=", 1)[1].strip().lower()
        if raw.startswith("0x"):
            val = int(raw, 16)
        else:
            val = int(raw)
        # Active under-voltage / throttling / temp-limit flags (low nibble)
        active_mask = 0x1 | 0x2 | 0x4 | 0x8
        return (val & active_mask) != 0
    except Exception:
        return False


def make_record_filename(container: str) -> str:
    ext = str(container or "").strip().lower()
    if ext not in {"mp4", "mkv"}:
        ext = "mp4"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"CLIP_{ts}.{ext}"


def mux_audio_with_video(video_path: Path, audio_path: Path) -> None:
    if (not video_path.exists()) or (not audio_path.exists()):
        return
    merged = video_path.with_suffix(f".mux{video_path.suffix}")
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_path),
                "-i",
                str(audio_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                str(merged),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and merged.exists() and merged.stat().st_size > 0:
            merged.replace(video_path)
        else:
            merged.unlink(missing_ok=True)
    except Exception as exc:
        print(f"Mux audio/video failed ({exc})")
        merged.unlink(missing_ok=True)
    finally:
        audio_path.unlink(missing_ok=True)


def mux_audio_with_video_format(
    video_path: Path, audio_path: Path, settings: dict[str, Any]
) -> None:
    if (not video_path.exists()) or (not audio_path.exists()):
        return

    audio_format = str(settings.get("audioFormat", "AAC") or "AAC").strip().lower()
    ext = video_path.suffix.lower()
    use_float = audio_format == "32-bit float"
    low_cut = bool(settings.get("lowCut", True))
    low_cut_hz = int(settings.get("lowCutHz", 100) or 100)
    hum_filter = str(settings.get("humFilter", "Off") or "Off").strip()
    hum_harmonics = bool(settings.get("humHarmonics", True))
    try:
        gain_raw = int(settings.get("audioGain", 50) or 50)
    except Exception:
        gain_raw = 50
    gain_raw = max(0, min(100, gain_raw))
    if gain_raw <= 50:
        # 0..50 => -24dB..0dB
        db = -24.0 + (gain_raw / 50.0) * 24.0
    else:
        # 50..100 => 0dB..+18dB
        db = ((gain_raw - 50) / 50.0) * 18.0
    gain_mult = 10 ** (db / 20.0)

    audio_codec = "aac"
    audio_bitrate = ["-b:a", "192k"]
    if use_float and ext in {".mkv", ".mov"}:
        audio_codec = "pcm_f32le"
        audio_bitrate = []
    elif use_float:
        print(
            "Audio format 32-bit Float selected with MP4; using AAC for container compatibility"
        )

    merged = video_path.with_suffix(f".mux{video_path.suffix}")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        audio_codec,
    ]
    audio_filters = [f"volume={gain_mult:.3f}"]
    if low_cut:
        audio_filters.append(f"highpass=f={low_cut_hz}")
    if hum_filter == "50Hz":
        audio_filters.append("bandreject=f=50:w=3")
        if hum_harmonics:
            audio_filters.extend(["bandreject=f=100:w=4", "bandreject=f=150:w=5"])
    elif hum_filter == "60Hz":
        audio_filters.append("bandreject=f=60:w=3")
        if hum_harmonics:
            audio_filters.extend(["bandreject=f=120:w=4", "bandreject=f=180:w=5"])
    cmd[cmd.index("-c:a") : cmd.index("-c:a")] = ["-filter:a", ",".join(audio_filters)]
    cmd.extend(audio_bitrate)
    cmd.extend(["-shortest", str(merged)])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and merged.exists() and merged.stat().st_size > 0:
            merged.replace(video_path)
        else:
            merged.unlink(missing_ok=True)
    except Exception as exc:
        print(f"Mux audio/video failed ({exc})")
        merged.unlink(missing_ok=True)
    finally:
        audio_path.unlink(missing_ok=True)


def _parse_arecord_l() -> list[dict[str, str]]:
    try:
        proc = subprocess.run(
            ["arecord", "-l"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except Exception:
        return []

    if proc.returncode != 0:
        return []

    import re

    devices: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        m = re.search(r"card\s+(\d+)\s*:\s*([^,]+),\s*device\s+(\d+)\s*:\s*(.+)$", line)
        if not m:
            continue
        card, card_name, dev, dev_name = m.groups()
        value = f"plughw:{card},{dev}"
        if value in seen:
            continue
        seen.add(value)
        label = f"{card_name.strip()} ({value})"
        devices.append({"label": label, "value": value})
    return devices


def _parse_arecord_L() -> list[dict[str, str]]:
    try:
        proc = subprocess.run(
            ["arecord", "-L"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except Exception:
        return []

    if proc.returncode != 0:
        return []

    out = proc.stdout or ""
    lines = out.splitlines()
    devices: list[dict[str, str]] = []
    seen: set[str] = set()

    i = 0
    while i < len(lines):
        line = lines[i]
        if line and (not line.startswith(" ")) and (not line.startswith("\t")):
            value = line.strip()
            if value and value not in seen:
                desc = ""
                if i + 1 < len(lines) and lines[i + 1].startswith(" "):
                    desc = lines[i + 1].strip()
                seen.add(value)
                label = f"{value} - {desc}" if desc else value
                devices.append({"label": label, "value": value})
        i += 1
    return devices


def list_audio_devices() -> list[dict[str, str]]:
    devices = _parse_arecord_l()
    if not devices:
        devices = _parse_arecord_L()

    fallback = [{"label": "Default ALSA Input (default)", "value": "default"}]
    if not devices:
        return fallback

    if not any(d.get("value") == "default" for d in devices):
        devices.insert(0, fallback[0])
    return devices


def _split_escaped_colon(raw: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    esc = False
    for ch in raw:
        if esc:
            buf.append(ch)
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == ":":
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _nmcli_available() -> bool:
    return os.name != "nt" and shutil.which("nmcli") is not None


def _run_nmcli(args: list[str], timeout: float = 4.0) -> tuple[bool, str, str]:
    def _run(cmd: list[str]) -> tuple[bool, str, str]:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except Exception as exc:
            return False, "", str(exc)
        ok_local = proc.returncode == 0
        return ok_local, (proc.stdout or ""), (proc.stderr or "")

    # First try regular nmcli.
    try:
        cmd = ["nmcli", *args]
        ok, out, err = _run(cmd)
    except Exception as exc:
        return False, "", str(exc)

    # If blocked by privileges, retry with sudo -n for universal service installs.
    if (not ok) and (
        "Insufficient privileges" in err or "not authorized" in err.lower()
    ):
        return _run(["sudo", "-n", "nmcli", *args])
    return ok, out, err


def _wifi_device() -> str:
    ok, out, _ = _run_nmcli(["-t", "-f", "DEVICE,TYPE", "device", "status"])
    if not ok:
        return ""
    for line in out.splitlines():
        parts = _split_escaped_colon(line)
        if len(parts) >= 2 and parts[1] == "wifi":
            return parts[0]
    return ""


def _active_wifi_connection(device: str) -> tuple[str, bool]:
    ok, out, _ = _run_nmcli(
        ["-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"]
    )
    if not ok:
        return "", False
    for line in out.splitlines():
        parts = _split_escaped_colon(line)
        if len(parts) < 3:
            continue
        name, conn_type, dev = parts[0], parts[1], parts[2]
        if conn_type in {"802-11-wireless", "wifi"} and dev == device:
            ok_mode, mode_out, _ = _run_nmcli(
                ["-t", "-g", "802-11-wireless.mode", "connection", "show", name]
            )
            mode = mode_out.strip().lower() if ok_mode else ""
            return name, mode == "ap"
    return "", False


def _active_wifi_connections(device: str) -> list[tuple[str, bool]]:
    ok, out, _ = _run_nmcli(
        ["-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"]
    )
    if not ok:
        return []
    rows: list[tuple[str, bool]] = []
    for line in out.splitlines():
        parts = _split_escaped_colon(line)
        if len(parts) < 3:
            continue
        name, conn_type, dev = parts[0], parts[1], parts[2]
        if dev != device or conn_type not in {"802-11-wireless", "wifi"}:
            continue
        ok_mode, mode_out, _ = _run_nmcli(
            ["-t", "-g", "802-11-wireless.mode", "connection", "show", name]
        )
        mode = mode_out.strip().lower() if ok_mode else ""
        rows.append((name, mode == "ap"))
    return rows


def _active_wifi_ssid() -> str:
    ok, out, _ = _run_nmcli(["-t", "-f", "IN-USE,SSID", "device", "wifi", "list"])
    if not ok:
        return ""
    for line in out.splitlines():
        parts = _split_escaped_colon(line)
        if len(parts) < 2:
            continue
        if parts[0].strip() == "*":
            return parts[1].strip()
    return ""


def _default_hotspot_ssid() -> str:
    host = socket.gethostname() or "picam"
    host = (host or "picam").strip().replace(" ", "-")
    return f"picam-{host}"[:31]


def _start_hotspot_internal(ssid: str, password: str) -> tuple[bool, str]:
    ssid = str(ssid or "").strip()
    password = str(password or "")
    if not ssid:
        ssid = _default_hotspot_ssid()
    if len(password) < 8:
        return False, "invalid hotspot credentials"

    device = _wifi_device()
    if not device:
        return False, "no wifi device"

    profile = f"picam-hotspot-{device}"
    ok_exists, _, _ = _run_nmcli(["connection", "show", profile], timeout=8.0)
    if not ok_exists:
        ok_add, _, err_add = _run_nmcli(
            [
                "connection",
                "add",
                "type",
                "wifi",
                "ifname",
                device,
                "con-name",
                profile,
                "autoconnect",
                "no",
                "ssid",
                ssid,
            ],
            timeout=20.0,
        )
        if not ok_add:
            return False, (err_add or "").strip()

    _run_nmcli(
        ["connection", "modify", profile, "802-11-wireless.mode", "ap"], timeout=10.0
    )
    _run_nmcli(
        ["connection", "modify", profile, "802-11-wireless.band", "bg"], timeout=10.0
    )
    _run_nmcli(
        ["connection", "modify", profile, "802-11-wireless.ssid", ssid], timeout=10.0
    )
    _run_nmcli(
        [
            "connection",
            "modify",
            profile,
            "wifi-sec.key-mgmt",
            "wpa-psk",
            "wifi-sec.psk",
            password,
        ],
        timeout=12.0,
    )
    _run_nmcli(["connection", "modify", profile, "ipv4.method", "shared"], timeout=10.0)
    _run_nmcli(["connection", "modify", profile, "ipv6.method", "ignore"], timeout=10.0)
    ok_up, _, err_up = _run_nmcli(
        ["connection", "up", profile, "ifname", device], timeout=25.0
    )
    return ok_up, (err_up or "").strip()


def finalize_placeholder_record(path: Path) -> None:
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(b"PICAMV3_PLACEHOLDER_RECORDING\n")
    thumb = THUMBS_DIR / f"{path.stem}.jpg"
    thumb.write_bytes(FRAME_JPEG)


@app.on_event("startup")
def startup() -> None:
    global settings_cache, recorder_backend
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    settings_cache = load_settings()

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogPathFilter) for f in access_logger.filters):
        access_logger.addFilter(AccessLogPathFilter())

    recorder_backend = select_recorder_backend()

    camera_worker.start()
    audio_level_worker.start()
    camera_worker.apply_preview_settings(settings_cache)

    def _auto_hotspot_boot_guard() -> None:
        if not _nmcli_available():
            return
        time.sleep(20.0)
        for _ in range(8):
            with state_lock:
                cfg = dict(settings_cache)
            if not bool(cfg.get("autoHotspot", True)):
                return

            device = _wifi_device()
            if not device:
                time.sleep(15.0)
                continue

            active_name, is_ap = _active_wifi_connection(device)
            if is_ap:
                return

            ok_stat, out_stat, _ = _run_nmcli(
                ["-t", "-f", "DEVICE,STATE", "device", "status"]
            )
            connected = False
            if ok_stat:
                for line in out_stat.splitlines():
                    parts = _split_escaped_colon(line)
                    if (
                        len(parts) >= 2
                        and parts[0] == device
                        and parts[1] == "connected"
                    ):
                        connected = True
                        break
            if (
                connected
                and active_name
                and (not active_name.startswith("picam-hotspot-"))
            ):
                return

            ssid = str(cfg.get("hotspotSSID", "") or "").strip()
            password = str(cfg.get("hotspotPassword", "") or "")
            ok_ap, err_ap = _start_hotspot_internal(ssid, password)
            if ok_ap:
                print("Auto-hotspot: started AP due to missing client Wi-Fi")
                return

            print(f"Auto-hotspot: attempt failed ({err_ap})")
            time.sleep(15.0)

    threading.Thread(target=_auto_hotspot_boot_guard, daemon=True).start()


@app.on_event("shutdown")
def on_shutdown() -> None:
    shutdown_flag.set()
    stream_publisher.stop()
    audio_record_session.stop()
    audio_level_worker.stop()
    camera_worker.stop()


CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/captures", StaticFiles(directory=str(CAPTURES_DIR)), name="captures")


@app.get("/ping")
def ping() -> PlainTextResponse:
    return PlainTextResponse("pong")


@app.get("/api/config")
def get_config() -> JSONResponse:
    with state_lock:
        return JSONResponse(settings_cache)


@app.get("/api/camera/status")
def camera_status() -> JSONResponse:
    return JSONResponse(camera_worker.status())


@app.post("/api/config")
def update_config(payload: dict[str, Any]) -> JSONResponse:
    global settings_cache
    with state_lock:
        merged = DEFAULT_CONFIG.copy()
        merged.update(settings_cache)
        merged.update(payload)
        merged = normalize_settings(merged)
        settings_cache = merged
        save_settings(settings_cache)
        active_recording = is_recording
        response_settings = dict(settings_cache)

    if not active_recording:
        camera_worker.apply_preview_settings(response_settings)

    return JSONResponse(response_settings)


@app.post("/api/record")
def toggle_record() -> JSONResponse:
    global is_recording, record_started_at, record_started_fps, record_last_path
    with state_lock:
        if not is_recording:
            try:
                record_last_path = recorder_backend.start(settings_cache)
                is_recording = True
                record_started_at = time.time()
                record_started_fps = max(1, int(settings_cache.get("fps", 24) or 24))
                _sync_audio_level_worker()
            except Exception as exc:
                print(f"Recorder start failed: {exc}")
                is_recording = False
                record_started_at = None
                record_started_fps = max(1, int(settings_cache.get("fps", 24) or 24))
                record_last_path = None
        else:
            stop_requested_at = time.time()
            try:
                preview_settings = dict(settings_cache)
                recorder_backend.stop(record_last_path, preview_settings)

                if record_started_at is not None:
                    elapsed_sec = max(0.0, stop_requested_at - record_started_at)
                    added_frames = int(round(elapsed_sec * max(1, record_started_fps)))
                    base_frames = int(settings_cache.get("timecodeFrames", 0) or 0)
                    settings_cache["timecodeFrames"] = max(
                        0, base_frames + added_frames
                    )
                    save_settings(settings_cache)
            except Exception as exc:
                print(f"Recorder stop failed: {exc}")
            finally:
                try:
                    camera_worker.apply_preview_settings(dict(settings_cache))
                except Exception as exc:
                    print(f"Preview recover after stop failed: {exc}")
                is_recording = False
                record_started_at = None
                record_started_fps = max(1, int(settings_cache.get("fps", 24) or 24))
                record_last_path = None
                _sync_audio_level_worker()
        return JSONResponse({"recording": is_recording})


@app.get("/api/captures")
def captures() -> JSONResponse:
    return JSONResponse(list_captures())


@app.delete("/api/captures")
def delete_capture(name: str = Query(default="")) -> JSONResponse:
    target = (CAPTURES_DIR / name).resolve()
    if not name or CAPTURES_DIR.resolve() not in target.parents:
        raise HTTPException(status_code=400, detail="invalid capture name")
    ok = False
    if target.exists() and target.is_file():
        target.unlink(missing_ok=True)
        thumb = THUMBS_DIR / f"{target.stem}.jpg"
        thumb.unlink(missing_ok=True)
        ok = True
    return JSONResponse({"success": ok})


@app.post("/api/captures/download")
def download_captures_zip(payload: dict[str, Any]) -> FileResponse:
    raw_files = payload.get("files") if isinstance(payload, dict) else None
    names = [str(n or "").strip() for n in (raw_files or [])]
    names = [n for n in names if n]
    if not names:
        raise HTTPException(status_code=400, detail="no files requested")

    unique_names = list(dict.fromkeys(names))
    files_to_zip: list[Path] = []
    for name in unique_names:
        target = (CAPTURES_DIR / name).resolve()
        if CAPTURES_DIR.resolve() not in target.parents:
            raise HTTPException(status_code=400, detail=f"invalid capture name: {name}")
        if target.exists() and target.is_file():
            files_to_zip.append(target)

    if not files_to_zip:
        raise HTTPException(status_code=404, detail="no capture files found")

    fd, temp_zip = tempfile.mkstemp(prefix="picam_captures_", suffix=".zip")
    os.close(fd)
    temp_zip_path = Path(temp_zip)
    with zipfile.ZipFile(
        temp_zip_path, mode="w", compression=zipfile.ZIP_DEFLATED
    ) as zf:
        for file_path in files_to_zip:
            zf.write(file_path, arcname=file_path.name)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    download_name = f"PiCam_Captures_{ts}.zip"
    return FileResponse(
        str(temp_zip_path),
        media_type="application/zip",
        filename=download_name,
        background=BackgroundTask(lambda: temp_zip_path.unlink(missing_ok=True)),
    )


@app.get("/frame.jpg")
def frame_jpg() -> Response:
    with frame_lock:
        frame = latest_frame
    return Response(content=frame, media_type="image/jpeg")


async def mjpeg_generator(request: Request):
    boundary = b"--frame\r\n"
    header = b"Content-Type: image/jpeg\r\n\r\n"
    try:
        while True:
            if shutdown_flag.is_set():
                break
            if await request.is_disconnected():
                break
            with frame_lock:
                frame = latest_frame
            yield boundary + header + frame + b"\r\n"
            await asyncio.sleep(1.0 / 12.0)
    except asyncio.CancelledError:
        return


@app.get("/stream")
def stream(request: Request) -> StreamingResponse:
    return StreamingResponse(
        mjpeg_generator(request),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Connection": "close", "Cache-Control": "no-store"},
    )


# Placeholder endpoints to keep existing frontend from crashing during MVP.
@app.get("/api/stats")
def stats() -> JSONResponse:
    with hist_lock:
        hist = list(latest_histogram)
    disk_free, disk_total = read_disk_bytes()
    voltage = read_voltage_v()
    throttled = read_throttled_flag()
    with state_lock:
        audio_enabled = bool(settings_cache.get("audioEnabled", False))
    audio_status = audio_level_worker.get_status(audio_enabled)
    return JSONResponse(
        {
            "cpuTemp": read_cpu_temp_c(),
            "voltage": voltage,
            "diskFree": disk_free,
            "diskTotal": max(1, disk_total),
            "memoryFree": read_memory_free_gb(),
            "isThrottled": throttled,
            "audioLevels": audio_level_worker.get_levels(),
            "audioStatus": audio_status,
            "histogram": hist,
        }
    )


@app.get("/api/audio")
def audio_levels() -> JSONResponse:
    return JSONResponse(audio_level_worker.get_levels())


@app.get("/api/audio/devices")
def audio_devices() -> JSONResponse:
    return JSONResponse(list_audio_devices())


@app.get("/api/wifi/status")
def wifi_status() -> JSONResponse:
    if not _nmcli_available():
        return JSONResponse(
            {
                "supported": False,
                "connected": False,
                "ssid": "",
                "device": "",
                "ip": "",
                "error": "nmcli not found",
                "mode": "client",
                "hotspot": False,
            }
        )

    device = _wifi_device()
    if not device:
        return JSONResponse(
            {
                "supported": True,
                "connected": False,
                "ssid": "",
                "device": "",
                "ip": "",
                "error": "no wifi device",
                "mode": "client",
                "hotspot": False,
            }
        )

    ok_stat, out_stat, err_stat = _run_nmcli(
        ["-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status"]
    )
    connected = False
    ssid = ""
    if ok_stat:
        for line in out_stat.splitlines():
            parts = _split_escaped_colon(line)
            if len(parts) < 3:
                continue
            if parts[0] == device:
                connected = parts[1] == "connected"
                ssid = parts[2] if parts[2] != "--" else ""
                break

    ok_ip, out_ip, _ = _run_nmcli(["-t", "-g", "IP4.ADDRESS", "device", "show", device])
    ip = ""
    if ok_ip and out_ip.strip():
        ip = out_ip.strip().splitlines()[0].split("/")[0].strip()

    active_name, hotspot = _active_wifi_connection(device)
    mode = "hotspot" if hotspot else "client"
    live_ssid = _active_wifi_ssid()
    if live_ssid:
        ssid = live_ssid
    elif not ssid and active_name:
        ssid = active_name

    prefix = f"netplan-{device}-"
    if ssid.startswith(prefix):
        ssid = ssid[len(prefix) :]

    return JSONResponse(
        {
            "supported": True,
            "connected": connected,
            "ssid": ssid,
            "device": device,
            "ip": ip,
            "error": "" if ok_stat else err_stat.strip(),
            "mode": mode,
            "hotspot": hotspot,
        }
    )


@app.get("/api/wifi/scan")
def wifi_scan() -> JSONResponse:
    if not _nmcli_available():
        return JSONResponse([])

    def _scan_nm_once(wait_s: float) -> dict[str, dict[str, Any]]:
        _run_nmcli(["device", "wifi", "rescan"], timeout=8.0)
        time.sleep(wait_s)
        ok, out, _ = _run_nmcli(
            [
                "-t",
                "-f",
                "IN-USE,BSSID,SSID,SIGNAL,SECURITY",
                "device",
                "wifi",
                "list",
            ],
            timeout=10.0,
        )
        if not ok:
            return {}
        by: dict[str, dict[str, Any]] = {}
        for raw in out.splitlines():
            parts = _split_escaped_colon(raw)
            if len(parts) < 5:
                continue
            in_use, _bssid, ssid, signal_raw, security = (
                parts[0],
                parts[1],
                parts[2].strip(),
                parts[3],
                parts[4].strip(),
            )
            if not ssid:
                continue
            try:
                signal = int(float(signal_raw or 0))
            except Exception:
                signal = 0
            row = {
                "ssid": ssid,
                "signal": max(0, min(100, signal)),
                "security": security or "Open",
                "inUse": in_use.strip() == "*",
            }
            if ssid not in by:
                by[ssid] = row
                continue
            prev = by[ssid]
            if row["inUse"] or int(row["signal"]) > int(prev.get("signal", 0)):
                by[ssid] = row
        return by

    by_ssid = _scan_nm_once(1.2)
    # Retry once automatically when scan is sparse.
    if len(by_ssid) <= 1:
        retry_rows = _scan_nm_once(1.0)
        for ssid, row in retry_rows.items():
            if ssid not in by_ssid:
                by_ssid[ssid] = row
                continue
            prev = by_ssid[ssid]
            if bool(row.get("inUse")) or int(row.get("signal", 0)) > int(
                prev.get("signal", 0)
            ):
                by_ssid[ssid] = row

    nets = list(by_ssid.values())

    if len(nets) <= 1:
        iw_rows = _scan_wifi_rows_iw()
        for row in iw_rows:
            ssid = str(row.get("ssid", "")).strip()
            if not ssid:
                continue
            candidate = {
                "ssid": ssid,
                "signal": int(row.get("signal", 0) or 0),
                "security": str(row.get("security", "Open") or "Open"),
                "inUse": False,
            }
            if ssid not in by_ssid:
                by_ssid[ssid] = candidate
                continue
            prev = by_ssid[ssid]
            if int(candidate["signal"]) > int(prev.get("signal", 0)):
                by_ssid[ssid] = {**prev, **candidate}
        nets = list(by_ssid.values())

    nets.sort(key=lambda n: int(n.get("signal", 0)), reverse=True)
    return JSONResponse(nets)


def _scan_wifi_rows() -> list[dict[str, Any]]:
    _run_nmcli(["device", "wifi", "rescan"], timeout=8.0)
    time.sleep(1.0)
    ok, out, _ = _run_nmcli(
        ["-t", "-f", "BSSID,SSID,SIGNAL,SECURITY", "device", "wifi", "list"],
        timeout=8.0,
    )
    if not ok:
        return []
    rows: list[dict[str, Any]] = []
    for raw in out.splitlines():
        parts = _split_escaped_colon(raw)
        if len(parts) < 4:
            continue
        bssid, ssid, signal_raw, security = (
            parts[0].strip(),
            parts[1].strip(),
            parts[2],
            parts[3].strip(),
        )
        if not ssid:
            continue
        try:
            signal = int(float(signal_raw or 0))
        except Exception:
            signal = 0
        rows.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "signal": max(0, min(100, signal)),
                "security": security,
            }
        )
    rows.sort(key=lambda r: int(r.get("signal", 0)), reverse=True)
    return rows


def _scan_wifi_rows_iw() -> list[dict[str, Any]]:
    device = _wifi_device() or "wlan0"
    cmd = ["iw", "dev", device, "scan"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=12.0,
            check=False,
        )
        if proc.returncode != 0:
            proc = subprocess.run(
                ["sudo", "-n", *cmd],
                capture_output=True,
                text=True,
                timeout=12.0,
                check=False,
            )
    except Exception:
        return []

    if proc.returncode != 0:
        return []

    rows: list[dict[str, Any]] = []
    bssid = ""
    ssid = ""
    signal = 0
    sec = "Open"

    def _flush() -> None:
        nonlocal bssid, ssid, signal, sec
        if ssid:
            rows.append(
                {
                    "bssid": bssid,
                    "ssid": ssid,
                    "signal": max(0, min(100, signal)),
                    "security": sec,
                }
            )
        bssid = ""
        ssid = ""
        signal = 0
        sec = "Open"

    for raw in (proc.stdout or "").splitlines():
        line = raw.strip()
        if line.startswith("BSS "):
            _flush()
            parts = line.split()
            if len(parts) >= 2:
                bssid = parts[1].split("(")[0].strip()
            continue
        if line.startswith("SSID:"):
            ssid = line[5:].strip()
            continue
        if line.startswith("signal:"):
            try:
                dbm = float(line.split()[1])
                signal = int(max(0.0, min(100.0, 2.0 * (dbm + 100.0))))
            except Exception:
                signal = 0
            continue
        if "WPA" in line or "RSN" in line:
            sec = "WPA2"

    _flush()
    rows.sort(key=lambda r: int(r.get("signal", 0)), reverse=True)
    return rows


@app.post("/api/wifi/connect")
def wifi_connect(payload: dict[str, Any]) -> JSONResponse:
    if not _nmcli_available():
        return JSONResponse({"success": False, "error": "nmcli not found"})
    ssid = str((payload or {}).get("ssid", "") or "").strip()
    password = str((payload or {}).get("password", "") or "")
    if not ssid:
        return JSONResponse({"success": False, "error": "ssid required"})

    device = _wifi_device()
    scan_rows = _scan_wifi_rows()
    candidates = [r for r in scan_rows if str(r.get("ssid", "")) == ssid]
    chosen_bssid = str(candidates[0].get("bssid", "")) if candidates else ""

    args = ["device", "wifi", "connect", ssid]
    if password:
        args.extend(["password", password])
    if device:
        args.extend(["ifname", device])
    if chosen_bssid:
        args.extend(["bssid", chosen_bssid])

    ok, _, err = _run_nmcli(args, timeout=20.0)
    if ok:
        return JSONResponse({"success": True, "error": ""})

    # Fallback 1: if a profile already exists for this SSID, try activating it.
    ok_up, _, err_up = _run_nmcli(["connection", "up", ssid], timeout=20.0)
    if ok_up:
        return JSONResponse({"success": True, "error": ""})

    # Fallback 2: create/update an explicit profile, then activate it.
    profile_name = f"picam-{ssid}"
    ok_profile_exists, _, _ = _run_nmcli(
        ["connection", "show", profile_name], timeout=8.0
    )
    add_err = ""
    if not ok_profile_exists:
        add_args = [
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            device or "wlan0",
            "con-name",
            profile_name,
            "ssid",
            ssid,
        ]
        ok_add, _, err_add = _run_nmcli(add_args, timeout=20.0)
        if not ok_add:
            add_err = (err_add or "").strip()

    # Ensure profile exists before trying to modify/up it.
    ok_verify, _, err_verify = _run_nmcli(
        ["connection", "show", profile_name], timeout=8.0
    )
    if not ok_verify:
        merged_err = (err or "").strip()
        if err_up and err_up.strip():
            merged_err = (
                f"{merged_err} | fallback: {err_up.strip()}"
                if merged_err
                else err_up.strip()
            )
        if add_err:
            merged_err = f"{merged_err} | add: {add_err}" if merged_err else add_err
        if err_verify and err_verify.strip():
            merged_err = (
                f"{merged_err} | verify: {err_verify.strip()}"
                if merged_err
                else err_verify.strip()
            )
        return JSONResponse({"success": False, "error": merged_err})

    _run_nmcli(
        ["connection", "modify", profile_name, "connection.autoconnect", "yes"],
        timeout=10.0,
    )
    _run_nmcli(
        ["connection", "modify", profile_name, "802-11-wireless.hidden", "yes"],
        timeout=10.0,
    )
    if password:
        _run_nmcli(
            [
                "connection",
                "modify",
                profile_name,
                "wifi-sec.key-mgmt",
                "wpa-psk",
                "wifi-sec.psk",
                password,
            ],
            timeout=12.0,
        )
    else:
        _run_nmcli(
            ["connection", "modify", profile_name, "wifi-sec.key-mgmt", "none"],
            timeout=10.0,
        )

    up_args = ["connection", "up", profile_name]
    if device:
        up_args.extend(["ifname", device])
    ok_profile_up, _, err_profile_up = _run_nmcli(up_args, timeout=25.0)
    if ok_profile_up:
        return JSONResponse({"success": True, "error": ""})

    merged_err = (err or "").strip()
    if err_up and err_up.strip():
        merged_err = (
            f"{merged_err} | fallback: {err_up.strip()}"
            if merged_err
            else err_up.strip()
        )
    if err_profile_up and err_profile_up.strip():
        merged_err = (
            f"{merged_err} | profile: {err_profile_up.strip()}"
            if merged_err
            else err_profile_up.strip()
        )
    return JSONResponse({"success": False, "error": merged_err})


@app.post("/api/wifi/hotspot/start")
def hotspot_start(payload: dict[str, Any]) -> JSONResponse:
    global last_wifi_client_profile
    if not _nmcli_available():
        return JSONResponse({"success": False, "error": "nmcli not found"})
    ssid = str((payload or {}).get("ssid", "") or "").strip()
    password = str((payload or {}).get("password", "") or "")
    device = _wifi_device()

    for name, is_ap in _active_wifi_connections(device):
        if not is_ap:
            last_wifi_client_profile = name
            break

    ok_up, err_up = _start_hotspot_internal(ssid, password)
    return JSONResponse({"success": ok_up, "error": err_up})


@app.post("/api/wifi/hotspot/stop")
def hotspot_stop() -> JSONResponse:
    global last_wifi_client_profile
    if not _nmcli_available():
        return JSONResponse({"success": False, "error": "nmcli not found"})
    device = _wifi_device()
    if not device:
        return JSONResponse({"success": False, "error": "no wifi device"})
    errors: list[str] = []
    active_rows = _active_wifi_connections(device)
    targets: list[str] = []
    for name, is_ap in active_rows:
        if is_ap or name.startswith("picam-hotspot-"):
            targets.append(name)

    fallback_profile = f"picam-hotspot-{device}"
    if fallback_profile not in targets:
        targets.append(fallback_profile)

    for target in targets:
        ok_down, _, err_down = _run_nmcli(["connection", "down", target], timeout=15.0)
        if ok_down:
            continue
        err_text = (err_down or "").strip().lower()
        if ("not active" in err_text) or ("unknown connection" in err_text):
            continue
        if err_down and err_down.strip():
            errors.append(err_down.strip())

    client_candidates: list[str] = []
    if last_wifi_client_profile:
        client_candidates.append(last_wifi_client_profile)

    ok_profiles, out_profiles, _ = _run_nmcli(
        ["-t", "-f", "NAME,TYPE,AUTOCONNECT", "connection", "show"], timeout=10.0
    )
    if ok_profiles:
        for line in out_profiles.splitlines():
            parts = _split_escaped_colon(line)
            if len(parts) < 3:
                continue
            name, conn_type, autoconnect = parts[0], parts[1], parts[2]
            if conn_type not in {"802-11-wireless", "wifi"}:
                continue
            if name.startswith("picam-hotspot-"):
                continue
            if autoconnect.strip().lower() != "yes":
                continue
            if name not in client_candidates:
                client_candidates.append(name)

    restored = False
    for profile in client_candidates:
        ok_up, _, err_up = _run_nmcli(
            ["connection", "up", profile, "ifname", device], timeout=25.0
        )
        if ok_up:
            restored = True
            last_wifi_client_profile = profile
            break
        if err_up and err_up.strip():
            errors.append(f"restore {profile}: {err_up.strip()}")

    time.sleep(0.8)
    _, still_hotspot = _active_wifi_connection(device)
    if still_hotspot:
        _run_nmcli(
            ["connection", "up", f"picam-hotspot-{device}", "ifname", device],
            timeout=20.0,
        )
        return JSONResponse(
            {
                "success": False,
                "error": "hotspot still active after stop request"
                + ("; no client restore target" if not client_candidates else "")
                + (f" | {' | '.join(errors)}" if errors else ""),
            }
        )

    return JSONResponse(
        {
            "success": bool(restored or client_candidates),
            "error": "" if not errors else " | ".join(errors),
        }
    )


@app.get("/api/stream/status")
def stream_status() -> JSONResponse:
    with state_lock:
        cfg = dict(settings_cache)
    path = str(cfg.get("streamPath", "picam") or "picam").strip().strip("/") or "picam"
    enabled = bool(cfg.get("streamEnabled", False))
    stream_audio = bool(cfg.get("streamAudio", True))
    stream_mode = str(cfg.get("streamMode", "hw-v2") or "hw-v2")
    audio_enabled = bool(cfg.get("audioEnabled", False))
    audio_status = audio_level_worker.get_status(audio_enabled)
    host = os.environ.get("PICAM_STREAM_HOST", "<pi-ip>")
    active = stream_publisher.is_active()
    stream_error = stream_publisher.get_last_error()
    audio_state = stream_publisher.get_audio_state()
    return JSONResponse(
        {
            "enabled": enabled,
            "active": active,
            "server": active,
            "audio": stream_audio,
            "audioLive": bool(active and audio_state.get("active", False)),
            "audioRequested": bool(audio_state.get("requested", False)),
            "audioReason": str(audio_state.get("reason", "")),
            "mode": stream_mode,
            "path": path,
            "rtspUrl": f"rtsp://{host}:8554/{path}",
            "webrtcUrl": f"http://{host}:8889/{path}",
            "srtUrl": f"srt://{host}:8890?streamid=read:{path}&latency=120",
            "rtmpUrl": f"rtmp://{host}:1935/{path}",
            "error": stream_error,
        }
    )


@app.post("/api/stream/start")
def stream_start() -> JSONResponse:
    with state_lock:
        next_cfg = dict(settings_cache)
        next_cfg["streamEnabled"] = True
        normalized = normalize_settings(next_cfg)
        settings_cache.update(normalized)
        cfg = dict(settings_cache)
    if bool(cfg.get("streamAudio", True)) and bool(cfg.get("audioEnabled", False)):
        audio_level_worker.pause()
    ok, err = stream_publisher.start(cfg)
    if not ok:
        _sync_audio_level_worker()
    save_settings(settings_cache)
    return JSONResponse({"success": ok, "error": err})


@app.post("/api/stream/stop")
def stream_stop() -> JSONResponse:
    with state_lock:
        next_cfg = dict(settings_cache)
        next_cfg["streamEnabled"] = False
        normalized = normalize_settings(next_cfg)
        settings_cache.update(normalized)
    stream_publisher.stop()
    _sync_audio_level_worker()
    save_settings(settings_cache)
    return JSONResponse({"success": True})


@app.get("/{full_path:path}")
def spa_files(full_path: str):
    if not FRONTEND_DIST.exists():
        return PlainTextResponse(
            "frontend/dist not found. Run frontend build first.", status_code=404
        )

    req = (full_path or "").strip("/")
    if req == "":
        req = "index.html"

    target = (FRONTEND_DIST / req).resolve()
    if (
        FRONTEND_DIST.resolve() in target.parents
        and target.exists()
        and target.is_file()
    ):
        return FileResponse(str(target))

    return FileResponse(str(FRONTEND_DIST / "index.html"))
