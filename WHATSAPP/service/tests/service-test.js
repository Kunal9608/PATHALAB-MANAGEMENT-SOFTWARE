/**
 * Executable automated test suite for internal WhatsApp Service (npm test).
 */
const assert = require('assert');
const http = require('http');

process.env.WHATSAPP_SERVICE_TOKEN = 'test-wa-service-token-123456';
process.env.WHATSAPP_ALLOWED_ORIGINS = 'http://localhost:8000,http://127.0.0.1:8000';

const { app } = require('../src/server');
const connectionManager = require('../src/connection-manager');
const messageService = require('../src/message-service');

function httpRequest(port, method, path, { headers = {}, body = null } = {}) {
  return new Promise((resolve, reject) => {
    const payload = body ? JSON.stringify(body) : null;
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port,
        path,
        method,
        headers: {
          ...(payload ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(payload) } : {}),
          ...headers,
        },
      },
      (res) => {
        let raw = '';
        res.on('data', (c) => (raw += c));
        res.on('end', () => {
          let json = null;
          try { json = JSON.parse(raw); } catch {}
          resolve({ status: res.statusCode, body: json, raw });
        });
      }
    );
    req.on('error', reject);
    if (payload) req.write(payload);
    req.end();
  });
}

async function runTests() {
  const server = await new Promise((resolve) => {
    const s = app.listen(0, '127.0.0.1', () => resolve(s));
  });
  const port = server.address().port;

  let passed = 0;
  async function test(name, fn) {
    await fn();
    passed++;
    console.log(`  PASS: ${name}`);
  }

  try {
    await test('GET /health is public and returns healthy', async () => {
      const res = await httpRequest(port, 'GET', '/health');
      assert.strictEqual(res.status, 200);
      assert.strictEqual(res.body.status, 'healthy');
    });

    await test('Protected route rejects missing Authorization header (401)', async () => {
      const res = await httpRequest(port, 'GET', '/status');
      assert.strictEqual(res.status, 401);
    });

    await test('Protected route rejects wrong service token (403)', async () => {
      const res = await httpRequest(port, 'GET', '/status', {
        headers: { Authorization: 'Bearer wrong-token-value' },
      });
      assert.strictEqual(res.status, 403);
    });

    await test('Protected route accepts valid timing-safe token (200)', async () => {
      const res = await httpRequest(port, 'GET', '/status', {
        headers: { Authorization: `Bearer ${process.env.WHATSAPP_SERVICE_TOKEN}` },
      });
      assert.strictEqual(res.status, 200);
      assert.strictEqual(res.body.success, true);
    });

    await test('POST /messages/send rejects missing phone number (400)', async () => {
      const res = await httpRequest(port, 'POST', '/messages/send', {
        headers: { Authorization: `Bearer ${process.env.WHATSAPP_SERVICE_TOKEN}` },
        body: { text: 'Hello' },
      });
      assert.strictEqual(res.status, 400);
    });

    await test('MessageService formats 10-digit Indian phone + enforces idempotency with mock socket', async () => {
      const origGetSocket = connectionManager.getSocket.bind(connectionManager);
      const origStatus = connectionManager.status;
      let sentCalls = [];
      connectionManager.status = 'connected';
      connectionManager.getSocket = () => ({
        sendMessage: async (jid, content) => {
          sentCalls.push({ jid, content });
          return { key: { id: 'msg-123' } };
        },
      });
      try {
        const key = 'wa-idem-' + Date.now();
        const r1 = await messageService.sendText('9876543210', 'Report Ready', key);
        const r2 = await messageService.sendText('9876543210', 'Report Ready', key);
        assert.strictEqual(r1.to, '919876543210');
        assert.strictEqual(r2.isDuplicate, true);
        assert.strictEqual(sentCalls.length, 1);
      } finally {
        connectionManager.getSocket = origGetSocket;
        connectionManager.status = origStatus;
      }
    });

    console.log(`\nALL ${passed} WHATSAPP SERVICE TESTS PASSED`);
  } finally {
    await new Promise((r) => server.close(r));
  }
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
