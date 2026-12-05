/**
 * AKRITI — Offline Queue (IndexedDB + auto-sync)
 * SRS §5.11 — FR-11.1, FR-11.2
 *
 * While offline: Add Patient + Attendance actions are queued with their
 * original Idempotency-Key so the backend's idempotency replay prevents
 * duplicates on sync even if the connection drops mid-replay.
 */

const OfflineQueue = (() => {
  const DB_NAME  = 'akriti-offline';
  const DB_VER   = 1;
  const STORE    = 'queue';
  let db = null;
  let onlineBanner = null;
  let syncInProgress = false;

  // ── IndexedDB setup ───────────────────────────────────────────────────────
  function openDB() {
    return new Promise((resolve, reject) => {
      if (db) return resolve(db);
      const req = indexedDB.open(DB_NAME, DB_VER);
      req.onupgradeneeded = e => {
        const d = e.target.result;
        if (!d.objectStoreNames.contains(STORE)) {
          const store = d.createObjectStore(STORE, { keyPath: 'id', autoIncrement: true });
          store.createIndex('timestamp', 'timestamp');
        }
      };
      req.onsuccess = e => { db = e.target.result; resolve(db); };
      req.onerror   = e => reject(e.target.error);
    });
  }

  function getCurrentUserId() {
    if (window._me && window._me.id) return String(window._me.id);
    try {
      const u = JSON.parse(localStorage.getItem('akriti_current_user') || '{}');
      return u.id ? String(u.id) : null;
    } catch (_) {
      return null;
    }
  }

  function generateTempRefId() {
    const d = new Date().toISOString().slice(0, 10).replace(/-/g, '');
    const rand = Math.random().toString(36).substring(2, 8).toUpperCase();
    return `TMP-${d}-${rand}`;
  }

  async function enqueue(endpoint, method, payload, idempotencyKey, tempRefId = null) {
    const currentUserId = getCurrentUserId();
    if (!currentUserId) {
      throw new Error("Cannot queue offline action: active authenticated user session is required.");
    }
    const d = await openDB();
    const refId = tempRefId || generateTempRefId();
    payload.temp_ref_id = refId;

    // Ensure offline patient registrations target the durable offline endpoint
    if ((endpoint === '/api/v1/patients' || !endpoint) && method === 'POST') {
      endpoint = '/api/v1/offline-patients';
    }

    return new Promise((resolve, reject) => {
      const tx = d.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).add({
        endpoint,
        method,
        payload,
        idempotencyKey,
        tempRefId: refId,
        ownerId: currentUserId,
        status: 'PENDING',
        retryCount: 0,
        lastAttempt: null,
        failureReason: null,
        timestamp: Date.now(),
      });
      tx.oncomplete = () => resolve(refId);
      tx.onerror    = e => reject(e.target.error);
    });
  }

  async function updateItem(item) {
    const d = await openDB();
    return new Promise((resolve, reject) => {
      const tx = d.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).put(item);
      tx.oncomplete = resolve;
      tx.onerror = e => reject(e.target.error);
    });
  }

  async function getAll(filterUser = true) {
    const d = await openDB();
    const userId = getCurrentUserId();
    return new Promise((resolve, reject) => {
      const req = d.transaction(STORE, 'readonly').objectStore(STORE).getAll();
      req.onsuccess = e => {
        let items = e.target.result || [];
        if (filterUser) {
          if (userId) {
            items = items.filter(it => it.ownerId && String(it.ownerId) === String(userId));
          } else {
            // Unauthenticated state: strictly isolate patient data, return empty
            items = [];
          }
        }
        resolve(items);
      };
      req.onerror   = e => reject(e.target.error);
    });
  }

  async function remove(id) {
    const d = await openDB();
    return new Promise((resolve, reject) => {
      const tx = d.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).delete(id);
      tx.oncomplete = resolve;
      tx.onerror    = e => reject(e.target.error);
    });
  }

  let _lastServerOkAt = 0;

  // ── Connectivity detection ────────────────────────────────────────────────
  async function _probeHealthUrl(url) {
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const tid = ctrl ? setTimeout(() => ctrl.abort(), 3500) : null;
    try {
      const res = await fetch(url, {
        method: 'GET',
        cache: 'no-store',
        signal: ctrl ? ctrl.signal : undefined,
      });
      return !!res && res.ok;
    } catch {
      return false;
    } finally {
      if (tid) clearTimeout(tid);
    }
  }

  async function isOnline() {
    if (!navigator.onLine) return false;
    if (await _probeHealthUrl('/health')) {
      _lastServerOkAt = Date.now();
      return true;
    }
    // Retry once after a short delay (handles cold-start/SW/Opera preconnect races)
    await new Promise(r => setTimeout(r, 450));
    if (!navigator.onLine) return false;
    if (await _probeHealthUrl('/health') || await _probeHealthUrl('/api/v1/settings/lab/public')) {
      _lastServerOkAt = Date.now();
      return true;
    }
    return false;
  }

  function markOnline() {
    _lastServerOkAt = Date.now();
    if (!onlineBanner) onlineBanner = document.querySelector('.offline-banner');
    if (onlineBanner && onlineBanner.classList.contains('state-offline') && !onlineBanner.textContent.includes('Conflict')) {
      updateBanner('hide');
      broadcastState('dismiss');
    }
  }

  const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('akriti-network-status') : null;
  let hideTimeout = null;

  function broadcastState(state, count = 0, message = '') {
    if (channel) {
      channel.postMessage({ state, count, message });
    }
  }

  const BANNER_ICONS = {
    offline: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px" aria-hidden="true"><circle cx="12" cy="12" r="9"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
    syncing: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>',
    success: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>',
    conflict: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px" aria-hidden="true"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
  };

  function setBannerContent(el, iconKey, text) {
    const safe = String(text || '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
    el.innerHTML = `${BANNER_ICONS[iconKey] || ''}${safe}`;
  }

  function updateBanner(state, count = 0, customMsg = '') {
    if (!onlineBanner) onlineBanner = document.querySelector('.offline-banner');
    if (!onlineBanner) return;

    if (hideTimeout) {
      clearTimeout(hideTimeout);
      hideTimeout = null;
    }

    const isAddPatient = window.location.pathname.includes('add-patient');
    onlineBanner.classList.remove('state-offline', 'state-syncing', 'state-success');

    if (state === 'offline') {
      onlineBanner.classList.add('state-offline');
      setBannerContent(onlineBanner, 'offline', customMsg || (isAddPatient
        ? 'Offline: Saving draft locally...'
        : (count > 0 ? `Offline — ${count} action${count > 1 ? 's' : ''} queued` : 'Offline — Changes will sync when connection is restored')));
      onlineBanner.classList.add('show');
    } else if (state === 'syncing') {
      onlineBanner.classList.add('state-syncing');
      setBannerContent(onlineBanner, 'syncing', customMsg || 'Syncing changes...');
      onlineBanner.classList.add('show');
    } else if (state === 'success') {
      onlineBanner.classList.add('state-success');
      setBannerContent(onlineBanner, 'success', customMsg || 'Connected — All pending changes have been synchronized.');
      onlineBanner.classList.add('show');

      hideTimeout = setTimeout(() => {
        onlineBanner.classList.remove('show');
        broadcastState('dismiss');
      }, 3000);
    } else if (state === 'conflict') {
      onlineBanner.classList.add('state-offline'); // keep it visible and red/yellow
      setBannerContent(onlineBanner, 'conflict', customMsg || 'Sync Paused — Conflict Detected');
      onlineBanner.classList.add('show');
    } else if (state === 'hide') {
      onlineBanner.classList.remove('show');
    }
  }

  if (channel) {
    channel.onmessage = (event) => {
      const { state, count, message, conflictData } = event.data;
      if (state === 'dismiss') {
        if (onlineBanner) onlineBanner.classList.remove('show');
      } else if (state === 'conflict') {
        updateBanner(state, count, message);
        // Dispatch custom event so the UI can show the modal
        window.dispatchEvent(new CustomEvent('offline-sync-conflict', { detail: conflictData }));
      } else {
        updateBanner(state, count, message);
      }
    };
  }

  // ── Sync ──────────────────────────────────────────────────────────────────
  async function flush() {
    if (syncInProgress) return;
    const currentUserId = getCurrentUserId();
    if (!currentUserId) return; // Never sync without authenticated user session

    const online = await isOnline();
    if (!online) return;

    const items = await getAll(true);
    if (!items.length) {
      if (onlineBanner && onlineBanner.classList.contains('show')) {
        updateBanner('success');
        broadcastState('success');
      } else {
        updateBanner('hide');
        broadcastState('hide');
      }
      return;
    }

    syncInProgress = true;
    let synced = 0;
    let failed = 0;

    for (let i = 0; i < items.length; i++) {
      const item = items[i];
      // Do not re-hammer permanent validation/conflict failures more than once every 30 seconds
      if (item.status === 'FAILED' && item.lastAttempt && (Date.now() - item.lastAttempt < 30000)) {
        failed++;
        continue;
      }

      let targetEndpoint = item.endpoint;
      if ((targetEndpoint === '/api/v1/patients' || !targetEndpoint) && item.method === 'POST') {
        targetEndpoint = '/api/v1/offline-patients';
      }

      const progressMsg = `Syncing changes (${i + 1}/${items.length})...`;
      updateBanner('syncing', items.length - i, progressMsg);
      broadcastState('syncing', items.length - i, progressMsg);

      try {
        const fetchFn = (window.API && typeof window.API.fetchWithAuthRetry === 'function')
          ? window.API.fetchWithAuthRetry
          : fetch;
        const csrfToken = (window.API && window.API.getCsrfToken) ? window.API.getCsrfToken() : '';
        const headers = {
          'Content-Type': 'application/json',
          'Idempotency-Key': item.idempotencyKey,
          ...(csrfToken ? { 'X-CSRF-Token': csrfToken } : {}),
        };
        if (item.tempRefId) {
          headers['X-Temp-Ref-ID'] = item.tempRefId;
        }

        const res = await fetchFn(targetEndpoint, {
          method: item.method,
          credentials: 'include',
          headers,
          body: JSON.stringify(item.payload),
        });

        if (res.ok) {
          const resData = await res.json().catch(() => ({}));
          if (resData && resData.status === 'FAILED') {
            item.status = 'FAILED';
            item.failureReason = resData.failure_reason || 'Synchronization rejected';
            item.retryCount = (item.retryCount || 0) + 1;
            item.lastAttempt = Date.now();
            await updateItem(item);
            failed++;
          } else {
            await remove(item.id);
            synced++;
          }
        } else if (res.status === 409) {
          const errData = await res.json().catch(() => ({}));
          const existingPatient = (errData.detail && typeof errData.detail === 'object') ? errData.detail.existing_patient : null;
          item.status = existingPatient ? 'CONFLICT' : 'FAILED';
          item.existingPatient = existingPatient;
          item.failureReason = (typeof errData.detail === 'string' ? errData.detail : (errData.detail?.message || 'Duplicate patient detected'));
          item.retryCount = (item.retryCount || 0) + 1;
          item.lastAttempt = Date.now();
          await updateItem(item);
          failed++;

          if (existingPatient) {
            updateBanner('conflict', items.length - i, "Sync issue — Duplicate detected.");
            if (channel) {
              channel.postMessage({
                state: 'conflict',
                count: items.length - i,
                message: "Sync conflict",
                conflictData: { itemId: item.id, payload: item.payload, existingPatient }
              });
            } else {
              window.dispatchEvent(new CustomEvent('offline-sync-conflict', { 
                detail: { itemId: item.id, payload: item.payload, existingPatient } 
              }));
            }
          }
        } else {
          const errData = await res.json().catch(() => ({}));
          item.status = 'FAILED';
          item.failureReason = (typeof errData.detail === 'string' ? errData.detail : (errData.detail?.message || 'Server rejected registration'));
          item.retryCount = (item.retryCount || 0) + 1;
          item.lastAttempt = Date.now();
          await updateItem(item);
          failed++;
        }
      } catch (networkErr) {
        item.status = 'FAILED';
        item.failureReason = 'Network or backend unavailable';
        item.retryCount = (item.retryCount || 0) + 1;
        item.lastAttempt = Date.now();
        await updateItem(item).catch(() => {});
        failed++;
      }
    }

    syncInProgress = false;

    if (synced > 0 && typeof window.Toast !== 'undefined') {
      window.Toast.show(`${synced} offline action${synced > 1 ? 's' : ''} synced successfully`, 'success');
    }

    if (failed === 0) {
      updateBanner('success', 0, "Connected — All pending changes have been synchronized.");
      broadcastState('success', 0, "Connected — All pending changes have been synchronized.");
    } else {
      const msg = `Connected — Sync completed. ${synced} synced, ${failed} failed.`;
      updateBanner('offline', failed, msg);
      broadcastState('offline', failed, msg);
    }
  }

  async function syncSingleItem(item) {
    try {
      let targetEndpoint = item.endpoint;
      if ((targetEndpoint === '/api/v1/patients' || !targetEndpoint) && item.method === 'POST') {
        targetEndpoint = '/api/v1/offline-patients';
      }
      const fetchFn = (window.API && typeof window.API.fetchWithAuthRetry === 'function')
        ? window.API.fetchWithAuthRetry
        : fetch;
      const csrfToken = (window.API && window.API.getCsrfToken) ? window.API.getCsrfToken() : '';
      const headers = {
        'Content-Type': 'application/json',
        'Idempotency-Key': item.idempotencyKey,
        ...(csrfToken ? { 'X-CSRF-Token': csrfToken } : {}),
      };
      if (item.tempRefId) {
        headers['X-Temp-Ref-ID'] = item.tempRefId;
      }

      const res = await fetchFn(targetEndpoint, {
        method: item.method,
        credentials: 'include',
        headers,
        body: JSON.stringify(item.payload),
      });

      if (res.ok) {
        const resData = await res.json().catch(() => ({}));
        if (resData && resData.status === 'FAILED') {
          item.status = 'FAILED';
          item.failureReason = resData.failure_reason || 'Synchronization rejected';
          item.retryCount = (item.retryCount || 0) + 1;
          item.lastAttempt = Date.now();
          await updateItem(item);
          return { success: false, status: 'FAILED', reason: item.failureReason };
        } else {
          await remove(item.id);
          return {
            success: true,
            status: 'SUCCESS',
            patient_code: resData.patient_code || resData.permanent_patient_code,
            patient_id: resData.id || resData.patient_id,
          };
        }
      } else if (res.status === 409) {
        const errData = await res.json().catch(() => ({}));
        const existingPatient = (errData.detail && typeof errData.detail === 'object') ? errData.detail.existing_patient : null;
        item.status = existingPatient ? 'CONFLICT' : 'FAILED';
        item.existingPatient = existingPatient;
        item.failureReason = (typeof errData.detail === 'string' ? errData.detail : (errData.detail?.message || 'Duplicate patient detected'));
        item.retryCount = (item.retryCount || 0) + 1;
        item.lastAttempt = Date.now();
        await updateItem(item);
        return { success: false, status: item.status, existingPatient, reason: item.failureReason };
      } else {
        const errData = await res.json().catch(() => ({}));
        item.status = 'FAILED';
        item.failureReason = (typeof errData.detail === 'string' ? errData.detail : (errData.detail?.message || 'Server rejected registration'));
        item.retryCount = (item.retryCount || 0) + 1;
        item.lastAttempt = Date.now();
        await updateItem(item);
        return { success: false, status: 'FAILED', reason: item.failureReason };
      }
    } catch (networkErr) {
      item.status = 'FAILED';
      item.failureReason = 'Network or backend unavailable';
      item.retryCount = (item.retryCount || 0) + 1;
      item.lastAttempt = Date.now();
      await updateItem(item).catch(() => {});
      return { success: false, status: 'FAILED', reason: item.failureReason };
    }
  }

  async function retryItem(itemId) {
    const items = await getAll(true);
    const item = items.find(i => i.id === itemId);
    if (!item) {
      return { success: false, reason: 'Record not found in local offline storage.' };
    }
    return await syncSingleItem(item);
  }

  async function retryAll() {
    const items = await getAll(true);
    const failedItems = items.filter(i => i.status === 'FAILED' || i.status === 'PENDING' || i.status === 'CONFLICT');
    let succeeded = 0;
    let failed = 0;
    const results = [];

    for (const item of failedItems) {
      const res = await syncSingleItem(item);
      results.push({ item, res });
      if (res.success) succeeded++;
      else failed++;
    }

    return { succeeded, failed, total: failedItems.length, results };
  }

  async function resolveConflict(itemId, resolution, reason = 'Admin verified duplicate registration') {
    const items = await getAll(true);
    const item = items.find(i => i.id === itemId);
    if (!item) {
      flush();
      return;
    }

    if (resolution === 'discard') {
      await remove(itemId);
    } else if (resolution === 'force') {
      item.payload.force_duplicate = true;
      item.payload.duplicate_override_reason = (reason || 'Admin verified duplicate registration').trim();
      item.idempotencyKey = (typeof crypto !== 'undefined' && crypto.randomUUID) ? crypto.randomUUID() : ('idem-' + Date.now() + '-' + Math.random().toString(36).slice(2));
      item.status = 'PENDING';
      await updateItem(item);
      await syncSingleItem(item);
    }

    flush();
  }

  async function updateAndResetItem(itemId, updatedPayload) {
    const items = await getAll(true);
    const item = items.find(i => i.id === itemId);
    if (!item) {
      return { success: false, reason: 'Record not found in local offline storage.' };
    }
    const nextPayload = { ...(item.payload || {}), ...(updatedPayload || {}) };
    delete nextPayload.force_duplicate;
    delete nextPayload.duplicate_override_reason;
    item.payload = nextPayload;
    item.status = 'PENDING';
    item.failureReason = null;
    item.existingPatient = null;
    item.idempotencyKey = (typeof crypto !== 'undefined' && crypto.randomUUID)
      ? crypto.randomUUID()
      : ('idem-' + Date.now() + '-' + Math.random().toString(36).slice(2));
    await updateItem(item);
    return await syncSingleItem(item);
  }

  let checkIntervalId = null;
  let listenersBound = false;

  // ── Init: connectivity listeners ──────────────────────────────────────────
  async function init() {
    onlineBanner = document.querySelector('.offline-banner');

    const check = async () => {
      const online = await isOnline();
      const items = await getAll();
      if (!online) {
        // Avoid flashing a false offline banner immediately after a live API response succeeded
        if (navigator.onLine && (Date.now() - _lastServerOkAt) < 4000) {
          return;
        }
        updateBanner('offline', items.length);
        broadcastState('offline', items.length);
      } else {
        await flush();
      }
    };

    if (!listenersBound) {
      listenersBound = true;
      window.addEventListener('online',  () => flush());
      window.addEventListener('offline', () => check());
    }

    // Initial check
    check();

    // Periodic ping every 30s
    if (checkIntervalId) clearInterval(checkIntervalId);
    checkIntervalId = setInterval(check, 30_000);
  }

  function stop() {
    syncInProgress = false;
    if (checkIntervalId) {
      clearInterval(checkIntervalId);
      checkIntervalId = null;
    }
    if (onlineBanner) {
      onlineBanner.classList.remove('show');
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  async function clear(clearAll = false) {
    if (!clearAll) {
      const uid = getCurrentUserId();
      if (uid) {
        return purgeUserQueue(uid);
      }
      return;
    }
    const d = await openDB();
    return new Promise((resolve, reject) => {
      const tx = d.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = e => reject(e.target.error);
    });
  }

  async function purgeUserQueue(userId) {
    if (!userId) return;
    const d = await openDB();
    return new Promise((resolve, reject) => {
      const tx = d.transaction(STORE, 'readwrite');
      const store = tx.objectStore(STORE);
      const req = store.openCursor();
      req.onsuccess = e => {
        const cursor = e.target.result;
        if (cursor) {
          if (cursor.value.ownerId && String(cursor.value.ownerId) === String(userId)) {
            cursor.delete();
          }
          cursor.continue();
        }
      };
      tx.oncomplete = () => resolve();
      tx.onerror = e => reject(e.target.error);
    });
  }

  return { enqueue, flush, getAll, isOnline, markOnline, resolveConflict, updateAndResetItem, remove, retryItem, retryAll, stop, clear, purgeUserQueue };
})();

window.OfflineQueue = OfflineQueue;

