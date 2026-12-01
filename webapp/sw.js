/* CubaPincha — service worker mínimo.
   Solo guarda en caché los archivos estáticos de la web app (mismo origen).
   La API (functions/v1) y Auth (auth/v1) SIEMPRE van por red: nunca se cachean. */
const CACHE = 'cubapincha-webapp-v15';
const CORE = ['app.html', 'config.js', 'manifest.json', 'assets/logo.png', 'assets/icon-192.png', 'assets/icon-512.png'];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(c => c.addAll(CORE)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET') return;
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf('/functions/v1/') !== -1 || url.pathname.indexOf('/auth/v1/') !== -1) return;
  event.respondWith(
    caches.match(event.request).then(hit => {
      const net = fetch(event.request).then(res => {
        if (res && res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(event.request, copy)); }
        return res;
      }).catch(() => hit);
      return hit || net;
    })
  );
});
