import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT = path.resolve(__dirname, '..');

function createStorageMock() {
  const store = new Map();
  return {
    getItem(k) { return store.has(k) ? store.get(k) : null; },
    setItem(k, v) { store.set(String(k), String(v)); },
    removeItem(k) { store.delete(String(k)); },
    clear() { store.clear(); },
    _keys() { return Array.from(store.keys()); },
  };
}

function createIndexedDBMock() {
  const databases = new Map();

  function makeRequest() {
    return { onsuccess: null, onerror: null, onupgradeneeded: null, result: undefined };
  }

  return {
    open(name, version) {
      const req = makeRequest();
      queueMicrotask(() => {
        let isNew = !databases.has(name);
        let db = databases.get(name);
        if (!db) {
          const stores = new Map();
          db = {
            name,
            version,
            _stores: stores,
            objectStoreNames: {
              contains: (s) => stores.has(s),
            },
            createObjectStore(storeName, opts = {}) {
              const rows = new Map();
              const obj = {
                name: storeName,
                keyPath: opts.keyPath || 'id',
                autoIncrement: Boolean(opts.autoIncrement),
                _nextId: 1,
                _rows: rows,
                createIndex() { return {}; },
              };
              stores.set(storeName, obj);
              return obj;
            },
            transaction(storeName) {
              const storeMeta = stores.get(storeName);
              const tx = {
                oncomplete: null,
                onerror: null,
                objectStore() {
                  return {
                    add(val) {
                      const r = makeRequest();
                      const clone = structuredClone(val);
                      const key = clone[storeMeta.keyPath] ?? storeMeta._nextId++;
                      clone[storeMeta.keyPath] = key;
                      storeMeta._rows.set(key, clone);
                      r.result = key;
                      queueMicrotask(() => {
                        if (r.onsuccess) r.onsuccess({ target: r });
                        if (tx.oncomplete) tx.oncomplete({});
                      });
                      return r;
                    },
                    put(val) {
                      const r = makeRequest();
                      const clone = structuredClone(val);
                      const key = clone[storeMeta.keyPath] ?? storeMeta._nextId++;
                      clone[storeMeta.keyPath] = key;
                      storeMeta._rows.set(key, clone);
                      r.result = key;
                      queueMicrotask(() => {
                        if (r.onsuccess) r.onsuccess({ target: r });
                        if (tx.oncomplete) tx.oncomplete({});
                      });
                      return r;
                    },
                    get(key) {
                      const r = makeRequest();
                      r.result = storeMeta._rows.has(key) ? structuredClone(storeMeta._rows.get(key)) : undefined;
                      queueMicrotask(() => {
                        if (r.onsuccess) r.onsuccess({ target: r });
                        if (tx.oncomplete) tx.oncomplete({});
                      });
                      return r;
                    },
                    getAll() {
                      const r = makeRequest();
                      r.result = Array.from(storeMeta._rows.values()).map((v) => structuredClone(v));
                      queueMicrotask(() => {
                        if (r.onsuccess) r.onsuccess({ target: r });
                        if (tx.oncomplete) tx.oncomplete({});
                      });
                      return r;
                    },
                    delete(key) {
                      const r = makeRequest();
                      storeMeta._rows.delete(key);
                      queueMicrotask(() => {
                        if (r.onsuccess) r.onsuccess({ target: r });
                        if (tx.oncomplete) tx.oncomplete({});
                      });
                      return r;
                    },
                    clear() {
                      const r = makeRequest();
                      storeMeta._rows.clear();
                      queueMicrotask(() => {
                        if (r.onsuccess) r.onsuccess({ target: r });
                        if (tx.oncomplete) tx.oncomplete({});
                      });
                      return r;
                    },
                    openCursor() {
                      const r = makeRequest();
                      const entries = Array.from(storeMeta._rows.entries());
                      let idx = 0;
                      const emitNext = () => {
                        if (idx >= entries.length) {
                          r.result = null;
                          if (r.onsuccess) r.onsuccess({ target: r });
                          if (tx.oncomplete) tx.oncomplete({});
                          return;
                        }
                        const [k, v] = entries[idx++];
                        r.result = {
                          key: k,
                          value: structuredClone(v),
                          delete: () => { storeMeta._rows.delete(k); },
                          continue: () => queueMicrotask(emitNext),
                        };
                        if (r.onsuccess) r.onsuccess({ target: r });
                      };
                      queueMicrotask(emitNext);
                      return r;
                    },
                  };
                },
              };
              return tx;
            },
          };
          databases.set(name, db);
        }
        req.result = db;
        if (isNew && req.onupgradeneeded) {
          req.onupgradeneeded({ target: req });
        }
        if (req.onsuccess) req.onsuccess({ target: req });
      });
      return req;
    },
  };
}

function buildSandbox() {
  const fetchCalls = [];
  let fetchHandler = async () => ({
    ok: true,
    status: 200,
    headers: { get: () => 'application/json' },
    json: async () => ({}),
    text: async () => '{}',
  });

  const localStorage = createStorageMock();
  const sessionStorage = createStorageMock();
  const document = {
    cookie: 'csrf_token=test-csrf-token-xyz',
    readyState: 'loading',
    addEventListener() {},
    querySelector() { return null; },
  };
  const windowObj = {
    _me: null,
    location: { pathname: '/staff/patients.html', href: '/staff/patients.html', origin: 'http://localhost:8000' },
    addEventListener() {},
    dispatchEvent() {},
    CustomEvent: class CustomEvent {
      constructor(type, init = {}) {
        this.type = type;
        this.detail = init.detail;
      }
    },
  };

  const sandbox = {
    window: windowObj,
    self: windowObj,
    document,
    localStorage,
    sessionStorage,
    indexedDB: createIndexedDBMock(),
    navigator: { onLine: true },
    CustomEvent: windowObj.CustomEvent,
    fetch: async (url, init = {}) => {
      fetchCalls.push({ url, init: structuredClone({ method: init.method || 'GET', headers: init.headers || {}, credentials: init.credentials, body: init.body }) });
      return fetchHandler(url, init);
    },
    setInterval: () => 1,
    clearInterval: () => {},
    setTimeout,
    clearTimeout,
    console,
    Date,
    Promise,
    JSON,
    URL,
    FormData: class FormData {},
    BroadcastChannel: class BroadcastChannel {
      constructor() { this.onmessage = null; }
      postMessage() {}
    },
    crypto: globalThis.crypto,
  };
  windowObj.window = windowObj;
  windowObj.document = document;
  windowObj.localStorage = localStorage;
  windowObj.sessionStorage = sessionStorage;

  vm.createContext(sandbox);
  const apiClientCode = fs.readFileSync(path.join(ROOT, 'frontend/assets/js/api-client.js'), 'utf8');
  const offlineQueueCode = fs.readFileSync(path.join(ROOT, 'frontend/assets/js/offline-queue.js'), 'utf8');
  vm.runInContext(apiClientCode, sandbox, { filename: 'api-client.js' });
  vm.runInContext(offlineQueueCode, sandbox, { filename: 'offline-queue.js' });

  return {
    sandbox,
    fetchCalls,
    setFetchHandler(fn) { fetchHandler = fn; },
    get API() { return sandbox.window.API; },
    get OfflineQueue() { return sandbox.window.OfflineQueue; },
  };
}

async function runTests() {
  const ctx = buildSandbox();
  const { API, OfflineQueue, sandbox, fetchCalls, setFetchHandler } = ctx;

  // 1. CSRF cookie extraction and cookie-auth headers on mutating API calls
  assert.equal(API.getCsrfToken(), 'test-csrf-token-xyz');
  sandbox.localStorage.setItem('akriti_token', 'stale-should-never-be-sent');
  await API.post('/api/v1/patients', { name: 'Header Check' });
  const apiPost = fetchCalls.find((c) => c.url === '/api/v1/patients' && c.init.method === 'POST');
  assert.ok(apiPost, 'Expected POST /api/v1/patients call');
  assert.equal(apiPost.init.credentials, 'include');
  assert.equal(apiPost.init.headers['X-CSRF-Token'], 'test-csrf-token-xyz');
  assert.equal(apiPost.init.headers['Authorization'], undefined, 'Must not read or attach localStorage Bearer token');
  fetchCalls.length = 0;

  // 2. Staff A queues an offline patient registration
  sandbox.window._me = { id: 'staff-a-1111', role: 'staff' };
  await OfflineQueue.enqueue(
    '/api/v1/patients',
    'POST',
    { name: 'Queued Patient A', age: 30, gender: 'male', mobile: '9876543210', test_ids: [] },
    'idem-key-staff-a-1',
    'temp-ref-a-1'
  );
  const staffAItems = await OfflineQueue.getAll(true);
  assert.equal(staffAItems.length, 1);
  assert.equal(staffAItems[0].ownerId, 'staff-a-1111');

  // 3. Logout MUST retain queued offline registrations (never wipe on logout)
  sandbox.window.location.href = '/staff/patients.html';
  await API.clearLocalAuthState();
  const logoutCall = fetchCalls.find((c) => c.url === '/api/v1/auth/logout');
  assert.ok(logoutCall, 'Expected logout API call');
  assert.equal(logoutCall.init.credentials, 'include');
  assert.equal(logoutCall.init.headers['X-CSRF-Token'], 'test-csrf-token-xyz');
  fetchCalls.length = 0;

  const afterLogoutAll = await OfflineQueue.getAll(false);
  assert.equal(afterLogoutAll.length, 1, 'Queued patient registration must survive logout');

  // 4. Staff B login isolates Staff A items: cannot view or flush Staff A queue
  sandbox.window._me = { id: 'staff-b-2222', role: 'staff' };
  const staffBVisible = await OfflineQueue.getAll(true);
  assert.equal(staffBVisible.length, 0, 'Staff B must not see Staff A queued records');

  await OfflineQueue.flush();
  const patientSyncByB = fetchCalls.filter((c) => c.url === '/api/v1/patients');
  assert.equal(patientSyncByB.length, 0, 'Staff B flush must not upload Staff A records');

  // Staff B queues own item, then purges ONLY own user queue
  await OfflineQueue.enqueue('/api/v1/patients', 'POST', { name: 'Patient B' }, 'idem-b-1', 'temp-ref-b-1');
  assert.equal((await OfflineQueue.getAll(true)).length, 1);
  await OfflineQueue.purgeUserQueue('staff-b-2222');
  assert.equal((await OfflineQueue.getAll(true)).length, 0);
  assert.equal((await OfflineQueue.getAll(false)).length, 1, 'Purging Staff B must preserve Staff A queue');

  // 5. Staff A signs back in (receives new CSRF cookie) and flushes queue with CSRF + Idempotency-Key + X-Temp-Ref-ID
  sandbox.window._me = { id: 'staff-a-1111', role: 'staff' };
  sandbox.document.cookie = 'csrf_token=staff-a-new-csrf';
  setFetchHandler(async (url) => {
    if (url === '/health') {
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ status: 'ok' }) };
    }
    if (url === '/api/v1/offline-patients') {
      return { ok: true, status: 201, headers: { get: () => 'application/json' }, json: async () => ({ id: 'srv-pat-1' }) };
    }
    return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({}) };
  });

  await OfflineQueue.flush();
  const syncedCalls = fetchCalls.filter((c) => c.url === '/api/v1/offline-patients' && c.init.method === 'POST');
  assert.equal(syncedCalls.length, 1, 'Expected Staff A item to sync once');
  assert.equal(syncedCalls[0].init.credentials, 'include');
  assert.equal(syncedCalls[0].init.headers['X-CSRF-Token'], 'staff-a-new-csrf');
  assert.equal(syncedCalls[0].init.headers['Idempotency-Key'], 'idem-key-staff-a-1');
  assert.equal(syncedCalls[0].init.headers['X-Temp-Ref-ID'], 'temp-ref-a-1');

  const remainingAll = await OfflineQueue.getAll(false);
  assert.equal(remainingAll.length, 0, 'Successfully synced item should be removed from queue');

  console.log('ALL_OFFLINE_QUEUE_JS_TESTS_PASSED (5/5 scenarios)');
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
