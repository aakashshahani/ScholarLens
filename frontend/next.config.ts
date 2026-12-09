import type { NextConfig } from "next";

// Who may frame the app. The portfolio at aakashshahani.github.io embeds the
// live site in an iframe, so this is an allowlist rather than X-Frame-Options:
// DENY (which can't name another origin). Override with FRAME_ANCESTORS.
const frameAncestors = process.env.FRAME_ANCESTORS || "'self' https://aakashshahani.github.io";

const securityHeaders = [
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  // Only frame-ancestors: a script/style CSP needs Next's inline scripts
  // handled first, so it is not enforced here.
  { key: "Content-Security-Policy", value: `frame-ancestors ${frameAncestors}` },
];

const nextConfig: NextConfig = {
  // Next 16.5 writes agent instruction files into the project on every dev
  // start; they aren't part of this app.
  agentRules: false,
  experimental: { agentUpgrade: false },
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders }];
  },
};

export default nextConfig;
