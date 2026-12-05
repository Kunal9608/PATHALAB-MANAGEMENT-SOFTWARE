/**
 * AKRITI — Theme Manager
 * Persists light/dark preference; applies data-theme="dark" to <html>.
 *
 * FIX: shell.js injects the topbar HTML AFTER theme.js init(), so the
 * [data-theme-toggle] button didn't exist yet when init() ran.
 * Solution: expose Theme.bindButtons() so shell.js calls it after render.
 */

// Apply theme and block page flashing IMMEDIATELY (before DOMContentLoaded)
(function () {
  const path = window.location.pathname;
  const isProtected = path.includes('/admin/') || path.includes('/staff/') || path.includes('/profile');
  const isErrorPage = path === '/404' || path === '/404.html' || path === '/offline' || path === '/offline.html' ||
                      (document.title && (document.title.includes('404') || document.title.includes('Offline')));
  if (isProtected && !isErrorPage) {
    const style = document.createElement('style');
    style.id = 'page-blocking-style';
    style.innerHTML = 'body { display: none !important; }';
    document.documentElement.appendChild(style);
  }
  const saved = localStorage.getItem('akriti-theme');
  if (saved === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
})();

const Theme = (() => {
  const KEY  = 'akriti-theme';
  const DARK = 'dark';
  const LIGHT = 'light';

  const ICON_MOON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z"/></svg>`;
  const ICON_SUN  = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>`;

  function current() {
    return localStorage.getItem(KEY) || LIGHT;
  }

  const MOTION = {
    duration: {
      ripple: 620,
      fallback: 520,
      pulse: 560,
    },
    easing: {
      sweep: 'cubic-bezier(0.4, 0, 0.2, 1)',
      smooth: 'cubic-bezier(0.22, 1, 0.36, 1)',
    },
  };

  let _transitionSeq = 0;
  let _activeVT = null;
  let _fallbackTimer = null;

  function _shouldAnimate() {
    if (typeof window === 'undefined') return false;
    if (document.visibilityState === 'hidden') return false;
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      return false;
    }
    return true;
  }

  function _spawnOriginPulse(x, y) {
    if (!document.body) return;
    const ripple = document.createElement('span');
    ripple.className = 'theme-switch-ripple';
    ripple.style.left = `${x}px`;
    ripple.style.top = `${y}px`;
    document.body.appendChild(ripple);
    setTimeout(() => {
      ripple.remove();
    }, MOTION.duration.pulse + 40);
  }

  function _syncButtons(theme) {
    document.querySelectorAll('[data-theme-toggle]').forEach(btn => {
      if (btn.classList.contains('toggle')) {
        if (theme === DARK) {
          btn.classList.add('on');
        } else {
          btn.classList.remove('on');
        }
      } else {
        btn.innerHTML = theme === DARK ? ICON_SUN : ICON_MOON;
      }
      btn.setAttribute('aria-pressed', theme === DARK ? 'true' : 'false');
      btn.setAttribute('aria-label', theme === DARK ? 'Switch to light mode' : 'Switch to dark mode');
    });
  }

  function _commitTheme(theme, { deferEvent = false } = {}) {
    if (theme === DARK) {
      document.documentElement.setAttribute('data-theme', 'dark');
    } else {
      document.documentElement.removeAttribute('data-theme');
    }
    localStorage.setItem(KEY, theme);
    _syncButtons(theme);
    const dispatch = () => {
      window.dispatchEvent(new CustomEvent('akriti-theme-change', { detail: { theme } }));
    };
    if (deferEvent) {
      return dispatch;
    }
    dispatch();
    return null;
  }

  function _getOrigin(options) {
    if (options && typeof options.x === 'number' && typeof options.y === 'number') {
      return { x: options.x, y: options.y };
    }
    const el = options && options.sourceEl;
    if (el && typeof el.getBoundingClientRect === 'function') {
      const rect = el.getBoundingClientRect();
      if (rect.width > 0 || rect.height > 0) {
        return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
      }
    }
    return { x: window.innerWidth / 2, y: window.innerHeight / 2 };
  }

  function apply(theme, options = {}) {
    const nextTheme = theme === DARK ? DARK : LIGHT;
    const prevTheme = document.documentElement.getAttribute('data-theme') === 'dark' ? DARK : LIGHT;
    const shouldAnimate = options.animate === true && _shouldAnimate();

    // If a View Transition is currently mid-flight, reverse it smoothly instead of snapping/colliding
    if (shouldAnimate && _activeVT) {
      if (nextTheme === _activeVT.desiredTheme) return;
      _activeVT.desiredTheme = nextTheme;
      _syncButtons(nextTheme);
      localStorage.setItem(KEY, nextTheme);
      if (_activeVT.anim && _activeVT.anim.playState === 'running') {
        _activeVT.anim.reverse();
      }
      return;
    }

    if (nextTheme === prevTheme && !options.forceSync) {
      _syncButtons(nextTheme);
      return;
    }

    if (!shouldAnimate || nextTheme === prevTheme) {
      _commitTheme(nextTheme);
      return;
    }

    const { x, y } = _getOrigin(options);
    const endRadius = Math.hypot(
      Math.max(x, window.innerWidth - x),
      Math.max(y, window.innerHeight - y)
    );
    const isToDark = nextTheme === DARK;

    if (typeof document.startViewTransition === 'function') {
      const seq = ++_transitionSeq;
      document.documentElement.setAttribute(
        'data-theme-transition',
        isToDark ? 'to-dark' : 'to-light'
      );

      let deferredDispatch = null;
      const transition = document.startViewTransition(() => {
        deferredDispatch = _commitTheme(nextTheme, { deferEvent: true });
      });

      const vtState = {
        seq,
        transition,
        anim: null,
        targetTheme: nextTheme,
        desiredTheme: nextTheme,
      };
      _activeVT = vtState;

      transition.ready
        .then(() => {
          if (seq !== _transitionSeq) return;
          const anim = document.documentElement.animate(
            {
              clipPath: isToDark
                ? [
                    `circle(0px at ${x}px ${y}px)`,
                    `circle(${endRadius}px at ${x}px ${y}px)`,
                  ]
                : [
                    `circle(${endRadius}px at ${x}px ${y}px)`,
                    `circle(0px at ${x}px ${y}px)`,
                  ],
            },
            {
              duration: MOTION.duration.ripple,
              easing: MOTION.easing.sweep,
              fill: 'both',
              pseudoElement: isToDark
                ? '::view-transition-new(root)'
                : '::view-transition-old(root)',
            }
          );
          vtState.anim = anim;

          // If user clicked back before transition.ready resolved, reverse immediately from start
          if (vtState.desiredTheme !== vtState.targetTheme) {
            anim.reverse();
          }

          anim.finished
            .then(() => {
              if (seq !== _transitionSeq) return;
              // If reversed back to original theme, sync DOM quietly while overlay hides it
              if (vtState.desiredTheme !== vtState.targetTheme) {
                deferredDispatch = _commitTheme(vtState.desiredTheme, { deferEvent: true });
              }
            })
            .catch(() => {});
        })
        .catch(() => {});

      transition.finished
        .finally(() => {
          if (seq === _transitionSeq) {
            document.documentElement.removeAttribute('data-theme-transition');
            _activeVT = null;
          }
          if (typeof deferredDispatch === 'function') {
            requestAnimationFrame(deferredDispatch);
          }
        });
      return;
    }

    // CSS transition fallback for browsers without View Transitions API
    _spawnOriginPulse(x, y);
    if (_fallbackTimer) clearTimeout(_fallbackTimer);
    document.documentElement.classList.add('theme-animating');
    requestAnimationFrame(() => {
      _commitTheme(nextTheme);
    });
    _fallbackTimer = setTimeout(() => {
      document.documentElement.classList.remove('theme-animating');
      _fallbackTimer = null;
    }, MOTION.duration.fallback + 60);
  }

  function toggle(event) {
    const sourceEl = event && event.currentTarget ? event.currentTarget : null;
    const hasCoords = event && typeof event.clientX === 'number' && typeof event.clientY === 'number' && (event.clientX !== 0 || event.clientY !== 0);
    const options = { animate: true, sourceEl };
    if (hasCoords && !sourceEl) {
      options.x = event.clientX;
      options.y = event.clientY;
    }
    const activeCurrent = _activeVT ? _activeVT.desiredTheme : current();
    apply(activeCurrent === DARK ? LIGHT : DARK, options);
  }

  /**
   * Call this after any dynamic HTML injection that adds [data-theme-toggle] buttons.
   * Clones buttons to remove stale listeners, then re-attaches a single click handler.
   */
  function bindButtons() {
    document.querySelectorAll('[data-theme-toggle]').forEach(btn => {
      const fresh = btn.cloneNode(true);
      btn.parentNode.replaceChild(fresh, btn);
      fresh.addEventListener('click', toggle);
    });
    // Sync icon/state immediately on bind without triggering a transition animation
    apply(current(), { animate: false });
  }

  // Initial bind on DOMContentLoaded (for any static [data-theme-toggle] in HTML)
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindButtons);
  } else {
    bindButtons();
  }

  return { toggle, current, apply, bindButtons };
})();

window.Theme = Theme;
