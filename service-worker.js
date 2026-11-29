const CACHE_NAME = 'gks-tychy-calendar-v2';
const APP_SHELL = [
  './index.html',
  './manifest.json',
  './mecze.json',
  './icons/icon-192.png',
  './icons/icon-512.png',
  './icons/apple-touch-icon.png',
  './icons/gks-tychy-crest.png'
];
const appUrl = (path) => new URL(path, self.registration.scope).href;
const indexUrl = appUrl('./index.html');
const matchesUrl = appUrl('./mecze.json');

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await cache.addAll(APP_SHELL.map(appUrl));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys
      .filter((key) => key.startsWith('gks-tychy-calendar-') && key !== CACHE_NAME)
      .map((key) => caches.delete(key)));
    await self.clients.claim();
  })());
});

async function networkFirst(request, fallbackUrl) {
  try {
    const response = await fetch(request);
    if (response.ok) {
      const cache = await caches.open(CACHE_NAME);
      await cache.put(fallbackUrl, response.clone());
    }
    return response;
  } catch (error) {
    const cached = await caches.match(request) || await caches.match(fallbackUrl);
    if (cached) return cached;
    console.error('Brak sieci i zapisanej wersji aplikacji.', error);
    throw error;
  }
}

async function cacheFirst(request) {
  const cached = await caches.match(request);
  if (cached) return cached;

  const response = await fetch(request);
  if (response.ok || response.type === 'opaque') {
    const cache = await caches.open(CACHE_NAME);
    await cache.put(request, response.clone());
  }
  return response;
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request, indexUrl));
    return;
  }

  if (url.origin === self.location.origin && url.href === matchesUrl) {
    event.respondWith(networkFirst(request, matchesUrl));
    return;
  }

  if (['script', 'style', 'font'].includes(request.destination)) {
    event.respondWith(cacheFirst(request));
  }
});
