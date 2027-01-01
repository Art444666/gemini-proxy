/**
 * Service Worker - Caching for instant loads
 */
const CACHE_NAME = 'gemini-chat-v1';
const STATIC_ASSETS = [
  '/',
  '/chat',
  '/static/css/chat.css',
  '/static/css/vendor.css',
  '/static/js/chat.js',
  '/static/js/vendor.js',
  '/static/fonts/inter-var.woff2',
  '/static/fonts/source-serif-var.woff2'
];

// Install - cache static assets
self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(STATIC_ASSETS))
      .then(() => self.skipWaiting())
  );
});

// Activate - clean old caches
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Fetch - cache first for static, network first for API
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  
  // Skip non-GET
  if (event.request.method !== 'GET') return;
  
  // Skip non-same-origin (API calls to Google, GitHub, etc)
  if (url.origin !== location.origin) return;
  
  // Static assets - cache first
  if (url.pathname.startsWith('/static/') || 
      url.pathname === '/' ||
      url.pathname === '/chat') {
    event.respondWith(cacheFirst(event.request));
    return;
  }
  
  // API calls - network first with fallback
  if (url.pathname.startsWith('/api/') || 
      url.pathname.startsWith('/chats') ||
      url.pathname.startsWith('/models') ||
      url.pathname.startsWith('/account') ||
      url.pathname.startsWith('/health')) {
    event.respondWith(networkFirst(event.request));
    return;
  }
  
  // Default - network first
  event.respondWith(networkFirst(event.request));
});

async function cacheFirst(request) {
  const cached = await caches.match(request);
  if (cached) return cached;
  
  try {
    const response = await fetch(request);
    if (response.ok) {
      const cache = await caches.open(CACHE_NAME);
      cache.put(request, response.clone());
    }
    return response;
  } catch (e) {
    return new Response('Offline', { status: 503 });
  }
}

async function networkFirst(request) {
  try {
    const response = await fetch(request);
    if (response.ok) {
      const cache = await caches.open(CACHE_NAME);
      cache.put(request, response.clone());
    }
    return response;
  } catch (e) {
    const cached = await caches.match(request);
    if (cached) return cached;
    return new Response(JSON.stringify({ error: 'Offline' }), { 
      status: 503, 
      headers: { 'Content-Type': 'application/json' } 
    });
  }
}

// Background sync for pending messages
self.addEventListener('sync', event => {
  if (event.tag === 'send-message') {
    event.waitUntil(syncMessages());
  }
});

async function syncMessages() {
  // Implementation for offline message queue
  console.log('[SW] Background sync triggered');
}

// Push notifications (optional)
self.addEventListener('push', event => {
  if (!event.data) return;
  const data = event.data.json();
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/static/icon-192.png',
      badge: '/static/badge-72.png',
      tag: data.tag,
      data: data.url
    })
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  if (event.notification.data) {
    event.waitUntil(clients.openWindow(event.notification.data));
  }
});