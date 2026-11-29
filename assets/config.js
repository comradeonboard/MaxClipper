/*
 * Max Clipper site configuration.
 *
 * Fill these in after you create your Supabase and Paystack accounts.
 * Nothing here is a secret: this file is public on GitHub Pages.
 * Never put a Supabase "service_role" key or a Paystack secret key here.
 */
window.MAXCLIPPER_CONFIG = {
  // The landing page is the public entry point. This button opens sign-in first,
  // then the app after the user logs in. The Render root redirects back here.
  appUrl: "https://maxclippertool.onrender.com/login",

  // Supabase project URL and PUBLIC anon key (safe for browser code).
  // Example: https://abcdefghijkl.supabase.co
  supabaseUrl: "https://zthwvsinygbwyzujqzod.supabase.co",
  supabaseAnonKey: "sb_publishable_1nkfEJ7eLX7fr4sBG0rPkw__Ee53daV",

  // Paystack public key (starts with pk_test_ or pk_live_) and a hosted
  // payment link for the Pro plan. Both are public by design.
  paystackPublicKey: "pk_live_615891f62b131ddf3cd0e55f3ce12cb11fb91a81",
  proCheckoutUrl: "https://maxclippertool.onrender.com/login",

  // Live data only. No demo/sample numbers on the public site.
  demo: false,
};
