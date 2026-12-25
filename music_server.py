# MUSIC_KEY=doi-khoa-nay uvicorn music_api:app --host 0.0.0.0 --port 8000

import json
import logging
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from flask import Flask, Response, jsonify, request
import yt_dlp

# Cấu hình log hiển thị rõ ràng trên terminal
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("MusicServer")

app = Flask(__name__)

# Bộ nhớ đệm tạm lưu URL stream và lời bài hát (tự hết hạn sau 30 phút)
CACHE_TTL = 1800
lyrics_cache = {}
stream_url_cache = {}
cache_lock = threading.Lock()


def cleanup_expired_cache():
    now = time.time()
    with cache_lock:
        for k in list(lyrics_cache.keys()):
            if now - lyrics_cache[k]["ts"] > CACHE_TTL:
                del lyrics_cache[k]
        for k in list(stream_url_cache.keys()):
            if now - stream_url_cache[k]["ts"] > CACHE_TTL:
                del stream_url_cache[k]

def fetch_lrc_lyrics(song, artist=""):
    return ""

def extract_youtube_audio_url(query: str) -> str:
    """Trích xuất URL luồng audio tốt nhất từ YouTube qua yt-dlp"""
    now = time.time()
    with cache_lock:
        cached = stream_url_cache.get(query)
        if cached and (now - cached["ts"] < CACHE_TTL):
            return cached["url"]

    ydl_opts = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch1",
        "extract_flat": False,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{query}", download=False)
        if not info or "entries" not in info or len(info["entries"]) == 0:
            raise ValueError("Không tìm thấy video phù hợp trên YouTube")
        entry = info["entries"][0]
        stream_url = entry["url"]
        title = entry.get("title", query)
        logger.info(f"Đã khớp bài hát: {title}")

    with cache_lock:
        stream_url_cache[query] = {"url": stream_url, "ts": now}
    return stream_url


@app.route("/health", methods=["GET"])
def health_check():
    return jsonify({"status": "ok", "service": "ESP32-S3 Music Backend API"})


@app.route("/stream_pcm", methods=["GET"])
def stream_pcm():
    cleanup_expired_cache()
    song = request.args.get("song", "").strip()
    artist = request.args.get("artist", "").strip()

    if not song:
        return jsonify({"error": "Missing song parameter"}), 400

    query = f"{song} {artist}".strip()
    logger.info(f"ESP32 yêu cầu bài hát: '{query}'")

    # Tìm lời bài hát đồng bộ
    lrc_text = fetch_lrc_lyrics(song, artist)
    has_lyrics = bool(lrc_text)
    if has_lyrics:
        with cache_lock:
            lyrics_cache[query] = {"text": lrc_text, "ts": time.time()}

    # Trích xuất trước link YouTube để khi ESP32 gọi /play là phát ngay không bị trễ
    try:
        extract_youtube_audio_url(query)
    except Exception as e:
        logger.error(f"Lỗi tìm nhạc '{query}': {e}")
        return jsonify({"error": str(e)}), 404

    encoded_q = urllib.parse.quote(query)
    return jsonify(
        {
            "audio_url": f"/play?q={encoded_q}",
            "lyric_url": f"/lyric?q={encoded_q}" if has_lyrics else "",
            "language": "vietnamese",
        }
    )


@app.route("/lyric", methods=["GET"])
def get_lyric():
    query = request.args.get("q", "")
    with cache_lock:
        entry = lyrics_cache.get(query)
        lrc_content = entry["text"] if entry else ""
    return Response(lrc_content, mimetype="text/plain; charset=utf-8")


@app.route("/play", methods=["GET"])
def play_audio():
    query = request.args.get("q", "")
    if not query:
        return "Missing query", 400

    try:
        stream_url = extract_youtube_audio_url(query)
    except Exception as e:
        logger.error(f"Không thể lấy link stream cho '{query}': {e}")
        return "Extraction failed", 500

    logger.info(f"Bắt đầu stream MP3 cho ESP32: '{query}'")

    def generate_mp3_stream():
        # Dùng yt-dlp tải luồng gốc và đẩy qua pipe cho ffmpeg để tránh YouTube chặn 403
        yt_cmd = [
            "yt-dlp",
            "-f", "bestaudio/best",
            "--no-playlist",
            "--quiet",
            "-o", "-",
            f"ytsearch1:{query}",
        ]
        ffmpeg_cmd = [
            "ffmpeg",
            "-i", "pipe:0",
            "-vn",
            "-map_metadata", "-1",
            "-f", "mp3",
            "-b:a", "128k",
            "-ar", "24000",
            "-ac", "1",
            "pipe:1",
        ]
        yt_proc = subprocess.Popen(
            yt_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        ff_proc = subprocess.Popen(
            ffmpeg_cmd,
            stdin=yt_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=4096,
        )
        yt_proc.stdout.close()  # Cho phép yt_proc nhận tín hiệu SIGPIPE nếu ffmpeg dừng

        try:
            while True:
                chunk = ff_proc.stdout.read(2048)
                if not chunk:
                    break
                yield chunk
        except GeneratorExit:
            logger.info(f"ESP32 đã ngắt kết nối stream: '{query}'")
        finally:
            for p in (ff_proc, yt_proc):
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        p.kill()

    return Response(generate_mp3_stream(), mimetype="audio/mpeg")


if __name__ == "__main__":
    logger.info("Khởi động Music Backend API tại http://192.168.68.119:5005 ...")
    app.run(host="0.0.0.0", port=5005, threaded=True)