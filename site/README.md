# Max Clipper - website + admin dashboard

This folder is a **static site** for GitHub Pages. It does not contain the video app.
It gives you:

- `index.html` - public landing page with pricing, FAQ and a waiting list
- `admin.html` - private admin dashboard with login, visitor stats, jobs, signups and payments
- `supabase/schema.sql` - the database tables and security rules the dashboard reads from

Everything works with **₦0 monthly cost** using free tiers.

---

## 1. Preview it right now (no accounts needed)

Open `site/index.html` in a browser. Open `site/admin.html`, click **Preview with demo
data**, and you'll see what the real dashboard will look like. Demo numbers are fake and
labelled `DEMO DATA`.

## 2. Create the database (free)

1. Create a free project at **https://supabase.com**.
2. In **SQL Editor → New query**, paste the whole contents of `supabase/schema.sql` and click **Run**.
3. In **Authentication → Providers → Email**, make sure Email sign-in is enabled.
4. In **Authentication → Users → Add user**, create your admin email + password. Confirm the email if Supabase asks.
5. At the bottom of `schema.sql`, change `you@example.com` to that same admin email and run that last `INSERT` line again. Without this, sign-in will say "This account is not an admin."

## 3. Fill in the config

Open `assets/config.js` and set:

```js
appUrl: "https://your-public-app-url",        // later, from Cloudflare Tunnel or Render
supabaseUrl: "https://xxxx.supabase.co",      // from Supabase → Settings → API
supabaseAnonKey: "eyJ...",                    // the "anon / public" key - safe in browser code
proCheckoutUrl: "",                           // your Paystack payment link, when ready
paystackPublicKey: "",                        // pk_test_... or pk_live_...
demo: false,
```

> Never put a Supabase `service_role` key or a Paystack secret key in this file.
> This file is public.

## 4. Paystack setup (for real payments)

In Paystack dashboard, open **Settings -> Webhooks** and add this URL:

`https://counsel-deborah-editor-been.trycloudflare.com/api/billing/webhook`

Select the `charge.success`, `subscription.renewed`, `subscription.expired`, `subscription.cancelled` and `invoice.payment_failed` events. The webhook is what upgrades a user after payment.

The ₦5,000 monthly plan code is stored privately on the app server, never in this public site.

## 5. Put it on GitHub Pages

1. GitHub repo → **Settings → Pages → Build and deployment → Source: GitHub Actions**.
2. Push this branch. The workflow in `.github/workflows/deploy-pages.yml` publishes the `site/` folder.
3. Your site will be at `https://comradeonboard.github.io/MaxClipper/`.

## 6. What still needs to be built

The dashboard currently **reads** from Supabase. The video app still needs to **write** to it:

| Event | Meaning |
|---|---|
| `page_view` | someone opened the app |
| `signup` | someone created an account |
| `job_started` / `job_completed` | a clip job began / finished |
| `payment` | a Paystack payment was verified |

That wiring (login, usage limits, Paystack webhook) is the next phase of work. Until then
the real dashboard will show empty tables - which is correct and expected.
