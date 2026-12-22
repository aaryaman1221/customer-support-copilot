import type { NextConfig } from "next";

const api = process.env.COPILOT_API_URL ?? "http://127.0.0.1:8000";
const config: NextConfig = {
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${api}/:path*` }];
  },
  devIndicators: false,
  // Keep this repository's contributor instructions in its root AGENTS.md.
  agentRules: false,
  experimental: { agentUpgrade: false },
};

export default config;
