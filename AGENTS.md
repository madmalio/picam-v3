# PiCam V3 - Project Guide

This repo is a clean migration track for PiCam focused on a Python backend (FastAPI + Picamera2) while reusing the existing React operator UI.

## Stack
- Backend: Python 3, FastAPI (`backend_py/main.py`)
- Camera: Picamera2 on Raspberry Pi (fallback placeholder mode on non-Pi hosts)
- Frontend: React + Tailwind (`frontend/src/App.jsx`, built to `frontend/dist`)
- Runtime: Uvicorn (`backend_py/run_dev.py`)

## Current Status
- Preview path is running through backend `/frame.jpg` polling (frontend) for stable dev/shutdown behavior.
- Recording path is wired with Picamera2 backend selection and starts/stops from `POST /api/record`.
- Settings persistence is implemented via `settings.json`.
- Pi4 guardrails are enforced in backend normalization:
  - Preview/Record resolutions limited to `720p`/`1080p`
  - `recordResolution=1080p` clamps FPS to `24/25/30`
  - `recordResolution=720p` allows up to `60`
- Live histogram is wired into `/api/stats`.
- Overlay pipeline (peaking/zebra/false color) is implemented with throttling/downsampling.
- System stats are wired for Pi (`cpuTemp`, memory free, disk usage, voltage, throttled flag).

## Development Workflow

### Windows (primary editing)
1. Edit code locally.
2. Build frontend when UI changes:
   - `cd frontend && npm run build`
3. Sync changed files to Pi with `scp`.

### Pi (runtime/test)
1. `cd ~/picam-v3`
2. `source .venv/bin/activate`
3. `python backend_py/run_dev.py`

## Common Sync Commands (Windows -> Pi)

Backend changes:
- `scp .\backend_py\main.py mark@192.168.8.146:~/picam-v3/backend_py/main.py`
- `scp .\backend_py\run_dev.py mark@192.168.8.146:~/picam-v3/backend_py/run_dev.py`
- `scp .\backend_py\requirements.txt mark@192.168.8.146:~/picam-v3/backend_py/requirements.txt`

Frontend runtime changes:
- `scp -r .\frontend\dist\* mark@192.168.8.146:~/picam-v3/frontend/dist/`

If required, ensure directories exist on Pi first:
- `mkdir -p ~/picam-v3/backend_py ~/picam-v3/frontend/dist`

## Python Environment

Recommended on Pi:
- Use distro Python with system site packages so `python3-picamera2` is importable.
- Example:
  - `/usr/bin/python3 -m venv --system-site-packages .venv`
  - `source .venv/bin/activate`
  - `pip install -r backend_py/requirements.txt`

Pi packages commonly needed:
- `sudo apt install -y python3-picamera2 ffmpeg`

## API Contract (current)
- `GET /ping`
- `GET /frame.jpg`
- `GET /stream`
- `GET /api/config`
- `POST /api/config`
- `POST /api/record`
- `GET /api/captures`
- `DELETE /api/captures?name=<file>`
- `GET /api/camera/status`
- `GET /api/stats`

Compatibility placeholders currently exist for some network/stream/audio endpoints while migration continues.

## Camera Settings Notes
- Shutter is moving toward angle-driven workflow in UI.
- White balance/tint behavior depends on AWB mode:
  - Auto WB can override manual color controls.
  - Manual/preset WB paths apply color-temperature/tint controls.
- Metering and flicker are best-effort depending on libcamera control availability.

## Performance Notes
- Overlay processing is intentionally throttled and downsampled to reduce CPU/thermal load.
- Preview uses `/frame.jpg` polling for stability during development.
- If overlays are too heavy, reduce overlay cadence first before increasing complexity.

## Validation Commands

Check camera backend state:
- `curl http://<pi-ip>:8080/api/camera/status`

Check clip resolution/fps:
- `latest="$(ls -t captures/*.mp4 captures/*.mkv 2>/dev/null | head -n 1)"; echo "$latest"; ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height,avg_frame_rate,r_frame_rate -of default=noprint_wrappers=1:nokey=0 "$latest"`

## Near-Term Priorities
1. Finalize focus tools (peaking quality and zoom-assist UX).
2. Continue overlay optimization/tuning for Pi4 thermals.
3. Wire audio capture/record controls end-to-end.
4. Tighten UI/backend setting parity for all Camera tab controls.

## Known Issues (Current)
- Overlay load on Pi4 can still spike when `falseColor` + `zebras` are both enabled; keep an eye on CPU temp and throttled flag.
- WB/tint behavior is still mode-sensitive: tint influence is most predictable when WB is not Auto.
- Some camera controls (metering/flicker) are best-effort and depend on libcamera control support on the running image.
- Frontend uses `/frame.jpg` polling for preview stability; this is intentional for dev but not the final low-latency path.

## Session Notes Template
- Date:
- What changed:
- What regressed/broke:
- Validation performed:
- Next actions:

## Session Notes
- Date: 2026-05-21
- What changed: Added Picamera2 recorder ownership through active camera worker, wired settings normalization/persistence with Pi4 guardrails, implemented live histogram + overlay pipeline (peaking/zebra/false color) with throttling/downsampling, added focus zoom assist, improved quick-picker sizing/placement, and wired Pi stats (temp/memory/disk/voltage/throttled).
- What regressed/broke: Overlay-heavy combinations can still raise load; preview currently uses `/frame.jpg` polling path (stable but not final low-latency design).
- Validation performed: Picamera2 backend/recorder selected on Pi, record start/stop logs confirmed, ffprobe used on generated clips, UI settings flow and picker behavior verified, shutdown behavior improved vs initial hangs.
- Next actions: Tune peaking sensitivity/thickness controls, optimize heavy overlay cadence further, complete remaining camera-tab parity checks, then proceed to audio capture/recording integration.

- Date: 2026-05-21 (late session)
- What changed: Wired additional camera-tab behavior (record-resolution-driven FPS guardrails in frontend/backend, WB+tint handling improvements, metering/flicker best-effort controls), switched shutter picker to angle values, added overlay quality control (`low/medium/high`), reduced falseColor/zebra load (frame-skipping + downscale), moved false-color legend to avoid portrait overlap, added focus zoom toggle/assist and stronger peaking visibility, and reduced noisy API logs (`/frame.jpg`, `/api/camera/status`).
- What regressed/broke: Preview remains `/frame.jpg` polling (intentional for stability); heavy overlays can still impact thermals if set to high quality.
- Validation performed: Frontend builds succeeded after each UI pass, backend Python compile checks passed, Pi-side logs confirmed Picamera2 recording start/stop and improved shutdown behavior.
- Next actions: 1) Add configurable peaking strength (low/medium/high), 2) complete remaining camera-tab wiring parity (including clearer WB/tint behavior in UI), 3) start audio integration phase (device selection -> level meter -> record mux path), 4) revisit low-latency preview path once stability baseline is locked.

- Date: 2026-05-22
- What changed: Completed audio pipeline milestones with ALSA device enumeration, live L/R level polling, record-time audio sidecar capture, and mux to final clip; validated AAC in MP4 and 32-bit float PCM in MKV; added backend guardrail to force `container=MKV` when `audioFormat=32-bit Float`; shortened audio-device labels and added picker truncation in UI; applied `audioGain` during mux via ffmpeg volume filter; added audio health telemetry (`audioStatus`) in `/api/stats` and UI badges for input active/no-signal.
- What regressed/broke: None functionally observed; while recording, live meter pauses by design to avoid capture-device contention.
- Validation performed: Pi `curl` checks for `/api/audio/devices`, `/api/audio`, and `/api/config`; recording + `ffprobe` confirmed dual-stream clips and `pcm_f32le` for MKV float mode.
- Next actions: Calibrate `audioGain` mapping curve with real mic tests, expose explicit clipping indicator in UI, and start stream-audio integration parity checks.

- Date: 2026-05-22 (late)
- What changed: Added clipping indicator in UI VU meter (`Safe`/`Clip`), wired stream placeholder parity so `/api/stream/status` reflects persisted stream/audio settings and audio-capture health, and made stream start/stop toggle and persist `streamEnabled` state.
- What regressed/broke: Stream endpoints remain compatibility placeholders (status/persistence only; no live publisher process started yet).
- Validation performed: Backend compile checks and frontend build succeeded after stream/audiometer updates.
- Next actions: Validate stream status UX on Pi, then implement real stream publisher lifecycle with audio path parity.

- Date: 2026-05-22 (network/audio polish)
- What changed: Completed audio polish pass (low-cut wiring, hum filter with harmonics, configurable low-cut frequency, removed phantom-power placeholder, codec UI locked to `H.264 (HW)` only), added media multi-select with bulk delete/download + zip download endpoint, and hardened Wi-Fi endpoints with live SSID normalization, scan retry, and fallback connect profile flow (`picam-<ssid>`). Added nmcli privilege fallback via `sudo -n` when non-root policy blocks profile operations.
- What regressed/broke: Wi-Fi scan visibility remains adapter/driver-state dependent while connected; fallback/retry improves discovery but can still vary moment-to-moment on single-radio setups.
- Validation performed: Frontend builds and backend compile checks passed across iterations; Pi-side `curl` and `nmcli` confirmed working connect flow to alternate SSID (`cabcon`) and improved multi-SSID scan recovery.
- Next actions: Focus next session on hotspot reliability/end-to-end behavior (start/stop UX, status parity, credential validation, and install-time permission/policy hardening for universal setup).

- Date: 2026-05-22 (hotspot reliability)
- What changed: Implemented deterministic hotspot profile lifecycle (`picam-hotspot-<iface>`), strengthened hotspot stop with active-profile teardown and client-profile restore attempts, added Wi-Fi scan resiliency (automatic second scan pass + `iw` fallback merge), and improved Network tab messaging to surface backend hotspot errors and transition states.
- What regressed/broke: Hotspot stop can intentionally remain in AP mode when no valid client profile can be restored (safety behavior to avoid lockout), returning explicit failure text.
- Validation performed: Pi-side `curl` verified hotspot mode activation (`10.42.0.1`) and successful return to client profile (`netplan-wlan0-cabcon_5G`); repeated scan calls showed multi-SSID recovery after sparse scans.
- Next actions: Add install-script/policy hardening checklist for `nmcli`/`iw` non-interactive permissions and run 5+ hotspot start/stop cycle stress test with status snapshots.

- Date: 2026-05-27
- What changed: Added `systemd` unit template (`deploy/systemd/picam.service`) so backend can auto-start at boot; wired backend auto-hotspot boot guard with retry window (multiple attempts over ~2 minutes), refactored hotspot start into shared internal helper, and improved hotspot stop reliability by restoring client profiles while preserving AP fallback safety. Updated Network tab hotspot controls to reflect live mode state (`Start Hotspot` vs `Hotspot Active - Stop`) with clearer AP/client status text.
- What regressed/broke: Automatic AP->client failback is still manual by design (AP remains active until explicit stop) to avoid unintended operator disconnects.
- Validation performed: Pi boot/service checks confirmed backend startup under systemd; hotspot start/stop and status parity verified via `curl` and `nmcli` (`PiCam-Test` AP mode -> client restore to `cabcon_5G`).
- Next actions: Add install-time policy checklist/script for `nmcli`/`iw` non-interactive execution, run 5+ hotspot cycle stress test with status snapshots, and consider explicit UI action for safe AP->client return when known client network is available.

- Date: 2026-05-27 (streaming deep-dive)
- What changed: Installed and validated MediaMTX under systemd (`deploy/systemd/mediamtx.service`), wired real backend stream publisher lifecycle (start/stop/status with process-based active/error reporting), added stream tuning controls (resolution/fps/bitrate/preset), added `hw-v2` stream mode path with attempted V4L2 M2M video encode and browser-friendly audio codec options, and added OBS-oriented SRT mode (`obs-srt`) with SRT URL exposure in status/UI. Confirmed RTSP publish contains both video and audio streams via `ffprobe` (H264 + Opus/AAC depending mode).
- What regressed/broke: Audio capture contention caused repeated stream/record conflicts during experimentation. Recording audio was temporarily broken and restored by returning to stable capture path (`audioDevice=plughw:1,0`, `streamAudio=false`) and restarting backend. Live stream with audio remains unstable; video-only stream is stable and visually good.
- Validation performed: `ffprobe` on recorded clips confirmed recording audio restored (`pcm_f32le` in MKV). MediaMTX service now stable after resolving duplicate process/port conflicts. RTSP/SRT ingest tests in OBS/VLC showed best stability with video-only; enabling stream audio degrades reliability.
- Next actions: Freeze recording path (no further changes to record audio flow), keep stream video-only as default stable mode, and implement a narrow stream-audio stabilization pass (single-purpose profile + detailed ffmpeg error telemetry) before re-enabling stream audio by default.
