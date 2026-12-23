"""ছোট RTMP লাইভ টেস্ট অ্যাপ (Streamlit + ffmpeg + yt-dlp)।

নিরাপত্তা:
- অ্যাপটা Streamlit-এ Private করে Deploy করতে হবে।
- Stream key কোথাও সেভ হয় না, লগে দেখানো হয় না (redact করা হয়)।
- ভিডিও শেষ হলে লাইভ নিজে থেকে বন্ধ হবে। লুপ নেই।
"""

import hmac
import io
import ipaddress
import json
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
import streamlit as st

WORKDIR = Path("/tmp/rtmp-live-test")
WORKDIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = WORKDIR / "state.json"
LOG_FILE = WORKDIR / "ffmpeg.log"
COOKIES_FILE = WORKDIR / "yt_cookies.txt"
DENO_BIN = WORKDIR / "deno"
MAX_BYTES = 600 * 1024 * 1024  # 600 MB (শুধু Drive ফাইলের জন্য)

QUALITIES = {
    "480p (টেস্টের জন্য ভালো)": (480, "1200k"),
    "360p (সবচেয়ে হালকা)": (360, "800k"),
    "720p (বেশি CPU লাগবে)": (720, "2500k"),
    "Copy — রি-এনকোড ছাড়া (ভিডিও H.264/AAC হলে)": (0, ""),
}


# ---------- pure helpers ----------

def ensure_deno() -> Path:
    """yt-dlp-এর YouTube JS challenge সলভ করার জন্য Deno বাইনারি নিশ্চিত করে।"""
    if DENO_BIN.exists():
        return DENO_BIN
    url = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        zf.extract("deno", WORKDIR)
    DENO_BIN.chmod(DENO_BIN.stat().st_mode | stat.S_IEXEC)
    return DENO_BIN


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").lower()
    return host in (
        "youtu.be",
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    )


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
    if (p.hostname or "").endswith(".rtmp.youtube.com"):
        return "rtmps://a.rtmps.youtube.com:443/live2"
    return server


DEFAULT_SERVER = "rtmps://a.rtmps.youtube.com:443/live2"


def parse_stream_input(text: str):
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
                     has_audio: bool) -> list:
    height, bitrate = QUALITIES[quality]
    dest = f"{server}/{key}"
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
           "-stats_period", "5", "-re", "-i", src]
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-map", "0:v:0",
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
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return None
    except (ChildProcessError, OSError):
        pass
    try:
        pstat = Path(f"/proc/{pid}/stat").read_text()
        if pstat.rsplit(")", 1)[-1].split()[0] == "Z":
            return None
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return pid
    except (ProcessLookupError, PermissionError, OSError):
        return None


def start_stream(cmd: list, source_name: str, env: dict | None = None) -> int:
    if running_pid():
        raise RuntimeError("একটা লাইভ ইতিমধ্যে চলছে — আগে Stop করুন।")
    log = open(LOG_FILE, "wb")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                            env=env, start_new_session=True)
    STATE_FILE.write_text(json.dumps({
        "pid": proc.pid, "started_at": time.time(),
        "source": source_name,
    }))
    return proc.pid


def start_youtube_stream(yt_url: str, server: str, key: str, quality: str,
                         source_name: str, cookies_path: Path | None = None) -> int:
    """YouTube থেকে সরাসরি পাইপ করে ffmpeg-এ পাঠিয়ে লাইভ চালায় (ডাউনলোড ছাড়াই)।"""
    deno = ensure_deno()
    height, bitrate = QUALITIES[quality]
    h = height or 480
    b = bitrate or "1200k"

    yt_cmd = [
        "yt-dlp", "--no-playlist", "--force-ipv4", "--no-progress",
        "--js-runtimes", f"deno:{deno}",
        "--remote-components", "ejs:github",
        "-f", f"best[height<={h}]/bestvideo[height<={h}]+bestaudio/best",
        "-o", "-",
    ]
    if cookies_path and cookies_path.exists():
        yt_cmd += ["--cookies", str(cookies_path)]
    else:
        yt_cmd += ["--extractor-args", "youtube:player_client=web_safari,ios"]

    ff_cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
        "-stats_period", "5", "-re", "-i", "pipe:0",
    ]
    if height == 0:
        ff_cmd += ["-c", "copy"]
    else:
        ff_cmd += [
            "-vf", f"scale=-2:'min({h},ih)',fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", b,
            "-maxrate", b, "-bufsize", b, "-g", "60", "-keyint_min", "60",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        ]
    ff_cmd += ["-f", "flv"]

    yt_str = " ".join(shlex.quote(x) for x in yt_cmd)
    ff_str = " ".join(shlex.quote(x) for x in ff_cmd)
    pipeline = f'{yt_str} "$YT_URL" | {ff_str} "$STREAM_DEST"'

    env = os.environ.copy()
    env["YT_URL"] = yt_url.strip()
    env["STREAM_DEST"] = f"{server}/{key}"

    return start_stream(["bash", "-o", "pipefail", "-c", pipeline],
                        source_name, env=env)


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


def probe_youtube_title(url: str, cookies_path: Path | None = None) -> str:
    """YouTube লিংকটি চালু আছে কি না দ্রুত যাচাই করে টাইটেল আনে।"""
    deno = ensure_deno()
    cmd = [
        "yt-dlp", "--no-playlist", "--force-ipv4",
        "--js-runtimes", f"deno:{deno}",
        "--remote-components", "ejs:github",
        "--ignore-no-formats-error",
        "--print", "%(title)s", "--skip-download",
    ]
    if cookies_path and cookies_path.exists():
        cmd += ["--cookies", str(cookies_path)]
    else:
        cmd += ["--extractor-args", "youtube:player_client=web_safari,ios"]
    cmd.append(url.strip())

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except FileNotFoundError:
        raise ValueError("সার্ভারে yt-dlp ইনস্টল নেই — requirements.txt-এ yt-dlp[default] যোগ করুন।")
    except subprocess.TimeoutExpired:
        raise ValueError("YouTube লিংক যাচাই করতে সময় বেশি লাগছে, আবার চেষ্টা করুন।")

    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip().splitlines()
        msg = err[-1] if err else "লিংক লোড করা যায়নি।"
        raise ValueError(f"YouTube লিংক লোড হয়নি: {msg}\n(বট ব্লক হলে নিচে Cookies পেস্ট করুন)")

    title = res.stdout.strip().splitlines()[0] if res.stdout.strip() else "YouTube ভিডিও"
    return title[:70]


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


# ---------- UI ----------

st.set_page_config(page_title="RTMP লাইভ টেস্ট", page_icon="📡")
st.title("📡 RTMP লাইভ টেস্ট")
st.caption("ভিডিও শেষ হলে লাইভ নিজে থেকে বন্ধ হবে। লুপ নেই। Stream key সেভ হয় না।")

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
               f"{elapsed // 60} মিনিট {elapsed % 60} সেকেন্ড হয়েছে।")
    col1, col2 = st.columns(2)
    if col1.button("⏹ Stop — লাইভ বন্ধ করুন", type="primary"):
        stop_stream()
        st.rerun()
    if col2.button("↻ অবস্থা আবার দেখুন"):
        st.rerun()
else:
    url = st.text_input("১) Google Drive বা YouTube ভিডিওর লিংক paste করুন")

    with st.expander("YouTube cookies (বট ব্লক বা 403 এরর এলে)"):
        raw_cookie = st.text_area(
            "ব্রাউজার থেকে Copy করা Cookies এখানে Paste করুন",
            placeholder="__Secure-YNID=...; GPS=1; ...",
            height=90,
        )
        if st.button("💾 Cookies সেভ করুন") and raw_cookie.strip():
            lines = ["# Netscape HTTP Cookie File"]
            for part in raw_cookie.strip().split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    if k:
                        lines.append(f".youtube.com\tTRUE\t/\tTRUE\t2147483647\t{k}\t{v}")
            COOKIES_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
            st.success("✅ Cookies কনভার্ট হয়ে সেভ হয়েছে!")

        uploaded_cookies = st.file_uploader("অথবা cookies.txt আপলোড করুন", type=["txt"])
        if uploaded_cookies is not None:
            COOKIES_FILE.write_bytes(uploaded_cookies.getvalue())
            st.success("✅ cookies.txt লোড হয়েছে।")

        if COOKIES_FILE.exists():
            st.info("Cookies সেট করা আছে।")
            if st.button("Cookies মুছুন"):
                COOKIES_FILE.unlink(missing_ok=True)
                st.rerun()

    if st.button("⬇ Load — ভিডিও লোড করুন") and url:
        try:
            if is_youtube_url(url):
                with st.spinner("YouTube লিংক যাচাই করা হচ্ছে… (প্রথমবার ১০–১৫ সেকেন্ড লাগতে পারে)"):
                    title = probe_youtube_title(
                        url, cookies_path=COOKIES_FILE if COOKIES_FILE.exists() else None
                    )
                st.session_state["src_type"] = "youtube"
                st.session_state["src"] = url.strip()
                st.session_state["src_name"] = f"YouTube: {title}"
            else:
                with st.spinner("Drive থেকে নামানো হচ্ছে…"):
                    dest = download_url(url)
                st.session_state["src_type"] = "file"
                st.session_state["src"] = str(dest)
                st.session_state["src_name"] = "Drive-এর ভিডিও"
        except Exception as e:
            st.error(str(e))

    src_type = st.session_state.get("src_type")
    source_path = st.session_state.get("src")
    source_name = st.session_state.get("src_name", "")

    if src_type == "youtube" and source_path:
        st.info(f"✅ সরাসরি লাইভের জন্য তৈরি: {source_name}")
    elif src_type == "file" and source_path and Path(source_path).exists():
        size_mb = Path(source_path).stat().st_size / 1024 / 1024
        st.info(f"✅ ভিডিও তৈরি: {source_name} ({size_mb:.1f} MB)")

    stream_paste = st.text_input(
        "২) YouTube থেকে কপি করা Stream URL আর key এখানে paste করুন",
        type="password",
        help="Studio থেকে Stream URL কপি করে paste করুন, তারপর space দিয়ে "
             "stream key-টাও paste করুন। শুধু key paste করলেও চলবে।")
    stream_quality = st.selectbox("৩) স্ট্রিম কোয়ালিটি", list(QUALITIES.keys()), index=0)
    st.caption("YouTube Studio-তে লাইভটা Unlisted বা Private রাখুন। "
               "সংযোগ RTMPS (443 পোর্ট) দিয়ে হবে।")

    if st.button("▶ Start Live", type="primary"):
        try:
            srv, key = parse_stream_input(stream_paste)
            if src_type == "youtube" and source_path:
                start_youtube_stream(
                    source_path, srv, key, stream_quality, source_name,
                    cookies_path=COOKIES_FILE if COOKIES_FILE.exists() else None,
                )
            elif src_type == "file" and source_path and Path(source_path).exists():
                has_audio = probe_has_audio(source_path)
                cmd = build_ffmpeg_cmd(source_path, srv, key, stream_quality, has_audio)
                start_stream(cmd, source_name or "ভিডিও")
            else:
                raise ValueError("আগে Drive বা YouTube লিংক দিয়ে Load চাপুন।")

            time.sleep(5)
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
