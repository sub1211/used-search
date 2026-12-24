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


def fetch_joongna(keyword: str, sort: str = "recent", min_price: int = 0, max_price: int = 0, hide_bait: bool = True):
    q = keyword.strip()
    if not q:
        return [], None
    url = "https://web.joongna.com/search/" + urllib.parse.quote(q)
    if sort == "low":
        url += "?sort=PRICE_ASC"
    elif sort == "high":
        url += "?sort=PRICE_DESC"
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
        })

    if sort == "low":
        items.sort(key=lambda x: (x["price"] is None, x["price"] or 10**12))
    elif sort == "high":
        items.sort(key=lambda x: (x["price"] is None, -(x["price"] or 0)))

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
