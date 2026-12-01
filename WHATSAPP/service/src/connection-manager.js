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
    this.reconnectAttempts = 0;
    this.maxReconnectAttempts = 5;

    // Ensure session directory exists
    if (!fs.existsSync(config.sessionPath)) {
      fs.mkdirSync(config.sessionPath, { recursive: true });
    }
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
      hasSavedSession: this._hasSavedSession()
    };
  }

  getQr() {
    const isExpired = this.qrExpiresAt && Date.now() > this.qrExpiresAt;
    return {
      status: this.status,
      qr: isExpired ? null : this.qrDataUrl,
      generatedAt: this.qrGeneratedAt,
      expiresAt: this.qrExpiresAt,
      isExpired: Boolean(isExpired)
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

  async initialize(autoRestore = true) {
    if (this._hasSavedSession() && autoRestore) {
      console.log('[WhatsApp] Found existing session, restoring connection...');
      await this.connect({ isReconnect: false });
    } else {
      console.log('[WhatsApp] Ready. No active session. Awaiting Admin connect request.');
    }
  }

  async _resolveWaVersion() {
    if (typeof fetchLatestWaWebVersion === 'function') {
      try {
        const waInfo = await fetchLatestWaWebVersion({});
        if (waInfo && Array.isArray(waInfo.version) && waInfo.version.length === 3) {
          return waInfo.version;
        }
      } catch (err) {
        console.warn('[WhatsApp] fetchLatestWaWebVersion failed:', err.message);
      }
    }
    try {
      const vInfo = await fetchLatestBaileysVersion();
      if (vInfo && Array.isArray(vInfo.version) && vInfo.version.length === 3) {
        return vInfo.version;
      }
    } catch (verErr) {
      console.warn('[WhatsApp] fetchLatestBaileysVersion failed:', verErr.message);
    }
    return undefined;
  }

  async connect({ isReconnect = false } = {}) {
    if (this.status === 'connected') {
      return { success: true, status: 'connected', message: 'Already connected' };
    }
    if (this.isConnecting) {
      return { success: true, status: this.status, message: 'Connection already in progress' };
    }

    if (!isReconnect) {
      this.reconnectAttempts = 0;
    }

    this.isConnecting = true;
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

      this.sock = makeWASocket({
        version,
        logger,
        printQRInTerminal: false,
        auth: state,
        browser: typeof Browsers?.ubuntu === 'function' ? Browsers.ubuntu('Chrome') : ['Ubuntu', 'Chrome', '22.04'],
        syncFullHistory: false,
        markOnlineOnConnect: false,
        shouldSyncHistoryMessage: () => false,
        getMessage: async () => undefined,
        connectTimeoutMs: config.messageTimeoutMs,
        keepAliveIntervalMs: 25000,
        defaultQueryTimeoutMs: config.messageTimeoutMs
      });

      // Bind credentials update
      this.sock.ev.on('creds.update', saveCreds);

      // Bind connection update
      this.sock.ev.on('connection.update', async (update) => {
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
            this.reconnectAttempts = 0;
            console.log('[WhatsApp] New QR code generated. Available securely in Admin Settings UI.');
            if (process.env.NODE_ENV !== 'production') {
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
          this.status = 'disconnected';
          this.lastDisconnectedAt = new Date().toISOString();
          const statusCode = lastDisconnect?.error?.output?.statusCode;
          const isReplaced = statusCode === DisconnectReason.connectionReplaced || statusCode === 440;
          const isLoggedOut = statusCode === DisconnectReason.loggedOut || statusCode === 401;
          const shouldReconnect = !isLoggedOut && !isReplaced;

          this.lastError = lastDisconnect?.error || 'Connection closed';
          console.log(`[WhatsApp] Connection closed. Reason: ${statusCode}, Reconnect: ${shouldReconnect}`);

          if (isLoggedOut) {
            console.log('[WhatsApp] Session logged out by device. Cleaning session credentials...');
            this._cleanSession();
          } else if (isReplaced) {
            console.log('[WhatsApp] Connection replaced by another session/process (Reason 440). Halting auto-reconnect to prevent duplicate session collision.');
          } else if (shouldReconnect && this.reconnectAttempts < this.maxReconnectAttempts) {
            if (statusCode === 405 && !this.connectedUser && this._hasSavedSession()) {
              console.log('[WhatsApp] Clearing stale unlinked session credentials after 405...');
              this._cleanSession();
            }
            this.reconnectAttempts++;
            const backoffMs = Math.min(1000 * Math.pow(2, this.reconnectAttempts), 15000);
            console.log(`[WhatsApp] Reconnecting in ${backoffMs / 1000}s (Attempt ${this.reconnectAttempts})...`);
            setTimeout(() => this.connect({ isReconnect: true }), backoffMs);
          }
        } else if (connection === 'open') {
          this.isConnecting = false;
          this.status = 'connected';
          this.reconnectAttempts = 0;
          this.lastConnectedAt = new Date().toISOString();
          this.qrDataUrl = null;
          this.qrRaw = null;
          this.qrExpiresAt = null;

          const me = this.sock.user;
          const phone = me?.id ? me.id.split(':')[0].split('@')[0] : 'Unknown';
          this.connectedUser = {
            id: me?.id || null,
            phone: phone,
            name: me?.name || 'Akriti Diagnostics WhatsApp'
          };
          console.log(`[WhatsApp] Connection opened successfully! Connected as: +${phone}`);
        }
      });

      return {
        success: true,
        status: this.status,
        message: 'Connection initialization triggered'
      };
    } catch (err) {
      this.isConnecting = false;
      this.status = 'disconnected';
      this.lastError = err;
      console.error('[WhatsApp] Connection error:', err.message);
      return { success: false, error: err.message };
    }
  }

  async disconnect() {
    try {
      if (this.sock) {
        try {
          await this.sock.logout();
        } catch {}
        try {
          this.sock.end(undefined);
        } catch {}
      }
    } finally {
      this.sock = null;
      this.status = 'disconnected';
      this.connectedUser = null;
      this.qrDataUrl = null;
      this.qrRaw = null;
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
          const p = path.join(config.sessionPath, file);
          try { fs.unlinkSync(p); } catch {}
        }
      }
    } catch (err) {
      console.error('[WhatsApp] Failed to clean session folder:', err.message);
    }
  }

  getSocket() {
    return this.sock;
  }
}

module.exports = new ConnectionManager();
