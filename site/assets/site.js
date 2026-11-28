(function () {
  const cfg = window.MAXCLIPPER_CONFIG || {};
  const appUrl = (cfg.appUrl || "").trim();

  // Wire up the "Open the app" buttons.
  document.querySelectorAll("#open-app, #free-app-btn").forEach((el) => {
    if (appUrl) {
      el.href = appUrl;
      el.removeAttribute("aria-disabled");
      el.classList.remove("disabled");
    } else {
      el.addEventListener("click", (e) => e.preventDefault());
      el.classList.add("disabled");
    }
  });

  const appNote = document.getElementById("app-note");
  if (appNote && appUrl) {
    appNote.textContent = "Free to start. No card needed for the free plan.";
  }

  // Wire up the Pro button.
  const proBtn = document.getElementById("pro-btn");
  if (proBtn) {
    const checkout = (cfg.proCheckoutUrl || "").trim();
    if (checkout) {
      proBtn.href = checkout;
      proBtn.textContent = "Get Pro";
      proBtn.removeAttribute("aria-disabled");
      proBtn.classList.remove("disabled");
    } else {
      proBtn.addEventListener("click", (e) => e.preventDefault());
      proBtn.classList.add("disabled");
    }
  }

  // Waiting list. Stored in Supabase when configured; otherwise be honest
  // that the list is not live yet instead of pretending to save an email.
  const form = document.getElementById("waitlist-form");
  if (form) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const msg = document.getElementById("waitlist-msg");
      const email = document.getElementById("waitlist-email").value.trim();
      const url = (cfg.supabaseUrl || "").replace(/\/$/, "");
      const key = cfg.supabaseAnonKey || "";

      if (!url || !key) {
        msg.textContent = "The waiting list is not connected yet — please check back soon.";
        msg.className = "form-msg warn";
        return;
      }

      msg.textContent = "Joining…";
      msg.className = "form-msg";
      try {
        const res = await fetch(url + "/rest/v1/waitlist", {
          method: "POST",
          headers: {
            apikey: key,
            Authorization: "Bearer " + key,
            "Content-Type": "application/json",
            Prefer: "return=minimal",
          },
          body: JSON.stringify({ email: email }),
        });
        if (!res.ok) throw new Error("HTTP " + res.status);
        msg.textContent = "You're on the list. We'll be in touch!";
        msg.className = "form-msg ok";
        form.reset();
      } catch (err) {
        msg.textContent = "Could not save that email right now. Please try again later.";
        msg.className = "form-msg warn";
      }
    });
  }
})();
