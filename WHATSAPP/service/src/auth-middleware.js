/**
 * Internal Service Authentication Middleware
 * Enforces constant-time token verification.
 */
const crypto = require('crypto');
const config = require('./config');

const _HMAC_KEY = crypto.randomBytes(32);

function safeCompare(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  const macA = crypto.createHmac('sha256', _HMAC_KEY).update(a, 'utf8').digest();
  const macB = crypto.createHmac('sha256', _HMAC_KEY).update(b, 'utf8').digest();
  return crypto.timingSafeEqual(macA, macB);
}

function internalAuthMiddleware(req, res, next) {
  // Allow health check without token
  if (req.path === '/health') {
    return next();
  }

  const authHeader = req.headers.authorization;
  if (!authHeader || !authHeader.startsWith('Bearer ')) {
    return res.status(401).json({
      success: false,
      error: 'Unauthorized: Missing or malformed Authorization header'
    });
  }

  const token = authHeader.slice(7).trim();
  if (!config.serviceToken || !safeCompare(token, config.serviceToken)) {
    return res.status(403).json({
      success: false,
      error: 'Forbidden: Invalid service authentication token'
    });
  }

  next();
}

module.exports = internalAuthMiddleware;
