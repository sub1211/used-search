import html
import os
import re
import urllib.parse
from flask import Flask, jsonify, request, send_from_directory
import requests

app = Flask(__name__, static_folder="static")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}


TIME_MULT = {
    "초": 1,
    "분": 60,
    "시간": 3600,
    "일": 86400,
    "주": 604800,
    "개월": 2592000,
    "달": 2592000,
    "년": 31536000,
}

REVERSE_CACHE = {}
REVERSE_HEADERS = {"User-Agent": "used-search-pwa", "Accept-Language": "ko"}


def time_to_seconds(t: str) -> int:
    """'12초 전' < '3분 전' < '2시간 전' < '1일 전' 비교용 초 단위 값."""
    if not t:
        return 10**12
    if "방금" in t:
        return 0
    m = re.search(r"(\d+)\s*(초|분|시간|일|주|개월|달|년)", t)
    if not m:
        return 10**12
    return int(m.group(1)) * TIME_MULT.get(m.group(2), 1)


def extract_thumb(inner: str) -> str:
    """상품 카드 HTML에서 대표 이미지 URL 추출. http→https, data:/placeholder는 빈 값."""
    m = re.search(r'<img[^>]+src="([^"]+)"', inner)
    if not m:
        return ""
    src = html.unescape(m.group(1)).strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src.startswith("http://"):
        src = "https://" + src[len("http://"):]
    low = src.lower()
    if not src.startswith("https://") or "placeholder" in low or "noimage" in low:
        return ""
    return src


def fetch_joongna(keyword: str, sort: str = "recent", min_price: int = 0, max_price: int = 0, hide_bait: bool = True):
    q = keyword.strip()
    if not q:
        return [], None
    url = "https://web.joongna.com/search/" + urllib.parse.quote(q)
    if sort == "low":
        url += "?sort=PRICE_ASC"
    elif sort == "high":
        url += "?sort=PRICE_DESC"
    elif sort == "recent":
        url += "?sort=NEWEST"
    try:
        r = requests.get(url, headers=HEADERS, timeout=7)
        if r.status_code != 200:
            return [], f"중고나라 응답 오류 (HTTP {r.status_code})"
    except Exception as exc:
        return [], f"중고나라 조회 실패: {exc}"

    cards = re.findall(r'<a[^>]*href="(/product/\d+)"[^>]*>(.*?)</a>', r.text, re.S)
    items = []
    seen = set()
    for href, inner in cards:
        if href in seen:
            continue
        seen.add(href)
        raw = re.sub(r"<[^>]+>", " | ", inner)
        raw = html.unescape(re.sub(r"\s+", " ", raw)).strip(" |")
        parts = [p.strip() for p in raw.split("|") if p.strip()]
        if not parts:
            continue

        title = parts[0]
        # Extract price (e.g. "25,000" followed by "원")
        price_val = None
        for idx, p in enumerate(parts):
            m = re.fullmatch(r"([\d,]+)", p)
            if m and idx + 1 < len(parts) and "원" in parts[idx + 1]:
                try:
                    price_val = int(m.group(1).replace(",", ""))
                    break
                except ValueError:
                    pass
        if price_val is None:
            m2 = re.search(r"([\d,]+)\s*원", raw)
            if m2:
                try:
                    price_val = int(m2.group(1).replace(",", ""))
                except ValueError:
                    pass

        time_txt = ""
        mt = re.search(r"(\d+\s*(?:초|분|시간|일|달|년)\s*전|방금\s*전)", raw)
        if mt:
            time_txt = mt.group(1)

        if hide_bait and price_val is not None and price_val <= 3000:
            continue
        if min_price > 0 and (price_val is None or price_val < min_price):
            continue
        if max_price > 0 and (price_val is None or price_val > max_price):
            continue

        items.append({
            "market": "중고나라",
            "title": title[:80],
            "price": price_val,
            "time": time_txt,
            "url": "https://web.joongna.com" + href,
            "thumb": extract_thumb(inner),
        })

    if sort == "low":
        items.sort(key=lambda x: (x["price"] is None, x["price"] or 10**12))
    elif sort == "high":
        items.sort(key=lambda x: (x["price"] is None, -(x["price"] or 0)))
    else:
        # recent / distance: 최신순 (초 < 분 < 시간 < 일)
        items.sort(key=lambda x: time_to_seconds(x.get("time")))

    return items[:40], None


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


@app.get("/api/leo-results")
def leo_results():
    resp = send_from_directory(app.static_folder, "leo-results.json", mimetype="application/json")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.get("/api/load")
def load():
    return jsonify(
        ok=True,
        markets=[
            {"id": "joongna", "name": "중고나라", "live": True, "note": "실시간 매물 즉시 조회"},
            {"id": "daangn", "name": "당근", "live": False, "note": "봇 차단으로 1탭 앱/웹 이동"},
            {"id": "bunjang", "name": "번개장터", "live": False, "note": "봇 차단으로 1탭 앱/웹 이동"},
            {"id": "naver", "name": "네이버 중고카페", "live": False, "note": "1탭 통합 검색"},
        ],
    )


@app.get("/api/reverse")
def reverse_geo():
    try:
        lat = float(request.args.get("lat"))
        lon = float(request.args.get("lon"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="lat, lon 값이 필요해요.", region=""), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify(ok=False, error="좌표 범위가 올바르지 않아요.", region=""), 400

    fallback = f"{lat:.4f},{lon:.4f}"
    key = (round(lat, 3), round(lon, 3))
    cached = REVERSE_CACHE.get(key)
    if cached:
        return jsonify(**cached)

    result = None
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 16, "accept-language": "ko"},
            headers=REVERSE_HEADERS,
            timeout=4,
        )
        if r.status_code == 200:
            data = r.json() or {}
            addr = data.get("address") or {}
            city = addr.get("city") or addr.get("province") or addr.get("state") or ""
            district = (
                addr.get("city_district") or addr.get("borough") or addr.get("county") or addr.get("district") or ""
            )
            dong = (
                addr.get("suburb") or addr.get("quarter") or addr.get("neighbourhood")
                or addr.get("village") or addr.get("town") or addr.get("hamlet") or ""
            )
            region = " ".join(p for p in (district, dong) if p) or city or (data.get("display_name") or "").split(",")[0].strip()
            if region:
                result = {
                    "ok": True,
                    "region": region,
                    "district": district,
                    "dong": dong,
                    "city": city,
                    "display": data.get("display_name") or "",
                    "lat": lat,
                    "lon": lon,
                }
    except Exception:
        result = None

    if result is None:
        fallback_result = {
            "ok": False,
            "region": fallback,
            "district": "",
            "dong": "",
            "city": "",
            "display": "",
            "lat": lat,
            "lon": lon,
            "error": "역지오코딩 실패",
        }
        return jsonify(**fallback_result)

    if len(REVERSE_CACHE) > 300:
        REVERSE_CACHE.clear()
    REVERSE_CACHE[key] = result
    return jsonify(**result)


@app.get("/api/search")
def search():
    q = (request.args.get("q") or "").strip()
    sort = (request.args.get("sort") or "low").strip()
    hide_bait = request.args.get("hide_bait", "1") != "0"
    try:
        min_p = max(0, int(request.args.get("min") or 0))
    except ValueError:
        min_p = 0
    try:
        max_p = max(0, int(request.args.get("max") or 0))
    except ValueError:
        max_p = 0

    if not q:
        return jsonify(ok=False, error="검색어를 입력해 주세요.", items=[])

    items, err = fetch_joongna(q, sort=sort, min_price=min_p, max_price=max_p, hide_bait=hide_bait)
    prices = sorted(x["price"] for x in items if isinstance(x["price"], int) and x["price"] > 0)
    stats = None
    if prices:
        mid = prices[len(prices) // 2]
        stats = {
            "count": len(items),
            "min": prices[0],
            "median": mid,
            "avg": int(sum(prices) / len(prices)),
        }

    return jsonify(ok=err is None, error=err, query=q, items=items, stats=stats)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
