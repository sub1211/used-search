"""실시간 영상 목록 뷰어 백엔드.

twidouga.net 의 실시간 동영상 목록 페이지에서 영상 카드(data-video / data-video-lq /
data-image / data-url)만 추출해 정규화된 JSON으로 내려준다.

- 광고·배너·팝업·외부 리다이렉트 요소는 파싱 단계에서 읽지 않으며,
  결과 URL도 화이트리스트 도메인(video.twimg.com, pbs.twimg.com, x.com)만 통과시킨다.
- twidouga 페이지의 '더 불러오기'가 쓰는 내부 API(api/videos.php?page=N, X-Api-Token)를
  서버에서 대신 호출해 광고·카운트다운 없이 다음 페이지 영상을 내려준다.
- 앱 잠금: 서버에서 PIN 해시를 검증하고 발급한 토큰이 있어야 /api/videos 를 내려준다.
"""
import hashlib
import hmac
import html as html_lib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, request, send_from_directory

try:
    from curl_cffi import requests as curl_requests
except Exception:  # curl_cffi 미설치 시 curl 서브프로세스/requests 로 폴백
    curl_requests = None

_CURL_BIN = shutil.which("curl")
_IMPERSONATE = "chrome"

app = Flask(__name__, static_folder="static")

SOURCE_URL = "https://www.twidouga.net/ko/realtime_t1.php"
API_URL = "https://www.twidouga.net/ko/api/videos.php"
KST = timezone(timedelta(hours=9))
CACHE_TTL = 60  # seconds
FETCH_TIMEOUT = 12  # seconds
MAX_PAGE = 5000

# --- 앱 잠금 (4자리 PIN) ---
# 클라이언트에는 PIN을 두지 않고, 서버에서 sha256 해시를 비교한다.
_DEFAULT_PIN_HASH = hashlib.sha256(b"6035").hexdigest()
TOKEN_TTL = 12 * 3600  # seconds
_token_store = {}
_token_lock = threading.Lock()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# 허용 도메인 (광고/외부 리다이렉트 차단)
VIDEO_HOSTS = {"video.twimg.com"}
THUMB_HOSTS = {"pbs.twimg.com"}
TWEET_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}

_cache = {"ts": 0.0, "payload": None}
_page_cache = {}
_cache_lock = threading.Lock()
_api_token_cache = {"token": None, "ts": 0.0}
_API_TOKEN_RE = re.compile(r'API_TOKEN\s*=\s*["\']([^"\']+)["\']')


class _HttpResult:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


def _tw_get_curl(url, headers, timeout):
    """curl 서브프로세스(HTTP/2)로 원본 페이지/API를 받아 온다."""
    cmd = [_CURL_BIN, "-sS", "-L", "--http2", "--compressed", "--max-time", str(int(timeout))]
    for key, value in headers.items():
        cmd.extend(["-H", "%s: %s" % (key, value)])
    cmd.extend(["-w", "\n%{http_code}", url])
    out = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
    if out.returncode != 0:
        err = out.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError("curl 실패 (code %s): %s" % (out.returncode, err[:200]))
    raw = out.stdout
    idx = raw.rfind(b"\n")
    if idx < 0:
        raise RuntimeError("curl 응답 형식 오류")
    body = raw[:idx]
    status = int(raw[idx + 1:].decode("ascii", "replace").strip() or "0")
    return _HttpResult(status, body.decode("utf-8", "replace"))


def _tw_get(url, headers, params=None, timeout=FETCH_TIMEOUT):
    """twidouga.net 요청용 HTTP 클라이언트.

    Cloudflare 가 Python requests 의 TLS/HTTP1.1 핑거프린트를 403 으로 막기 때문에
    브라우저 TLS 핑거프린트를 흉내 내는 curl_cffi(impersonate=chrome)를 우선 사용하고,
    실패하면 curl 서브프로세스(HTTP/2), 마지막으로 requests 순으로 폴백한다.
    """
    full_url = url
    if params:
        sep = "&" if "?" in full_url else "?"
        full_url = full_url + sep + urllib.parse.urlencode(params)
    last_exc = None
    if curl_requests is not None:
        try:
            # impersonate 의 브라우저 핑거프린트와 User-Agent 가 어긋나면 Cloudflare 가
            # 챌린지를 걸므로, curl_cffi 에서는 UA 헤더를 덮어쓰지 않고 기본값을 쓰게 한다.
            cffi_headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
            resp = curl_requests.get(
                full_url, headers=cffi_headers, impersonate=_IMPERSONATE, timeout=timeout
            )
            challenge = resp.status_code == 403 and (
                "just a moment" in (resp.text or "").lower()
                or "cf-mitigated" in (resp.headers.get("cf-mitigated") or "").lower()
            )
            if not challenge:
                return _HttpResult(resp.status_code, resp.text)
            last_exc = RuntimeError("Cloudflare 챌린지 (HTTP 403)")
        except Exception as exc:
            last_exc = exc
    if _CURL_BIN:
        try:
            return _tw_get_curl(full_url, headers, timeout)
        except Exception as exc:
            last_exc = exc
    try:
        resp = requests.get(full_url, headers=headers, timeout=timeout)
        return _HttpResult(resp.status_code, resp.text)
    except Exception as exc:
        if last_exc is not None:
            raise RuntimeError("원본 요청 실패: %s" % exc) from exc
        raise


def _pin_hash():
    """환경변수 APP_PIN_HASH(해시 직접) 또는 APP_PIN(평문 재정의)으로 PIN을 바꿀 수 있다."""
    env_hash = (os.environ.get("APP_PIN_HASH") or "").strip().lower()
    if env_hash:
        return env_hash
    env_pin = os.environ.get("APP_PIN")
    if env_pin:
        return hashlib.sha256(env_pin.encode("utf-8")).hexdigest()
    return _DEFAULT_PIN_HASH


def _issue_token():
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with _token_lock:
        for key in [k for k, exp in _token_store.items() if exp < now]:
            _token_store.pop(key, None)
        _token_store[tok] = now + TOKEN_TTL
    return tok


def _request_token():
    tok = (request.headers.get("X-App-Token") or "").strip()
    if not tok:
        auth = (request.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
    return tok


def _token_valid(tok):
    if not tok:
        return False
    now = time.time()
    with _token_lock:
        exp = _token_store.get(tok)
        if exp is None:
            return False
        if exp < now:
            _token_store.pop(tok, None)
            return False
    return True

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

    return _finalize_items(raw)


def _finalize_items(raw):
    """같은 영상(쿼리 제외 URL 기준)은 1개로 합치고, 가장 높은 해상도를 videoUrl,
    가장 낮은 해상도를 fallbackUrl로 남긴다."""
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


def parse_api_rows(rows):
    """twidouga api/videos.php JSON 행을 페이지 HTML과 같은 화이트리스트 규칙으로 정규화한다."""
    raw = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        base_id = str(row.get("id") or "").strip()
        if not re.fullmatch(r"\d+", base_id):
            continue
        tweet_id = str(row.get("tweetid") or "")
        tweet_url = _clean_tweet_url(row.get("url") or "")
        for n in range(1, 5):
            suffix = "" if n == 1 else str(n)
            video_url = _clean_video_url(row.get("video" + suffix) or "")
            lq_url = _clean_video_url(row.get("video" + suffix + "_lq") or "")
            if not video_url and lq_url:
                video_url, lq_url = lq_url, ""
            if not video_url:
                continue
            res, w, h, area = _res_info(video_url)
            fb_res, fb_w, fb_h, fb_area = _res_info(lq_url) if lq_url else ("", 0, 0, 0)
            if lq_url and lq_url == video_url:
                lq_url, fb_area, fb_res = "", 0, ""
            if lq_url and fb_area > area:
                video_url, lq_url = lq_url, video_url
                res, w, h, area, fb_res = fb_res, fb_w, fb_h, fb_area, res
            thumb = _clean_thumb_url(row.get("image" + suffix) or "")
            if not thumb and n == 1:
                thumb = _clean_thumb_url(row.get("image") or "")
            item_id = base_id if n == 1 else "%s-%d" % (base_id, n)
            raw.append({
                "id": item_id,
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
    return _finalize_items(raw)


def _get_api_token(force=False):
    """realtime_t1.php 페이지에 박힌 X-Api-Token을 읽어 둔다(30분 캐시)."""
    now = time.time()
    if not force and _api_token_cache["token"] and now - _api_token_cache["ts"] < 1800:
        return _api_token_cache["token"]
    resp = _tw_get(SOURCE_URL, HEADERS)
    if resp.status_code != 200:
        raise RuntimeError("원본 페이지 오류 (HTTP %s)" % resp.status_code)
    m = _API_TOKEN_RE.search(resp.text)
    if not m:
        raise RuntimeError("원본 API 토큰을 찾지 못했어요")
    _api_token_cache["token"] = m.group(1)
    _api_token_cache["ts"] = time.time()
    return _api_token_cache["token"]


def _api_headers(token):
    h = dict(HEADERS)
    h["Accept"] = "application/json, text/javascript, */*; q=0.01"
    h["X-Requested-With"] = "XMLHttpRequest"
    h["Referer"] = SOURCE_URL
    h["X-Api-Token"] = token
    return h


def _fetch_api_page(page):
    token = _get_api_token()
    resp = _tw_get(API_URL, _api_headers(token), params={"page": page})
    if resp.status_code == 403:
        token = _get_api_token(force=True)
        resp = _tw_get(API_URL, _api_headers(token), params={"page": page})
    if resp.status_code != 200:
        raise RuntimeError("원본 응답 오류 (HTTP %s)" % resp.status_code)
    try:
        rows = resp.json()
    except ValueError:
        raise RuntimeError("원본 응답 형식 오류")
    if not isinstance(rows, list):
        raise RuntimeError("원본 응답 형식 오류")
    items = parse_api_rows(rows)
    has_more = len(rows) > 0
    return {
        "ok": True,
        "page": page,
        "count": len(items),
        "hasMore": has_more,
        "nextPage": page + 1 if has_more else None,
        "fetchedAt": _kst_now_text(),
        "items": items,
    }


def fetch_videos(force=False):
    """1페이지 목록(캐시 60초). twidouga 실시간 API를 먼저 쓰고, 실패하면 HTML 파싱으로 대체한다."""
    now = time.time()
    if not force and _cache["payload"] is not None and now - _cache["ts"] < CACHE_TTL:
        return _cache["payload"]

    with _cache_lock:
        now = time.time()
        if not force and _cache["payload"] is not None and now - _cache["ts"] < CACHE_TTL:
            return _cache["payload"]
        payload = None
        try:
            payload = _fetch_api_page(1)
        except Exception:
            payload = None
        if payload is None:
            try:
                resp = _tw_get(SOURCE_URL, HEADERS)
                if resp.status_code != 200:
                    raise RuntimeError("원본 응답 오류 (HTTP %s)" % resp.status_code)
                items = parse_videos(resp.text)
                has_more = len(items) > 0
                payload = {
                    "ok": True,
                    "page": 1,
                    "count": len(items),
                    "hasMore": has_more,
                    "nextPage": 2 if has_more else None,
                    "fetchedAt": _kst_now_text(),
                    "items": items,
                }
            except Exception as exc:
                # 실패 시 직전 캐시가 있으면 그대로 보여 준다.
                if _cache["payload"] is not None:
                    return _cache["payload"]
                raise exc
        _cache["payload"] = payload
        _cache["ts"] = time.time()
        return payload


def fetch_videos_page(page=1, force=False):
    """page 1은 실시간 첫 페이지, 2 이상은 twidouga api/videos.php 의 다음 페이지."""
    if page <= 1:
        return fetch_videos(force=force)
    now = time.time()
    with _cache_lock:
        ent = _page_cache.get(page)
        if not force and ent and now - ent["ts"] < CACHE_TTL:
            return ent["payload"]
        try:
            payload = _fetch_api_page(page)
        except Exception:
            if ent:
                return ent["payload"]
            raise
        _page_cache[page] = {"ts": time.time(), "payload": payload}
        if len(_page_cache) > 60:
            for key in sorted(_page_cache, key=lambda p: _page_cache[p]["ts"])[: len(_page_cache) - 60]:
                _page_cache.pop(key, None)
        return payload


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


@app.post("/api/unlock")
def api_unlock():
    data = request.get_json(silent=True) or {}
    pin = data.get("pin") if isinstance(data, dict) else None
    if not isinstance(pin, str):
        return jsonify(ok=False, error="wrong_pin"), 401
    submitted = hashlib.sha256(pin.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(submitted, _pin_hash()):
        return jsonify(ok=False, error="wrong_pin"), 401
    return jsonify(ok=True, token=_issue_token())


@app.post("/api/lock")
def api_lock():
    tok = _request_token()
    if tok:
        with _token_lock:
            _token_store.pop(tok, None)
    return jsonify(ok=True)


@app.get("/api/videos")
def api_videos():
    if not _token_valid(_request_token()):
        return jsonify(ok=False, error="locked"), 401
    force = request.args.get("force", "0") in ("1", "true", "yes")
    try:
        page = int(request.args.get("page", "1") or "1")
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    if page > MAX_PAGE:
        return jsonify(
            ok=False,
            page=page,
            count=0,
            hasMore=False,
            nextPage=None,
            fetchedAt="",
            items=[],
            error="페이지 범위를 벗어났어요.",
        ), 400
    try:
        payload = fetch_videos_page(page, force=force)
    except Exception as exc:
        return jsonify(
            ok=False,
            page=page,
            count=0,
            hasMore=False,
            nextPage=None,
            fetchedAt="",
            items=[],
            error="실시간 영상 목록을 불러오지 못했어요: %s" % exc,
        ), 502
    return jsonify(payload)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
