/**
 * AKRITI — API Client
 * Wraps fetch with:
 *  - credentials: 'include' (httpOnly cookies)
 *  - Idempotency-Key on mutating requests (UUID v4)
 *  - Silent 401 → token refresh → retry once
 *  - Structured error handling → Toast
 *
 * Usage:
 *   const data = await API.get('/api/v1/patients');
 *   const result = await API.post('/api/v1/patients', payload);
 *   const result = await API.patch('/api/v1/patients/123', payload);
 *   const result = await API.delete('/api/v1/patients/123');
 */

const API = (() => {
  let refreshPromise = null;

  function uuidv4() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
      const buf = new Uint8Array(16);
      crypto.getRandomValues(buf);
      buf[6] = (buf[6] & 0x0f) | 0x40;
      buf[8] = (buf[8] & 0x3f) | 0x80;
      const hex = Array.from(buf, b => b.toString(16).padStart(2, '0')).join('');
      return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
    }
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
      const r = Math.random() * 16 | 0;
      return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
    });
  }

  function getCsrfToken() {
    const m = document.cookie.match(/(?:^|;\s*)csrf_token=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }

  async function refreshToken() {
    const csrf = getCsrfToken();
    const res = await fetch('/api/v1/auth/refresh', {
      method: 'POST',
      credentials: 'include',
      headers: csrf ? { 'X-CSRF-Token': csrf } : {},
    });
    if (!res.ok) throw new Error('Session expired');
    return res.ok;
  }

  function isLoginPage() {
    const path = window.location.pathname.replace(/\/$/, "");
    return path === "" || path === "/index.html" || path === "/index" || path.endsWith("/index.html") || path.endsWith("/index");
  }

  async function clearLocalAuthState({ skipLogoutCall = false } = {}) {
    localStorage.removeItem('akriti_current_user');
    localStorage.removeItem('akriti_tests_cache');
    localStorage.removeItem('akriti_patient_draft');
    localStorage.removeItem('akriti_patient_draft_id');
    if (window.OfflineQueue) {
      try {
        if (typeof window.OfflineQueue.stop === 'function') {
          window.OfflineQueue.stop();
        }
        // IMPORTANT: Do NOT wipe IndexedDB OfflineQueue on logout so unsynced patient registrations
        // on shared reception devices survive session expiration or staff shift handoffs cleanly.
      } catch (e) {
        console.error("OfflineQueue stop failed on logout:", e);
      }
    }
    if (window.CacheManager) {
      try {
        await window.CacheManager.invalidate('.*');
      } catch (e) {
        console.error("CacheManager invalidation failed:", e);
      }
    } else if (typeof window.indexedDB !== 'undefined') {
      try {
        window.indexedDB.deleteDatabase('akriti-cache');
      } catch (_) {}
    }
    if (!skipLogoutCall) {
      try {
        const csrf = getCsrfToken();
        await fetch('/api/v1/auth/logout', {
          method: 'POST',
          credentials: 'include',
          headers: csrf ? { 'X-CSRF-Token': csrf } : {},
        });
      } catch (e) {
        console.error("Logout request failed:", e);
      }
    }
    const secAttr = window.location.protocol === 'https:' ? '; Secure' : '';
    document.cookie = `access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax${secAttr}`;
    document.cookie = `refresh_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax${secAttr}`;
    document.cookie = `csrf_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax${secAttr}`;
  }

  const activeRequests = new Map();
  const failureCounters = new Map(); // key -> { count, resetAt }
  const MAX_FAILURE_COUNTERS = 256;
  const fetchObservers = new Set();

  function _setFailureCounter(key, state) {
    if (failureCounters.size >= MAX_FAILURE_COUNTERS) {
      const now = Date.now();
      for (const [k, v] of failureCounters.entries()) {
        if (!v || v.resetAt <= now) failureCounters.delete(k);
      }
      if (failureCounters.size >= MAX_FAILURE_COUNTERS) {
        const oldest = failureCounters.keys().next().value;
        if (oldest !== undefined) failureCounters.delete(oldest);
      }
    }
    failureCounters.set(key, state);
  }

  function getInvalidationPrefixes(path) {
    const cleanPath = String(path || '').split('?')[0];
    const parts = cleanPath.split('/').filter(Boolean);
    const prefixes = new Set();
    if (cleanPath) prefixes.add(cleanPath);

    let root = cleanPath;
    if (parts[0] === 'api' && parts[1] === 'v1' && parts[2]) {
      if (parts[2] === 'admin' && parts[3]) {
        root = `/api/v1/admin/${parts[3]}`;
      } else {
        root = `/api/v1/${parts[2]}`;
      }
      prefixes.add(root);
    } else if (parts[0] === 'api' && parts[1]) {
      root = `/api/${parts[1]}`;
      prefixes.add(root);
    }

    if (
      root.startsWith('/api/v1/patients') ||
      root.startsWith('/api/v1/reports') ||
      root.startsWith('/api/payments') ||
      root.startsWith('/api/v1/offline-patients')
    ) {
      prefixes.add('/api/v1/patients');
      prefixes.add('/api/v1/reports');
      prefixes.add('/api/v1/offline-patients');
      prefixes.add('/api/payments');
      prefixes.add('/api/v1/dashboard');
      prefixes.add('/api/v1/finance');
      prefixes.add('/api/v1/revenue');
    } else if (
      root.startsWith('/api/v1/doctors') ||
      root.startsWith('/api/v1/tests') ||
      root.startsWith('/api/v1/corporate-billing') ||
      root.startsWith('/api/v1/finance')
    ) {
      prefixes.add('/api/v1/dashboard');
      prefixes.add('/api/v1/finance');
      prefixes.add('/api/v1/revenue');
    } else if (root.startsWith('/api/v1/staff')) {
      prefixes.add('/api/v1/staff');
      prefixes.add('/api/v1/dashboard');
    }

    return Array.from(prefixes);
  }

  function _escapeRegex(str) {
    return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  async function invalidateCacheForPath(path) {
    if (!window.CacheManager || !path) return [];
    const prefixes = getInvalidationPrefixes(path);
    const pattern = new RegExp(`(?:${prefixes.map(_escapeRegex).join('|')})`);
    await window.CacheManager.invalidate(pattern);
    return prefixes;
  }

  async function notifyMutation(path, method = 'POST') {
    const cleanPath = String(path || '').split('?')[0];
    const prefixes = await invalidateCacheForPath(cleanPath);
    const list = prefixes && prefixes.length ? prefixes : getInvalidationPrefixes(cleanPath);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('akriti:data-mutated', {
        detail: { method, path: cleanPath, prefixes: list },
      }));
    }
    return list;
  }

  function registerFetchObserver(fn) {
    if (typeof fn === 'function') fetchObservers.add(fn);
    return () => fetchObservers.delete(fn);
  }

  async function _doNetworkFetch(method, path, body, options, requestKey, endpointKey, cachedData, isReadOnlyQuery) {
    if (cachedData && activeRequests.has(requestKey)) {
      return activeRequests.get(requestKey);
    }

    const isFormData = typeof FormData !== 'undefined' && body instanceof FormData;
    const csrf = getCsrfToken();
    const mutating = ['POST', 'PATCH', 'PUT', 'DELETE'].includes(method.toUpperCase());
    const headers = {
      ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
      ...(mutating && csrf ? { 'X-CSRF-Token': csrf } : {}),
      ...(options.headers || {}),
    };

    if (mutating && !isReadOnlyQuery && !options.skipIdempotency) {
      headers['Idempotency-Key'] = options.idempotencyKey || uuidv4();
    }

    const init = {
      method: method.toUpperCase(),
      credentials: 'include',
      cache: 'no-store',
      headers,
    };

    if (body !== null) {
      init.body = isFormData ? body : JSON.stringify(body);
    }

    const reqPromise = (async () => {
      let res;
      try {
        res = await fetch(path, init);
        if (window.OfflineQueue && typeof window.OfflineQueue.markOnline === 'function') {
          window.OfflineQueue.markOnline();
        }
      } catch (err) {
        let errorMsg = 'Network connection failed';
        let category = 'NETWORK_ERROR';

        if (err.name === 'AbortError') {
          errorMsg = 'Request timed out or was aborted';
          category = 'TIMEOUT';
        } else if (navigator.onLine === false) {
          errorMsg = 'No internet connection. Please check your network.';
          category = 'OFFLINE';
        } else {
          errorMsg = 'Laboratory server is unreachable. Please check connection.';
          category = 'SERVER_UNREACHABLE';
        }

        if (!options.silent && typeof window.Toast !== 'undefined') {
          window.Toast.show(errorMsg, 'error');
        }

        const netErr = new Error(errorMsg);
        netErr.isNetworkError = true;
        netErr.category = category;
        netErr.originalError = err;
        throw netErr;
      }

      // 401 → try refresh once
      if (res.status === 401) {
        if (isLoginPage()) {
          await clearLocalAuthState({ skipLogoutCall: true });
          throw new Error('Unauthorized (on login page)');
        }

        if (options._retry) {
          await clearLocalAuthState();
          if (!isLoginPage()) {
            window.location.href = '/';
          }
          throw new Error('Unauthorized');
        }

        if (!refreshPromise) {
          refreshPromise = (async () => {
            try {
              await refreshToken();
            } finally {
              refreshPromise = null;
            }
          })();
        }

        try {
          await refreshPromise;
        } catch (err) {
          await clearLocalAuthState();
          if (!isLoginPage()) {
            window.location.href = '/';
          }
          throw err;
        }

        return _doNetworkFetch(method, path, body, { ...options, _retry: true }, requestKey, endpointKey, cachedData, isReadOnlyQuery);
      }

      if (!res.ok) {
        let failState = failureCounters.get(endpointKey) || { count: 0, resetAt: 0 };
        failState.count++;
        if (failState.count >= 5) {
          failState.resetAt = Date.now() + 120000;
        }
        _setFailureCounter(endpointKey, failState);

        let errData = {};
        try { errData = await res.json(); } catch (_) {}
        
        let msg = errData?.detail || errData?.message || errData?.error?.message;
        if (!msg) {
          if (res.status === 403) msg = 'Access denied: You do not have permission for this action.';
          else if (res.status === 404) msg = 'The requested diagnostic resource was not found.';
          else if (res.status === 429) msg = 'Too many requests. Please slow down and try again.';
          else if (res.status >= 500) msg = 'Laboratory server error. Please try again shortly.';
          else msg = `Request failed with status ${res.status}`;
        } else if (typeof msg === 'object' && msg !== null) {
          if (Array.isArray(msg)) {
            msg = msg.map(e => {
              if (e && e.loc && Array.isArray(e.loc) && e.loc.length > 1) {
                const rawField = e.loc[e.loc.length - 1];
                const fieldName = String(rawField).replace(/_/g, ' ');
                const capField = fieldName.charAt(0).toUpperCase() + fieldName.slice(1);
                let rawMsg = (e.msg || 'Invalid input').replace(/^Value error,\s*/i, '');
                if (rawMsg.includes('String should have at least')) {
                  rawMsg = rawMsg.replace('String should have at least', 'Minimum');
                  if (!rawMsg.includes('required')) rawMsg += ' required';
                }
                return `${capField}: ${rawMsg}`;
              }
              return e.msg || e.message || JSON.stringify(e);
            }).join(' • ');
          } else {
            msg = msg.message || msg.detail || JSON.stringify(msg);
          }
        }

        if (!options.silent && typeof window.Toast !== 'undefined') {
          window.Toast.show(msg, 'error');
        }

        const err = new Error(msg);
        err.status = res.status;
        err.data = errData;
        err.category = res.status >= 500 ? 'SERVER_ERROR' : (res.status === 404 ? 'NOT_FOUND' : 'CLIENT_ERROR');
        throw err;
      }

      failureCounters.delete(endpointKey);

      if (res.status === 204) {
          if (mutating && !isReadOnlyQuery && !options.skipCache) {
              await notifyMutation(path, method.toUpperCase());
          }
          return null;
      }

      const freshData = await res.json();

      if (mutating && !isReadOnlyQuery && !options.skipCache) {
          await notifyMutation(path, method.toUpperCase());
      }

      if (!mutating && window.CacheManager && options.cache !== false) {
          if (cachedData) {
              if (JSON.stringify(freshData) !== JSON.stringify(cachedData)) {
                  await window.CacheManager.set(requestKey, freshData);
                  window.dispatchEvent(new CustomEvent(`cache-updated:${path.split('?')[0]}`, { detail: { data: freshData, path } }));
              }
          } else {
              await window.CacheManager.set(requestKey, freshData);
          }
      }

      return freshData;
    })();

    if (cachedData) {
        activeRequests.set(requestKey, reqPromise);
        reqPromise.catch(() => {}).finally(() => activeRequests.delete(requestKey));
    }

    return reqPromise;
  }

  async function request(method, path, body = null, options = {}) {
    const cleanPath = String(path || '').split('?')[0];
    const upperMethod = method.toUpperCase();
    const mutating = ['POST', 'PATCH', 'PUT', 'DELETE'].includes(upperMethod);
    const isReadOnlyQuery = !mutating || options.readOnly === true || (upperMethod === 'POST' && cleanPath.endsWith('/search'));
    const endpointKey = `${upperMethod}:${path}`;
    const requestKey = window.CacheManager && typeof window.CacheManager.buildKey === 'function'
      ? window.CacheManager.buildKey(method, path, body)
      : `${endpointKey}:${body ? JSON.stringify(body) : ''}`;

    fetchObservers.forEach(fn => {
      try { fn(cleanPath, upperMethod, isReadOnlyQuery); } catch (_) {}
    });
    
    const failState = failureCounters.get(endpointKey);
    if (failState && failState.resetAt > Date.now()) {
      const remainingSeconds = Math.ceil((failState.resetAt - Date.now()) / 1000);
      if (!options.silent && typeof window.Toast !== 'undefined') {
        window.Toast.show(`Too many failed attempts. Please try again in ${remainingSeconds}s`, "error");
      }
      const rateErr = new Error(`Too many failed attempts. Please try again in ${remainingSeconds}s`);
      rateErr.category = 'RATE_LIMIT';
      return Promise.reject(rateErr);
    }

    if (mutating && !isReadOnlyQuery && window.CacheManager && !options.skipCache) {
       await invalidateCacheForPath(path);
    }

    if (activeRequests.has(requestKey)) {
        if (mutating && !isReadOnlyQuery && !options.allowConcurrent) {
            console.warn("Blocked duplicate concurrent mutation:", requestKey);
            const dupErr = new Error("Blocked duplicate concurrent mutation. Please wait for the current action to finish.");
            dupErr.category = 'DUPLICATE_MUTATION';
            return Promise.reject(dupErr);
        } else if (!mutating) {
            return activeRequests.get(requestKey);
        }
    }

    if (!mutating && window.CacheManager && options.cache !== false) {
       const cached = await window.CacheManager.get(requestKey);
       if (cached) {
           if (options.skipBackgroundRefresh) {
               return cached;
           }
           _doNetworkFetch(method, path, body, options, requestKey, endpointKey, cached, isReadOnlyQuery);
           return cached;
       }
    }

    const promise = _doNetworkFetch(method, path, body, options, requestKey, endpointKey, null, isReadOnlyQuery);
    activeRequests.set(requestKey, promise);
    try {
        return await promise;
    } finally {
        activeRequests.delete(requestKey);
    }
  }

  async function fetchWithAuthRetry(input, opts = {}) {
    const method = String(opts.method || 'GET').toUpperCase();
    const headers = new Headers(opts.headers || {});
    if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(method)) {
      const csrf = getCsrfToken();
      if (csrf && !headers.has('X-CSRF-Token')) {
        headers.set('X-CSRF-Token', csrf);
      }
    }
    let res = await fetch(input, { ...opts, credentials: 'include', headers });
    if (res.status === 401 && !isLoginPage()) {
      if (!refreshPromise) {
        refreshPromise = (async () => {
          try {
            await refreshToken();
          } finally {
            refreshPromise = null;
          }
        })();
      }
      try {
        await refreshPromise;
      } catch (err) {
        await clearLocalAuthState();
        window.location.href = '/';
        throw err;
      }
      const retryHeaders = new Headers(opts.headers || {});
      if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(method)) {
        const freshCsrf = getCsrfToken();
        if (freshCsrf) retryHeaders.set('X-CSRF-Token', freshCsrf);
      }
      res = await fetch(input, { ...opts, credentials: 'include', headers: retryHeaders });
    }
    return res;
  }

    return {
      get:      (path, opts)         => request('GET',    path, null, opts),
      post:     (path, body, opts)   => request('POST',   path, body, opts),
      postForm: (path, formData, opts) => request('POST', path, formData, opts),
      patch:    (path, body, opts)   => request('PATCH',  path, body, opts),
      put:      (path, body, opts)   => request('PUT',    path, body, opts),
      delete:   (path, opts)         => request('DELETE', path, null, opts),
      // Raw request with full control
      raw:    (method, path, body, opts) => request(method, path, body, opts),
      fetchWithAuthRetry,
      invalidateCache: invalidateCacheForPath,
      notifyMutation,
      registerFetchObserver,
      uuidv4,
      getCsrfToken,
      clearLocalAuthState,
    };
  })();

window.API = API;
