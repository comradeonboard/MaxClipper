(function () {
  "use strict";

  const cfg = window.MAXCLIPPER_CONFIG || {};
  const url = (cfg.supabaseUrl || "").replace(/\/$/, "");
  const key = cfg.supabaseAnonKey || "";
  const configured = Boolean(url && key);

  const $ = (id) => document.getElementById(id);
  const loginView = $("login-view");
  const dashboardView = $("dashboard-view");
  const loginMsg = $("login-msg");
  let accessToken = "";
  let isDemo = false;

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function prettyDate(value) {
    try {
      const d = new Date(value);
      return d.toLocaleString(undefined, {
        month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
      });
    } catch (e) {
      return String(value || "");
    }
  }

  function money(amount, currency) {
    const n = Number(amount) || 0;
    try {
      return new Intl.NumberFormat(undefined, {
        style: "currency", currency: currency || "NGN", maximumFractionDigits: 0,
      }).format(n);
    } catch (e) {
      return currency + " " + n.toFixed(0);
    }
  }

  // ---------- Demo data (only used in demo mode) ----------
  function demoData() {
    const now = Date.now();
    const hour = 3600 * 1000;
    const day = 24 * hour;
    const visitors = ["demo-1", "demo-2", "demo-3", "demo-4", "demo-5", "demo-6"];
    const events = [];
    for (let i = 0; i < 40; i++) {
      events.push({
        created_at: new Date(now - i * day / 6).toISOString(),
        event_type: ["page_view", "page_view", "job_started", "job_completed", "signup"][i % 5],
        user_id: visitors[i % visitors.length],
        metadata: { path: i % 3 === 0 ? "/pricing" : "/" },
      });
    }
    return {
      events: events,
      profiles: [
        { created_at: new Date(now - 2 * hour).toISOString(), email: "ada@example.com", plan: "free", credits: 3 },
        { created_at: new Date(now - 8 * hour).toISOString(), email: "tunde@example.com", plan: "pro", credits: 500 },
        { created_at: new Date(now - 1 * day).toISOString(), email: "zainab@example.com", plan: "free", credits: 1 },
      ],
      payments: [
        { created_at: new Date(now - 8 * hour).toISOString(), reference: "DEMO-1042", amount: 5000, status: "paid" },
        { created_at: new Date(now - 2 * day).toISOString(), reference: "DEMO-1039", amount: 5000, status: "paid" },
      ],
    };
  }

  // ---------- Supabase REST ----------
  async function sbGet(query) {
    const res = await fetch(url + "/rest/v1/" + query, {
      headers: {
        apikey: key,
        Authorization: "Bearer " + (accessToken || key),
      },
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  async function signIn(email, password) {
    const res = await fetch(url + "/auth/v1/token?grant_type=password", {
      method: "POST",
      headers: { apikey: key, "Content-Type": "application/json" },
      body: JSON.stringify({ email: email, password: password }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.msg || body.message || ("HTTP " + res.status));
    accessToken = body.access_token;

    // Only allow people listed in the admin allowlist table.
    const admins = await sbGet("admin_emails?select=email&email=eq." + encodeURIComponent(email));
    if (!admins.length) {
      accessToken = "";
      throw new Error("This account is not an admin. Add your email to the admin_emails table.");
    }
  }

  async function liveData() {
    const [events, profiles, payments] = await Promise.all([
      sbGet("events?select=created_at,event_type,user_id,metadata&order=created_at.desc&limit=200"),
      sbGet("profiles?select=created_at,email,plan,credits&order=created_at.desc&limit=100"),
      sbGet("payments?select=created_at,reference,amount,status&order=created_at.desc&limit=100"),
    ]);
    return { events: events, profiles: profiles, payments: payments };
  }

  // ---------- Rendering ----------
  function uniqueBy(rows, field) {
    return new Set(rows.map((r) => r[field]).filter(Boolean)).size;
  }

  function render(data) {
    const views = data.events.filter((e) => e.event_type === "page_view");
    const today = new Date().toISOString().slice(0, 10);
    const todayViews = views.filter((e) => String(e.created_at).slice(0, 10) === today);
    const completed = data.events.filter((e) => e.event_type === "job_completed");
    const revenue = data.payments
      .filter((p) => p.status === "paid")
      .reduce((sum, p) => sum + (Number(p.amount) || 0), 0);

    $("stat-visitors-today").textContent = uniqueBy(todayViews, "user_id");
    $("stat-visitors").textContent = uniqueBy(views, "user_id");
    $("stat-jobs").textContent = completed.length;
    $("stat-revenue").textContent = money(revenue, "NGN");

    // 7-day bar chart
    const days = [];
    for (let i = 6; i >= 0; i--) {
      const d = new Date(Date.now() - i * 86400000);
      const iso = d.toISOString().slice(0, 10);
      const count = views.filter((e) => String(e.created_at).slice(0, 10) === iso).length;
      days.push({
        label: d.toLocaleDateString(undefined, { weekday: "short" }),
        count: count,
      });
    }
    const max = Math.max(1, ...days.map((d) => d.count));
    $("bar-chart").innerHTML = days.map((d) =>
      '<div class="bar-col"><div class="bar" style="height:' +
      Math.max(4, Math.round((d.count / max) * 100)) + '%" title="' +
      esc(d.count) + ' visitors"></div><span>' + esc(d.label) +
      '</span><small>' + esc(d.count) + '</small></div>'
    ).join("");

    $("events-body").innerHTML = data.events.slice(0, 15).map((e) =>
      "<tr><td>" + esc(prettyDate(e.created_at)) + "</td><td><span class=\"tag\">" +
      esc(e.event_type) + "</span></td><td>" + esc(e.user_id || "anonymous") +
      "</td><td>" + esc((e.metadata && e.metadata.path) || "") + "</td></tr>"
    ).join("") || '<tr><td colspan="4" class="empty">No activity yet.</td></tr>';

    $("profiles-body").innerHTML = data.profiles.slice(0, 15).map((p) =>
      "<tr><td>" + esc(prettyDate(p.created_at)) + "</td><td>" + esc(p.email) +
      "</td><td><span class=\"tag\">" + esc(p.plan) + "</span></td><td>" +
      esc(p.credits) + "</td></tr>"
    ).join("") || '<tr><td colspan="4" class="empty">No signups yet.</td></tr>';

    $("payments-body").innerHTML = data.payments.slice(0, 15).map((p) =>
      "<tr><td>" + esc(prettyDate(p.created_at)) + "</td><td>" + esc(p.reference) +
      "</td><td>" + esc(money(p.amount, "NGN")) + "</td><td><span class=\"tag " +
      (p.status === "paid" ? "tag-ok" : "") + "\">" + esc(p.status) + "</span></td></tr>"
    ).join("") || '<tr><td colspan="4" class="empty">No payments yet.</td></tr>';
  }

  function showDashboard(demo) {
    isDemo = demo;
    loginView.classList.add("hidden");
    dashboardView.classList.remove("hidden");
    $("demo-badge").classList.toggle("hidden", !demo);
    $("dash-subtitle").textContent = demo
      ? "Preview data - connect Supabase to see real visitors."
      : "Live numbers from your app.";
  }

  async function renderWorkerStatus() {
    const el = $("worker-status");
    if (isDemo || !accessToken) {
      el.classList.add("hidden");
      return;
    }
    try {
      const res = await fetch("/api/worker/status", {
        headers: { Authorization: "Bearer " + accessToken },
      });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const info = await res.json();
      const queued = Number(info.queued_jobs) || 0;
      el.classList.remove("hidden");
      el.classList.toggle("online", Boolean(info.online));
      el.classList.toggle("offline", !info.online);
      el.textContent = info.online
        ? "Worker online · " + queued + " queued · last seen " +
          (info.age_seconds == null ? "just now" : info.age_seconds + "s ago")
        : "Worker offline · " + queued + " queued";
    } catch (err) {
      el.classList.remove("hidden", "online");
      el.classList.add("offline");
      el.textContent = "Worker status unavailable · " + err.message;
    }
  }

  async function load() {
    try {
      render(isDemo ? demoData() : await liveData());
      await renderWorkerStatus();
    } catch (err) {
      loginMsg.textContent = "Could not load data: " + err.message;
      loginMsg.className = "form-msg warn";
    }
  }

  // ---------- Events ----------
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    loginMsg.textContent = "Signing in…";
    loginMsg.className = "form-msg";
    if (!configured) {
      loginMsg.textContent = "Supabase is not configured yet. Open assets/config.js and fill in the URL and anon key, or use the demo preview.";
      loginMsg.className = "form-msg warn";
      return;
    }
    try {
      await signIn($("admin-email").value.trim(), $("admin-password").value);
      showDashboard(false);
      await load();
    } catch (err) {
      loginMsg.textContent = err.message;
      loginMsg.className = "form-msg warn";
    }
  });

  $("demo-btn").addEventListener("click", async () => {
    showDashboard(true);
    await load();
  });

  $("refresh-btn").addEventListener("click", load);

  $("logout-btn").addEventListener("click", () => {
    accessToken = "";
    isDemo = false;
    dashboardView.classList.add("hidden");
    loginView.classList.remove("hidden");
    loginMsg.textContent = "";
  });

  // Keep the demo preview available until real data is flowing.
  if (cfg.demo === true) {
    $("demo-btn").classList.remove("hidden");
  } else {
    $("demo-btn").classList.add("hidden");
  }
})();
