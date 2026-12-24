# 실시간 영상 목록

`twidouga.net` 실시간 동영상 목록을 서버에서 모아, 광고·배너 없이 미리보기 카드 그리드와 인앱 플레이어로 보여 주는 웹앱입니다.

## 주요 기능

- **실시간 영상 카드 그리드**: 다크 모드 2열(모바일 390px 최적화) 썸네일 카드. 카드마다 순번(`#1`…), 해상도(`720p`…), 즐겨찾기 별(☆/★) 표시.
- **중복 제거·고화질 우선**: 같은 영상의 여러 URL(`1280x720`·`480x270` 등)은 카드 1개로 합치고, 가장 높은 해상도를 `videoUrl`, 낮은 해상도를 `fallbackUrl`로 저장합니다.
- **시청 기록**: 이미 본 영상은 `localStorage` `twi_watched_v1`에 기록되어 `시청함` 배지가 붙고 카드가 흐려집니다.
- **즐겨찾기**: 별(☆/★) 버튼으로 저장(`localStorage` `twi_favs_v1`). `즐겨찾기` 탭에서 모아 봅니다.
- **탭 3개 + 새로고침**: `실시간` · `즐겨찾기` · `시청기록`, 오른쪽 위 `새로고침` 버튼.
- **인앱 플레이어 모달**: 카드를 누르면 앱 안에서 `<video controls playsinline autoplay>`로 바로 재생합니다. HD 재생 실패 시 `fallbackUrl` 자동 전환, 하단에 `☆ 즐겨찾기` · `다음 영상 ▶` · `원본 링크 ↗` 버튼. `닫기` 버튼·Android 뒤로가기·Escape로 닫히며 닫을 때 `pause()` + `src=""`로 정리합니다.
- **광고·팝업 완전 차단**: 서버 파싱에서 `video.twimg.com` MP4·`pbs.twimg.com` 썸네일·`x.com` 원본 링크만 허용하고, 광고 슬롯(`grid-item--wide`)·숨김 카나리아 요소·배너·스크립트·iframe을 모두 제외합니다. 프런트에도 iframe·광고 스크립트·`window.open`이 없습니다.
- **PWA**: 매니페스트 이름 `실시간 영상 목록`(short_name `영상목록`), 192/512 PNG 아이콘, 서비스 워커(`/api/` 제외, network-first로 새 버전 즉시 반영).

## 로컬 실행

```bash
pip install -r requirements.txt
python app.py            # PORT 환경변수 없으면 5000
# 또는
gunicorn app:app --bind 0.0.0.0:5000
```

- `GET /` : 웹앱 화면
- `GET /health` : `{"ok": true}`
- `GET /api/videos` : 실시간 영상 목록 JSON (`{"ok": true, "count": N, "fetchedAt": "M/D HH:mm", "items": [...]}`). 60초 메모리 캐시, `?force=1`로 즉시 갱신.
  - 각 항목: `id`, `index`, `videoUrl`, `fallbackUrl`, `thumb`, `tweetUrl`, `res`(그 외 `width`, `height`)
- `GET /manifest.json`, `GET /sw.js`, `GET /icon-192.png`, `GET /icon-512.png`

## Render 배포

`render.yaml` 값으로 자동 배포됩니다. GitHub에 푸시하면 Render가 자동 재배포합니다.
