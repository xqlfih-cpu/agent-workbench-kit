'use strict';

const CACHE_NAME = 'wb-workbench-shell-v1.8.1';
const SHELL_URLS = new Set([
  'tokens.css', 'tokens-mobile.css', 'a2ui.js', 'manifest.webmanifest',
  'icon.svg', 'icon-192.png', 'icon-512.png',
].map((path) => new URL(path, self.registration.scope).href));

self.addEventListener('install', (event) => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((key) =>
      key.startsWith('wb-workbench-shell-') && key !== CACHE_NAME
    ).map((key) => caches.delete(key)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET' || request.url.includes('/api/') || !SHELL_URLS.has(request.url)) return;
  event.respondWith((async () => {
    let response;
    try {
      response = await fetch(request);
    } catch (error) {
      const cache = await caches.open(CACHE_NAME);
      return (await cache.match(request)) || Response.error();
    }
    if (response.ok && !response.redirected && response.type === 'basic') {
      try {
        const cache = await caches.open(CACHE_NAME);
        await cache.put(request, response.clone());
      } catch (_) {
        // A storage failure must not hide a successful network response.
      }
    }
    return response;
  })());
});
