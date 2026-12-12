// Spec: knowledge/components/aeion-engine.md

import { app } from "./app.ts";
import { trustedProxyHopsNotice } from "./auth/limits.ts";
import { stopLoopbackRelayServer } from "./relay/context-relay.ts";

const port = Number(process.env.AEION_API_PORT || 4171);

// Elysia shares the port by default; a second instance must fail instead of silently splitting traffic.
// The body bound is the server's own: a streamed request carries no content-length to check. It matches
// the 105 MiB the web proxy forwards on every route, plus 1 MiB of slack.
const server = app.listen({
  hostname: "127.0.0.1",
  port,
  idleTimeout: 255,
  reusePort: false,
  maxRequestBodySize: 106 * 1024 * 1024,
});

console.log(
  `[aeion-spec] Elysia API listening on http://127.0.0.1:${server.server?.port ?? port}`,
);

// Without a trusted proxy hop, the per-client limits see one client behind the local Next: say so once.
const proxyNotice = trustedProxyHopsNotice(process.env.AEION_TRUSTED_PROXY_HOPS);
if (proxyNotice) console.warn(proxyNotice);

for (const sig of ["SIGINT", "SIGTERM"] as const) {
  process.on(sig, () => {
    stopLoopbackRelayServer();
    process.exit(0);
  });
}
