import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Next 16.5 writes agent instruction files into the project on every dev
  // start; they aren't part of this app.
  agentRules: false,
  experimental: { agentUpgrade: false },
};

export default nextConfig;
