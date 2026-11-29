/* Account gate, paywall and billing UI for the hosted Max Clipper app. */
(function () {
  'use strict';

  var token = localStorage.getItem('mc_token');
  if (!token) { location.replace('/login'); return; }

  var style = document.createElement('style');
  style.textContent = [
    '.app-bar-actions{display:flex;align-items:center;gap:8px;flex:0 0 auto}',
    '.mc-upgrade{background:#7c5cff;color:#fff;border:0;border-radius:999px;padding:7px 13px;',
    'cursor:pointer;font:700 12px system-ui;white-space:nowrap}',
    '.mc-menu{position:relative}',
    '.mc-menu-btn{display:flex;align-items:center;gap:7px;background:var(--bg-surface);color:var(--text-primary);',
    'border:1px solid var(--border);border-radius:999px;padding:7px 12px;cursor:pointer;font:600 12px system-ui;white-space:nowrap}',
    '.mc-menu-panel{position:absolute;top:calc(100% + 10px);right:0;z-index:200;display:flex;flex-direction:column;gap:4px;',
    'min-width:195px;padding:8px;background:var(--bg-surface);border:1px solid var(--border);',
    'border-radius:14px;box-shadow:0 18px 48px rgba(0,0,0,.45)}',
    '.mc-menu-panel.hidden{display:none}',
    '.mc-menu-panel .app-bar-tab,.mc-menu-link{display:block;width:100%;text-align:left;background:transparent;',
    'color:var(--text-secondary);border:0;border-radius:9px;padding:10px 12px;cursor:pointer;',
    'font:600 13px system-ui;text-decoration:none}',
    '.mc-menu-panel .app-bar-tab:hover,.mc-menu-link:hover,.mc-menu-panel .app-bar-tab.active{',
    'background:var(--bg-primary);color:var(--text-primary)}',
    '.mc-menu-link.admin-link{background:rgba(33,212,194,.14);color:#21d4c2}',
    '.account-strip{max-width:760px;margin:0 auto 16px;padding:12px 16px;background:var(--bg-surface);',
    'border:1px solid var(--border);border-radius:14px;color:var(--text-secondary);font:14px/1.5 system-ui;',
    'display:flex;align-items:center;gap:10px;flex-wrap:wrap}',
    '.account-strip b{color:var(--text-primary);font-weight:700}',
    '.mc-plan-pill{padding:4px 10px;border-radius:999px;background:var(--bg-primary);border:1px solid var(--border);',
    'color:var(--text-primary);font:700 12px system-ui;white-space:nowrap}',
    '.mc-modal{position:fixed;inset:0;z-index:10000;display:grid;place-items:center;background:rgba(0,0,0,.72);padding:12px}',
    '.mc-modal .box{width:min(440px,100%);background:#171b25;border:1px solid #262b38;',
    'border-radius:18px;padding:28px;color:#eef1f7;font:15px/1.55 system-ui;box-shadow:0 20px 60px rgba(0,0,0,.5)}',
    '.mc-modal h2{margin:0 0 8px;font-size:1.4rem}',
    '.mc-modal p{color:#9aa3b5;margin:0 0 16px}',
    '.mc-modal button{display:block;width:100%;margin:8px 0;padding:12px;border:0;border-radius:10px;',
    'cursor:pointer;font:700 14px system-ui;background:#7c5cff;color:#fff}',
    '.mc-modal button.ghost{background:#262b38;color:#eef1f7}',
    '.mc-modal small{display:block;color:#9aa3b5;margin-top:12px;font-size:12px}',
    '@media (max-width: 480px){',
    '.mc-upgrade{padding:6px 10px;font-size:11px}',
    '.mc-menu-btn{padding:6px 9px;font-size:11px}',
    '.mc-menu-panel{right:0;min-width:175px}',
    '.account-strip{font-size:13px;padding:10px 12px}',
    '.mc-modal .box{padding:22px;max-height:calc(100vh - 24px);overflow-y:auto}',
    '.mc-modal h2{font-size:1.2rem}',
    '.mc-modal button{padding:11px;font-size:13px}',
    '}'
  ].join('');
  document.head.appendChild(style);

  var slot = document.getElementById('mc-account-slot');
  var upgradeBtn = document.createElement('button');
  upgradeBtn.className = 'mc-upgrade';
  upgradeBtn.id = 'mc-upgrade';
  upgradeBtn.textContent = 'Upgrade';
  if (slot) slot.insertBefore(upgradeBtn, slot.firstChild);

  var menuBtn = document.getElementById('mc-menu-btn');
  var menuPanel = document.getElementById('mc-menu-panel');
  function closeMenu() {
    if (!menuPanel) return;
    menuPanel.classList.add('hidden');
    if (menuBtn) menuBtn.setAttribute('aria-expanded', 'false');
  }
  if (menuBtn && menuPanel) {
    menuBtn.addEventListener('click', function (e) {
      e.stopPropagation();
      var willOpen = menuPanel.classList.contains('hidden');
      menuPanel.classList.toggle('hidden', !willOpen);
      menuBtn.setAttribute('aria-expanded', String(willOpen));
    });
    document.addEventListener('click', function (e) {
      if (!e.target.closest('.mc-menu')) closeMenu();
    });
  }
  window.closeMcMenu = closeMenu;

  document.getElementById('mc-logout').addEventListener('click', function () {
    localStorage.removeItem('mc_token');
    localStorage.removeItem('mc_email');
    location.replace('/login');
  });

  var connectBtn = document.getElementById('mc-connect-youtube');
  var ytStatusEl = document.getElementById('yt-account-status');
  var ytConnectSettings = document.getElementById('yt-settings-connect');
  var ytDisconnectSettings = document.getElementById('yt-settings-disconnect');

  async function connectYouTube() {
    try {
      var res = await fetch('/api/publish/youtube/connect', { headers: authHeaders() });
      var data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not connect YouTube.');
      window.location.href = data.authorization_url;
    } catch (err) {
      alert(typeof err === 'string' ? err : err.message);
    }
  }

  async function disconnectYouTube() {
    if (!confirm('Disconnect this YouTube account?')) return false;
    try {
      var res = await fetch('/api/publish/youtube/disconnect', {
        method: 'POST', headers: authHeaders()
      });
      if (!res.ok) {
        var data = await res.json();
        throw new Error(data.detail || 'Could not disconnect YouTube.');
      }
      alert('YouTube disconnected.');
      await refreshYouTubeStatus();
      return true;
    } catch (err) {
      alert(typeof err === 'string' ? err : err.message);
      return false;
    }
  }

  window.connectYouTube = connectYouTube;
  window.disconnectYouTube = disconnectYouTube;

  if (connectBtn) {
    connectBtn.addEventListener('click', async function () {
      closeMenu();
      if (connectBtn.dataset.connected === 'true') await disconnectYouTube();
      else await connectYouTube();
    });
  }
  if (ytConnectSettings) ytConnectSettings.addEventListener('click', connectYouTube);
  if (ytDisconnectSettings) ytDisconnectSettings.addEventListener('click', disconnectYouTube);

  async function refreshYouTubeStatus() {
    try {
      var res = await fetch('/api/publish/youtube/status', { headers: authHeaders() });
      var data = await res.json();
      var connected = Boolean(data.connected);
      if (connectBtn) {
        connectBtn.dataset.connected = connected ? 'true' : 'false';
        connectBtn.textContent = connected
          ? 'YouTube: ' + (data.channel_title || 'Connected')
          : 'Connect YouTube';
      }
      if (ytStatusEl) {
        ytStatusEl.textContent = connected
          ? (data.channel_title || 'Connected')
          : (data.youtube_ready === false ? 'Publishing not configured' : 'Not connected');
      }
      if (ytConnectSettings) ytConnectSettings.classList.toggle('hidden', connected);
      if (ytDisconnectSettings) ytDisconnectSettings.classList.toggle('hidden', !connected);
    } catch (err) {
      if (connectBtn) {
        connectBtn.dataset.connected = 'false';
        connectBtn.textContent = 'Connect YouTube';
      }
    }
  }
  window.refreshYouTubeStatus = refreshYouTubeStatus;

  function authHeaders(extra) {
    var h = extra || {};
    if (h instanceof Headers) { h.set('Authorization', 'Bearer ' + token); return h; }
    h['Authorization'] = 'Bearer ' + token;
    return h;
  }

  function showPaywall(message) {
    if (document.getElementById('mc-paywall')) return;
    var modal = document.createElement('div');
    modal.id = 'mc-paywall';
    modal.className = 'mc-modal';
    modal.innerHTML = '<div class="box"><h2>Unlock unlimited clips</h2>' +
      '<p>' + (message || 'You have used your 2 free jobs.') + '</p>' +
      '<button id="mc-pay-once">Pay ₦5,000 for 30 days</button>' +
      '<button class="ghost" id="mc-pay-sub">Subscribe ₦5,000/month (auto-renew)</button>' +
      '<button class="ghost" id="mc-close">Maybe later</button>' +
      '<small>Manual payment gives you 30 days, then you pay again. Auto-renew charges your card every 30 days until you cancel.</small></div>';
    document.body.appendChild(modal);

    document.getElementById('mc-close').addEventListener('click', function () { modal.remove(); });
    document.getElementById('mc-pay-once').addEventListener('click', function () { checkout('once'); });
    document.getElementById('mc-pay-sub').addEventListener('click', function () { checkout('subscribe'); });
  }

  async function checkout(mode) {
    try {
      var res = await fetch('/api/billing/checkout', {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ mode: mode })
      });
      var data = await res.json();
      if (!res.ok) throw new Error(data.detail || data.message || 'Could not start checkout.');
      if (data.authorization_url) location.href = data.authorization_url;
      else if (data.subscription) { location.reload(); }
      else throw new Error('Payment provider did not return a link.');
    } catch (err) {
      alert(err.message);
    }
  }

  var originalFetch = window.fetch;
  window.fetch = function (input, init) {
    init = init || {};
    if (typeof input === 'string' && input.indexOf('/api/') === 0) {
      init.headers = authHeaders(init.headers);
    }
    return originalFetch(input, init).then(function (res) {
      if (res.status === 402) {
        res.clone().json().then(function (body) {
          var detail = body && body.detail;
          showPaywall(typeof detail === 'string' ? detail : (detail && detail.message));
        }).catch(function () { showPaywall(); });
      }
      if (res.status === 401 && input.indexOf('/api/auth/') !== 0) {
        localStorage.removeItem('mc_token');
        location.replace('/login');
      }
      return res;
    });
  };

  document.getElementById('mc-upgrade').addEventListener('click', function () {
    showPaywall('Upgrade for unlimited jobs, HD output and priority rendering.');
  });

  function applyBillingStatus(d) {
    var unlimited = d.plan === 'pro' || d.plan === 'admin';
    var label = d.plan === 'admin' ? 'Admin - Unlimited'
      : d.plan === 'pro' ? 'Pro'
      : 'Free ' + (d.jobs_used || 0) + '/2';
    window.mcPlan = d.plan;
    var planEl = document.getElementById('mc-account-strip');
    if (planEl) {
      var hello = document.createElement('span');
      hello.textContent = 'Hello, ';
      var email = document.createElement('b');
      email.textContent = localStorage.getItem('mc_email') || 'creator';
      hello.appendChild(email);
      var pill = document.createElement('span');
      pill.className = 'mc-plan-pill';
      pill.textContent = label;
      planEl.textContent = '';
      planEl.appendChild(hello);
      planEl.appendChild(pill);
    }
    document.getElementById('mc-upgrade').style.display = unlimited ? 'none' : '';
    document.getElementById('mc-admin').style.display = d.plan === 'admin' ? '' : 'none';
    if (connectBtn) connectBtn.style.display = unlimited ? '' : 'none';
    document.querySelectorAll('.publish-control').forEach(function (el) {
      el.classList.toggle('hidden', !unlimited);
    });
    if (ytStatusEl && !unlimited) ytStatusEl.textContent = 'Pro feature — upgrade to connect';
    if (ytConnectSettings) ytConnectSettings.classList.toggle('hidden', !unlimited);
    if (ytDisconnectSettings) ytDisconnectSettings.classList.add('hidden');
    return d;
  }

  function refreshBillingStatus() {
    return fetch('/api/billing/status')
      .then(function (r) { return r.json(); })
      .then(function (d) {
        applyBillingStatus(d);
        if (d.plan === 'pro' || d.plan === 'admin') refreshYouTubeStatus();
        return d;
      })
      .catch(function () {});
  }

  window.refreshBillingStatus = refreshBillingStatus;
  refreshBillingStatus();
})();
