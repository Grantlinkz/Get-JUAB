import { auth } from "@clerk/nextjs/server";
import { NextRequest, NextResponse } from "next/server";

const DEFAULT_INTERNAL_API =
  process.env.NODE_ENV === "production" ? "http://juab-core:8000" : "http://127.0.0.1:8000";

const PUBLIC_API_PATHS = new Set(["healthz", "ready"]);
const ALLOWED_TENANT_PREFIXES = [
  "v1/leads",
  "v1/resumes",
  "v1/me",
  "v1/api-keys",
  "v1/billing",
  "v1/observability/summary",
];

function canonicalizePathname(pathname: string): string {
  const trimmed = pathname.replace(/^\/+/, "");
  return trimmed;
}

function isAllowedProxyPath(pathname: string): boolean {
  const normalized = canonicalizePathname(pathname);
  if (PUBLIC_API_PATHS.has(normalized)) {
    return true;
  }
  return ALLOWED_TENANT_PREFIXES.some(
    (prefix) => normalized === prefix || normalized.startsWith(`${prefix}/`),
  );
}

function resolveUpstreamUrl(pathSegments: string[], search: string): URL | null {
  const base = (process.env.INTERNAL_API_BASE_URL || DEFAULT_INTERNAL_API).replace(/\/+$/, "");
  const baseUrl = new URL(`${base}/`);
  const decodedSegments: string[] = [];
  for (const seg of pathSegments) {
    let decoded: string;
    try {
      decoded = decodeURIComponent(seg);
    } catch {
      return null;
    }
    if (decoded.includes("/") || decoded.includes("\\")) {
      return null;
    }
    decodedSegments.push(decoded);
  }
  const joined = decodedSegments.join("/");
  const upstreamUrl = new URL(`/${joined}${search}`, baseUrl);
  if (upstreamUrl.origin !== baseUrl.origin) {
    return null;
  }
  return upstreamUrl;
}

async function proxyRequest(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  const { path } = await context.params;
  const upstreamUrl = resolveUpstreamUrl(path, request.nextUrl.search);
  if (upstreamUrl === null) {
    return NextResponse.json(
      { error_code: "http_400", message: "Invalid proxy path" },
      { status: 400 },
    );
  }
  const canonicalPath = canonicalizePathname(upstreamUrl.pathname);
  if (!isAllowedProxyPath(canonicalPath)) {
    return NextResponse.json(
      { error_code: "http_404", message: "Route not exposed via public proxy" },
      { status: 404 },
    );
  }
  const isPublic = PUBLIC_API_PATHS.has(canonicalPath);
  const authMode = process.env.NEXT_PUBLIC_AUTH_MODE || "clerk";

  const headers = new Headers();
  if (!isPublic && authMode !== "single_tenant") {
    const { getToken } = await auth();
    const token = await getToken();
    if (!token) {
      return NextResponse.json(
        { error_code: "http_401", message: "Authentication required" },
        { status: 401 },
      );
    }
    headers.set("authorization", `Bearer ${token}`);
  }

  const contentType = request.headers.get("content-type");
  if (contentType) {
    headers.set("content-type", contentType);
  }
  const traceId = request.headers.get("x-trace-id");
  if (traceId) {
    headers.set("x-trace-id", traceId);
  }
  const idempotencyKey = request.headers.get("idempotency-key");
  if (idempotencyKey) {
    headers.set("idempotency-key", idempotencyKey);
  }

  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  const body = hasBody ? await request.arrayBuffer() : undefined;

  try {
    const upstream = await fetch(upstreamUrl, {
      method: request.method,
      headers,
      body,
      cache: "no-store",
    });

    const responseBody = upstream.status === 204 ? null : await upstream.arrayBuffer();
    const resHeaders = new Headers();
    for (const key of ["content-type", "content-disposition", "x-content-type-options"]) {
      const val = upstream.headers.get(key);
      if (val) {
        resHeaders.set(key, val);
      }
    }
    return new NextResponse(responseBody, {
      status: upstream.status,
      headers: resHeaders,
    });
  } catch {
    return NextResponse.json(
      { error_code: "upstream_unavailable", message: "juab-core API is unreachable" },
      { status: 502 },
    );
  }
}

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  return proxyRequest(request, context);
}

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  return proxyRequest(request, context);
}

export async function PUT(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  return proxyRequest(request, context);
}

export async function PATCH(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  return proxyRequest(request, context);
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  return proxyRequest(request, context);
}
