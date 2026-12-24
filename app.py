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
REVERSE_HEADERS = {
    "User-Agent": "used-search-pwa/1.0 (https://used-search.onrender.com)",
    "Accept-Language": "ko",
}

REGION_SHORT = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구", "인천광역시": "인천",
    "광주광역시": "광주", "대전광역시": "대전", "울산광역시": "울산", "세종특별자치시": "세종",
    "경기도": "경기", "강원도": "강원", "강원특별자치도": "강원",
    "충청북도": "충북", "충청남도": "충남", "전라북도": "전북", "전북특별자치도": "전북",
    "전라남도": "전남", "경상북도": "경북", "경상남도": "경남",
    "제주도": "제주", "제주특별자치도": "제주",
}


def short_region_name(name: str) -> str:
    """'대구광역시' → '대구', '경상남도' → '경남'처럼 시·도 이름을 짧게 정리한다."""
    s = (name or "").strip()
    if not s:
        return ""
    if s in REGION_SHORT:
        return REGION_SHORT[s]
    for suffix in ("특별자치시", "특별자치도", "광역시", "특별시"):
        if s.endswith(suffix) and len(s) > len(suffix):
            return s[: -len(suffix)]
    if s.endswith("도") and len(s) > 1:
        return s[:-1]
    return s


def join_region_parts(*parts: str) -> str:
    """'대구', '북구', '침산동'을 '대구 북구 침산동'으로 합친다. 중복은 건너뛴다."""
    out = []
    seen = set()
    for p in parts:
        p = (p or "").strip()
        if not p:
            continue
        key = short_region_name(p)
        if p in out or key in seen:
            continue
        out.append(p)
        seen.add(key)
    return " ".join(out)


def normalize_dong(name: str) -> str:
    """'침산3동' 같은 행정동 번호를 뗀 통칭 '침산동'으로 다듬는다."""
    s = (name or "").strip()
    m = re.match(r"^(.*[^\d\s])\s*제?\d+동$", s)
    return (m.group(1) + "동") if m else s


def region_from_nominatim(addr: dict) -> dict:
    """Nominatim address에서 '대구 북구 침산동' 형태의 지역명을 만든다."""
    top = short_region_name(addr.get("city") or addr.get("province") or addr.get("state") or "")
    district = ""
    for cand in (addr.get("borough"), addr.get("city_district"), addr.get("county"), addr.get("district")):
        c = (cand or "").strip()
        if c and short_region_name(c) != top:
            district = c
            break
    dong = ""
    for cand in (
        addr.get("suburb"), addr.get("quarter"), addr.get("neighbourhood"),
        addr.get("town"), addr.get("village"), addr.get("hamlet"),
    ):
        c = (cand or "").strip()
        if c and short_region_name(c) not in (top, short_region_name(district)):
            dong = normalize_dong(c)
            break
    return {
        "region": join_region_parts(top, district, dong),
        "city": top,
        "district": district,
        "dong": dong,
    }


def region_from_bigdatacloud(data: dict) -> dict:
    """BigDataCloud 역지오코딩 응답에서 '대구 북구 침산동' 형태의 지역명을 만든다."""
    if str(data.get("countryCode") or "").upper() != "KR":
        return {"region": "", "city": "", "district": "", "dong": ""}
    admins = (data.get("localityInfo") or {}).get("administrative") or []
    by_level = {}
    for a in admins:
        name = str(a.get("name") or "").strip()
        lvl = a.get("adminLevel")
        if name and isinstance(lvl, int):
            by_level.setdefault(lvl, [])
            if name not in by_level[lvl]:
                by_level[lvl].append(name)

    top = short_region_name(data.get("principalSubdivision") or data.get("city") or "")
    district = ""
    for lvl in (6, 7, 5):
        for name in by_level.get(lvl, []):
            if short_region_name(name) != top:
                district = name
                break
        if district:
            break
    dong = ""
    for lvl in sorted(lv for lv in by_level if lv >= 8):
        for name in by_level[lvl]:
            if short_region_name(name) not in (top, short_region_name(district)):
                dong = normalize_dong(name)
                break
        if dong:
            break
    if not dong:
        loc = str(data.get("locality") or "").strip()
        if loc and short_region_name(loc) not in (top, short_region_name(district)):
            dong = normalize_dong(loc)
    return {
        "region": join_region_parts(top, district, dong),
        "city": top,
        "district": district,
        "dong": dong,
    }


def reverse_lookup(lat: float, lon: float):
    """역지오코딩. Nominatim 우선, 실패하면 BigDataCloud로 보완한다."""
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={
                "format": "jsonv2", "lat": lat, "lon": lon, "zoom": 16,
                "addressdetails": 1, "accept-language": "ko",
            },
            headers=REVERSE_HEADERS,
            timeout=7,
        )
        if r.status_code == 200:
            data = r.json() or {}
            parts = region_from_nominatim(data.get("address") or {})
            if parts["region"]:
                return {
                    "ok": True,
                    "region": parts["region"],
                    "district": parts["district"],
                    "dong": parts["dong"],
                    "city": parts["city"],
                    "display": data.get("display_name") or "",
                    "lat": lat,
                    "lon": lon,
                }
    except Exception:
        pass

    try:
        r = requests.get(
            "https://api.bigdatacloud.net/data/reverse-geocode-client",
            params={"latitude": lat, "longitude": lon, "localityLanguage": "ko"},
            headers=REVERSE_HEADERS,
            timeout=6,
        )
        if r.status_code == 200:
            data = r.json() or {}
            parts = region_from_bigdatacloud(data)
            if parts["region"]:
                return {
                    "ok": True,
                    "region": parts["region"],
                    "district": parts["district"],
                    "dong": parts["dong"],
                    "city": parts["city"],
                    "display": "",
                    "lat": lat,
                    "lon": lon,
                }
    except Exception:
        pass
    return None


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

    key = (round(lat, 3), round(lon, 3))
    cached = REVERSE_CACHE.get(key)
    if cached:
        return jsonify(**cached)

    result = reverse_lookup(lat, lon)
    if result is None:
        # 실패 시 위도·경도 숫자 fallback은 절대 내려 주지 않는다.
        return jsonify(
            ok=False,
            region="",
            district="",
            dong="",
            city="",
            display="",
            error="주소 변환에 실패했어요",
        )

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
