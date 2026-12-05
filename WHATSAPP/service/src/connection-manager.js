/**
 * WhatsApp Connection Manager
 * Wraps @whiskeysockets/baileys multi-device socket connection,
 * persists session files, tracks connection state, and manages QR lifecycle.
 */
const fs = require('fs');
const path = require('path');
const QRCode = require('qrcode');
const pino = require('pino');
const {
  default: makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
  fetchLatestWaWebVersion,
  Browsers
} = require('@whiskeysockets/baileys');

const config = require('./config');

const logger = pino({ level: 'silent' }); // Silent pino logger to avoid credential / raw token leakage

// Suppress noisy non-fatal libsignal Bad MAC stack traces on incoming peer messages (service is outbound-only)
const _origConsoleLog = console.log;
const _origConsoleError = console.error;
let _lastBadMacWarnAt = 0;
function _isLibsignalNoise(args) {
  const first = args && args[0] ? String(args[0]) : '';
  return (
    first.includes('Failed to decrypt message with any known session') ||
    first.includes('Session error:Error: Bad MAC') ||
    (args[0] instanceof Error && String(args[0].message || '').includes('Bad MAC'))
  );
}
console.log = (...args) => {
  if (_isLibsignalNoise(args)) {
    const now = Date.now();
    if (now - _lastBadMacWarnAt > 60000) {
      _lastBadMacWarnAt = now;
      _origConsoleLog('[WhatsApp] Ignored stale incoming Signal packet (Bad MAC); outbound sending unaffected.');
    }
    return;
  }
  _origConsoleLog.apply(console, args);
};
console.error = (...args) => {
  if (_isLibsignalNoise(args)) return;
  _origConsoleError.apply(console, args);
};

const FALLBACK_WA_VERSION = [2, 3000, 1043857760];
const WA_VERSION_CACHE_TTL_MS = 60 * 60 * 1000; // 1 hour

class ConnectionManager {
  constructor() {
    this.sock = null;
    this.status = 'disconnected'; // 'disconnected' | 'connecting' | 'qr_ready' | 'connected'
    this.qrDataUrl = null;
    this.qrRaw = null;
    this.qrGeneratedAt = null;
    this.qrExpiresAt = null;
    this.connectedUser = null;
    this.lastConnectedAt = null;
    this.lastDisconnectedAt = null;
    this.lastError = null;
    this.isConnecting = false;
    this.connectingSince = 0;
    this.reconnectAttempts = 0;
    this.maxReconnectAttempts = 5;
    this.reconnectTimer = null;
    this._connSeq = 0;
    this._cachedWaVersion = null;
    this._cachedWaVersionAt = 0;
    this._versionResolvePromise = null;
    this._preferBaileysVersion = false;
    this._firstQrWaiters = [];
    this._opLockChain = Promise.resolve();
    this._credsSaveChain = Promise.resolve();
    this._versionFilePath = path.join(config.sessionPath, '.wa-version.json');
    this._lockFilePath = path.join(config.sessionPath, '.wa-process.lock');

    // Ensure session directory exists
    if (!fs.existsSync(config.sessionPath)) {
      fs.mkdirSync(config.sessionPath, { recursive: true });
    }
    this._acquireProcessLock();
  }

  _withOpLock(fn) {
    const run = this._opLockChain.then(() => fn(), () => fn());
    this._opLockChain = run.catch(() => {});
    return run;
  }

  _acquireProcessLock() {
    try {
      if (fs.existsSync(this._lockFilePath)) {
        const prev = JSON.parse(fs.readFileSync(this._lockFilePath, 'utf8') || '{}');
        if (prev && prev.pid && prev.pid !== process.pid) {
          try {
            process.kill(prev.pid, 0);
            console.warn(`[WhatsApp] Another live process (PID ${prev.pid}) holds session lock at ${this._lockFilePath}. Ensure only 1 replica mounts this session path.`);
          } catch {
            // Stale PID from crashed container/restart — safe to take over
          }
        }
      }
      fs.writeFileSync(this._lockFilePath, JSON.stringify({ pid: process.pid, startedAt: new Date().toISOString() }), 'utf8');
    } catch {}
  }

  _releaseProcessLock() {
    try {
      if (fs.existsSync(this._lockFilePath)) {
        const prev = JSON.parse(fs.readFileSync(this._lockFilePath, 'utf8') || '{}');
        if (prev && prev.pid === process.pid) {
          fs.unlinkSync(this._lockFilePath);
        }
      }
    } catch {}
  }

  _isValidWaVersion(ver) {
    return Array.isArray(ver) && ver.length === 3 && ver.every((n) => Number.isInteger(n) && n > 0);
  }

  _readPersistedWaVersion() {
    try {
      if (!fs.existsSync(this._versionFilePath)) return null;
      const parsed = JSON.parse(fs.readFileSync(this._versionFilePath, 'utf8'));
      if (parsed && this._isValidWaVersion(parsed.version)) {
        return parsed.version;
      }
    } catch {}
    return null;
  }

  _persistWaVersion(ver) {
    if (!this._isValidWaVersion(ver)) return;
    try {
      if (!fs.existsSync(config.sessionPath)) {
        fs.mkdirSync(config.sessionPath, { recursive: true });
      }
      fs.writeFileSync(this._versionFilePath, JSON.stringify({ version: ver, savedAt: new Date().toISOString() }), 'utf8');
    } catch {}
  }

  getStatus() {
    return {
      enabled: config.enabled,
      status: this.status,
      connected: this.status === 'connected',
      user: this.connectedUser,
      lastConnectedAt: this.lastConnectedAt,
      lastDisconnectedAt: this.lastDisconnectedAt,
      lastError: this.lastError ? this.lastError.message || String(this.lastError) : null,
      hasSavedSession: this._hasRegisteredSession()
    };
  }

  getQr() {
    const isExpired = Boolean(this.qrExpiresAt && Date.now() > this.qrExpiresAt);
    return {
      status: this.status,
      qr: isExpired ? null : this.qrDataUrl,
      generatedAt: this.qrGeneratedAt,
      expiresAt: this.qrExpiresAt,
      isExpired,
      error: this.lastError ? this.lastError.message || String(this.lastError) : null
    };
  }

  _hasSavedSession() {
    try {
      if (!fs.existsSync(config.sessionPath)) return false;
      const files = fs.readdirSync(config.sessionPath);
      return files.some(f => f.startsWith('creds.json'));
    } catch {
      return false;
    }
  }

  _hasRegisteredSession() {
    try {
      const credsFile = path.join(config.sessionPath, 'creds.json');
      if (!fs.existsSync(credsFile)) return false;
      const raw = fs.readFileSync(credsFile, 'utf8');
      const parsed = JSON.parse(raw);
      return Boolean(parsed && (parsed.registered === true || (parsed.me && parsed.me.id)));
    } catch {
      return false;
    }
  }

  _clearReconnectTimer() {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  _resolveFirstQrWaiters(result) {
    if (!this._firstQrWaiters.length) return;
    const waiters = this._firstQrWaiters.splice(0, this._firstQrWaiters.length);
    for (const resolve of waiters) {
      try { resolve(result); } catch {}
    }
  }

  _waitForInitialQr(timeoutMs = 3800) {
    if (this.status === 'connected') {
      return Promise.resolve({ success: true, status: 'connected', message: 'Already connected' });
    }
    if (this.status === 'qr_ready' && this.qrDataUrl && this.qrExpiresAt && this.qrExpiresAt > Date.now() + 5000) {
      return Promise.resolve({
        success: true,
        status: 'qr_ready',
        qr: this.qrDataUrl,
        message: 'QR code ready'
      });
    }
    return new Promise((resolve) => {
      let settled = false;
      const done = (payload) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(payload);
      };
      this._firstQrWaiters.push(done);
      const timer = setTimeout(() => {
        const idx = this._firstQrWaiters.indexOf(done);
        if (idx !== -1) this._firstQrWaiters.splice(idx, 1);
        done({
          success: true,
          status: this.status,
          qr: (this.status === 'qr_ready' && this.qrDataUrl && (!this.qrExpiresAt || this.qrExpiresAt > Date.now())) ? this.qrDataUrl : null,
          message: this.status === 'qr_ready' ? 'QR code ready' : 'Connection initialization triggered'
        });
      }, timeoutMs);
    });
  }

  async initialize(autoRestore = true) {
    // Pre-warm live WhatsApp Web version in background so Admin QR /connect resolves in 0ms
    this._resolveWaVersion().catch(() => {});
    if (this._hasRegisteredSession() && autoRestore) {
      console.log('[WhatsApp] Found existing registered session, restoring connection...');
      await this.connect({ isReconnect: false });
    } else {
      if (this._hasSavedSession() && !this._hasRegisteredSession()) {
        console.log('[WhatsApp] Cleaning incomplete unlinked session artifacts from previous run...');
        this._cleanSession();
      }
      console.log('[WhatsApp] Ready. No active session. Awaiting Admin connect request.');
    }
  }

  async _resolveWaVersion() {
    if (this._cachedWaVersion && (Date.now() - this._cachedWaVersionAt) < WA_VERSION_CACHE_TTL_MS) {
      return this._cachedWaVersion;
    }
    if (this._versionResolvePromise) {
      return await this._versionResolvePromise;
    }

    const withDeadline = (promise, ms) => Promise.race([
      promise,
      new Promise((resolve) => setTimeout(() => resolve(null), ms))
    ]);

    const tryWaWeb = async () => {
      if (typeof fetchLatestWaWebVersion !== 'function') return null;
      try {
        const opts = { timeout: 5500 };
        if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
          opts.signal = AbortSignal.timeout(5500);
        }
        const waInfo = await withDeadline(fetchLatestWaWebVersion(opts), 6000);
        if (waInfo && !waInfo.error && this._isValidWaVersion(waInfo.version)) {
          return { version: waInfo.version, isLatest: waInfo.isLatest === true };
        }
        if (waInfo && waInfo.error) {
          console.warn('[WhatsApp] fetchLatestWaWebVersion fallback:', waInfo.error.message || waInfo.error);
        }
      } catch (err) {
        console.warn('[WhatsApp] fetchLatestWaWebVersion failed:', err.message);
      }
      return null;
    };

    const tryBaileys = async () => {
      if (typeof fetchLatestBaileysVersion !== 'function') return null;
      try {
        const opts = { timeout: 5500 };
        if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
          opts.signal = AbortSignal.timeout(5500);
        }
        const vInfo = await withDeadline(fetchLatestBaileysVersion(opts), 6000);
        if (vInfo && !vInfo.error && this._isValidWaVersion(vInfo.version)) {
          return { version: vInfo.version, isLatest: vInfo.isLatest === true };
        }
      } catch (verErr) {
        console.warn('[WhatsApp] fetchLatestBaileysVersion failed:', verErr.message);
      }
      return null;
    };

    this._versionResolvePromise = (async () => {
      try {
        // Resolve WaWeb and Baileys version sources in parallel without discarding valid non-error versions
        const [waWebRes, baileysRes] = await Promise.all([tryWaWeb(), tryBaileys()]);
        const candidates = this._preferBaileysVersion
          ? [baileysRes, waWebRes]
          : [waWebRes, baileysRes];
        const exactLatest = candidates.find((c) => c && c.isLatest);
        const anyValid = candidates.find((c) => c && this._isValidWaVersion(c.version));
        const resolved = (exactLatest && exactLatest.version) || (anyValid && anyValid.version) || null;
        if (resolved) {
          this._cachedWaVersion = resolved;
          this._cachedWaVersionAt = Date.now();
          this._persistWaVersion(resolved);
          return resolved;
        }

        const persisted = this._readPersistedWaVersion();
        if (persisted) {
          console.warn(`[WhatsApp] Using last known working WA Web version ${persisted.join('.')}`);
          return persisted;
        }

        console.warn(`[WhatsApp] Using verified fallback WA Web version ${FALLBACK_WA_VERSION.join('.')}`);
        return FALLBACK_WA_VERSION;
      } finally {
        this._versionResolvePromise = null;
      }
    })();

    return await this._versionResolvePromise;
  }

  async connect(opts = {}) {
    return await this._withOpLock(() => this._connectUnlocked(opts));
  }

  async _connectUnlocked({ isReconnect = false, force = false } = {}) {
    if (this.status === 'connected') {
      return { success: true, status: 'connected', message: 'Already connected' };
    }

    // Return unexpired QR immediately when one is already active and valid
    if (
      !isReconnect &&
      this.status === 'qr_ready' &&
      this.qrDataUrl &&
      this.qrExpiresAt &&
      this.qrExpiresAt > Date.now() + 10000
    ) {
      return { success: true, status: 'qr_ready', qr: this.qrDataUrl, message: 'QR code ready' };
    }

    const staleInFlight = this.isConnecting && this.connectingSince && (Date.now() - this.connectingSince > 15000);
    if (this.isConnecting && !force && !staleInFlight) {
      return isReconnect
        ? { success: true, status: this.status, message: 'Connection already in progress' }
        : await this._waitForInitialQr(3500);
    }

    this._clearReconnectTimer();

    if (!isReconnect) {
      this.reconnectAttempts = 0;
      this.qrDataUrl = null;
      this.qrRaw = null;
      this.qrGeneratedAt = null;
      this.qrExpiresAt = null;
      // Do not keep broken/unlinked creds.json when Admin explicitly triggers a fresh QR pairing
      if (this._hasSavedSession() && !this._hasRegisteredSession()) {
        this._cleanSession();
      }
    }

    const seq = ++this._connSeq;
    this.isConnecting = true;
    this.connectingSince = Date.now();
    this.status = 'connecting';
    this.lastError = null;

    try {
      if (this.sock) {
        try { this.sock.ev.removeAllListeners(); } catch {}
        try { this.sock.end(undefined); } catch {}
        this.sock = null;
      }

      const { state, saveCreds } = await useMultiFileAuthState(config.sessionPath);
      const version = await this._resolveWaVersion();
      if (seq !== this._connSeq) {
        return { success: true, status: this.status, message: 'Superseded by newer connection request' };
      }

      const sock = makeWASocket({
        version,
        logger,
        printQRInTerminal: false,
        auth: state,
        browser: typeof Browsers?.ubuntu === 'function' ? Browsers.ubuntu('Chrome') : ['Ubuntu', 'Chrome', '22.04'],
        syncFullHistory: false,
        markOnlineOnConnect: false,
        shouldSyncHistoryMessage: () => false,
        getMessage: async () => undefined,
        connectTimeoutMs: Math.max(config.messageTimeoutMs, 20000),
        keepAliveIntervalMs: 25000,
        defaultQueryTimeoutMs: Math.max(config.messageTimeoutMs, 20000)
      });
      this.sock = sock;

      // Bind credentials update cleanly on serialized chain to avoid concurrent creds.json writes
      sock.ev.on('creds.update', () => {
        this._credsSaveChain = this._credsSaveChain
          .then(() => saveCreds())
          .catch((err) => console.error('[WhatsApp] saveCreds error:', err.message));
      });

      // Bind connection update
      sock.ev.on('connection.update', async (update) => {
        if (seq !== this._connSeq) return;
        const { connection, lastDisconnect, qr } = update;

        if (qr) {
          try {
            this.qrRaw = qr;
            this.qrDataUrl = await QRCode.toDataURL(qr, {
              margin: 2,
              width: 280,
              color: { dark: '#000000', light: '#FFFFFF' }
            });
            this.qrGeneratedAt = new Date().toISOString();
            this.qrExpiresAt = Date.now() + 60000; // QR valid for 60 seconds
            this.status = 'qr_ready';
            this.isConnecting = false;
            this.reconnectAttempts = 0;
            this.lastError = null;
            console.log('[WhatsApp] New QR code generated. Available securely in Admin Settings UI.');
            this._resolveFirstQrWaiters({
              success: true,
              status: 'qr_ready',
              qr: this.qrDataUrl,
              message: 'QR code ready'
            });
            if (process.env.NODE_ENV !== 'production' && process.stdout && process.stdout.isTTY) {
              try {
                const terminalQR = await QRCode.toString(qr, { type: 'terminal', small: true });
                console.log(terminalQR);
              } catch (tErr) {}
            }
          } catch (err) {
            console.error('[WhatsApp] QR DataURL generation failed:', err.message);
          }
        }

        if (connection === 'close') {
          this.isConnecting = false;
          const statusCode = lastDisconnect?.error?.output?.statusCode;
          const isReplaced = statusCode === DisconnectReason.connectionReplaced || statusCode === 440;
          const isLoggedOut = statusCode === DisconnectReason.loggedOut || statusCode === 401;
          const isRestartRequired = statusCode === DisconnectReason.restartRequired || statusCode === 515;
          const isRegistered = this._hasRegisteredSession();

          if (statusCode === 405) {
            this._cachedWaVersion = null;
            this._cachedWaVersionAt = 0;
            this._preferBaileysVersion = !this._preferBaileysVersion;
          }

          if (!isRegistered && (statusCode === 405 || isLoggedOut || statusCode === 408 || statusCode === 428 || statusCode === 500)) {
            this._cleanSession();
          }

          const shouldReconnect = !isLoggedOut && !isReplaced;
          this.lastDisconnectedAt = new Date().toISOString();
          this.lastError = lastDisconnect?.error || (statusCode ? `Connection closed (${statusCode})` : 'Connection closed');

          if (isRestartRequired && isRegistered) {
            // Post-QR pairing handshake requires immediate socket restart while keeping UI in connecting state
            this.status = 'connecting';
            console.log('[WhatsApp] Pairing complete — restarting socket (Reason 515) immediately...');
            this._clearReconnectTimer();
            this.reconnectTimer = setTimeout(() => this.connect({ isReconnect: true }), 150);
            return;
          }

          this.status = 'disconnected';
          this.qrDataUrl = null;
          this.qrRaw = null;
          this.qrExpiresAt = null;
          console.log(`[WhatsApp] Connection closed. Reason: ${statusCode}, Reconnect: ${shouldReconnect}`);

          if (isLoggedOut) {
            console.log('[WhatsApp] Session logged out by device. Cleaning session credentials...');
            this._cleanSession();
            this._resolveFirstQrWaiters({
              success: false,
              status: 'disconnected',
              error: 'WhatsApp session logged out. Please try connecting again.'
            });
          } else if (isReplaced) {
            console.log('[WhatsApp] Connection replaced by another session/process (Reason 440). Halting auto-reconnect to prevent duplicate session collision.');
            this._resolveFirstQrWaiters({
              success: false,
              status: 'disconnected',
              error: 'Connection replaced by another active WhatsApp session.'
            });
          } else if (shouldReconnect && this.reconnectAttempts < this.maxReconnectAttempts) {
            this.reconnectAttempts++;
            const backoffMs = statusCode === 405 && this.reconnectAttempts <= 2
              ? 400
              : Math.min(1000 * Math.pow(2, this.reconnectAttempts - 1), 12000);
            console.log(`[WhatsApp] Reconnecting in ${backoffMs / 1000}s (Attempt ${this.reconnectAttempts})...`);
            this._clearReconnectTimer();
            this.reconnectTimer = setTimeout(() => this.connect({ isReconnect: true }), backoffMs);
          } else {
            this._resolveFirstQrWaiters({
              success: false,
              status: 'disconnected',
              error: `Unable to establish WhatsApp QR handshake (${statusCode || 'network error'}).`
            });
          }
        } else if (connection === 'open') {
          this.isConnecting = false;
          this.status = 'connected';
          this.reconnectAttempts = 0;
          this.lastConnectedAt = new Date().toISOString();
          this.lastError = null;
          this.qrDataUrl = null;
          this.qrRaw = null;
          this.qrExpiresAt = null;

          const me = sock.user;
          const phone = me?.id ? me.id.split(':')[0].split('@')[0] : 'Unknown';
          this.connectedUser = {
            id: me?.id || null,
            phone: phone,
            name: me?.name || 'PATHLAB WhatsApp'
          };
          console.log(`[WhatsApp] Connection opened successfully! Connected as: +${phone}`);
          this._resolveFirstQrWaiters({
            success: true,
            status: 'connected',
            message: 'WhatsApp connected'
          });
        }
      });

      if (isReconnect) {
        return {
          success: true,
          status: this.status,
          message: 'Connection initialization triggered'
        };
      }

      // Wait briefly so Admin UI normally receives the generated QR on the very first click
      return await this._waitForInitialQr(6000);
    } catch (err) {
      this.isConnecting = false;
      this.status = 'disconnected';
      this.lastError = err;
      console.error('[WhatsApp] Connection error:', err.message);
      this._resolveFirstQrWaiters({ success: false, status: 'disconnected', error: err.message });
      return { success: false, error: err.message };
    }
  }

  async disconnect() {
    return await this._withOpLock(() => this._disconnectUnlocked());
  }

  async _disconnectUnlocked() {
    this._connSeq++;
    this._clearReconnectTimer();
    this._resolveFirstQrWaiters({ success: false, status: 'disconnected', error: 'Cancelled' });
    this.isConnecting = false;
    try {
      if (this.sock) {
        try { this.sock.ev.removeAllListeners(); } catch {}
        if (this.status === 'connected') {
          try { await this.sock.logout(); } catch {}
        }
        try { this.sock.end(undefined); } catch {}
      }
    } finally {
      this.sock = null;
      this.status = 'disconnected';
      this.connectedUser = null;
      this.qrDataUrl = null;
      this.qrRaw = null;
      this.qrGeneratedAt = null;
      this.qrExpiresAt = null;
      this.lastDisconnectedAt = new Date().toISOString();
      this._cleanSession();
      console.log('[WhatsApp] Logged out and session cleared.');
      return { success: true, message: 'Disconnected and session cleared' };
    }
  }

  _cleanSession() {
    try {
      if (fs.existsSync(config.sessionPath)) {
        const files = fs.readdirSync(config.sessionPath);
        for (const file of files) {
          if (file === '.wa-version.json' || file === '.wa-process.lock') continue;
          const p = path.join(config.sessionPath, file);
          try { fs.unlinkSync(p); } catch {}
        }
      }
    } catch (err) {
      console.error('[WhatsApp] Failed to clean session folder:', err.message);
    }
  }

  shutdownCleanup() {
    this._connSeq++;
    this._clearReconnectTimer();
    this._resolveFirstQrWaiters({ success: false, status: 'disconnected', error: 'Service shutting down' });
    try {
      if (this.sock) {
        try { this.sock.ev.removeAllListeners(); } catch {}
        try { this.sock.end(undefined); } catch {}
        this.sock = null;
      }
    } finally {
      this._releaseProcessLock();
    }
  }

  getSocket() {
    return this.sock;
  }
}

module.exports = new ConnectionManager();
