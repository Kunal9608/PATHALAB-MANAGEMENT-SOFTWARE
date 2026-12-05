/**
 * Reusable Cashfree Dynamic UPI QR & Guarded Cash Collector for Patient Dues
 * Used across admin/patients.html & staff/patients.html (Pending Dues modal + Upload Report modal).
 * Never generates local upi://pay URIs; always creates/reuses server-side Cashfree orders and
 * mounts Cashfree's official `upiQr` Web Element SDK component with `redirect: "if_required"`.
 */
(function (global) {
  'use strict';

  function esc(val) {
    if (typeof global.escapeHtml === 'function') return global.escapeHtml(val);
    return String(val ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmtINR(val) {
    if (typeof global.formatCurrency === 'function') return global.formatCurrency(val);
    const num = Number(val || 0);
    return '₹' + num.toLocaleString('en-IN', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
  }

  class CashfreeDueCollector {
    /**
     * @param {Object} opts
     * @param {string} opts.patientId
     * @param {number} opts.dueAmount
     * @param {HTMLElement} opts.qrContainerEl - Element inside which Cashfree QR + status bar are rendered
     * @param {HTMLElement|null} [opts.cashNoticeEl] - Optional container to display active/paid UPI warning in Cash mode
     * @param {() => string} opts.getMode - Returns 'qr' | 'cash'
     * @param {(mode: string) => void} [opts.setMode] - Updates UI mode select/control
     * @param {(state: Object) => void} [opts.onSettled] - Fired once when server confirms dues settled (webhook/poll/reconcile/manual)
     * @param {string} [opts.instanceKey] - Unique DOM suffix e.g. 'collect' or 'upload'
     */
    constructor(opts) {
      this.patientId = opts.patientId;
      this.dueAmount = Number(opts.dueAmount || 0);
      this.qrContainerEl = opts.qrContainerEl;
      this.cashNoticeEl = opts.cashNoticeEl || null;
      this.getMode = opts.getMode;
      this.setMode = opts.setMode || (() => {});
      this.onSettled = opts.onSettled || (() => {});
      this.key = opts.instanceKey || ('cf_' + Math.random().toString(36).slice(2, 8));

      this.currentAttempt = null;
      this.dueState = null;
      this.settled = false;
      this.destroyed = false;
      this.pollTimer = null;
      this.countdownTimer = null;
      this.sdk = null;
      this.sdkMode = null;
      this.upiQrComponent = null;
      this.mountedSessionId = null;
      this.isRequestingOrder = false;
      this._settledCallbackFired = false;
    }

    destroy() {
      this.destroyed = true;
      if (this.pollTimer) {
        clearTimeout(this.pollTimer);
        this.pollTimer = null;
      }
      if (this.countdownTimer) {
        clearInterval(this.countdownTimer);
        this.countdownTimer = null;
      }
      this.unmountQr();
    }

    unmountQr() {
      if (this.upiQrComponent) {
        try { this.upiQrComponent.unmount(); } catch (_) {}
        try { this.upiQrComponent.destroy(); } catch (_) {}
      }
      this.upiQrComponent = null;
      this.mountedSessionId = null;
    }

    async syncState(reconcile = true) {
      if (this.destroyed || !this.patientId) return null;
      try {
        const state = await API.get(
          `/api/payments/patient-due/${this.patientId}/status?reconcile=${reconcile ? 'true' : 'false'}`,
          { silent: true }
        );
        if (this.destroyed) return state;
        this.dueState = state;
        if (state && typeof state.due_amount !== 'undefined') {
          this.dueAmount = Number(state.due_amount || 0);
        }
        if (state && state.settled) {
          this.settled = true;
          const verifiedUpi = (state.successful_attempt && state.successful_attempt.status === 'SUCCESS') ? state.successful_attempt : null;
          this.currentAttempt = verifiedUpi;
          if (this.getMode() === 'qr') {
            this.renderSuccessState(verifiedUpi, state);
          }
          this.renderCashNotice();
          this._notifySettled(state);
          return state;
        }
        this.currentAttempt =
          (state && (state.successful_attempt || state.active_attempt || state.latest_attempt)) ||
          this.currentAttempt;
        this.renderCashNotice();
        return state;
      } catch (_) {
        return null;
      }
    }

    _notifySettled(payload) {
      if (this._settledCallbackFired || this.destroyed) return;
      this._settledCallbackFired = true;
      if (this.pollTimer) {
        clearTimeout(this.pollTimer);
        this.pollTimer = null;
      }
      if (this.countdownTimer) {
        clearInterval(this.countdownTimer);
        this.countdownTimer = null;
      }
      this.onSettled(payload);
    }

    hasBlockingUpiAttempt() {
      if (this.settled) return { blocked: true, reason: 'already_paid' };
      const st = this.dueState;
      const att = this.currentAttempt;
      if ((st && st.successful_attempt) || (att && att.status === 'SUCCESS')) {
        return { blocked: true, reason: 'already_paid' };
      }
      if (
        (st && (st.blocks_cash_payment || st.active_attempt)) ||
        (att && (att.status === 'CREATED' || att.status === 'PENDING'))
      ) {
        return { blocked: true, reason: 'active_pending' };
      }
      return { blocked: false, reason: null };
    }

    renderCashNotice() {
      if (!this.cashNoticeEl) return;
      if (this.getMode() !== 'cash') {
        this.cashNoticeEl.style.display = 'none';
        this.cashNoticeEl.innerHTML = '';
        return;
      }
      const blk = this.hasBlockingUpiAttempt();
      if (!blk.blocked) {
        this.cashNoticeEl.style.display = 'none';
        this.cashNoticeEl.innerHTML = '';
        return;
      }
      const att = this.currentAttempt;
      this.cashNoticeEl.style.display = '';
      if (blk.reason === 'already_paid') {
        this.cashNoticeEl.innerHTML = `
          <div style="background:rgba(16,185,129,0.12);border:1px solid rgba(16,185,129,0.4);border-radius:8px;padding:10px 12px;font-size:12px;color:#34d399;text-align:left;margin-top:8px">
            <strong>Cashfree UPI Payment Already Succeeded!</strong><br>
            Order ${esc(att ? att.cashfree_order_id : '')} is already paid. Switch back to <strong>QR Code / UPI Scan</strong> — do not collect Cash twice.
          </div>`;
        return;
      }
      this.cashNoticeEl.innerHTML = `
        <div style="background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.4);border-radius:8px;padding:10px 12px;font-size:12px;color:#fbbf24;text-align:left;margin-top:8px">
          <strong>Active Cashfree UPI QR Pending</strong> (${esc(att ? att.cashfree_order_id : '')}).<br>
          Verify or cancel the active UPI QR before collecting Cash to prevent double payment.
          <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap">
            <button type="button" id="${this.key}-cash-verify-btn" class="btn btn-sm btn-secondary">Verify UPI Status</button>
            <button type="button" id="${this.key}-cash-cancel-btn" class="btn btn-sm btn-ghost">Cancel Unpaid QR</button>
          </div>
        </div>`;
      document.getElementById(`${this.key}-cash-verify-btn`)?.addEventListener('click', () => this.checkStatusNow(true));
      document.getElementById(`${this.key}-cash-cancel-btn`)?.addEventListener('click', () => this.cancelActiveAttempt());
    }

    async ensureQrRendered() {
      if (this.destroyed || this.getMode() !== 'qr' || !this.qrContainerEl) return;

      const latestState = await this.syncState(true);
      if (this.destroyed || this.getMode() !== 'qr') return;

      if (latestState && latestState.settled) {
        this.renderSuccessState(latestState.successful_attempt || this.currentAttempt, latestState);
        return;
      }

      if (this.dueAmount <= 0) {
        this.settled = true;
        this.renderSuccessState(this.currentAttempt, latestState);
        return;
      }

      if (
        this.currentAttempt &&
        (this.currentAttempt.status === 'CREATED' || this.currentAttempt.status === 'PENDING') &&
        this.mountedSessionId === this.currentAttempt.payment_session_id &&
        this.upiQrComponent
      ) {
        return;
      }

      if (
        this.currentAttempt &&
        (this.currentAttempt.status === 'CREATED' || this.currentAttempt.status === 'PENDING')
      ) {
        this.mountCashfreeQr(this.currentAttempt);
        return;
      }

      if (this.isRequestingOrder) return;
      this.isRequestingOrder = true;
      this.qrContainerEl.innerHTML =
        '<div style="padding:18px;text-align:center;font-size:12px;color:var(--color-ink-muted)"><span class="btn-loading-spinner" style="margin-right:6px"></span> Creating secure Cashfree UPI QR session...</div>';

      try {
        const attempt = await API.post(`/api/payments/patient-due/${this.patientId}/order`, {
          force_new_if_amount_changed: true,
        });
        if (this.destroyed || this.getMode() !== 'qr') return;
        this.currentAttempt = attempt;
        this.renderCashNotice();
        if (attempt.status === 'SUCCESS') {
          this.settled = true;
          this.renderSuccessState(attempt, null);
          this._notifySettled(attempt);
          return;
        }
        this.mountCashfreeQr(attempt);
      } catch (err) {
        if (this.destroyed) return;
        this.qrContainerEl.innerHTML = `
          <div style="padding:14px;text-align:center;color:var(--color-error,#ef4444);font-size:12px">
            <strong>Cashfree Gateway Error:</strong><br>${esc(err.message || 'Unable to generate Cashfree UPI QR.')}
            <div style="margin-top:8px">
              <button type="button" id="${this.key}-retry-btn" class="btn btn-sm btn-secondary">Retry Cashfree QR</button>
            </div>
          </div>`;
        document.getElementById(`${this.key}-retry-btn`)?.addEventListener('click', () => {
          this.currentAttempt = null;
          this.ensureQrRendered();
        });
      } finally {
        this.isRequestingOrder = false;
      }
    }

    async mountCashfreeQr(attempt) {
      if (this.destroyed || !this.qrContainerEl || !attempt) return;
      const mountId = `${this.key}-cf-mount`;
      const badgeId = `${this.key}-cf-badge`;
      const expiryId = `${this.key}-cf-expiry`;
      const checkBtnId = `${this.key}-cf-check`;
      const cancelBtnId = `${this.key}-cf-cancel`;

      this.qrContainerEl.innerHTML = `
        <div style="text-align:center">
          <div style="font-size:11px;color:var(--color-ink-muted);text-transform:uppercase;letter-spacing:0.5px;margin-bottom:2px">Cashfree Dynamic UPI QR</div>
          <div style="font-size:18px;font-weight:800;color:var(--color-primary);margin-bottom:2px">${fmtINR(attempt.amount)}</div>
          <div style="font-size:11px;color:var(--color-ink-faint);margin-bottom:8px">
            Order: <span style="font-family:monospace">${esc(attempt.cashfree_order_id)}</span>
            ${attempt.reused ? '· <span style="color:#38bdf8">Session Resumed</span>' : ''}
            · <span id="${expiryId}">Expires soon</span>
          </div>
          <div style="display:inline-flex;justify-content:center;align-items:center;background:#ffffff;padding:8px;border-radius:10px;min-width:176px;min-height:176px;border:1px solid rgba(148,163,184,0.28)">
            <div id="${mountId}" style="width:164px;min-height:164px"></div>
          </div>
          <div id="${badgeId}" style="margin-top:8px;font-size:12px;font-weight:600;color:#60a5fa">Initializing Cashfree UPI QR...</div>
          <div style="display:flex;justify-content:center;gap:8px;margin-top:8px;flex-wrap:wrap">
            <button type="button" id="${checkBtnId}" class="btn btn-sm btn-secondary">Check Payment Status</button>
            <button type="button" id="${cancelBtnId}" class="btn btn-sm btn-ghost">Cancel QR</button>
          </div>
        </div>
      `;

      document.getElementById(checkBtnId)?.addEventListener('click', () => this.checkStatusNow(true));
      document.getElementById(cancelBtnId)?.addEventListener('click', () => this.cancelActiveAttempt());
      this.startCountdown(attempt.expires_at, expiryId);

      if (typeof global.Cashfree !== 'function' && global.Shell && typeof global.Shell.ensureCashfreeSdk === 'function') {
        await global.Shell.ensureCashfreeSdk().catch(() => {});
      }
      if (this.destroyed) return;
      if (typeof global.Cashfree !== 'function') {
        const node = document.getElementById(mountId);
        if (node) {
          node.innerHTML = '<p style="font-size:12px;color:#b91c1c;padding:12px">Cashfree SDK failed to load. Check network/CSP.</p>';
        }
        return;
      }

      try {
        const mode = attempt.cashfree_env === 'production' ? 'production' : 'sandbox';
        if (!this.sdk || this.sdkMode !== mode) {
          this.sdk = global.Cashfree({ mode });
          this.sdkMode = mode;
        }
        this.unmountQr();
        const upiQr = this.sdk.create('upiQr', { values: { size: '164px' } });
        this.upiQrComponent = upiQr;
        this.mountedSessionId = attempt.payment_session_id;

        upiQr.on('loaderror', (data) => {
          const msg = (data && data.error && data.error.message) ? data.error.message : 'Unable to load Cashfree UPI QR.';
          const node = document.getElementById(mountId);
          if (node) node.innerHTML = `<p style="font-size:12px;color:#b91c1c;padding:10px">${esc(msg)}</p>`;
        });

        let payInvoked = false;
        const invokePay = () => {
          if (payInvoked || this.destroyed) return;
          if (this.upiQrComponent !== upiQr || this.mountedSessionId !== attempt.payment_session_id) return;
          if (typeof upiQr.isReady === 'function' && !upiQr.isReady()) return;
          if (typeof upiQr.isComplete === 'function' && !upiQr.isComplete()) return;
          payInvoked = true;
          const badge = document.getElementById(badgeId);
          if (badge) badge.textContent = 'Waiting for UPI scan...';

          this.sdk.pay({
            paymentMethod: upiQr,
            paymentSessionId: attempt.payment_session_id,
            redirect: 'if_required',
          }).then((result) => {
            if (this.destroyed) return;
            if (result && result.error) {
              const b = document.getElementById(badgeId);
              if (b) b.textContent = result.error.message || 'QR initialization error';
              this.checkStatusNow(true);
            } else if (result && (result.paymentDetails || result.redirect)) {
              this.checkStatusNow(true);
            }
          }).catch((err) => {
            if (this.destroyed) return;
            const b = document.getElementById(badgeId);
            if (b && err && err.error && err.error.message) {
              b.textContent = err.error.message;
            }
            this.checkStatusNow(false);
          });
        };

        upiQr.on('ready', () => {
          setTimeout(() => {
            const b = document.getElementById(badgeId);
            if (b) b.textContent = 'Waiting for UPI scan...';
            invokePay();
          }, 0);
        });
        upiQr.on('complete', invokePay);
        upiQr.on('paymentrequested', () => {
          const b = document.getElementById(badgeId);
          if (b) b.textContent = 'Waiting for UPI scan...';
        });

        upiQr.mount(`#${mountId}`);
        this.schedulePoll(3000);
      } catch (err) {
        const node = document.getElementById(mountId);
        if (node) {
          node.innerHTML = `<p style="font-size:12px;color:#b91c1c;padding:10px">${esc(err.message || 'Failed to mount Cashfree UPI QR')}</p>`;
        }
      }
    }

    startCountdown(expiresIso, expiryId) {
      if (this.countdownTimer) clearInterval(this.countdownTimer);
      if (!expiresIso) return;
      const targetMs = new Date(expiresIso).getTime();
      const tick = () => {
        const el = document.getElementById(expiryId);
        if (!el || this.destroyed) {
          clearInterval(this.countdownTimer);
          return;
        }
        const diff = Math.max(0, Math.floor((targetMs - Date.now()) / 1000));
        if (diff <= 0) {
          el.textContent = 'QR Expired';
          clearInterval(this.countdownTimer);
          this.checkStatusNow(true);
          return;
        }
        const m = String(Math.floor(diff / 60)).padStart(2, '0');
        const s = String(diff % 60).padStart(2, '0');
        el.textContent = `Expires in ${m}:${s}`;
      };
      tick();
      this.countdownTimer = setInterval(tick, 1000);
    }

    schedulePoll(delayMs = 3000) {
      if (this.pollTimer) clearTimeout(this.pollTimer);
      if (this.destroyed || this.settled) return;
      const att = this.currentAttempt;
      if (!att || (att.status !== 'CREATED' && att.status !== 'PENDING')) return;
      this.pollTimer = setTimeout(async () => {
        await this.checkStatusNow(false);
        if (!this.destroyed && !this.settled && this.currentAttempt && (this.currentAttempt.status === 'CREATED' || this.currentAttempt.status === 'PENDING')) {
          this.schedulePoll(3500);
        }
      }, delayMs);
    }

    async checkStatusNow(userTriggered = false) {
      if (this.destroyed) return null;
      const badge = document.getElementById(`${this.key}-cf-badge`);
      if (userTriggered && badge) badge.textContent = 'Verifying payment with Cashfree...';

      const state = await this.syncState(true);
      if (this.destroyed) return state;

      if (state && state.settled) {
        if (global.Toast) global.Toast.show('Cashfree UPI payment confirmed & dues cleared!', 'success');
        return state;
      }

      const att = this.currentAttempt;
      if (att && (att.status === 'EXPIRED' || att.status === 'FAILED' || att.status === 'CANCELLED')) {
        this.unmountQr();
        if (this.getMode() === 'qr') {
          this.renderTerminalState(att);
        }
        return state;
      }
      if (badge) {
        badge.textContent = userTriggered ? 'Still awaiting UPI payment confirmation...' : 'Waiting for UPI scan...';
      }
      return state;
    }

    renderTerminalState(attempt) {
      if (!this.qrContainerEl) return;
      const st = attempt ? attempt.status : 'EXPIRED';
      this.qrContainerEl.innerHTML = `
        <div style="padding:14px;text-align:center">
          <div style="font-size:13px;font-weight:700;color:#fbbf24">UPI QR ${esc(st)}</div>
          <div style="font-size:12px;color:var(--color-ink-muted);margin-top:4px">${esc((attempt && attempt.error_message) || 'Generate a fresh Cashfree QR to retry payment.')}</div>
          <button type="button" id="${this.key}-regen-btn" class="btn btn-sm btn-primary" style="margin-top:10px">Generate New Cashfree QR</button>
        </div>`;
      document.getElementById(`${this.key}-regen-btn`)?.addEventListener('click', () => {
        this.currentAttempt = null;
        this.ensureQrRendered();
      });
    }

    renderSuccessState(attempt, state) {
      this.unmountQr();
      if (!this.qrContainerEl) return;
      const isCashfreeSuccess = Boolean(attempt && attempt.status === 'SUCCESS');
      if (!isCashfreeSuccess) {
        const cashAmt = (state && (state.net_payable ?? state.amount_paid)) || this.dueAmount;
        this.qrContainerEl.innerHTML = `
          <div style="padding:16px;text-align:center;background:rgba(16,185,129,0.1);border:1px solid rgba(16,185,129,0.45);border-radius:10px">
            <div style="font-size:15px;font-weight:800;color:#34d399;margin-bottom:4px;display:inline-flex;align-items:center;gap:6px;justify-content:center"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>Dues Already Settled</div>
            <div style="font-size:13px;color:var(--color-ink);margin-bottom:4px">${state && state.payment_mode === 'cash' ? 'Dues cleared via Cash' : `No pending balance (${fmtINR(cashAmt)} total)`}</div>
          </div>`;
        return;
      }
      const amt = attempt.amount || (state && state.net_payable) || this.dueAmount;
      const ordId = attempt.cashfree_order_id ? attempt.cashfree_order_id : 'Verified';
      const cfPayId = attempt.cf_payment_id ? attempt.cf_payment_id : null;
      this.qrContainerEl.innerHTML = `
        <div style="padding:16px;text-align:center;background:rgba(16,185,129,0.1);border:1px solid rgba(16,185,129,0.45);border-radius:10px">
          <div style="font-size:15px;font-weight:800;color:#34d399;margin-bottom:4px;display:inline-flex;align-items:center;gap:6px;justify-content:center"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>Payment Successful</div>
          <div style="font-size:13px;color:var(--color-ink);margin-bottom:4px">${fmtINR(amt)} paid via Cashfree UPI</div>
          <div style="font-size:11px;color:var(--color-ink-muted)">
            Order: ${esc(ordId)}${cfPayId ? ` · Txn: ${esc(cfPayId)}` : ''}
          </div>
        </div>`;
    }

    async cancelActiveAttempt() {
      if (!this.currentAttempt || !this.currentAttempt.payment_attempt_id) return;
      if (this.pollTimer) {
        clearTimeout(this.pollTimer);
        this.pollTimer = null;
      }
      if (this.countdownTimer) {
        clearInterval(this.countdownTimer);
        this.countdownTimer = null;
      }
      try {
        const res = await API.post(`/api/payments/${this.currentAttempt.payment_attempt_id}/cancel`, {
          reason: 'Cancelled by staff on Patients dues modal',
        });
        this.currentAttempt = res;
        this.unmountQr();
        if (res.status === 'SUCCESS') {
          await this.syncState(true);
          return;
        }
        await this.syncState(false);
        if (this.getMode() === 'qr') {
          this.renderTerminalState(res);
        }
        if (global.Toast) global.Toast.show('Pending Cashfree UPI QR cancelled.', 'info');
      } catch (err) {
        if (global.Toast) global.Toast.show(err.message || 'Unable to cancel active QR', 'error');
      }
    }

    /**
     * Explicit backend settlement call for Confirm / Save button.
     */
    async settle() {
      const mode = this.getMode();
      if (mode === 'qr') {
        const state = await this.syncState(true);
        if (state && state.settled) {
          this.settled = true;
          return state;
        }
        const attemptId =
          (this.currentAttempt && this.currentAttempt.payment_attempt_id) ||
          (state && state.active_attempt && state.active_attempt.payment_attempt_id) ||
          null;
        const settledRes = await API.post(`/api/payments/patient-due/${this.patientId}/settle`, {
          payment_mode: 'qr',
          payment_attempt_id: attemptId,
        });
        this.settled = true;
        await this.syncState(false);
        return settledRes;
      }

      if (this.pollTimer) {
        clearTimeout(this.pollTimer);
        this.pollTimer = null;
      }
      if (this.countdownTimer) {
        clearInterval(this.countdownTimer);
        this.countdownTimer = null;
      }
      const settledRes = await API.post(`/api/payments/patient-due/${this.patientId}/settle`, {
        payment_mode: 'cash',
      });
      this.unmountQr();
      this.currentAttempt = null;
      this.dueState = settledRes;
      this.settled = true;
      this.renderCashNotice();
      return settledRes;
    }
  }

  global.CashfreeDueCollector = CashfreeDueCollector;
})(window);
