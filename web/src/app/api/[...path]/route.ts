import { NextRequest, NextResponse } from "next/server";

const DEFAULT_INTERNAL_API =
  process.env.NODE_ENV === "production" ? "http://juab-core:8000" : "http://127.0.0.1:8000";

function resolveUpstreamUrl(pathSegments: string[], search: string): string {
  const base = (process.env.INTERNAL_API_BASE_URL || DEFAULT_INTERNAL_API).replace(/\/+$/, "");
  const joined = pathSegments.join("/");
  return `${base}/${joined}${search}`;
}

async function proxyRequest(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
): Promise<NextResponse> {
  const { path } = await context.params;
  const upstreamUrl = resolveUpstreamUrl(path, request.nextUrl.search);

  const headers = new Headers();
  const contentType = request.headers.get("content-type");
  if (contentType) {
    headers.set("content-type", contentType);
  }
  const traceId = request.headers.get("x-trace-id");
  if (traceId) {
    headers.set("x-trace-id", traceId);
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

    const payload = await upstream.arrayBuffer();
    const resHeaders = new Headers();
    for (const key of ["content-type", "content-disposition", "x-content-type-options"]) {
      const val = upstream.headers.get(key);
      if (val) {
        resHeaders.set(key, val);
      }
    }
    return new NextResponse(payload, {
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
