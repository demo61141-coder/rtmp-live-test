"""ছোট RTMP লাইভ টেস্ট অ্যাপ (Streamlit + ffmpeg)।

নিরাপত্তা:
- অ্যাপটা Streamlit-এ Private করে Deploy করতে হবে (শুধু মালিকের
  অ্যাকাউন্টে খুলবে)। APP_PASSWORD secret বসালে বাড়তি পাসওয়ার্ডও চাইবে।
- Stream key কোথাও সেভ হয় না, লগে দেখানো হয় না (redact করা হয়)।
- একবারে সর্বোচ্চ ১৫ মিনিট — লুপ নেই। এটা শুধু টেস্টের জন্য।
"""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
import streamlit as st

WORKDIR = Path("/tmp/rtmp-live-test")
WORKDIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = WORKDIR / "state.json"
LOG_FILE = WORKDIR / "ffmpeg.log"
MAX_BYTES = 600 * 1024 * 1024  # 600 MB
MAX_MINUTES = 15

QUALITIES = {
    "480p (টেস্টের জন্য ভালো)": (480, "1200k"),
    "360p (সবচেয়ে হালকা)": (360, "800k"),
    "720p (বেশি CPU লাগবে)": (720, "2500k"),
    "Copy — রি-এনকোড ছাড়া (ভিডিও H.264/AAC হলে)": (0, ""),
}


# ---------- pure helpers (টেস্টযোগ্য) ----------

def drive_direct_url(url: str) -> str:
    """Google Drive শেয়ার লিংককে সরাসরি ডাউনলোড লিংকে বদলায়।"""
    m = re.search(r"drive\.google\.com/file/d/([\w-]+)", url)
    if not m:
        qs = parse_qs(urlparse(url).query)
        if "drive.google.com" in url and qs.get("id"):
            m = type("M", (), {"group": lambda self, i: qs["id"][0]})()
    if m:
        return (
            "https://drive.usercontent.google.com/download"
            f"?id={m.group(1)}&export=download&confirm=t"
        )
    return url


def validate_rtmp_server(server: str) -> str:
    server = server.strip().rstrip("/")
    p = urlparse(server)
    if p.scheme not in ("rtmp", "rtmps") or not p.netloc:
        raise ValueError("RTMP ঠিকানা ঠিক নেই — rtmp:// দিয়ে শুরু হতে হবে।")
    if p.username or p.password:
        raise ValueError("RTMP ঠিকানায় পাসওয়ার্ড বসাবেন না।")
    # YouTube-এর সাধারণ RTMP (1935 পোর্ট) Streamlit সার্ভার থেকে বন্ধ
    # থাকতে পারে — তাই নিজে থেকে RTMPS (443 পোর্ট) ঠিকানায় বদলে দেওয়া হয়।
    if (p.hostname or "").endswith(".rtmp.youtube.com"):
        return "rtmps://a.rtmps.youtube.com:443/live2"
    return server


DEFAULT_SERVER = "rtmps://a.rtmps.youtube.com:443/live2"


def parse_stream_input(text: str):
    """একটাই paste box: পুরো RTMP URL, বা server + key, বা শুধু key — সব চলবে।

    - rtmp://a.rtmp.youtube.com/live2/KEY
    - rtmp://a.rtmp.youtube.com/live2 KEY   (space/newline দিয়ে)
    - KEY শুধু (server নিজে বসে যাবে)
    """
    parts = [p.strip("\"'`,;") for p in text.strip().split()]
    if not parts:
        raise ValueError("YouTube থেকে কপি করা Stream URL / key paste করুন।")
    first = parts[0].rstrip("/")
    if first.startswith(("rtmp://", "rtmps://")):
        rest = first.split("/live2/", 1)
        if len(rest) == 2 and rest[1]:
            return validate_rtmp_server(rest[0] + "/live2"), rest[1]
        if len(parts) >= 2:
            return validate_rtmp_server(first), parts[1].strip()
        raise ValueError(
            "শুধু server URL দিলে হবে না — YouTube Studio থেকে stream key-টাও "
            "কপি করে একই box-এ paste করুন (URL-এর পরে space দিয়ে)।")
    if "/" in first or "." in first:
        raise ValueError("এটা ঠিক মনে হচ্ছে না — YouTube থেকে Stream URL আর key কপি করে paste করুন।")
    return DEFAULT_SERVER, first


def redact(text: str, key: str = "") -> str:
    if key:
        text = text.replace(key, "***")
    return re.sub(r"(rtmps?://\S+?/live2/)\S+", r"\1***", text)


def build_ffmpeg_cmd(src: str, server: str, key: str, quality: str,
                     minutes: int, has_audio: bool) -> list:
    height, bitrate = QUALITIES[quality]
    dest = f"{server}/{key}"
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
           "-stats_period", "5", "-re", "-i", src]
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-t", str(int(minutes) * 60), "-map", "0:v:0",
            "-map", "0:a:0" if has_audio else "1:a:0"]
    if height == 0 and has_audio:
        cmd += ["-c", "copy"]
    else:
        h = height or 480
        b = bitrate or "1200k"
        cmd += [
            "-vf", f"scale=-2:'min({h},ih)',fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", b,
            "-maxrate", b, "-bufsize", b, "-g", "60", "-keyint_min", "60",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-shortest",
        ]
    cmd += ["-f", "flv", dest]
    return cmd


# ---------- process state ----------

def read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def running_pid():
    pid = read_state().get("pid")
    if not pid:
        return None
    try:
        # zombie হলে মৃত ধরা হবে (Streamlit-এর child হলে waitpid দরকার)
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return None
    except (ChildProcessError, OSError):
        pass
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        if stat.rsplit(")", 1)[-1].split()[0] == "Z":
            return None
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return pid
    except (ProcessLookupError, PermissionError, OSError):
        return None


def start_stream(cmd: list, source_name: str, minutes: int) -> int:
    if running_pid():
        raise RuntimeError("একটা লাইভ ইতিমধ্যে চলছে — আগে Stop করুন।")
    log = open(LOG_FILE, "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    STATE_FILE.write_text(json.dumps({
        "pid": proc.pid, "started_at": time.time(),
        "source": source_name, "minutes": minutes,
    }))
    return proc.pid


def stop_stream() -> bool:
    pid = running_pid()
    if not pid:
        return False
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    for _ in range(30):
        if not running_pid():
            break
        time.sleep(0.1)
    if running_pid():
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
        for _ in range(30):
            if not running_pid():
                break
            time.sleep(0.1)
    return True


def probe_has_audio(path: str) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30)
        return "audio" in out.stdout
    except Exception:
        return False


def check_public_host(url: str):
    host = urlparse(url).hostname or ""
    if host in ("localhost",):
        raise ValueError("এই লিংক চলবে না।")
    for info in socket.getaddrinfo(host, None):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError("এই লিংক চলবে না (private ঠিকানা)।")


def download_url(url: str) -> Path:
    url = url.strip()
    if "youtube.com" in url or "youtu.be" in url:
        raise ValueError("YouTube লিংক থেকে সরাসরি হবে না — ভিডিওটা Drive-এ তুলে সেই লিংক দিন, বা আপলোড করুন।")
    url = drive_direct_url(url)
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError("শুধু http/https লিংক চলবে।")
    check_public_host(url)
    dest = WORKDIR / "input_url.mp4"
    with requests.get(url, stream=True, timeout=(15, 120),
                      headers={"User-Agent": "Mozilla/5.0"}) as r:
        r.raise_for_status()
        check_public_host(r.url)
        ctype = r.headers.get("content-type", "")
        if "text/html" in ctype:
            raise ValueError("লিংক থেকে ভিডিও নামলো না — Drive ফাইলটা 'যে কেউ লিংক থাকলে দেখতে পারবে' করা আছে কিনা দেখুন।")
        total = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 256):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise ValueError("ফাইল 600 MB-এর বেশি — ছোট ফাইল দিন।")
                f.write(chunk)
    if total < 10_000:
        raise ValueError("নামানো ফাইলটা খুব ছোট — লিংকটা ঠিক আছে কিনা দেখুন।")
    return dest


def make_test_video() -> Path:
    dest = WORKDIR / "test_video.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=30",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=30",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(dest)],
        check=True, timeout=120)
    return dest


# ---------- UI ----------

st.set_page_config(page_title="RTMP লাইভ টেস্ট", page_icon="📡")
st.title("📡 RTMP লাইভ টেস্ট")
st.caption("ছোট টেস্টের জন্য — একবারে সর্বোচ্চ ১৫ মিনিট, লুপ নেই। "
           "Stream key সেভ হয় না।")

try:
    app_password = st.secrets.get("APP_PASSWORD", "") or os.environ.get("APP_PASSWORD", "")
except Exception:
    app_password = os.environ.get("APP_PASSWORD", "")

if app_password and not st.session_state.get("authed"):
    pw = st.text_input("অ্যাপের পাসওয়ার্ড", type="password")
    if st.button("ঢুকুন"):
        if hmac.compare_digest(pw, app_password):
            st.session_state["authed"] = True
            st.rerun()
        else:
            st.error("পাসওয়ার্ড মেলেনি।")
    st.stop()

pid = running_pid()
state = read_state()
if pid:
    elapsed = int(time.time() - state.get("started_at", time.time()))
    st.success(f"🔴 লাইভ চলছে — {state.get('source', '')} · "
               f"{elapsed // 60} মিনিট {elapsed % 60} সেকেন্ড হয়েছে · "
               f"সর্বোচ্চ {state.get('minutes', '?')} মিনিটে নিজে থামবে।")
    col1, col2 = st.columns(2)
    if col1.button("⏹ Stop — লাইভ বন্ধ করুন", type="primary"):
        stop_stream()
        st.rerun()
    if col2.button("↻ অবস্থা আবার দেখুন"):
        st.rerun()
else:
    # শুধু দুটো box: ১) Drive লিংক  ২) YouTube Stream URL/key paste
    url = st.text_input("১) Google Drive ভিডিওর লিংক paste করুন")
    if st.button("⬇ Load — ভিডিও নামান") and url:
        try:
            with st.spinner("Drive থেকে নামানো হচ্ছে…"):
                dest = download_url(url)
            st.session_state["src"] = str(dest)
            st.session_state["src_name"] = "Drive-এর ভিডিও"
        except Exception as e:
            st.error(str(e))

    source_path = st.session_state.get("src")
    source_name = st.session_state.get("src_name", "")
    if source_path and Path(source_path).exists():
        size_mb = Path(source_path).stat().st_size / 1024 / 1024
        st.info(f"✅ ভিডিও তৈরি: {source_name} ({size_mb:.1f} MB)")

    stream_paste = st.text_input(
        "২) YouTube থেকে কপি করা Stream URL আর key এখানে paste করুন",
        type="password",
        help="Studio থেকে Stream URL কপি করে paste করুন, তারপর space দিয়ে "
             "stream key-টাও paste করুন। শুধু key paste করলেও চলবে।")
    st.caption("টেস্টের সময় YouTube Studio-তে লাইভটা Unlisted বা Private রাখুন। "
               "একবারে সর্বোচ্চ ১৫ মিনিট চলবে। সংযোগ RTMPS (443 পোর্ট) দিয়ে হবে।")

    if st.button("▶ Start Live", type="primary"):
        try:
            if not source_path or not Path(source_path).exists():
                raise ValueError("আগে Drive লিংক দিয়ে Load চাপুন।")
            srv, key = parse_stream_input(stream_paste)
            has_audio = probe_has_audio(source_path)
            cmd = build_ffmpeg_cmd(source_path, srv, key,
                                   "480p (টেস্টের জন্য ভালো)",
                                   MAX_MINUTES, has_audio)
            start_stream(cmd, source_name or "ভিডিও", MAX_MINUTES)
            time.sleep(3)
            if running_pid():
                st.rerun()
            else:
                st.error("লাইভ শুরু হয়েই থেমে গেছে — নিচের লগ দেখুন।")
                if not re.fullmatch(r"[a-z0-9]{4}(-[a-z0-9]{4}){4}", key):
                    st.warning(
                        f"key-টা YouTube-এর সাধারণ আকারের (xxxx-xxxx-xxxx-xxxx-xxxx) "
                        f"মনে হচ্ছে না — দৈর্ঘ্য {len(key)} অক্ষর। Studio-র ওই একই "
                        "লাইভ থেকে key আবার কপি করে শুধু key-টা paste করে দেখুন।")
        except Exception as e:
            st.error(str(e))

if LOG_FILE.exists() and LOG_FILE.stat().st_size:
    with st.expander("ffmpeg লগ (শেষ অংশ)"):
        tail = LOG_FILE.read_bytes()[-4000:].decode("utf-8", "replace")
        st.code(redact(tail))
