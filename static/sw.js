// 실시간 영상 목록 service worker (v2)
// Network-first: always try the network first so a new deploy shows up immediately.
// /api/ requests are never cached (live video list). Cross-origin media is not touched.
const CACHE_NAME = 'video-list-v2';
const CACHEABLE = /^\/($|index\.html$|manifest\.json$|icon.*\.(png|svg)$|sw\.js$)/;

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return; // video.twimg.com / pbs.twimg.com 등 외부 요청은 건드리지 않음
  if (url.pathname.startsWith('/api/')) return; // never cache API responses

  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.ok && (req.mode === 'navigate' || CACHEABLE.test(url.pathname))) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req).then((hit) => hit || Response.error()))
  );
});
