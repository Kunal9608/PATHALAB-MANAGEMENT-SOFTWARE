/**
 * AKRITI — Shared Shell Utilities
 * Injects the sidebar + topbar into any authenticated page.
 * Also handles: logout, current user display, active nav highlighting,
 * mobile hamburger, and role-gating.
 */

// Global helper functions
window.escapeHtml = function(str) {
  if (str == null) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/`/g, '&#96;');
};
if (typeof window.formatCurrency === 'undefined') {
  window.formatCurrency = function(n) {
    if (n == null) return '—';
    return '₹' + Number(n).toLocaleString('en-IN', { minimumFractionDigits: 0 });
  };
}
if (typeof window.formatDate === 'undefined') {
  window.formatDate = function(iso) {
    if (!iso) return '—';
    return new Date(iso).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' });
  };
}
if (typeof window.formatDateTime === 'undefined') {
  window.formatDateTime = function(iso) {
    if (!iso) return '—';
    return new Date(iso).toLocaleString('en-IN', { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  };
}
if (typeof window.statusBadge === 'undefined') {
  window.statusBadge = function(status) {
    const map = {
      'sample_collected': ['badge-info',    'Collected'],
      'under_process':    ['badge-warning', 'Processing'],
      'partial_release':  ['badge-warning', 'Partial Release'],
      'report_ready':     ['badge-success', 'Report Ready'],
      'paid':             ['badge-success', 'Paid'],
      'partial':          ['badge-warning', 'Partial'],
      'due':              ['badge-error',   'Due'],
      'active':           ['badge-success', 'Active'],
      'inactive':         ['badge-neutral', 'Inactive'],
      'success':          ['badge-success', 'Success'],
      'bad_password':     ['badge-error',   'Failed'],
      'locked_out':       ['badge-error',   'Locked'],
      'unknown_email':    ['badge-error',   'Unknown'],
    };
    const [cls, label] = map[status] || ['badge-neutral', status];
    return `<span class="badge ${escapeHtml(cls)}">${escapeHtml(label)}</span>`;
  };
}

const Shell = (() => {
  const NAV_ADMIN = [
    {
      group: 'Main',
      items: [
        { href: '/admin/dashboard',         label: 'Dashboard',        icon: 'grid' },
        { href: '/admin/patients',           label: 'Patients',         icon: 'users' },
        { href: '/admin/failed-patients',    label: 'Failed Registrations', icon: 'clipboard' },
        { href: '/admin/staff',              label: 'Staff',            icon: 'user-check' },
        { href: '/admin/tests',              label: 'Tests',            icon: 'flask' },
        { href: '/admin/doctors',            label: 'Doctors',          icon: 'stethoscope' },
      ],
    },
    {
      group: 'Finance',
      items: [
        { href: '/admin/revenue',            label: 'Revenue',          icon: 'trending-up' },
        { href: '/admin/payments',           label: 'Track Payments',   icon: 'indian-rupee' },
        { href: '/admin/expenses',           label: 'Expenses',         icon: 'credit-card' },
        { href: '/admin/corporate-billing',   label: 'Corporate Billing', icon: 'file-text' },
      ],
    },
    {
      group: 'Admin',
      items: [
        { href: '/profile',                  label: 'My Profile',       icon: 'person' },
        { href: '/admin/vault',              label: 'Important Documents', icon: 'lock' },
        { href: '/admin/audit-log',          label: 'Audit Log',        icon: 'shield' },
        { href: '/admin/settings',           label: 'Settings',         icon: 'settings' },
      ],
    },
  ];

  const NAV_STAFF = [
    {
      group: 'Main',
      items: [
        { href: '/staff/add-patient',        label: 'Add Patient',      icon: 'user-plus' },
        { href: '/staff/patients',           label: 'Patients',         icon: 'users' },
        { href: '/staff/failed-patients',    label: 'Failed Registrations', icon: 'clipboard' },
        { href: '/staff/tests',              label: 'Available Tests',  icon: 'flask' },
      ],
    },
    {
      group: 'Account',
      items: [
        { href: '/profile',                  label: 'My Profile',       icon: 'person' },
        { href: '/staff/settings',           label: 'Settings',         icon: 'settings' },
      ],
    },
  ];

  const ICONS = {
    'grid':         `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>`,
    'users':        `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 00-3-3.87"/><path d="M16 3.13a4 4 0 010 7.75"/></svg>`,
    'user-check':   `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2"/><circle cx="8.5" cy="7" r="4"/><polyline points="17 11 19 13 23 9"/></svg>`,
    'user-plus':    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2"/><circle cx="8.5" cy="7" r="4"/><line x1="20" y1="8" x2="20" y2="14"/><line x1="23" y1="11" x2="17" y2="11"/></svg>`,
    'clipboard':    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 4h2a2 2 0 012 2v14a2 2 0 01-2 2H6a2 2 0 01-2-2V6a2 2 0 012-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg>`,
    'flask':        `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 2v7.31L4.15 20.15A1 1 0 0 0 5 21.5h14a1 1 0 0 0 .85-1.35L14 9.31V2"/><path d="M8.5 2h7"/><path d="M7 16h10"/></svg>`,
    'stethoscope':  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 3v5a4.5 4.5 0 0 0 9 0V3"/><path d="M4.5 3h3"/><path d="M10.5 3h3"/><path d="M9 12.5v3.5a3 3 0 0 0 6 0V14"/><circle cx="18" cy="14" r="3"/></svg>`,
    'camera':       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 19a2 2 0 01-2 2H3a2 2 0 01-2-2V8a2 2 0 012-2h4l2-3h6l2 3h4a2 2 0 012 2z"/><circle cx="12" cy="13" r="4"/></svg>`,
    'trending-up':  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 6 13.5 15.5 8.5 10.5 1 18"/><polyline points="17 6 23 6 23 12"/></svg>`,
    'indian-rupee': `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h12"/><path d="M6 8h12"/><path d="M6 13l8.5 8"/><path d="M6 13h3a4 4 0 0 0 0-8"/></svg>`,
    'credit-card':  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="1" y="4" width="22" height="16" rx="2" ry="2"/><line x1="1" y1="10" x2="23" y2="10"/></svg>`,
    'calendar':     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>`,
    'shield':       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`,
    'settings':     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.07 4.93l-1.41 1.41M4.93 4.93l1.41 1.41M12 2v2M12 20v2M2 12h2M20 12h2M19.07 19.07l-1.41-1.41M4.93 19.07l1.41-1.41"/></svg>`,
    'log-out':      `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>`,
    'person':       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 00-4-4H8a4 4 0 00-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>`,
    'file-text':    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>`,
    'search':       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>`,
    'filter':       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/></svg>`,
    'download':     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>`,
    'plus':         `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
    'sun':          `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>`,
    'moon':         `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>`,
    'lock':         `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>`,
  };

  function icon(name, size = 16) {
    const svg = ICONS[name] || '';
    return svg.replace('<svg ', `<svg width="${size}" height="${size}" `);
  }

  function showAccessDenied(expectedRole, actualRole) {
    document.getElementById('page-blocking-style')?.remove();
    const roleLabel = expectedRole === 'admin' ? 'Administrator' : 'Staff';
    const redirectDashboard = actualRole === 'admin' ? '/admin/dashboard' : '/staff/patients';
    const css = `
      <style>
        html, body { display: block !important; width: 100%; height: 100%; margin: 0; }
        .access-denied-container {
          position: fixed;
          inset: 0;
          display: flex;
          align-items: center;
          justify-content: center;
          background: var(--color-bg, #08090B);
          background-image: radial-gradient(circle at 50% 15%, rgba(21, 88, 201, 0.16) 0%, transparent 72%);
          z-index: 99999;
          font-family: var(--font-body, 'Inter', sans-serif);
          padding: 24px;
        }
        [data-theme="dark"] .access-denied-container {
          background: #08090B;
          background-image:
            radial-gradient(circle at 50% 12%, rgba(160, 0, 168, 0.22) 0%, transparent 55%),
            radial-gradient(circle at 80% 85%, rgba(21, 88, 201, 0.18) 0%, #08090B 78%);
        }
        .access-denied-card {
          background: var(--color-surface, #10131A);
          border: 1px solid var(--color-border, #232A3B);
          border-top: 4px solid #1558C9;
          border-radius: 16px;
          padding: 44px 36px;
          max-width: 440px;
          width: 100%;
          text-align: center;
          box-shadow: var(--shadow-lg, 0 24px 48px rgba(0, 0, 0, 0.72));
          animation: denSlideUp 0.45s cubic-bezier(0.16, 1, 0.3, 1);
        }
        [data-theme="dark"] .access-denied-card {
          background: #10131A;
          border-color: #232A3B;
          border-top-color: #A000A8;
        }
        @keyframes denSlideUp {
          from { transform: translateY(20px); opacity: 0; }
          to { transform: translateY(0); opacity: 1; }
        }
        .access-denied-icon {
          width: 80px;
          height: 80px;
          background: var(--color-error-tint, rgba(239, 68, 68, 0.14));
          color: var(--color-error, #EF4444);
          border-radius: 50%;
          display: flex;
          align-items: center;
          justify-content: center;
          margin: 0 auto 24px;
          border: 1.5px solid rgba(239, 68, 68, 0.35);
        }
        .access-denied-title {
          font-size: 26px;
          font-weight: 700;
          font-family: var(--font-display, 'Plus Jakarta Sans', sans-serif);
          color: var(--color-ink, #FFFFFF);
          margin: 0 0 8px;
          letter-spacing: -0.02em;
        }
        .access-denied-subtitle {
          font-size: 12px;
          font-weight: 700;
          color: var(--color-primary, #DF66E6);
          margin-bottom: 16px;
          text-transform: uppercase;
          letter-spacing: 0.08em;
        }
        .access-denied-text {
          font-size: 14px;
          color: var(--color-ink-muted, #C2C9D6);
          margin: 0 0 28px;
          line-height: 1.6;
        }
        .access-denied-btn {
          width: 100%;
          height: 44px;
          font-weight: 700;
          font-size: 14px;
          border-radius: 8px;
        }
      </style>
    `;
    const html = `
      ${css}
      <div class="access-denied-container">
        <div class="access-denied-card">
          <div class="access-denied-icon">
            <svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="11" width="18" height="11" rx="2" ry="2"/>
              <path d="M7 11V7a5 5 0 0 1 10 0v4"/>
            </svg>
          </div>
          <h1 class="access-denied-title">Access Denied</h1>
          <div class="access-denied-subtitle">${roleLabel} Access Required</div>
          <p class="access-denied-text">You do not have permission to view this section of the system. Please click below to return.</p>
          <button type="button" data-go-back="${redirectDashboard}" data-go-direct="true" class="btn btn-primary access-denied-btn">Return to Dashboard</button>
        </div>
      </div>
    `;
    document.body.innerHTML = html;
  }

  let inactivityTimer = null;
  const INACTIVITY_TIMEOUT = 30 * 60 * 1000; // 30 minutes in ms

  function startInactivityTimer() {
    resetInactivityTimer();
    const events = ['mousemove', 'click', 'keypress', 'touchstart'];
    events.forEach(evt => {
      document.addEventListener(evt, resetInactivityTimer, { passive: true });
    });
  }

  function resetInactivityTimer() {
    if (inactivityTimer) {
      clearTimeout(inactivityTimer);
    }
    inactivityTimer = setTimeout(triggerInactivityLogout, INACTIVITY_TIMEOUT);
  }

  async function triggerInactivityLogout() {
    const events = ['mousemove', 'click', 'keypress', 'touchstart'];
    events.forEach(evt => {
      document.removeEventListener(evt, resetInactivityTimer);
    });
    localStorage.setItem('akriti_logout_reason', 'inactivity');
    if (window.API && typeof window.API.clearLocalAuthState === 'function') {
      await window.API.clearLocalAuthState();
    } else {
      localStorage.removeItem('akriti_current_user');
      localStorage.removeItem('akriti_tests_cache');
      const csrf = (document.cookie.match(/(?:^|;\s*)csrf_token=([^;]+)/) || [])[1];
      document.cookie = "access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
      document.cookie = "refresh_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
      document.cookie = "csrf_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
      try {
        await fetch('/api/v1/auth/logout', {
          method: 'POST',
          credentials: 'include',
          headers: csrf ? { 'X-CSRF-Token': decodeURIComponent(csrf) } : {},
        });
      } catch (_) {}
    }
    window.location.href = '/';
  }

  let _initialized = false;
  let _isNavigating = false;
  let _pageAbortController = null;
  let _pageCleanupHandlers = [];
  let _cashfreeLoadPromise = null;

  function onPageCleanup(fn) {
    if (typeof fn === 'function') _pageCleanupHandlers.push(fn);
  }

  function getPageSignal() {
    if (!_pageAbortController || _pageAbortController.signal.aborted) {
      _pageAbortController = new AbortController();
    }
    return _pageAbortController.signal;
  }

  function _runPageCleanup() {
    if (_pageAbortController) {
      try { _pageAbortController.abort(); } catch (_) {}
      _pageAbortController = null;
    }
    while (_pageCleanupHandlers.length) {
      const fn = _pageCleanupHandlers.pop();
      try { fn(); } catch (_) {}
    }
  }

  function ensureCashfreeSdk() {
    if (typeof window.Cashfree === 'function') {
      return Promise.resolve(window.Cashfree);
    }
    if (_cashfreeLoadPromise) return _cashfreeLoadPromise;
    _cashfreeLoadPromise = new Promise((resolve, reject) => {
      const existing = Array.from(document.querySelectorAll('script[src]')).find(
        s => (s.getAttribute('src') || '').includes('sdk.cashfree.com')
      );
      const finish = () => {
        if (typeof window.Cashfree === 'function') {
          resolve(window.Cashfree);
        } else {
          _cashfreeLoadPromise = null;
          reject(new Error('Cashfree SDK unavailable. Please check internet connection.'));
        }
      };
      if (existing) {
        const start = Date.now();
        const waitPoll = () => {
          if (typeof window.Cashfree === 'function') return resolve(window.Cashfree);
          if (Date.now() - start > 5000) {
            _cashfreeLoadPromise = null;
            return reject(new Error('Cashfree SDK timed out.'));
          }
          setTimeout(waitPoll, 100);
        };
        return waitPoll();
      }
      const script = document.createElement('script');
      script.src = 'https://sdk.cashfree.com/js/v3/cashfree.js';
      script.async = true;
      const timer = setTimeout(() => {
        _cashfreeLoadPromise = null;
        reject(new Error('Cashfree SDK load timed out.'));
      }, 8000);
      script.onload = () => { clearTimeout(timer); finish(); };
      script.onerror = () => {
        clearTimeout(timer);
        _cashfreeLoadPromise = null;
        reject(new Error('Failed to load Cashfree SDK.'));
      };
      document.head.appendChild(script);
    });
    return _cashfreeLoadPromise;
  }
  let _sidebarRendered = false;

  function updateActiveNavLink(currentPath) {
    if (!currentPath) currentPath = window.location.pathname;
    const norm = currentPath.split('?')[0].replace(/\.html$/, '');
    const sidebarEl = document.getElementById('sidebar');
    if (!sidebarEl) return;
    sidebarEl.querySelectorAll('.nav-item').forEach(item => {
      const href = item.getAttribute('href');
      if (!href) return;
      const normHref = href.split('?')[0].replace(/\.html$/, '');
      if (norm === normHref || (normHref !== '/' && norm.startsWith(normHref))) {
        item.classList.add('active');
      } else {
        item.classList.remove('active');
      }
    });
  }

  function getSkeletonLoaderHtml() {
    return `
      <div class="skeleton-page-loader" style="animation: skelFadeIn 0.15s ease-out; padding: 4px 0;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 24px; gap: 16px; flex-wrap: wrap;">
          <div style="display: flex; flex-direction: column; gap: 8px;">
            <span class="skel skel-heading" style="width: 220px; height: 26px;"></span>
            <span class="skel skel-text-xs" style="width: 300px;"></span>
          </div>
          <div style="display: flex; gap: 10px;">
            <span class="skel skel-btn" style="width: 100px; height: 36px;"></span>
            <span class="skel skel-btn" style="width: 130px; height: 36px;"></span>
          </div>
        </div>
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 14px; margin-bottom: 24px;">
          <div class="ledger-item" style="padding: 16px; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md);"><span class="skel skel-label skel-w-12"></span><span class="skel skel-kpi skel-w-20" style="margin: 10px 0 6px;"></span><span class="skel skel-text-xs skel-w-16"></span></div>
          <div class="ledger-item" style="padding: 16px; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md);"><span class="skel skel-label skel-w-12"></span><span class="skel skel-kpi skel-w-20" style="margin: 10px 0 6px;"></span><span class="skel skel-text-xs skel-w-16"></span></div>
          <div class="ledger-item" style="padding: 16px; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md);"><span class="skel skel-label skel-w-12"></span><span class="skel skel-kpi skel-w-20" style="margin: 10px 0 6px;"></span><span class="skel skel-text-xs skel-w-16"></span></div>
          <div class="ledger-item" style="padding: 16px; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md);"><span class="skel skel-label skel-w-12"></span><span class="skel skel-kpi skel-w-20" style="margin: 10px 0 6px;"></span><span class="skel skel-text-xs skel-w-16"></span></div>
        </div>
        <div style="background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-lg); overflow: hidden; padding: 20px;">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px; gap: 16px;">
            <span class="skel skel-heading" style="width: 160px; height: 20px;"></span>
            <span class="skel" style="width: 220px; height: 34px; border-radius: var(--radius-md);"></span>
          </div>
          <div class="skel-table-row"><div class="skel skel-cell-a"></div><div class="skel skel-cell-b"></div><div class="skel skel-cell-c"></div><div class="skel skel-cell-d"></div><div class="skel skel-cell-e"></div></div>
          <div class="skel-table-row"><div class="skel skel-cell-a"></div><div class="skel skel-cell-b"></div><div class="skel skel-cell-c"></div><div class="skel skel-cell-d"></div><div class="skel skel-cell-e"></div></div>
          <div class="skel-table-row"><div class="skel skel-cell-a"></div><div class="skel skel-cell-b"></div><div class="skel skel-cell-c"></div><div class="skel skel-cell-d"></div><div class="skel skel-cell-e"></div></div>
          <div class="skel-table-row"><div class="skel skel-cell-a"></div><div class="skel skel-cell-b"></div><div class="skel skel-cell-c"></div><div class="skel skel-cell-d"></div><div class="skel skel-cell-e"></div></div>
        </div>
      </div>
    `;
  }

  async function setupFlatpickr() {
    try {
      const dateInputs = document.querySelectorAll('input[type="date"]');
      if (dateInputs.length === 0) return;

      if (!document.querySelector('link[href*="flatpickr"]')) {
        const link = document.createElement('link');
        link.rel = 'stylesheet';
        link.href = 'https://cdn.jsdelivr.net/npm/flatpickr/dist/flatpickr.min.css';
        document.head.appendChild(link);
      }
      
      if (!document.getElementById('flatpickr-custom-style')) {
        const style = document.createElement('style');
        style.id = 'flatpickr-custom-style';
        style.innerHTML = `
          .flatpickr-calendar {
            background: var(--color-surface) !important;
            border: 1.5px solid var(--color-border) !important;
            box-shadow: var(--shadow-md) !important;
            font-family: var(--font-body) !important;
            border-radius: var(--radius-md) !important;
          }
          .flatpickr-calendar .flatpickr-months { background: transparent !important; }
          .flatpickr-current-month { color: var(--color-ink) !important; }
          .flatpickr-current-month input.cur-year { color: var(--color-ink) !important; }
          .flatpickr-calendar .flatpickr-weekday { color: var(--color-ink-muted) !important; font-weight: 600 !important; }
          .flatpickr-day { color: var(--color-ink) !important; border-radius: var(--radius-sm) !important; }
          .flatpickr-day.today { border-color: var(--color-ink-muted) !important; }
          .flatpickr-day.today:hover { background: var(--color-border) !important; color: var(--color-ink) !important; }
          .flatpickr-day.selected, .flatpickr-day.selected:focus, .flatpickr-day.selected:hover {
            background: var(--primary-action) !important;
            border-color: var(--primary-action) !important;
            color: var(--on-primary, #fff) !important;
            font-weight: 700 !important;
          }
          .flatpickr-day:hover { background: var(--color-border) !important; }
          .flatpickr-months .flatpickr-prev-month, .flatpickr-months .flatpickr-next-month {
            fill: var(--color-ink) !important; color: var(--color-ink) !important;
          }
          .flatpickr-months .flatpickr-prev-month:hover svg, .flatpickr-months .flatpickr-next-month:hover svg {
            fill: var(--color-primary) !important;
          }
        `;
        document.head.appendChild(style);
      }
      
      if (typeof flatpickr === 'undefined') {
        await new Promise((resolve) => {
          const timeout = setTimeout(resolve, 2000);
          const script = document.createElement('script');
          script.src = 'https://cdn.jsdelivr.net/npm/flatpickr';
          script.onload = () => { clearTimeout(timeout); resolve(); };
          script.onerror = () => { clearTimeout(timeout); resolve(); };
          document.head.appendChild(script);
        });
      }
      
      if (typeof flatpickr === 'undefined') return;

      document.querySelectorAll('input[type="date"]').forEach(input => {
        if (input._flatpickr) return;
        input.type = 'text';
        flatpickr(input, {
          dateFormat: 'Y-m-d',
          maxDate: input.id === 'staff-dob' || input.id === 'patient-dob' ? 'today' : undefined,
          allowInput: true
        });
      });
    } catch (e) {
      console.warn("Flatpickr auto initialization failed:", e);
    }
  }

  function showTopProgressBar() {
    let bar = document.getElementById('spa-progress-bar');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'spa-progress-bar';
      bar.style.cssText = 'position:fixed;top:0;left:0;height:3px;background:linear-gradient(90deg, var(--color-primary,#1558C9), var(--accent-secondary,#1558C9));z-index:999999;transition:width 0.2s ease, opacity 0.3s ease;width:0%;box-shadow:0 0 8px var(--color-primary, rgba(21,88,201,0.5));';
      document.body.appendChild(bar);
    }
    bar.style.opacity = '1';
    bar.style.width = '30%';
    setTimeout(() => { if (bar.style.opacity === '1') bar.style.width = '70%'; }, 100);
  }

  function hideTopProgressBar() {
    const bar = document.getElementById('spa-progress-bar');
    if (bar) {
      bar.style.width = '100%';
      setTimeout(() => {
        bar.style.opacity = '0';
        setTimeout(() => { bar.style.width = '0%'; }, 300);
      }, 150);
    }
  }

  function normalizeAppRoute(rawPath) {
    const clean = String(rawPath || '').replace(/\/$/, '').replace(/\.html$/, '');
    if (clean === '/admin') return '/admin/dashboard';
    if (clean === '/staff') return '/staff/patients';
    if (clean === '/login' || clean === '/index' || clean === '') return '/';
    return clean;
  }

  function isAppRoute(rawUrl) {
    if (!rawUrl) return false;
    try {
      const u = new URL(rawUrl, window.location.href);
      if (u.origin !== window.location.origin) return false;
      const p = normalizeAppRoute(u.pathname);
      return p.startsWith('/admin') || p.startsWith('/staff') || p === '/profile';
    } catch (_) {
      return false;
    }
  }

  async function navigate(url, { pushState = true } = {}) {
    if (!url) return;

    // Normalize target URL (strip origin, clean .html and bare role paths)
    let cleanUrl = url;
    try {
      const parsed = new URL(url, window.location.href);
      if (parsed.origin === window.location.origin) {
        const normPath = normalizeAppRoute(parsed.pathname);
        cleanUrl = normPath + parsed.search + parsed.hash;
      }
    } catch (_) {}
    cleanUrl = cleanUrl.replace(/\.html(\?|#|$)/, '$1');

    const normTarget = cleanUrl.split('#')[0].split('?')[0].replace(/\/$/, '');
    const normCurrent = window.location.pathname.replace(/\.html$/, '').replace(/\/$/, '');
    if (normTarget === normCurrent && !cleanUrl.includes('?')) {
      document.getElementById('sidebar')?.classList.remove('open');
      document.getElementById('sidebar-overlay')?.classList.remove('open');
      return;
    }

    if (_isNavigating) return;
    _isNavigating = true;

    showTopProgressBar();

    try {
      if (typeof window.__savePaidDraftIfUnsaved === 'function') {
        try {
          await window.__savePaidDraftIfUnsaved({
            useKeepalive: false,
            reason: 'Online payment succeeded, but user navigated away before saving patient.',
          });
        } catch (_) {}
        window.__savePaidDraftIfUnsaved = null;
      }
      updateActiveNavLink(cleanUrl);

      // Close mobile drawer if open
      document.getElementById('sidebar')?.classList.remove('open');
      document.getElementById('sidebar-overlay')?.classList.remove('open');

      // Tear down listeners/timers registered by the outgoing SPA view
      _runPageCleanup();

      const pageContent = document.querySelector('.page-content');
      if (pageContent) {
        pageContent.style.transition = 'opacity 0.15s ease';
        pageContent.style.opacity = '0.5';
      }

      // Track last requested app route for offline recovery
      try {
        if (!cleanUrl.startsWith('/offline')) {
          sessionStorage.setItem('akriti_offline_from', cleanUrl);
        }
      } catch (_) {}

      // Fetch clean URL first
      let res = await fetch(cleanUrl, { credentials: 'include' });
      if (!res.ok && !cleanUrl.endsWith('.html') && !cleanUrl.includes('.')) {
        const altUrl = cleanUrl.includes('?') ? cleanUrl.replace('?', '.html?') : `${cleanUrl}.html`;
        const altRes = await fetch(altUrl, { credentials: 'include' });
        if (altRes.ok) res = altRes;
      }

      if (!res.ok) {
        console.warn('SPA fetch failed:', cleanUrl, res.status);
        if (res.status === 401 || res.status === 403) {
          window.location.href = '/';
          return;
        }
        if (res.status === 404) {
          window.location.assign(cleanUrl);
          return;
        }
        if (res.status === 503 && navigator.onLine === false) {
          window.location.href = `/offline?from=${encodeURIComponent(cleanUrl)}`;
          return;
        }
        if (typeof window.Toast !== 'undefined') {
          window.Toast.show('Failed to load page. Please check connection.', 'error');
        }
        if (pageContent) pageContent.style.opacity = '1';
        return;
      }

      const htmlText = await res.text();
      const parser = new DOMParser();
      const newDoc = parser.parseFromString(htmlText, 'text/html');
      const newPageContent = newDoc.querySelector('.page-content');

      if (!newPageContent || !pageContent) {
        console.warn('SPA page-content missing for', cleanUrl);
        if (typeof window.Toast !== 'undefined') {
          window.Toast.show('Unable to render page content.', 'error');
        }
        if (pageContent) pageContent.style.opacity = '1';
        return;
      }

      if (pushState) {
        window.history.pushState({ spa: true, url: cleanUrl }, '', cleanUrl);
      }

      if (newDoc.title) {
        document.title = newDoc.title;
      }

      const newTopbarTitle = newDoc.getElementById('topbar-title');
      const curTopbarTitle = document.getElementById('topbar-title');
      if (newTopbarTitle && curTopbarTitle) {
        curTopbarTitle.textContent = newTopbarTitle.textContent;
      }

      // Clean up previous page topbar actions (preventing leak across pages)
      document.querySelectorAll('.topbar button').forEach(btn => {
        const text = (btn.textContent || '').trim();
        if (text.includes('Lock Vault') || text.includes('Secure Note') || text.includes('Upload Document')) {
          btn.remove();
        }
      });
      document.getElementById('topbar-actions')?.remove();
      document.getElementById('lock-vault-btn')?.remove();
      document.getElementById('add-note-btn')?.remove();
      document.getElementById('upload-doc-btn')?.remove();

      // Clean up previous page modals/panels
      document.querySelectorAll('.modal-backdrop, .slide-panel, .panel-overlay').forEach(el => {
        if (!el.closest('.main-area') && !el.closest('.sidebar')) {
          el.remove();
        }
      });

      // Inject new page modals/panels (removing any duplicate IDs first)
      newDoc.querySelectorAll('.modal-backdrop, .slide-panel, .panel-overlay').forEach(el => {
        const id = el.getAttribute('id');
        if (id) {
          document.getElementById(id)?.remove();
        }
        document.body.appendChild(document.importNode(el, true));
      });

      // Inject page styles
      newDoc.querySelectorAll('head style').forEach(styleEl => {
        const existingStyles = Array.from(document.querySelectorAll('head style')).map(s => s.innerHTML.trim());
        if (!existingStyles.includes(styleEl.innerHTML.trim())) {
          const cloned = document.createElement('style');
          cloned.innerHTML = styleEl.innerHTML;
          document.head.appendChild(cloned);
        }
      });

      newDoc.querySelectorAll('head link[rel="stylesheet"]').forEach(linkEl => {
        const href = linkEl.getAttribute('href');
        if (href && !document.querySelector(`link[href="${href}"]`)) {
          const cloned = document.createElement('link');
          cloned.rel = 'stylesheet';
          cloned.href = href;
          document.head.appendChild(cloned);
        }
      });

      // Swap in the new page content smoothly
      pageContent.innerHTML = newPageContent.innerHTML;
      pageContent.style.opacity = '1';

      // Capture the active document's CSP nonce so dynamically executed scripts
      // satisfy strict script-src 'nonce-...' during SPA navigation.
      const activeNonce = (() => {
        for (const el of document.querySelectorAll('script')) {
          if (el.nonce) return el.nonce;
          const attr = el.getAttribute('nonce');
          if (attr) return attr;
        }
        return '';
      })();

      // Dynamically load any external scripts from the new page (with timeout)
      const scriptPromises = [];
      const newScripts = Array.from(newDoc.querySelectorAll('script'));

      for (const s of newScripts) {
        const src = s.getAttribute('src');
        if (src) {
          if (src.includes('sdk.cashfree.com')) {
            ensureCashfreeSdk().catch(() => {});
            continue;
          }
          const scriptName = src.split('/').pop().split('?')[0];

          // Check if this script is already present in document
          const isAlreadyInDom = Array.from(document.querySelectorAll('script[src]')).some(existing => {
            const existingSrc = existing.getAttribute('src') || '';
            return existingSrc === src || existingSrc.split('/').pop().split('?')[0] === scriptName;
          });

          // Extra safety check for key global variables that a page may need
          let needsLoad = !isAlreadyInDom;
          if (scriptName === 'table.js' && typeof window.DataTable === 'undefined') needsLoad = true;
          if (scriptName === 'patient-form.js' && typeof window.PatientForm === 'undefined') needsLoad = true;
          if (scriptName === 'modal.js' && typeof window.Modal === 'undefined') needsLoad = true;
          if (scriptName === 'toast.js' && typeof window.Toast === 'undefined') needsLoad = true;
          if (scriptName === 'offline-queue.js' && typeof window.OfflineQueue === 'undefined') needsLoad = true;
          if (scriptName === 'cache-manager.js' && typeof window.CacheManager === 'undefined') needsLoad = true;

          if (!needsLoad) continue;

          scriptPromises.push(new Promise((resolve) => {
            const timeout = setTimeout(() => resolve(), 3500);
            const scriptEl = document.createElement('script');
            if (activeNonce) {
              scriptEl.nonce = activeNonce;
              scriptEl.setAttribute('nonce', activeNonce);
            }
            scriptEl.src = src;
            scriptEl.onload = () => { clearTimeout(timeout); resolve(); };
            scriptEl.onerror = () => {
              clearTimeout(timeout);
              console.warn('Failed to load script in SPA:', src);
              resolve();
            };
            document.head.appendChild(scriptEl);
          }));
        }
      }

      if (scriptPromises.length > 0) {
        await Promise.all(scriptPromises);
      }

      // Execute new page inline scripts safely without crashing SPA
      for (const s of newScripts) {
        if (!s.getAttribute('src') && s.textContent.trim()) {
          try {
            const inlineScript = document.createElement('script');
            if (activeNonce) {
              inlineScript.nonce = activeNonce;
              inlineScript.setAttribute('nonce', activeNonce);
            }
            inlineScript.textContent = s.textContent;
            document.body.appendChild(inlineScript);
            inlineScript.remove();
          } catch (scriptErr) {
            console.error('Error executing inline script on', cleanUrl, scriptErr);
          }
        }
      }

      if (typeof window.Theme !== 'undefined' && typeof window.Theme.bindButtons === 'function') {
        window.Theme.bindButtons();
      }

      window.scrollTo({ top: 0, behavior: 'instant' });
    } catch (err) {
      console.error('SPA navigation error:', err);
      if (typeof window.Toast !== 'undefined') {
        window.Toast.show('Navigation error: ' + (err.message || 'Please try again'), 'error');
      }
      // Tear down listeners/timers registered by the outgoing SPA view
      _runPageCleanup();

      const pageContent = document.querySelector('.page-content');
      if (pageContent) pageContent.style.opacity = '1';
    } finally {
      hideTopProgressBar();
      _isNavigating = false;
    }
  }

  let _spaLinkInterceptionInitialized = false;
  function setupSpaLinkInterception() {
    if (_spaLinkInterceptionInitialized) return;
    _spaLinkInterceptionInitialized = true;

    document.addEventListener('click', (e) => {
      const a = e.target.closest('a');
      if (!a) return;
      const href = a.getAttribute('href');
      if (!href) return;

      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      if (a.target === '_blank' || a.hasAttribute('download') || a.getAttribute('data-no-spa') !== null) return;
      if (href.startsWith('#') || href.startsWith('mailto:') || href.startsWith('tel:') || href.startsWith('javascript:')) return;
      if (href.startsWith('/api/')) return;

      if (!isAppRoute(href)) return;

      e.preventDefault();
      navigate(href);
    });

    window.addEventListener('popstate', (e) => {
      navigate(window.location.pathname + window.location.search, { pushState: false });
    });
  }

  async function init({ role = 'admin', pageTitle = '', searchable = false } = {}) {
    // If already initialized in this SPA session, handle fast switch
    if (_initialized && window._me) {
      const path = window.location.pathname;
      let expectedRole = null;
      if (path.includes('/admin/')) expectedRole = 'admin';
      else if (path.includes('/staff/')) expectedRole = 'staff';

      if (expectedRole && window._me.role !== expectedRole) {
        showAccessDenied(expectedRole, window._me.role);
        throw new Error(`Access Denied: ${expectedRole} access required.`);
      }

      document.getElementById('page-blocking-style')?.remove();
      updateActiveNavLink(window.location.pathname);
      const topbarEl = document.getElementById('topbar-title');
      if (topbarEl && pageTitle) topbarEl.textContent = pageTitle;

      const topbar = document.querySelector('.topbar');
      if (topbar) {
        if (!window.location.pathname.includes('/vault')) {
          document.querySelectorAll('.topbar button').forEach(btn => {
            const text = (btn.textContent || '').trim();
            if (text.includes('Lock Vault') || text.includes('Secure Note') || text.includes('Upload Document')) {
              btn.remove();
            }
          });
          document.getElementById('topbar-actions')?.remove();
          document.getElementById('lock-vault-btn')?.remove();
          document.getElementById('add-note-btn')?.remove();
          document.getElementById('upload-doc-btn')?.remove();
        }
        let topbarRight = topbar.querySelector('.topbar-right');
        if (!topbarRight) {
          topbarRight = document.createElement('div');
          topbarRight.className = 'topbar-right';
          topbarRight.style.marginLeft = 'auto';
          topbar.appendChild(topbarRight);
        }
        const oldToggle = topbarRight.querySelector('[data-theme-toggle]');
        if (oldToggle) oldToggle.remove();
      }

      await setupFlatpickr();
      if (typeof window.Copilot !== 'undefined') {
        window.Copilot.init();
      }
      if (typeof window.Theme !== 'undefined' && typeof window.Theme.bindButtons === 'function') {
        window.Theme.bindButtons();
      }
      Shell.loadAndApplyLabBranding?.();
      return window._me;
    }

    // First time auth check
    let me;
    try {
      me = await API.get('/api/v1/auth/me', { silent: true, cache: false });
      localStorage.setItem('akriti_current_user', JSON.stringify(me));
      // Proactively pre-cache test catalog for offline add-patient forms
      API.get('/api/v1/tests?page_size=200', { silent: true }).then(res => {
        const tests = (res.items || res || []).filter(t => t.is_active !== false);
        localStorage.setItem('akriti_tests_cache', JSON.stringify(tests));
      }).catch(() => {});
    } catch (err) {
      const isNetworkError = Boolean(
        err?.isNetworkError ||
        ['NETWORK_ERROR', 'OFFLINE', 'SERVER_UNREACHABLE', 'TIMEOUT'].includes(err?.category) ||
        err?.status === 0 ||
        navigator.onLine === false
      );
      const cached = localStorage.getItem('akriti_current_user');
      if (isNetworkError && cached) {
        try {
          me = JSON.parse(cached);
        } catch (_) {}
      }
      if (!me) {
        window.location.href = '/';
        throw new Error('Redirecting to login... Access denied.');
      }
    }

    // Role gate
    const path = window.location.pathname;
    let expectedRole = null;
    if (path.includes('/admin/')) {
      expectedRole = 'admin';
    } else if (path.includes('/staff/')) {
      expectedRole = 'staff';
    }

    if (expectedRole && me.role !== expectedRole) {
      showAccessDenied(expectedRole, me.role);
      throw new Error(`Access Denied: ${expectedRole} access required.`);
    }

    // Access granted — unblock page rendering
    document.getElementById('page-blocking-style')?.remove();

    const nav = me.role === 'admin' ? NAV_ADMIN : NAV_STAFF;
    const currentPath = window.location.pathname;

    // Render sidebar
    const sidebarEl = document.getElementById('sidebar');
    if (sidebarEl && !_sidebarRendered) {
      const initials = (me.name || 'U').split(' ').map(w => w[0]).join('').toUpperCase().slice(0,2);
      sidebarEl.innerHTML = `
        <a href="${me.role === 'admin' ? '/admin/dashboard' : '/staff/patients'}" class="sidebar-brand" aria-label="Home">
          <div class="brand-mark">P</div>
          <div class="brand-text">
            <div class="brand-name">PATHLAB</div>
            <div class="brand-sub">Lab Management</div>
          </div>
        </a>
        ${nav.map(group => `
          <div class="nav-group">
            <div class="nav-group-label">${group.group}</div>
            ${group.items.map(item => `
              <a href="${item.href}" class="nav-item ${currentPath === item.href || currentPath.endsWith(item.href.replace('/','')) ? 'active' : ''}">
                ${icon(item.icon)} ${item.label}
              </a>
            `).join('')}
          </div>
        `).join('')}
        <div class="sidebar-footer">
          <a href="/profile" class="sidebar-user" id="sidebar-user-area" title="View Profile">
            <div class="user-avatar">${escapeHtml(initials)}</div>
            <div class="user-info">
              <div class="user-name">${escapeHtml(me.name || 'User')}</div>
              <div class="user-role">${escapeHtml(me.role || '')}</div>
            </div>
          </a>
        </div>
      `;

      _sidebarRendered = true;
      Shell.loadAndApplyLabBranding?.();

      // Logout
      document.getElementById('logout-btn')?.addEventListener('click', async (e) => {
        e.preventDefault();
        e.stopPropagation();
        await Modal.confirm('Sign Out', 'Are you sure you want to sign out?', {
          confirmText: 'Sign Out',
          danger: true,
          onConfirm: async () => {
            await performLogout();
          }
        });
      });
    }

    updateActiveNavLink(currentPath);

    // Render topbar
    const topbarEl = document.getElementById('topbar-title');
    if (topbarEl) topbarEl.textContent = pageTitle;

    // Ensure topbar-right has theme toggle button
    const topbar = document.querySelector('.topbar');
    if (topbar) {
      let topbarRight = topbar.querySelector('.topbar-right');
      if (!topbarRight) {
        topbarRight = document.createElement('div');
        topbarRight.className = 'topbar-right';
        topbarRight.style.marginLeft = 'auto';
        topbar.appendChild(topbarRight);
      }
      const oldToggle = topbarRight.querySelector('[data-theme-toggle]');
      if (oldToggle) oldToggle.remove();
    }

    // Make sure offline banner exists
    let onlineBanner = document.querySelector('.offline-banner');
    if (!onlineBanner) {
      const mainArea = document.querySelector('.main-area');
      if (mainArea) {
        onlineBanner = document.createElement('div');
        onlineBanner.className = 'offline-banner';
        onlineBanner.setAttribute('role', 'status');
        const topbar = mainArea.querySelector('.topbar');
        if (topbar) {
          topbar.after(onlineBanner);
        } else {
          mainArea.prepend(onlineBanner);
        }
      }
    }

    // Sync Conflict Handler
    window.addEventListener('offline-sync-conflict', async (e) => {
      const { itemId, payload, existingPatient } = e.detail;
      const content = `
        <div style="margin-bottom:16px;font-size:14px;color:var(--color-ink-muted)">
          A patient with the mobile number <strong>${escapeHtml(payload.mobile)}</strong> was already registered recently.
        </div>
        <div style="background:var(--color-bg-alt);border:1px solid var(--color-border);border-radius:var(--radius-md);padding:12px;margin-bottom:20px;">
          <div style="font-size:12px;font-weight:600;color:var(--color-ink-muted);margin-bottom:4px;text-transform:uppercase;letter-spacing:0.05em">Existing Patient Match:</div>
          <div style="font-weight:700;color:var(--color-ink)">${escapeHtml(existingPatient.name)}</div>
          <div style="font-size:13px;color:var(--color-ink-muted);margin-top:4px;">Registered on: ${formatDateTime(existingPatient.created_at)}</div>
        </div>
        <div style="font-size:14px;font-weight:500;color:var(--color-ink);margin-bottom:8px">Are these the same person?</div>
        <div style="font-size:13px;color:var(--color-ink-faint)">
          If yes, discard your offline draft (you may need to manually update the existing patient). If no, you can force save this as a new patient.
        </div>
      `;
      const forceSave = await window.Modal.confirm('Sync Conflict', content, {
        confirmText: 'Keep Both (Force Save)',
        cancelText: 'Discard Draft',
        danger: true,
        allowHtml: true
      });
      
      if (forceSave) {
        if (window.OfflineQueue) await window.OfflineQueue.resolveConflict(itemId, 'force');
      } else {
        if (window.OfflineQueue) await window.OfflineQueue.resolveConflict(itemId, 'discard');
      }
    });

    // Dynamically load offline-queue.js if not already present
    if (typeof window.OfflineQueue === 'undefined') {
      try {
        await new Promise((resolve, reject) => {
          const script = document.createElement('script');
          script.src = '/assets/js/offline-queue.js';
          script.onload = resolve;
          script.onerror = reject;
          document.head.appendChild(script);
        });
      } catch (err) {
        console.warn("Failed to dynamically load offline-queue.js:", err);
      }
    }

    // Dynamically load copilot.js if not already present
    if (typeof window.Copilot === 'undefined') {
      try {
        await new Promise((resolve, reject) => {
          const script = document.createElement('script');
          script.src = '/assets/js/copilot.js';
          script.onload = () => resolve();
          script.onerror = (err) => reject(err);
          document.head.appendChild(script);
        });
      } catch (err) {
        console.warn("Failed to dynamically load copilot.js:", err);
      }
    }

    // Mobile hamburger (idempotent listener binding across SPA navigations)
    const hamburger = document.getElementById('hamburger-btn');
    const overlay   = document.getElementById('sidebar-overlay');
    const sidebar   = document.getElementById('sidebar');
    if (hamburger && sidebar && !hamburger.dataset.bound) {
      hamburger.dataset.bound = '1';
      hamburger.addEventListener('click', () => {
        sidebar.classList.toggle('open');
        overlay?.classList.toggle('open');
      });
    }
    if (overlay && sidebar && !overlay.dataset.bound) {
      overlay.dataset.bound = '1';
      overlay.addEventListener('click', () => {
        sidebar.classList.remove('open');
        overlay.classList.remove('open');
      });
    }

    if (typeof window.Copilot !== 'undefined') {
      window.Copilot.init();
    }

    await setupFlatpickr();

    // Setup SPA link click interception & history listeners
    setupSpaLinkInterception();

    // Store me globally
    window._me = me;
    _initialized = true;
    startInactivityTimer();
    return me;
  }

  // Proactively initialize SPA link interception immediately upon script load
  setupSpaLinkInterception();

  return {
    init,
    icon,
    navigate,
    getSkeletonLoaderHtml,
    updateActiveNavLink,
    setupSpaLinkInterception,
    onPageCleanup,
    getPageSignal,
    ensureCashfreeSdk,
  };
})();
// Global password visibility toggle handler via event delegation
document.addEventListener('click', (e) => {
  const btn = e.target.closest('.password-toggle-btn');
  if (btn) {
    const input = document.getElementById(btn.getAttribute('data-target'));
    if (input) {
      const isPass = input.type === 'password';
      input.type = isPass ? 'text' : 'password';
      btn.setAttribute('aria-label', isPass ? 'Hide password' : 'Show password');
      btn.innerHTML = isPass
        ? `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0112 20c-7 0-11-8-11-8a18.45 18.45 0 015.06-5.94M9.9 4.24A9.12 9.12 0 0112 4c7 0 11 8 11 8a18.5 18.5 0 01-2.16 3.19m-6.72-1.07a3 3 0 11-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`
        : `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>`;
    }
  }
});

// Centralized authoritative logout routine
async function performLogout() {
  try {
    sessionStorage.removeItem('akriti_face_enroll_dismissed');
    sessionStorage.removeItem('akriti_just_reset_pw');
    if (window.OfflineQueue && typeof window.OfflineQueue.stop === 'function') {
      window.OfflineQueue.stop();
    }
    if (window.API && typeof window.API.clearLocalAuthState === 'function') {
      await window.API.clearLocalAuthState();
    } else {
      localStorage.removeItem('akriti_current_user');
      localStorage.removeItem('akriti_tests_cache');
      if (window.CacheManager) {
        try { await window.CacheManager.invalidate('.*'); } catch (_) {}
      }
      try {
        const csrf = (document.cookie.match(/(?:^|;\s*)csrf_token=([^;]+)/) || [])[1];
        await fetch('/api/v1/auth/logout', {
          method: 'POST',
          credentials: 'include',
          headers: csrf ? { 'X-CSRF-Token': decodeURIComponent(csrf) } : {},
        });
      } catch (_) {}
      document.cookie = "access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
      document.cookie = "refresh_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
      document.cookie = "csrf_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
    }
  } catch (_) {}
  window.location.href = '/';
}
const _LAB_CACHE_TTL_MS = 15 * 60 * 1000; // 15 min client cache; invalidated immediately on settings save
let _labSettingsInflight = null;

Shell.applyLabBranding = function(cfg, options = {}) {
  if (!cfg || typeof cfg !== 'object') return;
  try {
    localStorage.setItem('akriti_lab_settings', JSON.stringify(cfg));
    if (options.markFresh !== false) {
      localStorage.setItem('akriti_lab_settings_ts', String(Date.now()));
    }
  } catch (_) {}

  const labName = String(cfg.lab_name || '').trim();
  const labAddr = String(cfg.lab_address || '').trim();
  const labPhone = String(cfg.lab_phone || '').trim();
  const labGstin = String(cfg.lab_gstin || '').trim();
  const labUpi = String(cfg.lab_upi_vpa || '').trim();
  const labFooter = String(cfg.report_footer || '').trim();

  if (labName) {
    const markChar = (labName.match(/[A-Za-z0-9]/) || ['P'])[0].toUpperCase();
    document.querySelectorAll('.sidebar-brand .brand-mark').forEach(el => { el.textContent = markChar; });
    document.querySelectorAll('.sidebar-brand .brand-name, .js-lab-name, [data-lab-name]').forEach(el => {
      el.textContent = labName;
    });
    if (!window._akritiPagePrefix) {
      const idx = document.title.indexOf(' — ');
      window._akritiPagePrefix = idx >= 0 ? document.title.slice(0, idx) : '';
    }
    if (window._akritiPagePrefix) {
      document.title = `${window._akritiPagePrefix} — ${labName}`;
    }
  }
  if (labAddr) {
    document.querySelectorAll('.js-lab-address, [data-lab-address]').forEach(el => { el.textContent = labAddr; });
  }
  if (labPhone) {
    document.querySelectorAll('.js-lab-phone, [data-lab-phone]').forEach(el => { el.textContent = labPhone; });
  }
  if (labGstin) {
    document.querySelectorAll('.js-lab-gstin, [data-lab-gstin]').forEach(el => { el.textContent = labGstin; });
  }
  if (labUpi) {
    document.querySelectorAll('.js-lab-upi, [data-lab-upi]').forEach(el => { el.textContent = labUpi; });
  }
  if (labFooter) {
    document.querySelectorAll('.js-lab-footer, [data-lab-footer]').forEach(el => { el.textContent = labFooter; });
  }
};

Shell.getLabSettings = async function(options = {}) {
  let cached = null;
  let fresh = false;
  try {
    cached = JSON.parse(localStorage.getItem('akriti_lab_settings') || 'null');
    const ts = parseInt(localStorage.getItem('akriti_lab_settings_ts') || '0', 10);
    fresh = Boolean(cached && ts && (Date.now() - ts) < _LAB_CACHE_TTL_MS);
  } catch (_) {}
  if (cached && !options.refresh && fresh) {
    return cached;
  }
  if (_labSettingsInflight) return _labSettingsInflight;
  _labSettingsInflight = API.get('/api/v1/settings/lab', { silent: true, cache: false })
    .then(latest => {
      if (latest && typeof latest === 'object') {
        Shell.applyLabBranding(latest);
        return latest;
      }
      return cached || {};
    })
    .catch(() => cached || {})
    .finally(() => { _labSettingsInflight = null; });
  return _labSettingsInflight;
};

Shell.loadAndApplyLabBranding = function() {
  let isFresh = false;
  try {
    const cached = JSON.parse(localStorage.getItem('akriti_lab_settings') || 'null');
    if (cached) Shell.applyLabBranding(cached, { markFresh: false });
    const ts = parseInt(localStorage.getItem('akriti_lab_settings_ts') || '0', 10);
    isFresh = Boolean(cached && ts && (Date.now() - ts) < _LAB_CACHE_TTL_MS);
  } catch (_) {}
  if (!isFresh && typeof API !== 'undefined' && typeof API.get === 'function') {
    Shell.getLabSettings({ refresh: true }).catch(() => {});
  }
};

window.addEventListener('akriti:lab-settings-updated', (e) => {
  if (e && e.detail) Shell.applyLabBranding(e.detail);
});

Shell.logout = performLogout;

// Global delegated handlers for modal close, back navigation, target click, and logout (works across all SPA views)
document.addEventListener('click', async (e) => {
  const modalCloseBtn = e.target.closest('[data-modal-close]');
  if (modalCloseBtn && window.Modal) {
    window.Modal.close(modalCloseBtn.getAttribute('data-modal-close'));
    return;
  }
  const goBackBtn = e.target.closest('[data-go-back]');
  if (goBackBtn) {
    const dest = goBackBtn.getAttribute('data-go-back') || '/';
    const forceDirect = goBackBtn.getAttribute('data-go-direct') === 'true';
    if (!forceDirect && window.history.length > 1) window.history.back();
    else window.location.href = dest;
    return;
  }
  const clickTargetBtn = e.target.closest('[data-click-target]');
  if (clickTargetBtn) {
    const targetEl = document.getElementById(clickTargetBtn.getAttribute('data-click-target'));
    if (targetEl) targetEl.click();
    return;
  }
  const btn = e.target.closest('#logout-btn');
  if (btn) {
    e.preventDefault();
    if (typeof window.Modal !== 'undefined' && window.Modal.confirm) {
      await window.Modal.confirm('Sign Out', 'Are you sure you want to sign out?', {
        confirmText: 'Sign Out',
        danger: true,
        onConfirm: async () => {
          await performLogout();
        }
      });
    } else {
      if (confirm('Are you sure you want to sign out?')) {
        await performLogout();
      }
    }
  }
});

window.Shell = Shell;
