/* SPELLCODE 서비스 워커 (오프라인 실행·설치용)
 * 배포할 때마다 CACHE 값을 올릴 것 (예: spellcode-v2). 그래야 설치된 앱이 새 파일을 받고 옛 캐시가 지워짐.
 * - index.html / 페이지: 네트워크 우선 (온라인이면 항상 최신, 오프라인이면 캐시)
 * - assets/, audio/: 캐시 우선 (파일명이 내용 해시라 안전). Range 요청(음악 스트리밍)은 캐시하지 않음
 * - WebSocket(결투 중계)은 서비스 워커가 가로채지 않음 → 온라인 결투는 인터넷 필요
 */
const CACHE = "spellcode-v28";
const CORE = ["index.html", "manifest.webmanifest"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(CORE)));
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  const isPage = req.mode === "navigate" || url.pathname === "/" || url.pathname.endsWith("/index.html");
  if (isPage) {
    e.respondWith(
      fetch(req)
        .then((res) => {
          if (res.ok) caches.open(CACHE).then((c) => c.put("index.html", res.clone()));
          return res;
        })
        .catch(() => caches.match("index.html")),
    );
    return;
  }

  const isAsset = url.pathname.startsWith("/assets/") || url.pathname.startsWith("/audio/");
  if (isAsset && !req.headers.has("range")) {
    e.respondWith(
      caches.match(req).then(
        (hit) =>
          hit ||
          fetch(req).then((res) => {
            if (res.status === 200) caches.open(CACHE).then((c) => c.put(req, res.clone()));
            return res;
          }),
      ),
    );
  }
});
