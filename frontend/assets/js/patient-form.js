/**
 * AKRITI — Patient Form Logic
 * Handles: multi-test selection, live total, returning-patient lookup,
 * Cashfree dynamic UPI QR integration (upiQr Elements SDK), payment mode toggle, form submission.
 *
 * Requires: Cashfree JS v3 SDK (https://sdk.cashfree.com/js/v3/cashfree.js), API, Toast.
 * Zero local/fake upi://pay QR generation; server-verified payment_attempt_id & idempotency.
 */

const PatientForm = (() => {
  let allTests = [];
  let selectedTests = new Map(); // test_id → { name, price }
  let lookupDebounce = null;
  let qrDebounce = null;
  let labSettingsCache = null;
  let activeRender = null;
  let onDraftChangeCallback = null;

  function notifyDraftChange() {
    if (typeof onDraftChangeCallback === 'function') {
      try { onDraftChangeCallback(); } catch (_) {}
    }
  }

  function setDraftChangeHandler(fn) {
    onDraftChangeCallback = typeof fn === 'function' ? fn : null;
  }

  function escapeHtml(str) {
    if (typeof window.escapeHtml === 'function') return window.escapeHtml(str);
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function sortTestsAlpha(tests) {
    if (!Array.isArray(tests)) return [];
    return tests.slice().sort((a, b) =>
      String(a && a.name ? a.name : '').localeCompare(String(b && b.name ? b.name : ''), 'en', { sensitivity: 'base' })
    );
  }

  // ── Load tests from API with Stale-While-Revalidate caching ────────────────
  async function loadTests() {
    const cached = localStorage.getItem('akriti_tests_cache');
    if (cached) {
      try {
        allTests = sortTestsAlpha(JSON.parse(cached));
      } catch (_) {}
    }
    
    // If no cached tests are available, block and wait for network fetch
    if (!allTests || allTests.length === 0) {
      await revalidateTests().catch(() => {});
    } else {
      revalidateTests().catch(() => {});
    }
    
    return allTests;
  }

  async function revalidateTests() {
    try {
      const res = await API.get('/api/v1/tests?page_size=1000');
      const latestTests = sortTestsAlpha((res.items || res || []).filter(t => t.is_active !== false));
      const latestStr = JSON.stringify(latestTests);
      
      if (JSON.stringify(allTests) !== latestStr) {
        allTests = latestTests;
        localStorage.setItem('akriti_tests_cache', latestStr);
        
        // Refresh picker if currently visible on page
        if (document.getElementById('test-picker-container')) {
          renderTestPicker('test-picker-container', 'test-search-input');
        }
        if (document.getElementById('popular-test-chips')) {
          renderPopularChips('popular-test-chips');
        }
      }
    } catch (err) {
      if (!allTests.length) {
        Toast.show('Failed to load test catalog', 'error');
      }
    }
  }

  // ── Render test picker ────────────────────────────────────────────────────
  // Uses EVENT DELEGATION on the container — no per-item listener re-binding.
  function renderTestPicker(containerId, searchInputId) {
    const container  = document.getElementById(containerId);
    const searchInput = document.getElementById(searchInputId);
    if (!container) return;

    // Event delegation — one listener on container handles all clicks
    // Remove old listener by cloning (safe even if called multiple times)
    const fresh = container.cloneNode(false);
    container.parentNode.replaceChild(fresh, container);
    const cont = document.getElementById(containerId);

    function render(filter = '') {
      const q = (filter || '').toLowerCase().trim();
      const filtered = allTests.filter(t =>
        !q ||
        t.name.toLowerCase().includes(q) ||
        (t.category && t.category.toLowerCase().includes(q))
      );

      if (!filtered.length) {
        cont.innerHTML = `<p class="text-faint text-sm" style="padding:12px 16px">
          ${q ? `No tests match "<strong>${escapeHtml(q)}</strong>"` : 'No tests available'}
        </p>`;
        return;
      }

      // Group by category and sort both categories and tests alphabetically (A-Z)
      const groups = {};
      filtered.forEach(t => {
        const cat = t.category || 'General';
        if (!groups[cat]) groups[cat] = [];
        groups[cat].push(t);
      });

      const sortedEntries = Object.keys(groups)
        .sort((a, b) => a.localeCompare(b, 'en', { sensitivity: 'base' }))
        .map(cat => [cat, sortTestsAlpha(groups[cat])]);

      cont.innerHTML = sortedEntries.map(([cat, tests]) => `
        <div class="test-group-label" style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:var(--color-ink-faint);padding:10px 14px 4px;border-top:1px solid var(--color-border);user-select:none">${escapeHtml(cat)}</div>
        ${tests.map(t => `
          <div class="test-option ${selectedTests.has(String(t.id)) ? 'selected' : ''}" data-id="${t.id}" style="cursor:pointer;user-select:none">
            <span class="test-name">${escapeHtml(t.name)}</span>
            <span class="test-price">${formatCurrency(t.price)}</span>
          </div>
        `).join('')}
      `).join('');
    }

    cont.addEventListener('click', (e) => {
      const label = e.target.closest('.test-option');
      if (!label) return;
      const id = String(label.dataset.id);
      const test = allTests.find(t => String(t.id) === id);
      if (!test) return;

      if (selectedTests.has(id)) {
        selectedTests.delete(id);
        label.classList.remove('selected');
      } else {
        selectedTests.set(id, { name: test.name, price: Number(test.price) });
        label.classList.add('selected');
      }
      updateTotal();
      renderSelectedChips();
      triggerQRRefresh();
      notifyDraftChange();
    });

    // Wire search input without cloning to prevent focus loss during background revalidation
    if (searchInput) {
      if (!searchInput.dataset.listenerBound) {
        searchInput.addEventListener('input', e => {
          if (activeRender) {
            activeRender(e.target.value);
          }
        });
        searchInput.dataset.listenerBound = 'true';
      }
      activeRender = render;
      render(searchInput.value);
    } else {
      render();
    }
    return { render };
  }

  // ── Selected test chips ───────────────────────────────────────────────────
  function renderSelectedChips(chipContainerId = 'selected-tests-chips') {
    const el = document.getElementById(chipContainerId);
    if (!el) return;
    if (!selectedTests.size) {
      el.innerHTML = `<span class="text-faint text-xs">No tests selected</span>`;
      return;
    }
    el.innerHTML = [...selectedTests.entries()].map(([id, t]) => `
      <span class="chip">
        ${escapeHtml(t.name)}
        <span style="font-size:10px;color:var(--color-ink-muted);margin-left:2px">${formatCurrency(t.price)}</span>
        <button type="button" class="chip-remove" data-id="${id}" aria-label="Remove ${escapeHtml(t.name)}">×</button>
      </span>
    `).join('');

    el.querySelectorAll('.chip-remove').forEach(btn => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.id;
        selectedTests.delete(id);
        updateTotal();
        renderSelectedChips(chipContainerId);
        triggerQRRefresh();
        notifyDraftChange();
        // Deselect in picker
        const picker = document.querySelector(`#test-picker-container .test-option[data-id="${id}"]`);
        if (picker) {
          picker.classList.remove('selected');
        }
      });
    });
  }

  // ── Live total ────────────────────────────────────────────────────────────
  function updateTotal(totalElId = 'total-amount-display') {
    const el = document.getElementById(totalElId);
    const total = [...selectedTests.values()].reduce((s, t) => s + Number(t.price), 0);
    if (el) el.textContent = formatCurrency(total);
    const hidden = document.getElementById('total-amount-hidden');
    if (hidden) hidden.value = total;

    // Read discount to calculate net payable
    const discountInput = document.getElementById('discount-amount');
    let discount = 0;
    if (discountInput) {
      discount = parseFloat(discountInput.value) || 0;
      if (discount > total) {
        discount = total;
        discountInput.value = discount;
      }
    }
    const net = Math.max(0, total - discount);

    // Auto-adjust Amount Paid if it exceeds the net payable
    const amountInput = document.getElementById('amount-paid');
    if (amountInput) {
      let amount = parseFloat(amountInput.value) || 0;
      if (amount > net) {
        amountInput.value = net;
        // Trigger update to update visibility/QR code
        const modeSection = document.getElementById('payment-mode-section');
        const modeSelect  = document.getElementById('payment-mode');
        const qrSection   = document.getElementById('qr-code-section');
        if (modeSection) modeSection.style.display = net > 0 ? '' : 'none';
        if (qrSection) {
          const isQR = modeSelect && modeSelect.value === 'qr';
          qrSection.style.display = (net > 0 && isQR) ? '' : 'none';
        }
      }
    }
    return total;
  }

  const DRAFT_ID_KEY = 'akriti_patient_draft_id';
  const cfState = {
    sdkMode: null,
    sdk: null,
    upiQrComponent: null,
    mountedSessionId: null,
    currentAttempt: null,
    inFlightPromise: null,
    inFlightBillKey: null,
    pollTimer: null,
    pollIntervalMs: 3000,
    countdownTimer: null,
    isEditMode: false,
  };

  function getRegistrationDraftId() {
    let id = localStorage.getItem(DRAFT_ID_KEY);
    if (!id || id.length < 8) {
      id = 'draft_' + ((typeof crypto !== 'undefined' && crypto.randomUUID)
        ? crypto.randomUUID().replace(/-/g, '')
        : (Date.now().toString(36) + Math.random().toString(36).slice(2, 12)));
      localStorage.setItem(DRAFT_ID_KEY, id);
    }
    return id;
  }

  function setRegistrationDraftId(draftId) {
    if (draftId && String(draftId).trim().length >= 8) {
      localStorage.setItem(DRAFT_ID_KEY, String(draftId).trim());
    }
  }

  function resetRegistrationDraftId() {
    localStorage.removeItem(DRAFT_ID_KEY);
    stopPaymentTimers();
    unmountCashfreeQr();
    cfState.currentAttempt = null;
    cfState.mountedSessionId = null;
    cfState.inFlightPromise = null;
    cfState.inFlightBillKey = null;
    cfState.savedPatientDone = false;
    const qrEl = document.getElementById('qr-code-canvas');
    if (qrEl) qrEl.innerHTML = '';
    const cashBanner = document.getElementById('cash-upi-warning');
    if (cashBanner) cashBanner.style.display = 'none';
    const amountInput = document.getElementById('amount-paid');
    if (amountInput) amountInput.readOnly = false;
  }

  function stopPaymentTimers() {
    if (cfState.pollTimer) {
      clearTimeout(cfState.pollTimer);
      cfState.pollTimer = null;
    }
    if (cfState.countdownTimer) {
      clearInterval(cfState.countdownTimer);
      cfState.countdownTimer = null;
    }
  }

  function unmountCashfreeQr() {
    if (cfState.upiQrComponent) {
      try {
        if (typeof cfState.upiQrComponent.unmount === 'function') {
          cfState.upiQrComponent.unmount();
        } else if (typeof cfState.upiQrComponent.destroy === 'function') {
          cfState.upiQrComponent.destroy();
        }
      } catch (_) {}
      cfState.upiQrComponent = null;
    }
    cfState.mountedSessionId = null;
  }

  function computeBillSignature(amount) {
    const testIds = [...selectedTests.keys()].sort().join(',');
    const discountInput = document.getElementById('discount-amount');
    const discount = parseFloat(discountInput ? discountInput.value : 0) || 0;
    return `${testIds}|${discount.toFixed(2)}|${Number(amount || 0).toFixed(2)}`;
  }

  function getNetAndAmountState() {
    const total = [...selectedTests.values()].reduce((s, t) => s + Number(t.price), 0);
    const discountInput = document.getElementById('discount-amount');
    const amountInput = document.getElementById('amount-paid');
    let discount = discountInput ? (parseFloat(discountInput.value) || 0) : 0;
    if (discount > total) discount = total;
    const net = Math.max(0, total - discount);
    const amount = amountInput ? (parseFloat(amountInput.value) || 0) : 0;
    return { total, discount, net, amount };
  }

  function formatDisplayTime(isoStr) {
    if (!isoStr) return '';
    try {
      return new Date(isoStr).toLocaleString('en-IN', {
        day: '2-digit', month: 'short', year: 'numeric',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
      });
    } catch (_) {
      return String(isoStr);
    }
  }

  function renderCashConflictBanner() {
    const modeRow = document.getElementById('payment-mode-section')?.closest('.form-row');
    if (!modeRow || !modeRow.parentNode) return;
    let banner = document.getElementById('cash-upi-warning');
    const modeSelect = document.getElementById('payment-mode');
    const mode = modeSelect ? modeSelect.value : 'cash';
    const att = cfState.currentAttempt;

    const shouldShow = !cfState.isEditMode && mode === 'cash' && att && (
      att.status === 'SUCCESS' || att.status === 'PENDING' || att.status === 'CREATED'
    );

    if (!shouldShow) {
      if (banner) banner.style.display = 'none';
      return;
    }

    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'cash-upi-warning';
      banner.style.cssText = 'margin-top:12px;padding:12px 14px;border-radius:var(--radius-md);font-size:13px;';
      modeRow.parentNode.insertBefore(banner, document.getElementById('qr-code-section'));
    }
    banner.style.display = '';

    if (att.status === 'SUCCESS') {
      banner.style.background = 'rgba(16, 185, 129, 0.12)';
      banner.style.border = '1px solid rgba(16, 185, 129, 0.45)';
      banner.innerHTML = `
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;">
          <div>
            <strong style="color:#10b981;display:inline-flex;align-items:center;gap:5px;"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>UPI Payment Already Completed (${formatCurrency(att.amount)})</strong>
            <div class="text-xs text-muted" style="margin-top:2px;">Order ${escapeHtml(att.cashfree_order_id)} is already paid via UPI. Do not collect Cash again.</div>
          </div>
          <button type="button" id="btn-switch-verified-upi" class="btn btn-sm btn-primary">Use Verified UPI Payment</button>
        </div>
      `;
      document.getElementById('btn-switch-verified-upi')?.addEventListener('click', () => {
        if (modeSelect) {
          modeSelect.value = 'qr';
          modeSelect.dispatchEvent(new Event('change'));
        }
      });
    } else {
      banner.style.background = 'rgba(245, 158, 11, 0.12)';
      banner.style.border = '1px solid rgba(245, 158, 11, 0.45)';
      banner.innerHTML = `
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;">
          <div>
            <strong style="color:#d97706;">Active UPI QR Still Pending (${escapeHtml(att.cashfree_order_id)})</strong>
            <div class="text-xs text-muted" style="margin-top:2px;">If the patient already scanned the QR, check status before accepting Cash to avoid double payment.</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button type="button" id="btn-cash-check-upi" class="btn btn-sm btn-secondary">Check UPI Status</button>
            <button type="button" id="btn-cash-cancel-upi" class="btn btn-sm btn-ghost">Cancel Pending QR</button>
          </div>
        </div>
      `;
      document.getElementById('btn-cash-check-upi')?.addEventListener('click', () => checkPaymentStatusNow(true));
      document.getElementById('btn-cash-cancel-upi')?.addEventListener('click', cancelPendingAttemptFromUI);
    }
  }

  function renderSuccessCard(qrEl, att) {
    stopPaymentTimers();
    unmountCashfreeQr();
    const amountInput = document.getElementById('amount-paid');
    if (amountInput && att && att.amount != null && !cfState.isEditMode) {
      amountInput.value = Number(att.amount);
      amountInput.readOnly = true;
    }
    qrEl.innerHTML = `
      <div style="max-width:440px;margin:0 auto;padding:18px;border-radius:var(--radius-md);background:rgba(16,185,129,0.10);border:1.5px solid rgba(16,185,129,0.45);text-align:left;">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;">
          <span style="display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;border-radius:50%;background:#10b981;color:#fff;"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg></span>
          <div>
            <div style="font-size:15px;font-weight:700;color:#10b981;">Payment Successful</div>
            <div class="text-xs text-muted">Verified by Cashfree Payment Gateway</div>
          </div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12.5px;margin-top:8px;padding-top:10px;border-top:1px solid var(--color-border);">
          <div><span class="text-faint">Amount Paid</span><div style="font-weight:700;color:var(--color-ink);">${formatCurrency(att.amount)}</div></div>
          <div><span class="text-faint">Method</span><div style="font-weight:600;color:var(--color-ink);">UPI</div></div>
          <div><span class="text-faint">Order Reference</span><div style="font-family:var(--font-mono);font-size:11.5px;color:var(--color-ink);">${escapeHtml(att.cashfree_order_id)}</div></div>
          <div><span class="text-faint">Transaction ID</span><div style="font-family:var(--font-mono);font-size:11.5px;color:var(--color-ink);">${escapeHtml(att.cf_payment_id || 'Verified')}</div></div>
          ${att.bank_reference ? `<div><span class="text-faint">Bank / UTR Ref</span><div style="font-family:var(--font-mono);font-size:11.5px;color:var(--color-ink);">${escapeHtml(att.bank_reference)}</div></div>` : ''}
          <div><span class="text-faint">Timestamp</span><div style="font-size:11.5px;color:var(--color-ink);">${escapeHtml(formatDisplayTime(att.paid_at || att.last_verified_at))}</div></div>
        </div>
        <div class="text-xs" style="margin-top:12px;color:#10b981;font-weight:600;">Click "Save Patient" below to complete registration.</div>
      </div>
    `;
  }

  function renderTerminalOrErrorCard(qrEl, title, message, tone = 'warning', showCheckBtn = true, showRetryBtn = true) {
    stopPaymentTimers();
    unmountCashfreeQr();
    const borderCol = tone === 'error' ? 'rgba(239,68,68,0.45)' : 'rgba(245,158,11,0.45)';
    const bgCol = tone === 'error' ? 'rgba(239,68,68,0.10)' : 'rgba(245,158,11,0.10)';
    const textCol = tone === 'error' ? '#ef4444' : '#d97706';
    qrEl.innerHTML = `
      <div style="max-width:440px;margin:0 auto;padding:18px;border-radius:var(--radius-md);background:${bgCol};border:1.5px solid ${borderCol};text-align:center;">
        <div style="font-size:14px;font-weight:700;color:${textCol};margin-bottom:6px;">${escapeHtml(title)}</div>
        <p class="text-xs text-muted" style="margin:0 0 12px;">${escapeHtml(message)}</p>
        <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap;">
          ${showCheckBtn && cfState.currentAttempt ? '<button type="button" id="btn-cf-reconcile" class="btn btn-sm btn-secondary">Check Payment Status</button>' : ''}
          ${showRetryBtn ? '<button type="button" id="btn-cf-retry-qr" class="btn btn-sm btn-primary">Retry UPI QR</button>' : ''}
        </div>
      </div>
    `;
    document.getElementById('btn-cf-reconcile')?.addEventListener('click', () => checkPaymentStatusNow(true));
    document.getElementById('btn-cf-retry-qr')?.addEventListener('click', () => {
      cfState.mountedSessionId = null;
      _generateQR(true);
    });
  }

  function startCountdown(expiresAtIso) {
    if (cfState.countdownTimer) clearInterval(cfState.countdownTimer);
    const el = document.getElementById('cf-qr-expiry');
    if (!el || !expiresAtIso) return;
    const expiryMs = new Date(expiresAtIso).getTime();
    if (isNaN(expiryMs)) return;

    function tick() {
      const targetEl = document.getElementById('cf-qr-expiry');
      if (!targetEl) {
        clearInterval(cfState.countdownTimer);
        cfState.countdownTimer = null;
        return;
      }
      const remSec = Math.max(0, Math.floor((expiryMs - Date.now()) / 1000));
      const mm = String(Math.floor(remSec / 60)).padStart(2, '0');
      const ss = String(remSec % 60).padStart(2, '0');
      targetEl.textContent = remSec > 0 ? `Expires in ${mm}:${ss}` : 'Checking expiry status...';
      if (remSec === 0) {
        clearInterval(cfState.countdownTimer);
        cfState.countdownTimer = null;
        // Timer expiry NEVER marks failed on its own; query authoritative backend status!
        checkPaymentStatusNow(true);
      }
    }
    tick();
    cfState.countdownTimer = setInterval(tick, 1000);
  }

  function scheduleStatusPoll(delayMs = 3000) {
    if (cfState.pollTimer) clearTimeout(cfState.pollTimer);
    if (!cfState.currentAttempt) return;
    if (cfState.currentAttempt.status !== 'PENDING' && cfState.currentAttempt.status !== 'CREATED') return;

    cfState.pollTimer = setTimeout(async () => {
      cfState.pollTimer = null;
      await checkPaymentStatusNow(false);
      if (cfState.currentAttempt && (cfState.currentAttempt.status === 'PENDING' || cfState.currentAttempt.status === 'CREATED')) {
        cfState.pollIntervalMs = Math.min(8000, Math.round(cfState.pollIntervalMs * 1.25));
        scheduleStatusPoll(cfState.pollIntervalMs);
      }
    }, delayMs);
  }

  async function checkPaymentStatusNow(manual = false) {
    const att = cfState.currentAttempt;
    if (!att || !att.payment_attempt_id) return null;
    const statusBadge = document.getElementById('cf-qr-status-badge');
    if (manual && statusBadge) {
      statusBadge.textContent = 'Verifying payment...';
    }
    try {
      const url = manual
        ? `/api/payments/${att.payment_attempt_id}/reconcile`
        : `/api/payments/${att.payment_attempt_id}/status?reconcile=true`;
      const updated = manual
        ? await API.post(url, {}, { silent: true })
        : await API.get(url, { silent: true });
      if (updated) {
        cfState.currentAttempt = updated;
        renderCashConflictBanner();
        notifyDraftChange();
        const qrEl = document.getElementById('qr-code-canvas');
        if (updated.status === 'SUCCESS') {
          if (qrEl) renderSuccessCard(qrEl, updated);
          Toast.show('UPI payment confirmed!', 'success', 4000);
        } else if (updated.status === 'EXPIRED') {
          if (qrEl) renderTerminalOrErrorCard(qrEl, 'UPI QR Expired', `Order ${updated.cashfree_order_id} expired without confirmed payment.`, 'warning', true, true);
        } else if (updated.status === 'FAILED') {
          if (qrEl) renderTerminalOrErrorCard(qrEl, 'Payment Failed', updated.error_message || 'Gateway reported transaction failure.', 'error', true, true);
        } else if (updated.status === 'CANCELLED') {
          if (qrEl) renderTerminalOrErrorCard(qrEl, 'UPI Order Cancelled', `Order ${updated.cashfree_order_id} was cancelled.`, 'warning', false, true);
        } else if (updated.status === 'REQUIRES_REVIEW') {
          if (qrEl) renderTerminalOrErrorCard(qrEl, 'Payment Requires Verification', updated.reconciliation_note || 'Gateway returned an uncertain state. Please check status before retrying.', 'warning', true, false);
        } else if (statusBadge) {
          statusBadge.textContent = 'Waiting for UPI scan...';
        }
        return updated;
      }
    } catch (err) {
      if (manual) {
        Toast.show(err.message || 'Could not reach payment verification endpoint; keeping pending safely.', 'warning');
      }
    }
    return cfState.currentAttempt;
  }

  async function cancelPendingAttemptFromUI() {
    const att = cfState.currentAttempt;
    if (!att || !att.payment_attempt_id) return;
    try {
      const res = await API.post(`/api/payments/${att.payment_attempt_id}/cancel`, {
        reason: 'Staff cancelled pending UPI QR on Patient Add page',
      });
      cfState.currentAttempt = res;
      stopPaymentTimers();
      unmountCashfreeQr();
      renderCashConflictBanner();
      if (res.status === 'SUCCESS') {
        const qrEl = document.getElementById('qr-code-canvas');
        if (qrEl) renderSuccessCard(qrEl, res);
        Toast.show('Payment had already succeeded! Cannot cancel verified payment.', 'success', 5000);
      } else {
        Toast.show('Pending UPI QR cancelled cleanly.', 'info', 3000);
        const modeSelect = document.getElementById('payment-mode');
        if (modeSelect && modeSelect.value === 'qr') {
          const qrEl = document.getElementById('qr-code-canvas');
          if (qrEl) renderTerminalOrErrorCard(qrEl, 'UPI QR Cancelled', `Order ${res.cashfree_order_id} cancelled.`, 'warning', false, true);
        }
      }
    } catch (err) {
      Toast.show(err.message || 'Unable to cancel pending UPI QR', 'error');
    }
  }

  async function mountCashfreeUpiQrElement(qrEl, attempt) {
    const labName = (labSettingsCache && labSettingsCache.lab_name) || 'PATHLAB';
    qrEl.innerHTML = `
      <div style="margin-bottom:10px;">
        <div style="font-size:12px;color:var(--color-ink-faint);margin-bottom:2px;">Pay to: <strong>${escapeHtml(labName)}</strong></div>
        <div style="font-family:var(--font-display);font-size:28px;font-weight:700;color:var(--color-primary);">${formatCurrency(attempt.amount)}</div>
        <div style="font-size:11px;color:var(--color-ink-faint);font-family:var(--font-mono);">Order Ref: ${escapeHtml(attempt.cashfree_order_id)} · <span id="cf-qr-expiry">Active</span></div>
      </div>
      <div style="display:inline-block;padding:12px;background:#ffffff;border-radius:10px;border:2px solid var(--color-border);min-width:244px;min-height:244px;">
        <div id="cf-upi-qr-mount" style="width:220px;height:220px;margin:0 auto;display:flex;align-items:center;justify-content:center;"></div>
      </div>
      <div style="margin-top:10px;">
        <span id="cf-qr-status-badge" class="badge badge-info" style="font-size:11.5px;">Waiting for UPI scan...</span>
      </div>
      <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap;margin-top:12px;">
        <button type="button" id="btn-cf-check-status" class="btn btn-sm btn-secondary">Check Payment Status</button>
        <button type="button" id="btn-cf-cancel-qr" class="btn btn-sm btn-ghost">Cancel QR</button>
      </div>
    `;

    document.getElementById('btn-cf-check-status')?.addEventListener('click', () => checkPaymentStatusNow(true));
    document.getElementById('btn-cf-cancel-qr')?.addEventListener('click', cancelPendingAttemptFromUI);
    startCountdown(attempt.expires_at);

    if (typeof window.Cashfree !== 'function' && window.Shell && typeof window.Shell.ensureCashfreeSdk === 'function') {
      await window.Shell.ensureCashfreeSdk().catch(() => {});
    }
    if (typeof window.Cashfree !== 'function') {
      document.getElementById('cf-upi-qr-mount').innerHTML =
        '<p style="font-size:12px;color:#b91c1c;padding:12px;">Cashfree SDK failed to load. Check internet connection & CSP settings.</p>';
      return;
    }

    try {
      const mode = attempt.cashfree_env === 'production' ? 'production' : 'sandbox';
      if (!cfState.sdk || cfState.sdkMode !== mode) {
        cfState.sdk = window.Cashfree({ mode });
        cfState.sdkMode = mode;
      }
      unmountCashfreeQr();
      const upiQr = cfState.sdk.create('upiQr', { values: { size: '220px' } });
      cfState.upiQrComponent = upiQr;
      cfState.mountedSessionId = attempt.payment_session_id;

      upiQr.on('loaderror', (data) => {
        const msg = (data && data.error && data.error.message) ? data.error.message : 'Unable to load Cashfree UPI QR component.';
        const mountNode = document.getElementById('cf-upi-qr-mount');
        if (mountNode) {
          mountNode.innerHTML = `<p style="font-size:12px;color:#b91c1c;padding:10px;">${escapeHtml(msg)}</p>`;
        }
      });

      let payInvoked = false;
      const invokePay = () => {
        if (payInvoked) return;
        if (cfState.upiQrComponent !== upiQr || cfState.mountedSessionId !== attempt.payment_session_id) return;
        if (typeof upiQr.isReady === 'function' && !upiQr.isReady()) return;
        if (typeof upiQr.isComplete === 'function' && !upiQr.isComplete()) return;
        payInvoked = true;
        const badge = document.getElementById('cf-qr-status-badge');
        if (badge) badge.textContent = 'Generating live UPI QR...';

        cfState.sdk.pay({
          paymentMethod: upiQr,
          paymentSessionId: attempt.payment_session_id,
          redirect: 'if_required',
        }).then((result) => {
          if (result && result.error) {
            const b = document.getElementById('cf-qr-status-badge');
            if (b) b.textContent = result.error.message || 'QR initialization error';
            checkPaymentStatusNow(true);
          } else if (result && (result.paymentDetails || result.redirect)) {
            checkPaymentStatusNow(true);
          }
        }).catch((err) => {
          const b = document.getElementById('cf-qr-status-badge');
          if (b && err && err.error && err.error.message) {
            b.textContent = err.error.message;
          }
          checkPaymentStatusNow(false);
        });
      };

      upiQr.on('ready', () => {
        // Defer one microtask so Cashfree SDK updates internal complete/ready flags cleanly
        setTimeout(() => {
          const badge = document.getElementById('cf-qr-status-badge');
          if (badge) badge.textContent = 'Waiting for UPI scan...';
          invokePay();
        }, 0);
      });
      upiQr.on('complete', invokePay);
      upiQr.on('paymentrequested', () => {
        const badge = document.getElementById('cf-qr-status-badge');
        if (badge) badge.textContent = 'Waiting for UPI scan...';
      });

      upiQr.mount('#cf-upi-qr-mount');

      cfState.pollIntervalMs = 3000;
      scheduleStatusPoll(3000);
    } catch (err) {
      const mountNode = document.getElementById('cf-upi-qr-mount');
      if (mountNode) {
        mountNode.innerHTML = `<p style="font-size:12px;color:#b91c1c;padding:10px;">${escapeHtml(err.message || 'Failed to mount Cashfree UPI QR')}</p>`;
      }
    }
  }

  async function hydrateDraftPaymentState(editId = null) {
    cfState.isEditMode = Boolean(editId);
    if (editId) return;
    try {
      if (typeof OfflineQueue !== 'undefined') {
        const online = await OfflineQueue.isOnline();
        if (!online) return;
      }
      const draftId = getRegistrationDraftId();
      const state = await API.get(`/api/payments/draft/${encodeURIComponent(draftId)}/active?reconcile=true`, { silent: true });
      if (!state || !state.has_attempt) return;
      cfState.currentAttempt = state.successful_attempt || state.active_attempt || state.latest_attempt || null;
      const modeSelect = document.getElementById('payment-mode');
      const qrEl = document.getElementById('qr-code-canvas');
      const qrSection = document.getElementById('qr-code-section');
      if (state.successful_attempt && modeSelect) {
        modeSelect.value = 'qr';
        if (qrSection) qrSection.style.display = '';
        if (qrEl) renderSuccessCard(qrEl, state.successful_attempt);
      } else if (state.active_attempt && modeSelect && modeSelect.value === 'qr') {
        const { amount, total } = getNetAndAmountState();
        if (total > 0 && amount > 0 && qrEl) {
          if (qrSection) qrSection.style.display = '';
          await mountCashfreeUpiQrElement(qrEl, state.active_attempt);
        }
      }
      renderCashConflictBanner();
      if (state.successful_attempt || state.active_attempt) {
        notifyDraftChange();
      }
    } catch (_) {}
  }

  async function ensureUpiVerifiedBeforeSave() {
    const modeSelect = document.getElementById('payment-mode');
    const mode = modeSelect ? modeSelect.value : 'cash';
    const { amount } = getNetAndAmountState();
    if (amount <= 0 || mode !== 'qr' || cfState.isEditMode) return true;

    if (!cfState.currentAttempt) {
      await _generateQR(false);
    }
    if (cfState.currentAttempt && cfState.currentAttempt.status !== 'SUCCESS') {
      await checkPaymentStatusNow(true);
    }
    if (!cfState.currentAttempt || cfState.currentAttempt.status !== 'SUCCESS') {
      Toast.show('Waiting for Cashfree UPI payment confirmation. Ask the patient to scan the QR or click "Check Payment Status".', 'warning', 5000);
      return false;
    }
    return true;
  }

  function getPaymentSubmissionFields() {
    if (cfState.isEditMode) return {};
    const fields = { registration_draft_id: getRegistrationDraftId() };
    const modeSelect = document.getElementById('payment-mode');
    if (modeSelect && modeSelect.value === 'qr' && cfState.currentAttempt && cfState.currentAttempt.status === 'SUCCESS') {
      fields.payment_attempt_id = cfState.currentAttempt.payment_attempt_id;
    }
    return fields;
  }

  // ── Payment mode toggle ───────────────────────────────────────────────────
  function initPaymentMode(editId = null) {
    cfState.isEditMode = Boolean(editId);
    const amountInput = document.getElementById('amount-paid');
    const discountInput = document.getElementById('discount-amount');
    const modeSection = document.getElementById('payment-mode-section');
    const modeSelect  = document.getElementById('payment-mode');
    const qrSection   = document.getElementById('qr-code-section');
    if (!amountInput) return;

    function update() {
      const { total, discount, net, amount: rawAmt } = getNetAndAmountState();
      if (discountInput && parseFloat(discountInput.value) > total) {
        discountInput.value = discount;
      }
      let amount = rawAmt;
      if (amount > net) {
        amount = net;
        amountInput.value = net;
      }
      if (modeSection) modeSection.style.display = amount > 0 ? '' : 'none';
      const isQR = modeSelect && modeSelect.value === 'qr';
      if (qrSection) {
        qrSection.style.display = (amount > 0 && isQR) ? '' : 'none';
      }
      if (!isQR) {
        stopPaymentTimers();
        unmountCashfreeQr();
      }
      renderCashConflictBanner();
      triggerQRRefresh();
    }

    amountInput.addEventListener('input', update);
    if (discountInput) discountInput.addEventListener('input', update);
    if (modeSelect) modeSelect.addEventListener('change', update);
    update();
    if (!editId) {
      hydrateDraftPaymentState(editId);
    }
  }

  // ── Cashfree Dynamic UPI QR Generation & Reuse ────────────────────────────
  function triggerQRRefresh() {
    if (qrDebounce) clearTimeout(qrDebounce);
    qrDebounce = setTimeout(() => _generateQR(false), 380);
  }

  async function _generateQR(forceRefresh = false) {
    const modeSelect = document.getElementById('payment-mode');
    const qrEl = document.getElementById('qr-code-canvas');
    const qrSection = document.getElementById('qr-code-section');
    if (!qrEl) return;

    const mode = modeSelect ? modeSelect.value : '';
    const { total, discount, net, amount } = getNetAndAmountState();

    if (mode !== 'qr' || amount <= 0 || cfState.isEditMode) {
      stopPaymentTimers();
      unmountCashfreeQr();
      if (qrSection) qrSection.style.display = 'none';
      renderCashConflictBanner();
      return;
    }

    if (qrSection) qrSection.style.display = '';

    // 1. Existing verified SUCCESS payment on this draft — never create another payable QR
    if (cfState.currentAttempt && cfState.currentAttempt.status === 'SUCCESS') {
      renderSuccessCard(qrEl, cfState.currentAttempt);
      return;
    }

    // Wait until tests are selected and amount meets lab 20% floor
    if (!selectedTests.size || total <= 0) {
      renderTerminalOrErrorCard(qrEl, 'Select Tests First', 'Select at least one test before generating the Cashfree UPI QR.', 'warning', false, false);
      return;
    }
    const minRequired = 0.20 * net;
    if (net > 0 && amount < minRequired) {
      qrEl.innerHTML = `<p class="text-xs text-muted" style="margin:8px 0;">Enter at least 20% of net payable (${formatCurrency(minRequired)}) to generate UPI QR.</p>`;
      return;
    }

    if (typeof OfflineQueue !== 'undefined') {
      const online = await OfflineQueue.isOnline().catch(() => true);
      if (!online) {
        renderTerminalOrErrorCard(qrEl, 'Offline Mode', 'Cashfree UPI QR requires an active internet connection. Switch to Cash or reconnect to continue.', 'warning', false, true);
        return;
      }
    }

    // Fetch lab name once from Shell cache (avoids redundant /settings/lab requests)
    if (!labSettingsCache) {
      try {
        labSettingsCache = (
          window.Shell && typeof window.Shell.getLabSettings === 'function'
            ? await window.Shell.getLabSettings()
            : await API.get('/api/v1/settings/lab', { silent: true })
        ) || {};
      } catch {
        labSettingsCache = {};
      }
    }

    const billSig = computeBillSignature(amount);
    const activeAtt = cfState.currentAttempt;
    const isSamePendingUnexpired = (
      !forceRefresh &&
      activeAtt &&
      (activeAtt.status === 'PENDING' || activeAtt.status === 'CREATED') &&
      Number(activeAtt.amount).toFixed(2) === Number(amount).toFixed(2) &&
      (!activeAtt.expires_at || new Date(activeAtt.expires_at).getTime() > Date.now() + 5000)
    );

    if (isSamePendingUnexpired) {
      // Reuse existing pending session without calling backend create-order again
      if (cfState.mountedSessionId !== activeAtt.payment_session_id || !document.getElementById('cf-upi-qr-mount')) {
        await mountCashfreeUpiQrElement(qrEl, activeAtt);
      }
      return;
    }

    if (cfState.inFlightPromise && cfState.inFlightBillKey === billSig) {
      return cfState.inFlightPromise;
    }

    qrEl.innerHTML = `
      <div style="padding:26px 12px;text-align:center;">
        <span class="btn-loading-spinner" style="display:inline-block;margin-bottom:8px;"></span>
        <div class="text-xs text-muted">Loading Cashfree Dynamic UPI QR...</div>
      </div>`;

    const draftId = getRegistrationDraftId();
    cfState.savedPatientDone = false;
    const mobileVal = (document.getElementById('patient-mobile')?.value || '').trim();
    const orderReq = {
      registration_draft_id: draftId,
      test_ids: [...selectedTests.keys()],
      discount_amount: Number(discount.toFixed(2)),
      amount_paid: Number(amount.toFixed(2)),
      customer_phone: /^[6-9]\d{9}$/.test(mobileVal) ? mobileVal : null,
      force_new_if_amount_changed: true,
    };

    cfState.inFlightBillKey = billSig;
    const reqIdemKey = `cf-${draftId}-${billSig.replace(/[^a-zA-Z0-9_-]/g, '').slice(-24)}`;
    cfState.inFlightPromise = API.post('/api/payments/cashfree/order', orderReq, {
      idempotencyKey: reqIdemKey,
      silent: true,
    }).then(async (attempt) => {
      cfState.currentAttempt = attempt;
      renderCashConflictBanner();
      notifyDraftChange();
      if (attempt.status === 'SUCCESS') {
        renderSuccessCard(qrEl, attempt);
      } else {
        await mountCashfreeUpiQrElement(qrEl, attempt);
      }
      return attempt;
    }).catch((err) => {
      renderTerminalOrErrorCard(
        qrEl,
        'UPI QR Unavailable',
        err.message || 'Failed to initialize Cashfree UPI QR.',
        'error',
        Boolean(cfState.currentAttempt),
        true
      );
      return null;
    }).finally(() => {
      cfState.inFlightPromise = null;
      cfState.inFlightBillKey = null;
    });

    return cfState.inFlightPromise;
  }

  // ── Returning patient lookup ───────────────────────────────────────────────
  function initReturningPatientLookup() {
    const mobileInput  = document.getElementById('patient-mobile');
    const suggestionEl = document.getElementById('returning-patient-suggestion');
    if (!mobileInput) return;

    mobileInput.addEventListener('input', e => {
      const val = e.target.value.replace(/\D/g, '');
      if (lookupDebounce) clearTimeout(lookupDebounce);
      if (val.length < 10) {
        if (suggestionEl) suggestionEl.style.display = 'none';
        return;
      }
      lookupDebounce = setTimeout(async () => {
        try {
          if (typeof OfflineQueue !== 'undefined') {
            const online = await OfflineQueue.isOnline();
            if (!online) {
              if (suggestionEl) suggestionEl.style.display = 'none';
              return;
            }
          }
          const res = await API.get(`/api/v1/patients/search?mobile=${val}`, { silent: true });
          if (res && res.length > 0 && suggestionEl) {
            const p = res[0];
            suggestionEl.style.display = '';
            suggestionEl.innerHTML = `
              <div class="suggestion-card">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M20 21v-2a4 4 0 00-4-4H8a4 4 0 00-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
                Returning patient: <strong>${escapeHtml(p.name)}</strong> · Age ${p.age} · Dr. ${escapeHtml(p.doctor_name || 'Self')}
                <button type="button" id="autofill-btn" class="btn btn-sm btn-secondary" style="margin-left:8px">Autofill</button>
              </div>
            `;
            document.getElementById('autofill-btn')?.addEventListener('click', () => {
              const nameEl = document.getElementById('patient-name');
              const ageEl  = document.getElementById('patient-age');
              const genderEl = document.getElementById('patient-gender');
              const doctorEl = document.getElementById('patient-doctor');
              if (nameEl)   nameEl.value   = p.name;
              if (ageEl)    ageEl.value    = p.age;
              if (genderEl) genderEl.value = p.gender || '';
              if (doctorEl) doctorEl.value = p.doctor_id || '';
              suggestionEl.style.display = 'none';
              Toast.show('Patient details prefilled', 'info', 2000);
            });
          } else if (suggestionEl) {
            suggestionEl.style.display = 'none';
          }
        } catch {
          if (suggestionEl) suggestionEl.style.display = 'none';
        }
      }, 500);
    });
  }

  // ── Load doctors from API ──────────────────────────────────────────────────
  let allDoctors = [];
  async function loadDoctors() {
    try {
      const res = await API.get('/api/v1/doctors?page_size=1000', { silent: true });
      allDoctors = res.items || res || [];
      return allDoctors;
    } catch {
      return [];
    }
  }

  function renderDoctorDropdown(selectId) {
    const listEl = document.getElementById('doctor-dropdown-list');
    const selectEl = document.getElementById(selectId);
    
    if (listEl) {
      function renderItems(filter = '') {
        const q = filter.toLowerCase().trim();
        const filtered = allDoctors.filter(d => !q || d.name.toLowerCase().includes(q) || (d.clinic_name && d.clinic_name.toLowerCase().includes(q)));
        const currentVal = document.getElementById('patient-doctor')?.value || '';
        
        let html = `<div class="custom-dropdown-item ${!currentVal ? 'selected' : ''}" data-value="" data-name="SELF / Direct Walk-in">SELF / Direct Walk-in</div>`;
        html += filtered.map(d => {
          const isSel = String(currentVal) === String(d.id);
          return `<div class="custom-dropdown-item ${isSel ? 'selected' : ''}" data-value="${d.id}" data-name="${escapeHtml(d.name)}">${escapeHtml(d.name)}${d.clinic_name ? ` <span style="font-size:11px;opacity:0.7">(${escapeHtml(d.clinic_name)})</span>` : ''}</div>`;
        }).join('');
        listEl.innerHTML = html;

        listEl.querySelectorAll('.custom-dropdown-item').forEach(item => {
          item.addEventListener('click', (e) => {
            e.stopPropagation();
            const val = item.dataset.value;
            const name = item.dataset.name || item.textContent;
            setDoctor(val, name);
            
            const menu = document.getElementById('doctor-dropdown-menu');
            if (menu) menu.style.display = 'none';
            const trigger = document.getElementById('doctor-dropdown-trigger');
            if (trigger) trigger.classList.remove('open');
          });
        });
      }
      
      renderItems('');
      const searchInput = document.getElementById('doctor-search-input');
      if (searchInput && !searchInput.dataset.bound) {
        searchInput.dataset.bound = 'true';
        searchInput.addEventListener('input', e => renderItems(e.target.value));
      }
      
      const trigger = document.getElementById('doctor-dropdown-trigger');
      const menu = document.getElementById('doctor-dropdown-menu');
      if (trigger && menu && !trigger.dataset.bound) {
        trigger.dataset.bound = 'true';
        trigger.addEventListener('click', (e) => {
          e.stopPropagation();
          const isOpen = menu.style.display === 'block';
          menu.style.display = isOpen ? 'none' : 'block';
          trigger.classList.toggle('open', !isOpen);
          if (!isOpen && searchInput) {
            searchInput.value = '';
            renderItems('');
            setTimeout(() => searchInput.focus(), 50);
          }
        });
        document.addEventListener('click', (e) => {
          if (!trigger.contains(e.target) && !menu.contains(e.target)) {
            menu.style.display = 'none';
            trigger.classList.remove('open');
          }
        });
      }
    }

    if (selectEl && selectEl.tagName === 'SELECT') {
      selectEl.innerHTML = `
        <option value="">SELF</option>
        ${allDoctors.map(d => `<option value="${d.id}">${escapeHtml(d.name)}</option>`).join('')}
      `;
    }
  }

  function setDoctor(val, nameStr = null) {
    const hidden = document.getElementById('patient-doctor');
    const text = document.getElementById('doctor-selected-text');
    if (hidden) hidden.value = val || '';
    if (text) {
      if (nameStr) {
        text.textContent = nameStr;
      } else {
        const doc = allDoctors.find(d => String(d.id) === String(val));
        text.textContent = doc ? doc.name : 'SELF / Direct Walk-in';
      }
    }
    const listEl = document.getElementById('doctor-dropdown-list');
    if (listEl) {
      listEl.querySelectorAll('.custom-dropdown-item').forEach(i => {
        i.classList.toggle('selected', String(i.dataset.value) === String(val || ''));
      });
    }
    notifyDraftChange();
  }

  // ── Custom Gender Selector ─────────────────────────────────────────────
  function initGenderSelector() {
    const container = document.getElementById('gender-segmented-control');
    const hidden = document.getElementById('patient-gender');
    if (!container || !hidden) return;

    container.querySelectorAll('.gender-btn').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        setGender(btn.dataset.value);
      });
    });

    const currentVal = hidden.value || 'male';
    setGender(currentVal);
  }

  function setGender(val) {
    const container = document.getElementById('gender-segmented-control');
    const hidden = document.getElementById('patient-gender');
    if (hidden) hidden.value = val;
    if (container) {
      container.querySelectorAll('.gender-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.value === val);
      });
    }
    notifyDraftChange();
  }

  // ── Collect form data ─────────────────────────────────────────────────────
  function getFormData(extra = {}) {
    const v = id => { const el = document.getElementById(id); return el ? el.value : ''; };
    const docId = v('patient-doctor');
    return {
      name:          v('patient-name').trim(),
      mobile:        v('patient-mobile').trim(),
      age:           parseInt(v('patient-age')),
      gender:        v('patient-gender'),
      doctor_id:     docId ? docId : null,
      sample_date:   v('patient-sample-date'),
      amount_paid:   parseFloat(v('amount-paid')) || 0,
      payment_mode:  v('payment-mode') || 'cash',
      test_ids:      [...selectedTests.keys()],
      total_amount:  [...selectedTests.values()].reduce((s, t) => s + Number(t.price), 0),
      discount_amount: parseFloat(v('discount-amount')) || 0,
      registration_draft_id: getRegistrationDraftId(),
      payment_attempt_id: (cfState.currentAttempt && cfState.currentAttempt.status === 'SUCCESS')
        ? cfState.currentAttempt.payment_attempt_id
        : null,
      ...extra,
    };
  }

  function getSelectedTestIds() { return [...selectedTests.keys()]; }

  function setSelectedTests(tests) {
    selectedTests.clear();
    tests.forEach(t => selectedTests.set(String(t.test_id || t.id), { name: t.name, price: Number(t.price ?? t.price_at_booking ?? 0) }));
  }

  // ── Popular Test Chips ──────────────────────────────────────────────────
  function renderPopularChips(containerId) {
    const container = document.getElementById(containerId);
    if (!container || !allTests.length) return;
    
    // Pick first 8 active tests or popular ones
    const popular = allTests.slice(0, 8);
    container.innerHTML = popular.map(t => {
      const isSelected = selectedTests.has(String(t.id));
      const chipIcon = isSelected
        ? '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>'
        : '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px" aria-hidden="true"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>';
      return `<div class="popular-chip ${isSelected ? 'selected' : ''}" data-id="${t.id}">${chipIcon}${escapeHtml(t.name)} (₹${t.price})</div>`;
    }).join('');

    container.querySelectorAll('.popular-chip').forEach(chip => {
      chip.addEventListener('click', () => {
        const id = String(chip.dataset.id);
        const test = allTests.find(t => String(t.id) === id);
        if (!test) return;

        if (selectedTests.has(id)) {
          selectedTests.delete(id);
        } else {
          selectedTests.set(id, { name: test.name, price: Number(test.price) });
        }
        updateTotal();
        renderSelectedChips();
        renderTestPicker('test-picker-container', 'test-search-input');
        renderPopularChips(containerId);
        triggerQRRefresh();
        notifyDraftChange();
      });
    });
  }

  function clearForm() {
    selectedTests.clear();
    resetRegistrationDraftId();
    cfState.savedPatientDone = true;
  }

  function hasUnsavedPaidAttempt() {
    return Boolean(
      !cfState.savedPatientDone &&
      cfState.currentAttempt &&
      cfState.currentAttempt.status === 'SUCCESS' &&
      cfState.currentAttempt.payment_attempt_id
    );
  }

  function getVerifiedPaymentAmount() {
    if (cfState.currentAttempt && cfState.currentAttempt.status === 'SUCCESS' && cfState.currentAttempt.amount != null) {
      return Number(cfState.currentAttempt.amount);
    }
    return null;
  }

  function markSaved() {
    cfState.savedPatientDone = true;
  }

  function getActiveAttemptSummary() {
    return cfState.currentAttempt || null;
  }

  function hasPendingAttempt() {
    return Boolean(
      !cfState.savedPatientDone &&
      cfState.currentAttempt &&
      (cfState.currentAttempt.status === 'PENDING' || cfState.currentAttempt.status === 'CREATED')
    );
  }

  async function renderPaidRecoveryBanner({ hostId = 'paid-recovery-banner-host', role = 'admin', onLoadDraft, onRetrySuccess } = {}) {
    const host = document.getElementById(hostId);
    if (!host) return [];
    const failedUrl = role === 'admin' ? '/admin/failed-patients' : '/staff/failed-patients';
    const items = [];
    const seenKeys = new Set();

    try {
      const res = await API.get('/api/v1/offline-patients/recoverable-paid?reconcile=true', { silent: true });
      for (const it of (res && res.items) || []) {
        const k = it.payment_attempt_id || it.recover_id || it.cashfree_order_id;
        if (k && !seenKeys.has(k)) {
          seenKeys.add(k);
          items.push(it);
        }
      }
    } catch (_) {}

    try {
      if (typeof OfflineQueue !== 'undefined') {
        const localAll = await OfflineQueue.getAll(true);
        for (const loc of localAll || []) {
          const p = loc.payload || {};
          if (!p.payment_attempt_id && p.payment_mode !== 'qr') continue;
          const k = p.payment_attempt_id || loc.tempRefId || `local-${loc.id}`;
          if (seenKeys.has(k)) continue;
          seenKeys.add(k);
          items.push({
            source: 'local_offline_queue',
            recover_id: `local-${loc.id}`,
            local_id: loc.id,
            temp_ref_id: loc.tempRefId || p.temp_ref_id || 'LOCAL-QUEUE',
            is_local: true,
            payment_attempt_id: p.payment_attempt_id || null,
            registration_draft_id: p.registration_draft_id || null,
            cashfree_order_id: p.temp_ref_id || 'Offline Queue',
            paid_amount: Number(p.amount_paid || 0),
            patient_name: p.name || 'Paid Patient (Offline Queue)',
            mobile: p.mobile || '',
            failure_reason: loc.failureReason || p.failure_reason || 'Saved locally while network was offline after online payment.',
            patient_data: p,
          });
        }
      }
    } catch (_) {}

    if (!items.length) {
      host.innerHTML = '';
      host.style.display = 'none';
      return [];
    }

    host.style.display = '';
    host.innerHTML = items.map((item, idx) => {
      const p = item.patient_data || {};
      const canQuickRetry = Boolean(
        p.name &&
        !/^Paid Patient \(/i.test(String(p.name)) &&
        /^[6-9]\d{9}$/.test(String(p.mobile || '')) &&
        p.age != null && Number(p.age) >= 0 &&
        p.gender &&
        Array.isArray(p.test_ids) && p.test_ids.length > 0
      );
      const amtFmt = typeof formatCurrency === 'function'
        ? formatCurrency(item.paid_amount || p.amount_paid || 0)
        : `₹${Number(item.paid_amount || p.amount_paid || 0).toFixed(2)}`;
      return `
        <div class="card paid-recovery-card" data-rec-idx="${idx}" style="margin-bottom:14px;padding:14px 16px;border-radius:var(--radius-lg);border:1.5px solid rgba(245,158,11,0.55);background:rgba(245,158,11,0.08);">
          <div style="display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:12px;">
            <div style="min-width:0;flex:1 1 260px;">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px;">
                <span class="badge badge-success" style="font-size:11px;">Payment Succeeded (${escapeHtml(amtFmt)})</span>
                <span class="badge badge-warning" style="font-size:11px;">Patient Save Failed / Interrupted</span>
                ${item.temp_ref_id ? `<span style="font-family:var(--font-mono);font-size:11px;color:var(--color-ink-faint);">${escapeHtml(item.temp_ref_id)}</span>` : ''}
              </div>
              <div style="font-weight:700;font-size:14px;color:var(--color-ink);margin-top:2px;">
                ${escapeHtml(item.patient_name || 'Paid Online Patient')}
                ${item.mobile ? `<span style="font-weight:500;font-size:12.5px;color:var(--color-ink-muted);margin-left:6px;">${escapeHtml(item.mobile)}</span>` : ''}
              </div>
              <div style="font-size:12px;color:var(--color-ink-muted);margin-top:3px;line-height:1.45;">
                ${escapeHtml(item.failure_reason || 'Online payment succeeded, but patient registration did not complete.')}
                ${item.cashfree_order_id ? ` · Order: <span style="font-family:var(--font-mono);">${escapeHtml(item.cashfree_order_id)}</span>` : ''}
              </div>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
              ${canQuickRetry ? `<button type="button" class="btn btn-sm btn-primary" data-rec-action="retry-now" data-rec-idx="${idx}">Retry & Save Now</button>` : ''}
              <button type="button" class="btn btn-sm ${canQuickRetry ? 'btn-secondary' : 'btn-primary'}" data-rec-action="load-form" data-rec-idx="${idx}">Load in Form</button>
              <a href="${failedUrl}" class="btn btn-sm btn-ghost">Failed List</a>
            </div>
          </div>
        </div>
      `;
    }).join('');

    host.querySelectorAll('[data-rec-action="load-form"]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.getAttribute('data-rec-idx'));
        const item = items[idx];
        if (!item) return;
        const p = item.patient_data || {};
        let ownerId = null;
        try {
          ownerId = JSON.parse(localStorage.getItem('akriti_current_user') || 'null')?.id || null;
        } catch (_) {}
        const draftObj = {
          owner_id: ownerId || undefined,
          recover_id: item.recover_id || undefined,
          temp_ref_id: item.temp_ref_id || undefined,
          is_local: Boolean(item.is_local),
          failure_reason: item.failure_reason || undefined,
          name: (p.name && !/^Paid Patient \(/i.test(String(p.name))) ? p.name : '',
          mobile: p.mobile || '',
          age: p.age || '',
          gender: p.gender || 'male',
          doctor_id: p.doctor_id || null,
          sample_date: p.sample_date || new Date().toISOString().split('T')[0],
          test_ids: p.test_ids || [],
          total_amount: p.total_amount || 0,
          discount_amount: p.discount_amount || 0,
          amount_paid: item.paid_amount != null ? item.paid_amount : (p.amount_paid || 0),
          payment_mode: 'qr',
          registration_draft_id: item.registration_draft_id || p.registration_draft_id || null,
          payment_attempt_id: item.payment_attempt_id || p.payment_attempt_id || null,
          current_step: (p.name && /^[6-9]\d{9}$/.test(String(p.mobile || '')) && Array.isArray(p.test_ids) && p.test_ids.length) ? 3 : 1,
        };
        localStorage.setItem('akriti_patient_draft', JSON.stringify(draftObj));
        if (typeof onLoadDraft === 'function') {
          onLoadDraft(draftObj, item);
        }
      });
    });

    host.querySelectorAll('[data-rec-action="retry-now"]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const idx = Number(btn.getAttribute('data-rec-idx'));
        const item = items[idx];
        if (!item) return;
        const origHtml = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = '<span class="btn-loading-spinner"></span> Saving...';
        try {
          const p = item.patient_data || {};
          const promptBannerForceSave = async (mobile, existing = {}) => {
            if (typeof window.Modal === 'undefined' || !window.Modal.confirm) return { confirmed: false, reason: '' };
            const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
            const dt = existing.created_at ? (typeof formatDateTime === 'function' ? formatDateTime(existing.created_at) : new Date(existing.created_at).toLocaleString()) : '';
            const content = `
              <div style="margin-bottom:16px;font-size:14px;color:var(--color-ink-muted)">
                A patient with the mobile number <strong>${esc(mobile)}</strong> was already registered recently.
              </div>
              <div style="background:var(--color-bg-alt);border:1px solid var(--color-border);border-radius:var(--radius-md);padding:12px;margin-bottom:16px;">
                <div style="font-size:12px;font-weight:600;color:var(--color-ink-muted);margin-bottom:4px;text-transform:uppercase;letter-spacing:0.05em">Existing Patient Match:</div>
                <div style="font-weight:700;color:var(--color-ink)">${esc(existing.name || 'Existing Patient')}</div>
                ${dt ? `<div style="font-size:12px;color:var(--color-ink-faint);margin-top:2px">Registered: ${esc(dt)}</div>` : ''}
              </div>
              <div class="form-field" style="margin-bottom:4px">
                <label class="form-label" for="banner-dup-override-reason" style="font-size:13px">Reason for Force Save <span class="required">*</span></label>
                <input type="text" class="form-input" id="banner-dup-override-reason" placeholder="e.g. Family member sharing same mobile (min 5 chars)" maxlength="200" autocomplete="off">
              </div>
            `;
            let overrideReason = '';
            const confirmPromise = window.Modal.confirm('Duplicate Detected', content, {
              confirmText: 'Keep Both (Force Save)',
              cancelText: 'Cancel Save',
              danger: true,
              allowHtml: true,
            });
            setTimeout(() => {
              const reasonInput = document.getElementById('banner-dup-override-reason');
              const okBtn = document.getElementById('_confirm-ok');
              if (okBtn) okBtn.disabled = true;
              if (reasonInput) {
                reasonInput.focus();
                reasonInput.addEventListener('input', () => {
                  overrideReason = reasonInput.value.trim();
                  if (okBtn) okBtn.disabled = overrideReason.length < 5;
                });
              }
            }, 0);
            const confirmed = await confirmPromise;
            return { confirmed, reason: overrideReason };
          };

          let savedCode = '';
          if (!item.is_local && item.recover_id) {
            const retryPayload = {
              ...p,
              payment_mode: 'qr',
              payment_attempt_id: item.payment_attempt_id || p.payment_attempt_id,
              registration_draft_id: item.registration_draft_id || p.registration_draft_id,
            };
            let res = await API.post(`/api/v1/offline-patients/${encodeURIComponent(item.recover_id)}/retry`, {
              patient_data: retryPayload,
            });
            if (res.status === 'CONFLICT' || res.code === 'DUPLICATE_PATIENT') {
              const decision = await promptBannerForceSave(retryPayload.mobile, res.existing_patient || {});
              if (!decision.confirmed) {
                btn.disabled = false;
                btn.innerHTML = origHtml;
                Toast.show('Save cancelled — failed registration remains preserved.', 'warning', 4000);
                return;
              }
              res = await API.post(`/api/v1/offline-patients/${encodeURIComponent(item.recover_id)}/retry`, {
                patient_data: {
                  ...retryPayload,
                  force_duplicate: true,
                  duplicate_override_reason: decision.reason,
                },
                force_duplicate: true,
                duplicate_override_reason: decision.reason,
              });
            }
            if (res.status !== 'SUCCESS') {
              throw new Error(res.failure_reason || 'Retry failed');
            }
            savedCode = res.patient_code || '';
          } else {
            const directPayload = {
              name: p.name,
              mobile: p.mobile,
              age: p.age,
              gender: p.gender,
              doctor_id: p.doctor_id || null,
              sample_date: p.sample_date || new Date().toISOString().split('T')[0],
              test_ids: p.test_ids || [],
              discount_amount: Number(p.discount_amount || 0),
              amount_paid: Number(item.paid_amount != null ? item.paid_amount : (p.amount_paid || 0)),
              payment_mode: 'qr',
              registration_draft_id: item.registration_draft_id || p.registration_draft_id,
              payment_attempt_id: item.payment_attempt_id || p.payment_attempt_id,
            };
            let res;
            try {
              res = await API.post('/api/v1/patients', directPayload, { idempotencyKey: `retry-paid-${item.payment_attempt_id || Date.now()}`, silent: true });
            } catch (directErr) {
              const d = directErr.data?.detail || directErr.data?.error?.details;
              if (directErr.status === 409 && (d?.code === 'DUPLICATE_PATIENT' || d?.existing_patient)) {
                const decision = await promptBannerForceSave(directPayload.mobile, d.existing_patient || {});
                if (!decision.confirmed) {
                  btn.disabled = false;
                  btn.innerHTML = origHtml;
                  Toast.show('Save cancelled — failed registration remains preserved.', 'warning', 4000);
                  return;
                }
                res = await API.post('/api/v1/patients', {
                  ...directPayload,
                  force_duplicate: true,
                  duplicate_override_reason: decision.reason,
                }, { idempotencyKey: `retry-paid-force-${item.payment_attempt_id || Date.now()}`, silent: true });
              } else {
                throw directErr;
              }
            }
            savedCode = res.patient_code || '';
            if (item.is_local && item.local_id != null && typeof OfflineQueue !== 'undefined') {
              try { await OfflineQueue.remove(item.local_id); } catch (_) {}
            }
          }
          const currentDraftRaw = localStorage.getItem('akriti_patient_draft');
          if (currentDraftRaw) {
            try {
              const cur = JSON.parse(currentDraftRaw);
              if (cur && (cur.registration_draft_id === item.registration_draft_id || cur.payment_attempt_id === item.payment_attempt_id)) {
                localStorage.removeItem('akriti_patient_draft');
              }
            } catch (_) {}
          }
          Toast.show(`Patient recovered & registered${savedCode ? ` — ${savedCode}` : ''}`, 'success', 5000);
          if (typeof onRetrySuccess === 'function') {
            onRetrySuccess(savedCode, item);
          } else {
            await renderPaidRecoveryBanner({ hostId, role, onLoadDraft, onRetrySuccess });
          }
        } catch (err) {
          btn.disabled = false;
          btn.innerHTML = origHtml;
          Toast.show(err.message || 'Could not save patient directly — click "Load in Form" to fix details.', 'warning', 6000);
        }
      });
    });

    return items;
  }

  return {
    loadTests,
    revalidateTests,
    loadDoctors,
    renderDoctorDropdown,
    setDoctor,
    renderTestPicker,
    renderPopularChips,
    renderSelectedChips,
    initGenderSelector,
    setGender,
    updateTotal,
    initPaymentMode,
    initReturningPatientLookup,
    triggerQRRefresh,
    hydrateDraftPaymentState,
    ensureUpiVerifiedBeforeSave,
    getPaymentSubmissionFields,
    setRegistrationDraftId,
    resetRegistrationDraftId,
    getVerifiedPaymentAmount,
    getActiveAttemptSummary,
    hasPendingAttempt,
    checkPaymentStatusNow,
    setDraftChangeHandler,
    renderPaidRecoveryBanner,
    getFormData,
    getSelectedTestIds,
    setSelectedTests,
    hasUnsavedPaidAttempt,
    markSaved,
    clearForm,
  };
})();

window.PatientForm = PatientForm;
