"""실시간 영상 목록 뷰어 백엔드.

twidouga.net 의 실시간 동영상 목록 페이지에서 영상 카드(data-video / data-video-lq /
data-image / data-url)만 추출해 정규화된 JSON으로 내려준다.

- 광고·배너·팝업·외부 리다이렉트 요소는 파싱 단계에서 읽지 않으며,
  결과 URL도 화이트리스트 도메인(video.twimg.com, pbs.twimg.com, x.com)만 통과시킨다.
"""
import html as html_lib
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder="static")

SOURCE_URL = "https://www.twidouga.net/ko/realtime_t1.php"
KST = timezone(timedelta(hours=9))
CACHE_TTL = 60  # seconds
FETCH_TIMEOUT = 12  # seconds

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# 허용 도메인 (광고/외부 리다이렉트 차단)
VIDEO_HOSTS = {"video.twimg.com"}
THUMB_HOSTS = {"pbs.twimg.com"}
TWEET_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}

_cache = {"ts": 0.0, "payload": None}
_cache_lock = threading.Lock()

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|iframe|noscript|ins)\b[^>]*>.*?</\1\s*>", re.I | re.S
)
_DIV_TAG_RE = re.compile(r"<div\b[^>]*>", re.I)
_ATTR_RE = re.compile(
    r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))"
)
_IMG_SRC_RE = re.compile(r"<img\b[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)')", re.I)
_X_HREF_RE = re.compile(
    r"href\s*=\s*(?:\"(https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^\"]+/status/[^\"]+)\"|'([^']+)')",
    re.I,
)
_RES_RE = re.compile(r"/(\d{2,5})x(\d{2,5})/")


def _kst_now_text():
    now = datetime.now(KST)
    return "%d/%d %02d:%02d" % (now.month, now.day, now.hour, now.minute)


def _unescape(value):
    return html_lib.unescape((value or "").strip())


def _clean_https(url):
    """프로토콜 상대/HTTP URL을 HTTPS로 정리하고 앞뒤 공백·따옴표를 제거한다."""
    u = _unescape(url).strip().strip("\"'")
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    return u


def _host(url):
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _clean_video_url(url):
    """video.twimg.com 의 MP4만 허용한다. 그 외(광고·리다이렉트 등)는 빈 값."""
    u = _clean_https(url)
    if not u.startswith("https://"):
        return ""
    if _host(u) not in VIDEO_HOSTS:
        return ""
    path = urllib.parse.urlsplit(u).path
    if not path.lower().endswith(".mp4"):
        return ""
    return u


def _clean_thumb_url(url):
    """pbs.twimg.com 이미지 썸네일만 허용. 사이트 공통 ogp.png 등은 제외한다."""
    u = _clean_https(url)
    if not u.startswith("https://"):
        return ""
    if _host(u) not in THUMB_HOSTS:
        return ""
    parts = urllib.parse.urlsplit(u)
    name = (parts.path.rsplit("/", 1)[-1] or "").lower()
    if "ogp" in name or "logo" in name or "banner" in name:
        return ""
    if not re.search(r"\.(jpe?g|png|webp)(?:$|@)", name):
        return ""
    return u


def _clean_tweet_url(url):
    """X(트위터) 원본 상태 링크만 허용한다."""
    u = _clean_https(url)
    if not u.startswith("https://"):
        return ""
    if _host(u) not in TWEET_HOSTS:
        return ""
    if "/status/" not in urllib.parse.urlsplit(u).path:
        return ""
    return u


def _video_key(url):
    """같은 영상의 고화질/저화질 URL을 하나로 묶는 키 (…/vid/ 앞의 영상 ID 경로)."""
    path = urllib.parse.urlsplit(url).path.lower()
    idx = path.find("/vid/")
    if idx > 0:
        return path[:idx]
    return path


def _res_info(video_url):
    """URL 경로의 WxH에서 (짧은 변 기준 '720p', width, height, 면적)을 뽑는다."""
    m = _RES_RE.search(urllib.parse.urlsplit(video_url).path)
    if not m:
        return "", 0, 0, 0
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return "", 0, 0, 0
    return "%dp" % min(w, h), w, h, w * h


def _parse_attrs(tag):
    attrs = {}
    for m in _ATTR_RE.finditer(tag):
        key = m.group(1).lower()
        val = m.group(2)
        if val is None:
            val = m.group(3)
        if val is None:
            val = m.group(4)
        attrs[key] = _unescape(val)
    return attrs


def parse_videos(page_html):
    """페이지 HTML에서 영상 카드만 뽑아 중복 제거된 목록으로 반환한다."""
    # 스크립트·스타일·iframe·광고(ins) 마크업은 통째로 제거한 뒤 카드만 읽는다.
    cleaned = _SCRIPT_STYLE_RE.sub(" ", page_html or "")
    matches = []
    for dm in _DIV_TAG_RE.finditer(cleaned):
        tag_attrs = _parse_attrs(dm.group(0))
        if "grid-item" in (tag_attrs.get("class") or "").split():
            matches.append((dm, tag_attrs))

    raw = []
    for pos, (m, attrs) in enumerate(matches):
        tag = m.group(0)
        end = matches[pos + 1][0].start() if pos + 1 < len(matches) else min(len(cleaned), m.end() + 8000)
        inner = cleaned[m.end():end]

        # 광고 슬롯(grid-item--wide)·숨김 카나리아(tdg-cnry 등)·표시 숨김 요소는 제외
        classes = (attrs.get("class") or "").split()
        if "grid-item--wide" in classes:
            continue
        if (attrs.get("aria-hidden") or "").lower() == "true":
            continue
        style = (attrs.get("style") or "").replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            continue
        elem_id = (attrs.get("id") or "").strip().lower()
        if elem_id.startswith("tdg-") or "cnry" in elem_id:
            continue

        base_id = attrs.get("data-id") or ""
        if not re.fullmatch(r"\d+", base_id):
            # 실제 영상 카드는 모두 숫자 data-id를 가진다. 없으면 광고·미끼 요소로 본다.
            continue

        tweet_id = attrs.get("data-tweetid") or ""
        tweet_url = _clean_tweet_url(attrs.get("data-url") or "")
        if not tweet_url:
            hm = _X_HREF_RE.search(inner)
            if hm:
                tweet_url = _clean_tweet_url(hm.group(1) or hm.group(2) or "")

        inner_thumb = ""
        im = _IMG_SRC_RE.search(inner)
        if im:
            inner_thumb = im.group(1) or im.group(2) or ""

        # 카드 하나가 여러 영상(video2~4)을 가질 수 있어 각각을 별도 항목으로 만든다.
        for n in range(1, 5):
            suffix = "" if n == 1 else str(n)
            video_url = _clean_video_url(attrs.get("data-video" + suffix) or "")
            lq_url = _clean_video_url(attrs.get("data-video-lq" + suffix) or "")

            if not video_url and lq_url:
                video_url, lq_url = lq_url, ""
            if not video_url:
                continue

            res, w, h, area = _res_info(video_url)
            fb_res, fb_w, fb_h, fb_area = _res_info(lq_url) if lq_url else ("", 0, 0, 0)
            if lq_url and lq_url == video_url:
                lq_url, fb_area, fb_res = "", 0, ""
            if lq_url and fb_area > area:
                # 고화질/저화질이 뒤바뀐 경우 교체
                video_url, lq_url = lq_url, video_url
                res, w, h, area, fb_res = fb_res, fb_w, fb_h, fb_area, res

            thumb = _clean_thumb_url(attrs.get("data-image" + suffix) or "")
            if not thumb and n == 1:
                thumb = _clean_thumb_url(inner_thumb)

            item_id = base_id
            if n > 1:
                item_id = "%s-%d" % (base_id or (tweet_id or "v"), n)

            raw.append({
                "id": item_id or (tweet_id or video_url.rsplit("/", 1)[-1]),
                "tweetId": tweet_id,
                "videoUrl": video_url,
                "fallbackUrl": lq_url,
                "thumb": thumb,
                "tweetUrl": tweet_url,
                "res": res,
                "width": w,
                "height": h,
                "_area": area,
                "_fb_area": fb_area if lq_url else 0,
            })

    # 같은 영상(쿼리 제외 URL 기준)은 1개로 합치고, 가장 높은 해상도를 videoUrl,
    # 가장 낮은 해상도를 fallbackUrl로 남긴다.
    order = []
    by_key = {}
    for r in raw:
        key = _video_key(r["videoUrl"])
        if key in by_key:
            cur = by_key[key]
            # 후보 URL을 모두 모아 가장 높은 해상도=videoUrl, 가장 낮은 해상도=fallbackUrl
            scores = {}
            for cand in (cur["videoUrl"], r["videoUrl"], cur["fallbackUrl"], r["fallbackUrl"]):
                if cand and cand not in scores:
                    scores[cand] = _res_info(cand)[3] or 0
            main_url = max(scores.keys(), key=lambda c: scores[c])
            main_res, main_w, main_h, main_area = _res_info(main_url)
            fb_cands = [
                c for c in scores
                if c != main_url and scores[c] > 0 and scores[c] < main_area
            ]
            if fb_cands:
                fb_url = min(fb_cands, key=lambda c: scores[c])
            else:
                others = [c for c in scores if c != main_url]
                fb_url = others[0] if others else ""
            cur["videoUrl"] = main_url
            cur["res"] = main_res
            cur["width"] = main_w
            cur["height"] = main_h
            cur["_area"] = main_area
            cur["fallbackUrl"] = fb_url
            cur["_fb_area"] = scores.get(fb_url, 0)
            if not cur["thumb"] and r["thumb"]:
                cur["thumb"] = r["thumb"]
            if not cur["tweetUrl"] and r["tweetUrl"]:
                cur["tweetUrl"] = r["tweetUrl"]
            continue
        by_key[key] = r
        order.append(r)

    items = []
    for idx, r in enumerate(order, 1):
        items.append({
            "id": r["id"],
            "index": idx,
            "videoUrl": r["videoUrl"],
            "fallbackUrl": r["fallbackUrl"],
            "thumb": r["thumb"],
            "tweetUrl": r["tweetUrl"],
            "res": r["res"],
            "width": r["width"],
            "height": r["height"],
        })
    return items


def fetch_videos(force=False):
    """캐시(60초)를 쓰거나 twidouga에서 새로 받아 정규화한다."""
    now = time.time()
    if not force and _cache["payload"] is not None and now - _cache["ts"] < CACHE_TTL:
        return _cache["payload"]

    with _cache_lock:
        now = time.time()
        if not force and _cache["payload"] is not None and now - _cache["ts"] < CACHE_TTL:
            return _cache["payload"]
        try:
            resp = requests.get(SOURCE_URL, headers=HEADERS, timeout=FETCH_TIMEOUT)
            if resp.status_code != 200:
                raise RuntimeError("원본 응답 오류 (HTTP %s)" % resp.status_code)
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding or "utf-8"
            items = parse_videos(resp.text)
            payload = {
                "ok": True,
                "count": len(items),
                "fetchedAt": _kst_now_text(),
                "items": items,
            }
            _cache["payload"] = payload
            _cache["ts"] = time.time()
            return payload
        except Exception as exc:
            # 실패 시 직전 캐시가 있으면 그대로 보여 준다.
            if _cache["payload"] is not None:
                return _cache["payload"]
            raise exc


@app.after_request
def add_api_headers(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/manifest.json")
def manifest():
    return send_from_directory(app.static_folder, "manifest.json", mimetype="application/manifest+json")


@app.get("/icon.svg")
def icon():
    return send_from_directory(app.static_folder, "icon.svg", mimetype="image/svg+xml")


@app.get("/icon-192.png")
def icon_192():
    return send_from_directory(app.static_folder, "icon-192.png", mimetype="image/png")


@app.get("/icon-512.png")
def icon_512():
    return send_from_directory(app.static_folder, "icon-512.png", mimetype="image/png")


@app.get("/sw.js")
def sw():
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.get("/health")
def health():
    return jsonify(ok=True)


@app.get("/api/videos")
def api_videos():
    force = request.args.get("force", "0") in ("1", "true", "yes")
    try:
        payload = fetch_videos(force=force)
    except Exception as exc:
        return jsonify(
            ok=False,
            count=0,
            fetchedAt="",
            items=[],
            error="실시간 영상 목록을 불러오지 못했어요: %s" % exc,
        ), 502
    return jsonify(payload)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
