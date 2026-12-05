/**
 * WhatsApp Message Service
 * Handles recipient JID formatting, text and document dispatch,
 * in-memory idempotency deduplication, and timeout enforcement.
 */
const path = require('path');
const connectionManager = require('./connection-manager');
const config = require('./config');

// Bounded LRU in-memory idempotency cache: key -> { timestamp, result }
const idempotencyCache = new Map();
const inFlightRequests = new Map();
const IDEMPOTENCY_TTL_MS = 10 * 60 * 1000; // 10 minutes
const MAX_IDEMPOTENCY_ENTRIES = 2048;
const ALLOWED_DOC_MIME_RE = /^(application\/pdf|image\/(png|jpeg|jpg|webp|gif))$/i;

function _cacheSet(key, result) {
  if (!key) return;
  if (idempotencyCache.size >= MAX_IDEMPOTENCY_ENTRIES) {
    const oldestKey = idempotencyCache.keys().next().value;
    if (oldestKey !== undefined) idempotencyCache.delete(oldestKey);
  }
  idempotencyCache.delete(key);
  idempotencyCache.set(key, { timestamp: Date.now(), result });
}

function cleanIdempotencyCache() {
  const now = Date.now();
  for (const [key, val] of idempotencyCache.entries()) {
    if (now - val.timestamp > IDEMPOTENCY_TTL_MS) {
      idempotencyCache.delete(key);
    }
  }
}

const cacheInterval = setInterval(cleanIdempotencyCache, 60 * 1000);
if (cacheInterval.unref) cacheInterval.unref();

function sanitizeFileName(rawName) {
  const base = path.basename(String(rawName || 'document.pdf').replace(/\\/g, '/'));
  const clean = base.replace(/[\x00-\x1F\x7F"<>|*?:/]/g, '_').trim().slice(0, 180);
  return clean || 'document.pdf';
}

function formatRecipientJid(recipient) {
  if (!recipient) return null;
  let digits = String(recipient).replace(/\D/g, '');
  if (!digits) return null;
  // If 10 digits, assume India (+91)
  if (digits.length === 10) {
    digits = '91' + digits;
  }
  // Enforce valid E.164 international phone length (11 to 15 digits, never leading 0)
  if (digits.length < 11 || digits.length > 15 || digits.startsWith('0')) {
    return null;
  }
  return `${digits}@s.whatsapp.net`;
}

async function withTimeout(promise, ms, operationName = 'Operation') {
  let timeoutHandle;
  const timeoutPromise = new Promise((_, reject) => {
    timeoutHandle = setTimeout(() => {
      reject(new Error(`${operationName} timed out after ${ms / 1000} seconds`));
    }, ms);
  });
  try {
    const res = await Promise.race([promise, timeoutPromise]);
    clearTimeout(timeoutHandle);
    return res;
  } catch (err) {
    clearTimeout(timeoutHandle);
    throw err;
  }
}

class MessageService {
  async sendText(to, text, idempotencyKey = null) {
    if (idempotencyKey && idempotencyCache.has(idempotencyKey)) {
      const cached = idempotencyCache.get(idempotencyKey);
      if (Date.now() - cached.timestamp <= IDEMPOTENCY_TTL_MS) {
        return { ...cached.result, isDuplicate: true };
      }
      idempotencyCache.delete(idempotencyKey);
    }
    if (idempotencyKey && inFlightRequests.has(idempotencyKey)) {
      const res = await inFlightRequests.get(idempotencyKey);
      return { ...res, isDuplicate: true };
    }

    const jid = formatRecipientJid(to);
    if (!jid) {
      const err = new Error('Invalid destination phone number format (expected valid E.164 or 10-digit number)');
      err.statusCode = 400;
      throw err;
    }

    const sock = connectionManager.getSocket();
    if (!sock || connectionManager.status !== 'connected') {
      throw new Error('WhatsApp service is disconnected. Please connect via Admin Settings.');
    }

    const execPromise = (async () => {
      const sendPromise = sock.sendMessage(jid, { text: String(text) });
      const response = await withTimeout(sendPromise, config.messageTimeoutMs, 'WhatsApp text send');

      const result = {
        success: true,
        messageId: response?.key?.id || null,
        to: jid.split('@')[0],
        timestamp: new Date().toISOString()
      };

      if (idempotencyKey) {
        _cacheSet(idempotencyKey, result);
      }
      return result;
    })();

    if (idempotencyKey) inFlightRequests.set(idempotencyKey, execPromise);
    try {
      return await execPromise;
    } finally {
      if (idempotencyKey) inFlightRequests.delete(idempotencyKey);
    }
  }

  async sendDocument(to, buffer, fileName, caption = '', mimetype = 'application/pdf', idempotencyKey = null) {
    if (idempotencyKey && idempotencyCache.has(idempotencyKey)) {
      const cached = idempotencyCache.get(idempotencyKey);
      if (Date.now() - cached.timestamp <= IDEMPOTENCY_TTL_MS) {
        return { ...cached.result, isDuplicate: true };
      }
      idempotencyCache.delete(idempotencyKey);
    }
    if (idempotencyKey && inFlightRequests.has(idempotencyKey)) {
      const res = await inFlightRequests.get(idempotencyKey);
      return { ...res, isDuplicate: true };
    }

    const jid = formatRecipientJid(to);
    if (!jid) {
      const err = new Error('Invalid destination phone number format (expected valid E.164 or 10-digit number)');
      err.statusCode = 400;
      throw err;
    }

    const safeMime = String(mimetype || 'application/pdf').trim();
    if (!ALLOWED_DOC_MIME_RE.test(safeMime)) {
      const err = new Error('Unsupported document mimetype');
      err.statusCode = 400;
      throw err;
    }

    let docBuffer;
    if (Buffer.isBuffer(buffer)) {
      docBuffer = buffer;
    } else {
      const b64 = String(buffer || '').replace(/\s+/g, '');
      if (!b64 || b64.length % 4 !== 0 || !/^[A-Za-z0-9+/]+={0,2}$/.test(b64)) {
        const err = new Error('Document payload must be valid base64');
        err.statusCode = 400;
        throw err;
      }
      docBuffer = Buffer.from(b64, 'base64');
    }
    if (!docBuffer.length || docBuffer.length > 5 * 1024 * 1024) {
      const err = new Error('Document size must be between 1 byte and 5MB');
      err.statusCode = 400;
      throw err;
    }

    const sock = connectionManager.getSocket();
    if (!sock || connectionManager.status !== 'connected') {
      throw new Error('WhatsApp service is disconnected. Please connect via Admin Settings.');
    }

    const safeFileName = sanitizeFileName(fileName);
    const execPromise = (async () => {
      const sendPromise = sock.sendMessage(jid, {
        document: docBuffer,
        mimetype: safeMime,
        fileName: safeFileName,
        caption: String(caption || '').slice(0, 1024)
      });

      const response = await withTimeout(sendPromise, config.messageTimeoutMs * 2, 'WhatsApp document send');

      const result = {
        success: true,
        messageId: response?.key?.id || null,
        to: jid.split('@')[0],
        fileName: safeFileName,
        timestamp: new Date().toISOString()
      };

      if (idempotencyKey) {
        _cacheSet(idempotencyKey, result);
      }
      return result;
    })();

    if (idempotencyKey) inFlightRequests.set(idempotencyKey, execPromise);
    try {
      return await execPromise;
    } finally {
      if (idempotencyKey) inFlightRequests.delete(idempotencyKey);
    }
  }
}

function stopCleanup() {
  clearInterval(cacheInterval);
}

const instance = new MessageService();
instance.stopCleanup = stopCleanup;
module.exports = instance;
