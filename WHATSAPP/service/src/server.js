/**
 * PathLab OS — Internal WhatsApp Service Entrypoint
 * Listens on configured port (default 3001), restricted to internal requests.
 */
const express = require('express');
const cors = require('cors');
const config = require('./config');
const internalAuth = require('./auth-middleware');
const connectionManager = require('./connection-manager');
const messageService = require('./message-service');

const app = express();

// Body parsers with safe size limits (5MB maximum)
app.use(express.json({ limit: '5mb' }));
app.use(express.urlencoded({ extended: true, limit: '5mb' }));

// Strict CORS configuration
app.use(cors({
  origin: (origin, callback) => {
    // Allow requests with no origin (e.g. server-to-server HTTP calls from FastAPI)
    if (!origin) return callback(null, true);
    try {
      const originUrl = new URL(origin).origin;
      const isAllowed = config.allowedOrigins.some(ao => {
        try {
          return new URL(ao).origin === originUrl;
        } catch {
          return ao === originUrl;
        }
      });
      if (isAllowed) {
        return callback(null, true);
      }
      return callback(new Error('CORS origin denied'), false);
    } catch {
      return callback(new Error('Malformed CORS origin'), false);
    }
  },
  credentials: true
}));

// Apply authentication middleware to all routes except /health
app.use(internalAuth);

// ── Health Endpoint ─────────────────────────────────────────────────────────
app.get('/health', (req, res) => {
  res.json({
    status: 'healthy',
    service: 'pathlab-whatsapp-service',
    timestamp: new Date().toISOString()
  });
});

// ── Status Endpoint ─────────────────────────────────────────────────────────
app.get('/status', (req, res) => {
  res.json({
    success: true,
    data: connectionManager.getStatus()
  });
});

// ── Connect Endpoint (Admin-triggered) ───────────────────────────────────────
app.post('/connect', async (req, res) => {
  try {
    const result = await connectionManager.connect({ force: Boolean(req.body && req.body.force) });
    res.json(result);
  } catch (err) {
    res.status(500).json({ success: false, error: err.message });
  }
});

// ── QR Code Endpoint ─────────────────────────────────────────────────────────
app.get('/qr', (req, res) => {
  const qrState = connectionManager.getQr();
  res.json({
    success: true,
    data: qrState
  });
});

// ── Disconnect Endpoint ─────────────────────────────────────────────────────
app.post('/disconnect', async (req, res) => {
  try {
    const result = await connectionManager.disconnect();
    res.json(result);
  } catch (err) {
    res.status(500).json({ success: false, error: err.message });
  }
});

// ── Message Dispatch Endpoint ───────────────────────────────────────────────
app.post('/messages/send', async (req, res) => {
  const { to, text, type, document, fileName, caption, mimetype, idempotencyKey } = req.body || {};

  if (!to || (typeof to !== 'string' && typeof to !== 'number')) {
    return res.status(400).json({ success: false, error: 'Destination number "to" is required' });
  }
  if (idempotencyKey !== undefined && idempotencyKey !== null && (typeof idempotencyKey !== 'string' || idempotencyKey.length > 160)) {
    return res.status(400).json({ success: false, error: 'Invalid "idempotencyKey"' });
  }

  try {
    let result;
    if (type === 'document' || document) {
      if (!document || typeof document !== 'string') {
        return res.status(400).json({ success: false, error: 'Document base64 content is required' });
      }
      result = await messageService.sendDocument(
        to,
        document,
        fileName || 'report.pdf',
        caption || '',
        mimetype || 'application/pdf',
        idempotencyKey
      );
    } else {
      if (typeof text !== 'string' || !text.trim() || text.length > 16384) {
        return res.status(400).json({ success: false, error: 'Valid message "text" (1..16384 chars) is required' });
      }
      result = await messageService.sendText(to, text, idempotencyKey);
    }

    res.json({ success: true, data: result });
  } catch (err) {
    console.error(`[WhatsApp Send Error]: ${err.message}`);
    const statusCode = err.statusCode && err.statusCode >= 400 && err.statusCode < 500 ? err.statusCode : 500;
    res.status(statusCode).json({
      success: false,
      error: statusCode < 500 ? err.message : 'Failed to dispatch WhatsApp message'
    });
  }
});

// 404 & Terminal JSON Error Handler (prevents HTML stack traces on malformed JSON/CORS errors)
app.use((req, res) => {
  res.status(404).json({ success: false, error: 'Endpoint not found' });
});

app.use((err, req, res, _next) => {
  if (err && err.type === 'entity.parse.failed') {
    return res.status(400).json({ success: false, error: 'Malformed JSON request body' });
  }
  if (err && /CORS/i.test(err.message || '')) {
    return res.status(403).json({ success: false, error: err.message });
  }
  console.error('[WhatsApp Express Error]:', err && err.message ? err.message : err);
  res.status(500).json({ success: false, error: 'Internal WhatsApp service error' });
});

// Start Express Server only when run as main script
let server = null;
function startServer() {
  server = app.listen(config.port, config.host, async () => {
    console.log(`[WhatsApp Service] Running on http://${config.host}:${config.port}`);
    // Auto-restore connection if session exists
    await connectionManager.initialize(true);
  });
  return server;
}

if (require.main === module) {
  startServer();
}

// Graceful shutdown
const shutdown = async () => {
  console.log('[WhatsApp Service] Shutting down gracefully...');
  try { connectionManager.shutdownCleanup(); } catch {}
  try { if (typeof messageService.stopCleanup === 'function') messageService.stopCleanup(); } catch {}
  if (server) {
    server.close(() => {
      process.exit(0);
    });
    setTimeout(() => process.exit(0), 2000).unref();
  } else {
    process.exit(0);
  }
};

process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);

// Prevent unhandled Baileys / socket errors from crashing the Node.js process
process.on('uncaughtException', (err) => {
  console.error('[WhatsApp Uncaught Exception]:', err.message || err);
});

process.on('unhandledRejection', (reason) => {
  console.error('[WhatsApp Unhandled Rejection]:', reason);
});

module.exports = { app, server, startServer };
