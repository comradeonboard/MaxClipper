/* Account gate, paywall and billing UI for the hosted Max Clipper app. */
(function () {
  'use strict';

  var token = localStorage.getItem('mc_token');
  if (!token) { location.replace('/login'); return; }

  var style = document.createElement('style');
  style.textContent = [
    '.mc-account{position:fixed;top:64px;right:12px;z-index:9999;display:flex;gap:6px;align-items:center;',
    'background:#171b25;border:1px solid #262b38;border-radius:999px;padding:5px 8px 5px 12px;',
    'font:12px system-ui;color:#9aa3b5;box-shadow:0 8px 24px rgba(0,0,0,.3);max-width:calc(100% - 24px)}',
    '.mc-account span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}',
    '.mc-account b{color:#eef1f7;font-weight:600}',
    '.mc-account button,.mc-account a.admin-link{background:#262b38;border:0;color:#eef1f7;border-radius:999px;padding:5px 10px;cursor:pointer;font:12px system-ui;flex:0 0 auto;text-decoration:none}',
    '.mc-account a.admin-link{background:#21d4c2;color:#06110f;font-weight:700}',
    '.mc-account button.up{background:#7c5cff;color:#fff}',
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
    '.mc-account{top:auto;bottom:12px;left:12px;right:12px;justify-content:center;padding:6px}',
    '.mc-account span{font-size:11px;max-width:52vw}',
    '.mc-account button,.mc-account a.admin-link{padding:7px 10px;font-size:12px}',
    '.mc-modal .box{padding:22px;max-height:calc(100vh - 24px);overflow-y:auto}',
    '.mc-modal h2{font-size:1.2rem}',
    '.mc-modal button{padding:11px;font-size:13px}',
    '}'
  ].join('');
  document.head.appendChild(style);

  var widget = document.createElement('div');
  widget.className = 'mc-account';
  widget.innerHTML = '<span id="mc-plan">Account</span>' +
    '<a class="admin-link" id="mc-admin" href="/admin" style="display:none">Analytics</a>' +
    '<button class="up" id="mc-upgrade">Upgrade</button>' +
    '<button id="mc-logout">Log out</button>';
  document.body.appendChild(widget);

  document.getElementById('mc-logout').addEventListener('click', function () {
    localStorage.removeItem('mc_token');
    localStorage.removeItem('mc_email');
    location.replace('/login');
  });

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
    var planEl = document.getElementById('mc-plan');
    if (!planEl) return d;
    planEl.innerHTML = 'Hello, <b>' +
      (localStorage.getItem('mc_email') || 'creator') + '</b> &middot; ' + label;
    document.getElementById('mc-upgrade').style.display = unlimited ? 'none' : '';
    document.getElementById('mc-admin').style.display = d.plan === 'admin' ? '' : 'none';
    return d;
  }

  function refreshBillingStatus() {
    return fetch('/api/billing/status')
      .then(function (r) { return r.json(); })
      .then(applyBillingStatus)
      .catch(function () {});
  }

  window.refreshBillingStatus = refreshBillingStatus;
  refreshBillingStatus();
})();
