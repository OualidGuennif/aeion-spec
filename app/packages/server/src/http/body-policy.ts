// Spec: knowledge/components/aeion-engine.md
// The API's one request body policy. Elysia parses a body before the handler checks the session and
// before the schema is validated, so this policy, run in its parse step for every route, bounds what
// any caller, signed in or not, can make the server read and build: JSON only, at most 1 MiB, read as
// it streams. The archive upload is the one route that reads its own body (readUploadFormWithin).

import { PayloadTooLargeError, UnsupportedMediaTypeError } from "../openshell/service.ts";

const MIB = 1024 * 1024;

// The largest JSON body a client sends (an interview turn or a card update, with its decision answers)
// is tens of KiB; 1 MiB leaves room for any of them.
export const MAX_JSON_BODY_BYTES = 1 * MIB;

// Routes that read their own body, as the router matches them (a trailing slash included).
const OWN_BODY_ROUTES = [/^\/api\/projects\/[^/]+\/source\/upload\/*$/];

/**
 * Elysia's parse hook for every route. Returns the parsed JSON, or null when there is nothing to parse:
 * no body, a body without a content type (never read, as before), or an empty one. It never returns
 * undefined, so Elysia's own parsers never run. Any other content type is a 415 and a body past
 * MAX_JSON_BODY_BYTES a 413, the body cancelled either way; the 415 and a declared length past the
 * bound read nothing. JSON that does not parse is Elysia's 400. An upload route's body is left unread.
 */
export async function parseRequestBody(request: Request): Promise<unknown> {
  if (OWN_BODY_ROUTES.some((route) => route.test(new URL(request.url).pathname))) return null;
  const body = request.body;
  if (!body) return null;
  const mediaType = (request.headers.get("content-type") ?? "").split(";")[0]!.trim().toLowerCase();
  if (mediaType === "") return null;
  if (mediaType !== "application/json") {
    body.cancel().catch(() => undefined);
    throw new UnsupportedMediaTypeError("Request body must be application/json.");
  }
  const tooLarge = () => new PayloadTooLargeError(`Request body exceeds the ${MAX_JSON_BODY_BYTES / MIB} MiB limit.`);
  if (Number(request.headers.get("content-length")) > MAX_JSON_BODY_BYTES) {
    body.cancel().catch(() => undefined);
    throw tooLarge();
  }
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_JSON_BODY_BYTES) {
        await reader.cancel().catch(() => undefined);
        throw tooLarge();
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  if (total === 0) return null;
  // Decoded as request.json() does: UTF-8, a leading byte order mark dropped.
  return JSON.parse(new TextDecoder().decode(Buffer.concat(chunks, total)));
}
