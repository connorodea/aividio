import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  turbopack: { root: import.meta.dirname },
  // Self-contained server bundle for the production container (web/Dockerfile).
  output: "standalone",
};

export default nextConfig;
