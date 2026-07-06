import subprocess
import sys
import signal
import threading
import time
import traceback
import json
from pathlib import Path

_stdout_buffer = sys.stdout.buffer

if sys.platform == "win32":
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    else:
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(_stdout_buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')

SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / "output"
TEMP_DIR = SCRIPT_DIR / "temp"
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov"}

running = True
_ffmpeg_proc = None
_save_interval = 300
_gpu_encoder = None

# --- CONFIG (edit values directly to persist) ---
SKIP_STEP_START = 1  # first skip-forward increment in seconds
SKIP_STEP_STEP  = 1  # each subsequent retry adds this many more seconds
# ------------------------------------------------

def handle_signal(signum, frame):
    global running, _ffmpeg_proc
    if running:
        end_progress()
        sys.stderr.write("Gracefully shutting down after current file...\n")
        sys.stderr.flush()
        running = False
        if _ffmpeg_proc:
            _ffmpeg_proc.terminate()

signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)

def format_size(size):
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"

def get_duration(path):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = proc.communicate()
        val = stdout.decode().strip()
        if not val:
            log(f"get_duration: ffprobe returned empty for {path.name}")
            return None
        return float(val)
    except Exception:
        log(f"get_duration: exception for {path.name}")
        log(traceback.format_exc())
        return None

def is_valid_video(path, match_input=None):
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = proc.communicate()
        out = stdout.decode().strip()
        if proc.returncode != 0:
            log(f"is_valid_video: ffprobe failed for {path.name} (rc={proc.returncode}): {stderr.decode().strip()}")
            return False
        if out != "video":
            return False
        if match_input:
            out_dur = get_duration(path)
            in_dur = get_duration(match_input)
            if out_dur and in_dur and out_dur < in_dur - 1:
                log(f"is_valid_video: {path.name} duration ({out_dur:.1f}s) < input ({in_dur:.1f}s - 1s), marking incomplete")
                return False
        return True
    except Exception:
        log(f"is_valid_video: exception for {path.name}")
        log(traceback.format_exc())
        return False

_progress = ""
_log_file = None

def _ensure_log():
    global _log_file
    if _log_file is None:
        log_path = SCRIPT_DIR / "compress.log"
        _log_file = open(log_path, "a", encoding="utf-8")
    return _log_file

def write_progress(text):
    global _progress
    _progress = text
    _stdout_buffer.write(b"\r" + b" " * 120 + b"\r" + text.encode("utf-8"))
    _stdout_buffer.flush()

def clear_line():
    _stdout_buffer.write(b"\r" + b" " * 120)
    _stdout_buffer.flush()

def end_progress():
    clear_line()
    _stdout_buffer.write(b"\n")
    _stdout_buffer.flush()

def log(msg):
    clear_line()
    _stdout_buffer.write(b"\n")
    _stdout_buffer.flush()
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        lf = _ensure_log()
        lf.write(line + "\n")
        lf.flush()
    except Exception:
        pass
    if _progress:
        _stdout_buffer.write(_progress.encode("utf-8"))
        _stdout_buffer.flush()

def log_print(msg):
    clear_line()
    _stdout_buffer.write(b"\n")
    _stdout_buffer.flush()
    print(msg, flush=True)
    try:
        lf = _ensure_log()
        lf.write(msg + "\n")
        lf.flush()
    except Exception:
        pass
    if _progress:
        _stdout_buffer.write(_progress.encode("utf-8"))
        _stdout_buffer.flush()

def compress_video(input_path, output_path, name, file_num, total_count, encoder="cpu", corrupt_info=None):
    global _ffmpeg_proc
    duration = get_duration(input_path)
    TEMP_DIR.mkdir(exist_ok=True)
    partial_path = TEMP_DIR / f"{output_path.stem}.part.mp4"
    segment_path = TEMP_DIR / f"{output_path.stem}.segment.mp4"
    skip_secs = 0
    _skip_step = 0

    corrupt_start = corrupt_info.get("start") if corrupt_info else None
    corrupt_end = corrupt_info.get("end") if corrupt_info else None

    if corrupt_start and corrupt_end and corrupt_start < duration and corrupt_end < duration:
        log(f">> Known corruption range {corrupt_start:.0f}s - {corrupt_end:.0f}s, splitting encode ...")
        part1 = TEMP_DIR / f"{output_path.stem}.part1.mp4"
        part2 = TEMP_DIR / f"{output_path.stem}.part2.mp4"
        dec = ["-skip_loop_filter", "all", "-err_detect", "ignore_err", "-ec", "1"]
        cmd1 = ["ffmpeg"] + dec + ["-i", str(input_path), "-to", str(corrupt_start), "-vf", "scale=640:360,setsar=1"]
        cmd1 += ["-fflags", "+igndts", "-movflags", "+frag_keyframe+empty_moov"]
        if encoder == "gpu":
            cmd1 += ["-vcodec", _gpu_encoder or "h264_amf", "-rc", "qvbr", "-qvbr_quality_level", "23", "-quality", "quality"]
        else:
            cmd1 += ["-vcodec", "libx264", "-crf", "23", "-preset", "fast"]
        cmd1 += ["-max_muxing_queue_size", "1024", "-shortest", "-acodec", "aac", "-y", str(part1)]
        try:
            subprocess.run(cmd1, capture_output=True)
        except Exception:
            pass
        cmd2 = ["ffmpeg"] + dec + ["-ss", str(corrupt_end), "-i", str(input_path), "-vf", "scale=640:360,setsar=1"]
        cmd2 += ["-fflags", "+genpts+igndts", "-movflags", "+frag_keyframe+empty_moov"]
        if encoder == "gpu":
            cmd2 += ["-vcodec", _gpu_encoder or "h264_amf", "-rc", "qvbr", "-qvbr_quality_level", "23", "-quality", "quality"]
        else:
            cmd2 += ["-vcodec", "libx264", "-crf", "23", "-preset", "fast"]
        cmd2 += ["-max_muxing_queue_size", "1024", "-shortest", "-acodec", "aac", "-y", str(part2)]
        try:
            subprocess.run(cmd2, capture_output=True)
        except Exception:
            pass
        if part1.exists() and part2.exists():
            concat_list = TEMP_DIR / f"{output_path.stem}.concat.txt"
            concat_list.write_text(f"file '{part1}'\nfile '{part2}'\n", encoding='utf-8')
            merged = TEMP_DIR / f"{output_path.stem}.merged.mp4"
            r = subprocess.run([
                "ffmpeg", "-f", "concat", "-safe", "0",
                "-i", str(concat_list), "-c", "copy", "-y", str(merged)
            ], capture_output=True)
            concat_list.unlink(missing_ok=True)
            if r.returncode == 0 and get_duration(merged):
                merged.rename(output_path)
                return (True, 0)
        if part1.exists():
            part1.unlink(missing_ok=True)
        if part2.exists():
            part2.unlink(missing_ok=True)
        log(">> Split encode failed, falling back to normal encode")

    if partial_path.exists() and duration:
        partial_dur = get_duration(partial_path)
        if partial_dur and partial_dur > 0 and partial_dur < duration * 0.99:
            skip_secs = partial_dur
            log(f">> Partial ({skip_secs:.0f}s / {duration:.0f}s). Resuming {name} ...")
        else:
            log(">> Stale temp found, removing.")
            partial_path.unlink(missing_ok=True)

    def build_ffmpeg_cmd(out_path):
        dec = ["-skip_loop_filter", "all", "-err_detect", "ignore_err", "-ec", "1"]
        if skip_secs > 0:
            c = ["ffmpeg"] + dec + ["-ss", str(skip_secs), "-i", str(input_path), "-vf", "scale=640:360,setsar=1"]
            c += ["-fflags", "+genpts+igndts", "-movflags", "+frag_keyframe+empty_moov"]
        else:
            c = ["ffmpeg"] + dec + ["-i", str(input_path), "-vf", "scale=640:360,setsar=1"]
            c += ["-fflags", "+igndts", "-movflags", "+frag_keyframe+empty_moov"]
        if encoder == "gpu":
            c += ["-vcodec", _gpu_encoder or "h264_amf", "-rc", "qvbr", "-qvbr_quality_level", "23", "-quality", "quality"]
        else:
            c += ["-vcodec", "libx264", "-crf", "23", "-preset", "fast"]
        c += ["-max_muxing_queue_size", "1024", "-shortest"]
        c += ["-acodec", "aac", "-progress", "pipe:1", "-nostats", "-y", str(out_path)]
        return c

    def absorb():
        if skip_secs > 0 and segment_path.exists() and segment_path.stat().st_size > 102400:
            seg_dur = get_duration(segment_path)
            if seg_dur and seg_dur > 0:
                cl = TEMP_DIR / f"{output_path.stem}.absorb.txt"
                cl.write_text(f"file '{partial_path}'\nfile '{segment_path}'\n", encoding='utf-8')
                merged = TEMP_DIR / f"{output_path.stem}.absorbed.mp4"
                subprocess.run([
                    "ffmpeg", "-f", "concat", "-safe", "0",
                    "-i", str(cl), "-c", "copy", "-y", str(merged)
                ], capture_output=True)
                cl.unlink(missing_ok=True)
                if get_duration(merged):
                    partial_path.unlink(missing_ok=True)
                    segment_path.unlink(missing_ok=True)
                    merged.rename(partial_path)
                    ns = get_duration(partial_path)
                    if ns:
                        return ns
        return skip_secs

    while running:
        out_path = segment_path if skip_secs > 0 else partial_path
        cmd = build_ffmpeg_cmd(out_path)

        last_pct = -1
        last_fps = 0
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _ffmpeg_proc = proc

            stderr_buf = []

            def reader():
                nonlocal last_pct, last_fps
                while running:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    if line.startswith(b"out_time="):
                        raw = line[len(b"out_time="):].strip()
                        raw = raw.decode("utf-8", errors="replace").split(".")[0]
                        parts = raw.split(":")
                        if len(parts) == 3 and duration and duration > 0:
                            secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                            total_secs = skip_secs + secs
                            pct = int((total_secs / duration) * 100)
                            if pct != last_pct:
                                last_pct = pct
                                t_now = time.strftime("%H:%M:%S")
                                write_progress(f"{t_now} >> [{file_num}/{total_count}] {name} ... {(total_secs / duration) * 100:.1f}%")
                    elif line.startswith(b"fps="):
                        try:
                            val = float(line[4:].strip())
                            if val > last_fps:
                                last_fps = round(val)
                        except ValueError:
                            pass

            def stderr_reader():
                while running:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    try:
                        stderr_buf.append(line.decode("utf-8", errors="replace").rstrip())
                    except Exception:
                        pass

            t = threading.Thread(target=reader, daemon=True)
            t.start()
            t_stderr = threading.Thread(target=stderr_reader, daemon=True)
            t_stderr.start()

            timeout = _save_interval if (skip_secs > 0 and _save_interval > 0) else None
            if timeout:
                while running:
                    try:
                        proc.wait(timeout=timeout)
                        break
                    except subprocess.TimeoutExpired:
                        if not running:
                            break
                        proc.terminate()
                        proc.wait()
                        t.join(timeout=5)
                        _ffmpeg_proc = None
                        end_progress()
                        log_print(f"{time.strftime('%H:%M:%S')} >> Auto-save: absorbing segment ...")
                        ns = absorb()
                        if ns:
                            skip_secs = ns
                        if not running:
                            return (False, last_fps)
                        if skip_secs >= duration * 0.99:
                            partial_path.rename(output_path)
                            return (True, last_fps)
                        time.sleep(2)
                        _progress = ""
                        write_progress(f"{time.strftime('%H:%M:%S')} >> [{file_num}/{total_count}] {name} ... {(skip_secs / duration) * 100:.1f}%")
                        cmd = build_ffmpeg_cmd(segment_path)
                        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                        _ffmpeg_proc = proc
                        stderr_buf.clear()
                        t = threading.Thread(target=reader, daemon=True)
                        t.start()
                        t_stderr = threading.Thread(target=stderr_reader, daemon=True)
                        t_stderr.start()
            else:
                proc.wait()

            t.join(timeout=5)
            _ffmpeg_proc = None
            end_progress()

            if proc.returncode != 0:
                err_lines_raw = "\n  ".join(stderr_buf[-20:])
                err_clean = [l for l in stderr_buf[-20:] if any(k in l.lower() for k in ["error", "conversion failed", "empty, nothing", "task finished", "terminating thread", "frame=", "size=", "qavg"])]
                if not err_clean:
                    err_clean = ["ffmpeg exited with code %d" % proc.returncode]
                log_short = "\n  ".join(err_clean[-8:])
                log(f"ffmpeg failed for {name} (rc={proc.returncode}):\n  {log_short}")
                try:
                    lf = _ensure_log()
                    lf.write(f"[DETAILED STDER] ffmpeg failed for {name} (rc={proc.returncode}):\n  {err_lines_raw}\n")
                    lf.flush()
                except Exception:
                    pass
                ns = absorb()
                if ns and ns > skip_secs:
                    skip_secs = ns
                    _skip_step = 0
                    _progress = ""
                    write_progress(f"{time.strftime('%H:%M:%S')} >> [{file_num}/{total_count}] {name} ... {(skip_secs / duration) * 100:.1f}% (recovered)")
                    continue
                decoder_err = "-1145393733" in err_lines_raw or "empty, nothing was encoded" in err_lines_raw
                if decoder_err and duration and skip_secs + 1 < duration:
                    _skip_step += 1
                    skip_amount = SKIP_STEP_START + (_skip_step - 1) * SKIP_STEP_STEP
                    skip_secs += skip_amount
                    log(f">> Skipping forward {skip_amount}s ({skip_secs:.0f}s total) to avoid corrupt frame")
                    _progress = ""
                    write_progress(f"{time.strftime('%H:%M:%S')} >> [{file_num}/{total_count}] {name} ... {(skip_secs / duration) * 100:.1f}% (skip)")
                    if segment_path.exists():
                        segment_path.unlink(missing_ok=True)
                    continue
                if not running:
                    return (False, last_fps)
                return (False, last_fps)

            if skip_secs > 0:
                log(f">> Merging segments for {name} ...")
                merge_out = TEMP_DIR / f"{output_path.stem}.merged.mp4"
                concat_list = TEMP_DIR / f"{output_path.stem}.concat.txt"
                concat_list.write_text(f"file '{partial_path}'\nfile '{segment_path}'\n", encoding='utf-8')
                r = subprocess.run([
                    "ffmpeg", "-f", "concat", "-safe", "0",
                    "-i", str(concat_list), "-c", "copy", "-y", str(merge_out)
                ], capture_output=True)
                concat_list.unlink(missing_ok=True)
                if r.returncode != 0:
                    merge_stderr = r.stderr.decode("utf-8", errors="replace")[-500:]
                    log(f">> Merge failed for {name} (rc={r.returncode}): {merge_stderr}")
                    if merge_out.exists():
                        merge_out.unlink()
                    return (False, last_fps)
                partial_path.unlink(missing_ok=True)
                new_dur = get_duration(merge_out)
                if new_dur and duration and new_dur >= duration * 0.99:
                    merge_out.rename(output_path)
                    return (True, last_fps)
                merge_out.rename(partial_path)
                log(f">> Partial extended to {new_dur:.0f}s / {duration:.0f}s. Re-run to continue.")
                return (True, last_fps)
            else:
                if partial_path.exists():
                    new_dur = get_duration(partial_path)
                    if new_dur and duration and new_dur >= duration * 0.99:
                        partial_path.rename(output_path)
                        return (True, last_fps)
                    log(f">> Partial ({new_dur:.0f}s / {duration:.0f}s). Re-run to continue.")
                    return (True, last_fps)
                return (True, last_fps)

        except Exception:
            log(f"compress_video: exception during processing {name}")
            log(traceback.format_exc())
            if _ffmpeg_proc:
                _ffmpeg_proc.terminate()
                _ffmpeg_proc = None
            end_progress()
            if skip_secs > 0 and segment_path.exists():
                seg_dur = get_duration(segment_path)
                if seg_dur and seg_dur > 0:
                    log_print(f"{time.strftime('%H:%M:%S')} >> Error, but segment intact. Absorbing ...")
                    cl = TEMP_DIR / f"{output_path.stem}.absorb.txt"
                    cl.write_text(f"file '{partial_path}'\nfile '{segment_path}'\n", encoding='utf-8')
                    merged = TEMP_DIR / f"{output_path.stem}.absorbed.mp4"
                    subprocess.run([
                        "ffmpeg", "-f", "concat", "-safe", "0",
                        "-i", str(cl), "-c", "copy", "-y", str(merged)
                    ], capture_output=True)
                    cl.unlink(missing_ok=True)
                    if get_duration(merged):
                        partial_path.unlink(missing_ok=True)
                        segment_path.unlink(missing_ok=True)
                        merged.rename(partial_path)
            return (False, 0)

    return (False, 0)

def clean_output():
    if OUTPUT_DIR.exists():
        log_print("Scanning output folder ...")
        for f in OUTPUT_DIR.iterdir():
            if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                src = SCRIPT_DIR / f.name
                src = src if src.exists() else None
                if not is_valid_video(f, match_input=src):
                    log_print(f"  REMOVED (incomplete/corrupt): {f.name}")
                    f.unlink()
                else:
                    log_print(f"  OK: {f.name}")
    if TEMP_DIR.exists():
        log_print("Scanning temp folder ...")
        for f in TEMP_DIR.iterdir():
            if not f.is_file():
                continue
            if ".part" in f.name:
                stem = f.stem.replace(".part", "")
                src = None
                for ext in VIDEO_EXTS:
                    candidate = SCRIPT_DIR / f"{stem}{ext}"
                    if candidate.exists():
                        src = candidate
                        break
                if not src:
                    log_print(f"  REMOVED (orphaned): {f.name}")
                    f.unlink(missing_ok=True)
                    continue
                if f.stat().st_size < 1024:
                    log_print(f"  REMOVED (empty): {f.name}")
                    f.unlink(missing_ok=True)
                continue
            log_print(f"  Cleaned temp: {f.name}")
            f.unlink(missing_ok=True)

def quick_scan():
    log_print("Running quick scan ...")
    clean_output()

def load_corrupt_json():
    path = SCRIPT_DIR / ".corrupt.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}

def save_corrupt_json(data):
    path = SCRIPT_DIR / ".corrupt.json"
    try:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass

def check_corruption_at(path, timestamp):
    cmd = [
        "ffprobe", "-v", "error",
        "-ss", str(timestamp),
        "-i", str(path),
        "-verror",
        "-show_entries", "packet=pts_time",
        "-of", "json",
        "-read_intervals", f"{timestamp}%+1"
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = proc.communicate()
        err = stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0 or "error" in err.lower() or "invalid" in err.lower():
            return True
        return False
    except Exception:
        return False

def fast_scan():
    log_print("Running fast scan ...")
    clean_output()
    corrupt_data = load_corrupt_json()
    video_files = [f for f in SCRIPT_DIR.iterdir() if f.suffix.lower() in VIDEO_EXTS and f.is_file()]
    for src in video_files:
        duration = get_duration(src)
        if not duration:
            continue
        name = src.stem
        if name in corrupt_data and corrupt_data[name].get("scanned"):
            continue
        intervals = 10
        sample_points = [int(duration * i / intervals) for i in range(intervals + 1)]
        clean_ranges = []
        for ts in sample_points:
            if not check_corruption_at(src, ts):
                clean_ranges.append(ts)
        if not clean_ranges:
            corrupt_data[name] = {"scanned": True, "start": 0, "end": duration}
            log_print(f"  {src.name}: fully corrupted")
            continue
        first_clean = clean_ranges[0]
        last_clean = clean_ranges[-1]
        if first_clean == 0:
            corrupt_start = None
        else:
            corrupt_start = first_clean
        if last_clean >= duration - 1:
            corrupt_end = None
        else:
            corrupt_end = last_clean
        corrupt_data[name] = {"scanned": True, "start": corrupt_start, "end": corrupt_end}
        if corrupt_start or corrupt_end:
            log_print(f"  {src.name}: corruption from {corrupt_start}s to {corrupt_end}s")
        else:
            log_print(f"  {src.name}: no corruption detected")
    save_corrupt_json(corrupt_data)

def complete_scan():
    log_print("Running complete scan ...")
    clean_output()
    corrupt_data = load_corrupt_json()
    video_files = [f for f in SCRIPT_DIR.iterdir() if f.suffix.lower() in VIDEO_EXTS and f.is_file()]
    for src in video_files:
        duration = get_duration(src)
        if not duration:
            continue
        name = src.stem
        if name in corrupt_data and corrupt_data[name].get("scanned"):
            continue
        log_print(f"  Scanning {src.name} ...")
        step = max(1, int(duration / 100))
        clean_ranges = []
        for ts in range(0, int(duration), step):
            if not check_corruption_at(src, ts):
                clean_ranges.append(ts)
        if not clean_ranges:
            corrupt_data[name] = {"scanned": True, "start": 0, "end": duration}
            log_print(f"    fully corrupted")
            continue
        first_clean = clean_ranges[0]
        last_clean = clean_ranges[-1]
        if first_clean == 0:
            corrupt_start = None
        else:
            corrupt_start = first_clean
        if last_clean >= duration - 1:
            corrupt_end = None
        else:
            corrupt_end = last_clean
        corrupt_data[name] = {"scanned": True, "start": corrupt_start, "end": corrupt_end}
        if corrupt_start or corrupt_end:
            log_print(f"    corruption from {corrupt_start}s to {corrupt_end}s")
        else:
            log_print(f"    no corruption detected")
    save_corrupt_json(corrupt_data)

def configure():
    global _save_interval, _gpu_encoder, SKIP_STEP_START, SKIP_STEP_STEP
    print("Configuration:\n")

    val = input(f"Auto-save interval in seconds (default {_save_interval}): ").strip()
    if val:
        try:
            _save_interval = int(val)
        except ValueError:
            print(f"  Using default: {_save_interval}s")

    print()
    val = input(f"Skip step start in seconds (default {SKIP_STEP_START}): ").strip()
    if val:
        try:
            SKIP_STEP_START = int(val)
        except ValueError:
            print(f"  Using default: {SKIP_STEP_START}s")

    val = input(f"Skip step increment in seconds (default {SKIP_STEP_STEP}): ").strip()
    if val:
        try:
            SKIP_STEP_STEP = int(val)
        except ValueError:
            print(f"  Using default: {SKIP_STEP_STEP}s")

    print()
    enc = input("Encoder (cpu/gpu, default cpu): ").strip().lower()
    if enc not in ("cpu", "gpu"):
        enc = "cpu"

    if enc == "gpu":
        print()
        try:
            r = subprocess.run(["ffmpeg", "-encoders"], capture_output=True, text=True)
            available = []
            for line in r.stdout.splitlines():
                for codec in ["h264_amf", "h264_nvenc", "h264_qsv"]:
                    if codec in line and codec not in available:
                        available.append(codec)
            if available:
                print("  Available GPU encoders:")
                for i, a in enumerate(available):
                    print(f"    [{i}] {a}")
                idx = input(f"  Select (default {available[0]}): ").strip()
                if idx.isdigit() and int(idx) < len(available):
                    _gpu_encoder = available[int(idx)]
                else:
                    _gpu_encoder = available[0]
            else:
                print("  No GPU encoders found, falling back to CPU.")
                enc = "cpu"
        except Exception:
            print("  Detection failed, using h264_amf.")
            _gpu_encoder = "h264_amf"

    print()
    _save_config()
    return enc

def _save_config():
    path = Path(__file__).resolve()
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("SKIP_STEP_START"):
            lines[i] = f"SKIP_STEP_START = {SKIP_STEP_START}  # first skip-forward increment in seconds"
        elif line.startswith("SKIP_STEP_STEP"):
            lines[i] = f"SKIP_STEP_STEP  = {SKIP_STEP_STEP}  # each subsequent retry adds this many more seconds"
        elif line.startswith("_save_interval"):
            lines[i] = f"_save_interval = {_save_interval}"
    path.write_text("\n".join(lines), encoding="utf-8")

def main():
    global _progress
    OUTPUT_DIR.mkdir(exist_ok=True)

    try:
        lf = _ensure_log()
        lf.write("\n======================\n")
        lf.flush()
    except Exception:
        pass

    print("\nSelect scan mode:")
    print("  [C] Complete scan (full ffprobe on every file)")
    print("  [F] Fast scan (sample intervals to locate corruption)")
    print("  [Y] Quick scan (validate output & clean temps)  (Recommended)")
    print("  [N] No scan")
    scan_mode = input("Choose C/F/Y/N [Y]: ").strip().lower() or "y"

    if scan_mode == "c":
        complete_scan()
    elif scan_mode == "f":
        fast_scan()
    elif scan_mode == "y":
        quick_scan()
    elif scan_mode == "n":
        log_print("Skipping scan, cleaning temp ...")
        clean_output()
    else:
        quick_scan()

    edit = input("\nEdit configuration? [y/N]: ").strip().lower()
    if edit == "y":
        encoder = configure()
    else:
        encoder = "cpu"

    gpu_tag = _gpu_encoder if encoder == "gpu" else "libx264"
    video_files = [f for f in SCRIPT_DIR.iterdir() if f.suffix.lower() in VIDEO_EXTS and f.is_file()]
    corrupt_data = load_corrupt_json()
    log_print(f"Found {len(video_files)} video files. Encoder: {gpu_tag}, auto-save: {_save_interval}s")

    total_count = len(video_files)
    total_original = 0
    total_compressed = 0
    processed = 0
    skipped = 0
    errors = 0
    current = 0

    for src in sorted(video_files, key=lambda f: f.name):
        if not running:
            log(">> Cancelled by user.")
            break

        current += 1
        original_size = src.stat().st_size
        total_original += original_size

        output_path = OUTPUT_DIR / src.name
        if output_path.exists() and is_valid_video(output_path, match_input=src):
            name = src.name.encode('utf-8', errors='replace').decode('utf-8')
            compressed_size = output_path.stat().st_size
            total_compressed += compressed_size
            reduction = (1 - compressed_size / original_size) * 100
            log_print(f"{name}: {format_size(original_size)} -> {format_size(compressed_size)} ({reduction:.1f}% reduction) [skipped]")
            skipped += 1
            continue

        name = src.name.encode('utf-8', errors='replace').decode('utf-8')
        _progress = ""
        write_progress(f"[{current}/{total_count}] Processing: {name} ... 0%")
        corrupt_info = corrupt_data.get(src.stem)
        if corrupt_info and corrupt_info.get("start"):
            end_str = f"{corrupt_info.get('end')}s" if corrupt_info.get("end") else "end"
            log_print(f"  Known corruption: {corrupt_info['start']}s - {end_str}")
        try:
            success, speed = compress_video(src, output_path, name, current, total_count, encoder, corrupt_info)
        except Exception as e:
            log(f">> Error: {name} — {e}")
            success = False
            speed = 0
        _progress = ""
        end_progress()
        if not running:
            pass
        elif success:
            compressed_size = output_path.stat().st_size
            total_compressed += compressed_size
            reduction = (1 - compressed_size / original_size) * 100
            log_print(f"{name}: {format_size(original_size)} -> {format_size(compressed_size)} ({reduction:.1f}% reduction) [{speed} fps]")
            processed += 1
        else:
            log_print(f"{name}: Compression failed")
            errors += 1

    log_print(f"Compressed {processed} files to {OUTPUT_DIR}. {errors} errors.")
    if skipped:
        log_print(f"Skipped {skipped} already-completed files.")
    if total_compressed > 0:
        total_reduction = (1 - total_compressed / total_original) * 100
        log_print(f"Total size: {format_size(total_original)} -> {format_size(total_compressed)} ({total_reduction:.1f}% reduction)")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        end_progress()
        print(f"\nFatal error: {e}", flush=True)
        traceback.print_exc()
    except KeyboardInterrupt:
        pass
    try:
        input("\nPress Enter to exit...")
    except (EOFError, KeyboardInterrupt):
        print()
