import fs from "node:fs";
import path from "node:path";
import { loadEnvConfig } from "@next/env";
import type { NextConfig } from "next";

// Load frontend/proxy vars from the shared repo-root `.env` during local dev/build
// without overriding explicit process env or `web/.env.local`.
function loadRootEnv(): void {
  const rootDir = path.resolve(process.cwd(), "..");
  if (!fs.existsSync(path.join(rootDir, ".env"))) return;
  const previousEnv = new Map<string, string | undefined>();
  for (const [key, value] of Object.entries(process.env)) {
    previousEnv.set(key, value);
  }
  const { parsedEnv } = loadEnvConfig(rootDir, process.env.NODE_ENV !== "production", {
    info: () => {},
    error: () => {},
  });
  if (parsedEnv) {
    for (const [key, value] of Object.entries(parsedEnv)) {
      if (previousEnv.get(key) === undefined && value !== undefined) {
        process.env[key] = value;
      }
    }
  }
  for (const [key, prevValue] of previousEnv.entries()) {
    if (prevValue !== undefined) {
      process.env[key] = prevValue;
    }
  }
}

loadRootEnv();

const nextConfig: NextConfig = {
  output: "standalone",
  outputFileTracingRoot: path.resolve(process.cwd()),
};

export default nextConfig;
