import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  turbopack: { root: import.meta.dirname },
  // Self-contained server bundle for the production container (web/Dockerfile).
  output: "standalone",
  poweredByHeader: false,
  // Next development logs include the request URL. Share, magic-link, welcome, and login URLs can contain tokens.
  logging: {
    incomingRequests: {
      ignore: [/^\/published\//, /^\/login(?:\?|$)/, /^\/auth\/magic(?:\?|$)/, /^\/welcome(?:\?|$)/],
    },
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          {
            key: "Content-Security-Policy",
            // Next injects inline bootstrap scripts, hence 'unsafe-inline' for scripts; media comes from the API
            // origin (same host behind nginx) and blob: for previews. connect-src allows this computer's loopback
            // for "Voicebox on this computer" (lib/localVoicebox.ts), which the browser calls directly.
            value: [
              "default-src 'self'",
              process.env.NODE_ENV === "development"
                ? "script-src 'self' 'unsafe-inline' 'unsafe-eval'"
                : "script-src 'self' 'unsafe-inline'",
              "style-src 'self' 'unsafe-inline'",
              "img-src 'self' data: blob:",
              "media-src 'self' blob:",
              "connect-src 'self' http://127.0.0.1:* http://localhost:* https://127.0.0.1:* https://localhost:*",
              "frame-ancestors 'none'",
              "base-uri 'none'",
              "form-action 'self'",
              "object-src 'none'",
            ].join("; "),
          },
        ],
      },
    ];
  },
};

export default nextConfig;
