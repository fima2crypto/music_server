"""API tìm nhạc cho ESP32.

Cài:  pip install fastapi uvicorn zingmp3-api   (và cài ffmpeg có libopus)
Chạy: MUSIC_KEY=doi-khoa-nay uvicorn music_api:app --host 0.0.0.0 --port 8000
"""
import difflib
import os
import re
import secrets
import subprocess
import time
import unicodedata
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

MUSIC_DIR = Path(os.getenv("MUSIC_DIR", "./music"))
API_KEY = os.getenv("MUSIC_KEY", "")
SOURCES = os.getenv("MUSIC_SOURCES", "local,zing").split(",")
TTL = 3600
STREAMS: dict[str, tuple[float, str]] = {}   # id -> (hết hạn, nguồn)

app = FastAPI()


def norm(s: str) -> str:
    s = unicodedata.normalize("NFD", s.lower().replace("đ", "d"))
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


NUMBERS = dict(zip("mot hai ba bon nam sau bay tam chin muoi".split(), map(str, range(1, 11))))


def words(text: str) -> list[str]:
    """'Hồng Kông Một' -> ['hong', 'kong', '1']"""
    return [NUMBERS.get(w, w) for w in re.findall(r"[a-z]+|[0-9]+", norm(text))]


def from_local(q: str):
    files = [p for p in MUSIC_DIR.rglob("*") if p.suffix.lower() in (".mp3", ".wav", ".m4a", ".flac")]
    wq = words(q)
    if not files or not wq:
        return None

    def score(p):
        wn = words(p.stem)
        if "".join(wq) in "".join(wn):
            cover = 1.0
        else:
            cover = sum(w in wn for w in wq) / len(wq)
        # bằng điểm thì ưu tiên tên file gần giống nhất
        return cover, difflib.SequenceMatcher(None, " ".join(wq), " ".join(wn)).ratio()

    best = max(files, key=score)
    if score(best)[0] < 0.75:
        return None
    print(f"Local: '{q}' -> {best.name}")
    return best.stem, "", str(best.resolve())


def from_zing(q: str):
    from zingmp3_api import ZingMp3  # thư viện không chính thức

    # Sửa lỗi thư viện: nó ký bằng giờ hiện tại nhưng lại gửi giờ lúc import
    ZingMp3.CTIME = str(int(time.time()))
    ZingMp3._get_ctime = lambda: ZingMp3.CTIME

    res = ZingMp3.search(q)
    if res.get("err") != 0:
        raise RuntimeError(res.get("msg"))
    for song in (res.get("data", {}).get("songs") or [])[:5]:
        data = ZingMp3.get_song(song["encodeId"])
        url = (data.get("data") or {}).get("128")
        if data.get("err") == 0 and url and url.startswith("http"):
            return song["title"], song.get("artistsNames", ""), url
    return None


FINDERS = {"local": from_local, "zing": from_zing}


@app.get("/search")
def search(q: str, request: Request, x_api_key: str = Header("")):
    if API_KEY and not secrets.compare_digest(x_api_key.encode(), API_KEY.encode()):
        raise HTTPException(401, "Sai khóa")
    for name in SOURCES:
        try:
            found = FINDERS[name](q.strip()[:200])
        except Exception as e:
            print(f"Nguồn {name} lỗi: {e}")
            continue
        if found:
            title, artist, src = found
            now = time.time()
            for k in [k for k, v in list(STREAMS.items()) if v[0] < now]:
                STREAMS.pop(k, None)
            sid = secrets.token_urlsafe(16)
            STREAMS[sid] = (now + TTL, src)
            return {"title": title, "artist": artist,
                    "url": str(request.url_for("stream", sid=sid))}
    raise HTTPException(404, "Không tìm thấy bài hát")


@app.get("/stream/{sid}")
def stream(sid: str):
    item = STREAMS.get(sid)
    if not item or item[0] < time.time():
        raise HTTPException(404)

    def chunks():
        # Ogg/Opus mono, khung 60 ms: đúng định dạng firmware giải mã được
        # nguồn trên mạng có thể ngắt giữa chừng: cho ffmpeg tự nối lại
        retry = (["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
                 if item[1].startswith("http") else [])
        proc = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", *retry, "-i", item[1], "-vn", "-ac", "1", "-ar", "24000",
             "-c:a", "libopus", "-b:a", "48k", "-frame_duration", "60", "-f", "ogg", "pipe:1"],
            stdout=subprocess.PIPE)
        try:
            while data := proc.stdout.read1(4096):
                yield data
        finally:
            proc.kill()
            proc.wait()

    return StreamingResponse(chunks(), media_type="audio/ogg")