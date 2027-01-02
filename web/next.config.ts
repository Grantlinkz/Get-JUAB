import fs from "node:fs";
import path from "node:path";
import type { NextConfig } from "next";

function parseDotenvFile(filePath: string): Record<string, string> {
  if (!fs.existsSync(filePath)) return {};
  const content = fs.readFileSync(filePath, "utf8");
  const parsed: Record<string, string> = {};
  for (const rawLine of content.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const withoutExport = trimmed.startsWith("export ")
      ? trimmed.slice("export ".length).trimStart()
      : trimmed;
    const eqIndex = withoutExport.indexOf("=");
    if (eqIndex <= 0) continue;
    const key = withoutExport.slice(0, eqIndex).trim();
    if (!key) continue;
    let value = withoutExport.slice(eqIndex + 1).trim();
    if (value.startsWith('"') && value.endsWith('"') && value.length >= 2) {
      value = value
        .slice(1, -1)
        .replace(/\\n/g, "\n")
        .replace(/\\r/g, "\r")
        .replace(/\\t/g, "\t")
        .replace(/\\"/g, '"')
        .replace(/\\\\/g, "\\");
    } else if (value.startsWith("'") && value.endsWith("'") && value.length >= 2) {
      value = value.slice(1, -1);
    } else {
      const commentIndex = value.search(/\s+#/);
      if (commentIndex !== -1) {
        value = value.slice(0, commentIndex).trimEnd();
      }
    }
    parsed[key] = value;
  }
  return parsed;
}

// Load frontend/proxy vars from the shared repo-root `.env` independently of Next.js's
// `loadEnvConfig` cache, without overriding explicit shell env or `web/.env.local`.
function loadRootEnv(): void {
  const webDir = path.resolve(process.cwd());
  const rootDir = path.resolve(webDir, "..");
  const rootEnv = parseDotenvFile(path.join(rootDir, ".env"));
  const webLocalEnv = parseDotenvFile(path.join(webDir, ".env.local"));
  for (const [key, value] of Object.entries(rootEnv)) {
    if (process.env[key] === undefined && !Object.hasOwn(webLocalEnv, key)) {
      process.env[key] = value;
    }
  }
}

loadRootEnv();

const nextConfig: NextConfig = {
  output: "standalone",
  outputFileTracingRoot: path.resolve(process.cwd()),
};

export default nextConfig;
