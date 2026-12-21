import { expect, test } from "@playwright/test";
import nextConfig from "../next.config";

test("CSP permits eval only in development", async () => {
  const env: Record<string, string | undefined> = process.env;
  const previous = env.NODE_ENV;
  try {
    const policies: string[] = [];
    for (const mode of ["development", "production", "test", undefined]) {
      if (mode === undefined) delete env.NODE_ENV;
      else env.NODE_ENV = mode;
      const rules = await nextConfig.headers!();
      const policy = rules[0].headers.find((header) => header.key === "Content-Security-Policy")!.value;
      const script = policy.split("; ").find((directive) => directive.startsWith("script-src "))!;
      expect(script.includes("'unsafe-eval'")).toBe(mode === "development");
      policies.push(policy.split("; ").filter((directive) => !directive.startsWith("script-src ")).join("; "));
    }
    expect(policies[0]).toBe(policies[1]);
    expect(policies[1]).toBe(policies[2]);
    expect(policies[2]).toBe(policies[3]);
  } finally {
    if (previous === undefined) delete env.NODE_ENV;
    else env.NODE_ENV = previous;
  }
});
