/*
 * Max Clipper site configuration.
 *
 * Fill these in after you create your Supabase and Paystack accounts.
 * Nothing here is a secret: this file is public on GitHub Pages.
 * Never put a Supabase "service_role" key or a Paystack secret key here.
 */
window.MAXCLIPPER_CONFIG = {
  // Public URL where people can use the app (Cloudflare Tunnel or Render URL).
  appUrl: "https://maxclippertool.onrender.com",

  // Supabase project URL and PUBLIC anon key (safe for browser code).
  // Example: https://abcdefghijkl.supabase.co
  supabaseUrl: "https://zthwvsinygbwyzujqzod.supabase.co",
  supabaseAnonKey: "sb_publishable_1nkfEJ7eLX7fr4sBG0rPkw__Ee53daV",

  // Paystack public key (starts with pk_test_ or pk_live_) and a hosted
  // payment link for the Pro plan. Both are public by design.
  paystackPublicKey: "pk_live_615891f62b131ddf3cd0e55f3ce12cb11fb91a81",
  proCheckoutUrl: "https://maxclippertool.onrender.com/login",

  // Demo mode shows sample numbers so you can preview the dashboard before
  // Supabase is connected. Set to false once the keys above are filled in.
  demo: true,
};
