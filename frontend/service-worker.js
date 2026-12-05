/**
 * PATHLAB — Service Worker
 * Strategy:
 *  - Static assets (CSS, JS, images): Cache-first with network fallback
 *  - API calls & /health: Bypass SW intercept (network-only)
 *  - HTML pages (navigation + SPA fetches): Network-first, fallback to cache, then offline page
 */

const CACHE_VERSION = 'pathlab-v32';
const STATIC_CACHE  = `${CACHE_VERSION}-static`;
const PAGES_CACHE   = `${CACHE_VERSION}-pages`;

// Minimal shell needed for login & offline fallback (all other assets cache lazily on first use)
const CORE_STATIC_ASSETS = [
  '/assets/css/tokens.css',
  '/assets/css/components.css',
  '/assets/css/skeleton.css',
  '/assets/css/layout.css',
  '/assets/js/theme.js',
  '/assets/js/toast.js',
  '/assets/js/modal.js',
  '/assets/js/cache-manager.js',
  '/assets/js/api-client.js',
];

const CORE_HTML_PAGES = [
  '/',
  '/offline.html',
];

const KNOWN_HTML_PAGES = [
  '/',
  '/404.html',
  '/offline.html',
  '/profile',
  '/admin/dashboard',
  '/admin/patients',
  '/admin/failed-patients',
  '/admin/staff',
  '/admin/tests',
  '/admin/doctors',
  '/admin/expenses',
  '/admin/revenue',
  '/admin/payments',
  '/admin/corporate-billing',
  '/admin/sessions',
  '/admin/vault',
  '/admin/audit-log',
  '/admin/settings',
  '/admin/add-patient',
  '/staff/add-patient',
  '/staff/patients',
  '/staff/failed-patients',
  '/staff/settings',
  '/staff/tests',
];

// ── Install: pre-cache minimal offline shell only (rest cached lazily on visit) ──
self.addEventListener('install', event => {
  event.waitUntil(
    Promise.all([
      caches.open(STATIC_CACHE).then(cache => cache.addAll(CORE_STATIC_ASSETS)),
      caches.open(PAGES_CACHE).then(cache => cache.addAll(CORE_HTML_PAGES))
    ]).then(() => self.skipWaiting())
  );
});

// ── Activate: clear old caches ─────────────────────────────────────────────
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(
        keys.filter(k => k !== STATIC_CACHE && k !== PAGES_CACHE).map(k => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

// ── Fetch ─────────────────────────────────────────────────────────────────
self.addEventListener('fetch', event => {
  const { request } = event;
  const url = new URL(request.url);

  // Skip non-GET and cross-origin
  if (request.method !== 'GET' || url.origin !== location.origin) return;

  // API calls & /health — bypass SW intercept so browser handles network natively
  if (url.pathname.startsWith('/api/') || url.pathname === '/health') {
    return;
  }

  // Static assets (CSS, JS) — cache-first
  if (url.pathname.startsWith('/assets/')) {
    event.respondWith(
      caches.match(request).then(cached => {
        if (cached) return cached;
        return fetch(request).then(res => {
          if (res.ok) {
            const clone = res.clone();
            caches.open(STATIC_CACHE).then(c => c.put(request, clone));
          }
          return res;
        });
      })
    );
    return;
  }

  const cleanPath = (url.pathname === '/' ? '/' : url.pathname.replace(/\/+$/, ''))
    .replace(/\.html$/, '') || '/';
  const isKnownPage = KNOWN_HTML_PAGES.includes(cleanPath) || cleanPath === '/index';
  const isHtmlRequest =
    request.mode === 'navigate' ||
    isKnownPage ||
    (request.headers.get('accept') || '').includes('text/html');

  // HTML pages (full navigation or SPA route fetch) — network-first, fall back to cache, then offline
  if (isHtmlRequest) {
    event.respondWith(
      fetch(request).then(res => {
        if (res.ok && !res.redirected) {
          const clone = res.clone();
          caches.open(PAGES_CACHE).then(c => c.put(request, clone));
        }
        return res;
      }).catch(async () => {
        // 1. Check if the exact requested page or normalized clean route is in local cache
        const cached = await caches.match(request, { ignoreSearch: true });
        if (cached && !cached.redirected) return cached;

        const candidates = [cleanPath === '/index' ? '/' : cleanPath];
        if (cleanPath !== '/' && !cleanPath.includes('.')) {
          candidates.push(`${cleanPath}.html`);
        }
        for (const cand of candidates) {
          const hit = await caches.match(cand, { ignoreSearch: true });
          if (hit && !hit.redirected) return hit;
        }

        // 2. Offline fallback for page navigation
        if (request.mode === 'navigate') {
          const offlinePage = await caches.match('/offline.html');
          if (offlinePage && !offlinePage.redirected) return offlinePage;
          const fallback = await caches.match('/');
          if (fallback && !fallback.redirected) return fallback;
        }
        return new Response('PATHLAB is currently offline.', { status: 503, headers: { 'Content-Type': 'text/plain' } });
      })
    );
    return;
  }

  // Other assets (images, fonts not explicitly static)
  event.respondWith(
    fetch(request).then(res => res).catch(() => {
      return caches.match(request).then(cached => {
        if (cached) return cached;
        return new Response('Offline', { status: 503 });
      });
    })
  );
});

// ── Background sync (future) ───────────────────────────────────────────────
self.addEventListener('sync', event => {
  if (event.tag === 'offline-queue-flush') {
    event.waitUntil(
      self.clients.matchAll().then(clients => {
        clients.forEach(client => client.postMessage({ type: 'FLUSH_QUEUE' }));
      })
    );
  }
});
