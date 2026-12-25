/**
 * The built app and just enough API for one listener: no database, no recorder.
 *
 * `GET /api/calls/{id}/audio` answers as the real route does while the audio pass is
 * running: the original first, the processed copy from `READY_MS` after the call was
 * announced. `GET /requests` lists what was served, for the test to read.
 */
import { createReadStream, existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { createServer } from "node:http";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = fileURLToPath(new URL(".", import.meta.url));
const DIST = join(HERE, "..", "dist");
const FIXTURES = join(HERE, "..", "..", "backend", "tests", "fixtures", "audio");
const PORT = Number(process.env.PHONE_PORT ?? 5175);
const READY_MS = 600;
const TYPES = {
  ".html": "text/html",
  ".js": "text/javascript",
  ".css": "text/css",
  ".svg": "image/svg+xml",
  ".woff2": "font/woff2",
  ".json": "application/json",
};

/** Any short recording will do; the smallest of a second or so keeps the test quick. */
const recording = readdirSync(FIXTURES, { recursive: true })
  .map((name) => join(FIXTURES, String(name)))
  .filter((path) => path.endsWith(".mp3") && statSync(path).size > 4_000)
  .sort((a, b) => statSync(a).size - statSync(b).size)[0];
const bytes = readFileSync(recording);

const announced = new Map();
let served = [];

const json = (res, body, status = 200) => {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
};

function audio(req, res, id) {
  const processed = Date.now() - (announced.get(id) ?? 0) >= READY_MS;
  served.push({ id: Number(id), copy: processed ? "processed" : "raw" });
  const headers = {
    "content-type": "audio/mpeg",
    "accept-ranges": "bytes",
    "cache-control": "private, no-cache",
    etag: `"${id}-${processed}"`,
  };
  const range = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range ?? "");
  if (range === null) {
    res.writeHead(200, { ...headers, "content-length": bytes.length });
    res.end(bytes);
    return;
  }
  const start = Number(range[1]);
  const end = range[2] === "" ? bytes.length - 1 : Math.min(Number(range[2]), bytes.length - 1);
  res.writeHead(206, {
    ...headers,
    "content-range": `bytes ${start}-${end}/${bytes.length}`,
    "content-length": end - start + 1,
  });
  res.end(bytes.subarray(start, end + 1));
}

createServer((req, res) => {
  const { pathname } = new URL(req.url, "http://localhost");
  if (pathname === "/requests") return json(res, served);
  if (pathname === "/reset") {
    served = [];
    announced.clear();
    return json(res, {});
  }
  const announce = /^\/announce\/(\d+)$/.exec(pathname);
  if (announce) {
    announced.set(announce[1], Date.now());
    return json(res, {});
  }
  const call = /^\/api\/calls\/(\d+)\/audio$/.exec(pathname);
  if (call) return audio(req, res, call[1]);
  if (pathname === "/api/auth/me")
    return json(res, { user: null, scopes: [], default_listen_categories: [], tz: "UTC" });
  // Every other read is an empty archive.
  if (pathname.startsWith("/api/")) return json(res, { items: [], total: 0, page: 1, page_size: 50 });

  const file = join(DIST, normalize(pathname));
  const path =
    file.startsWith(DIST) && existsSync(file) && statSync(file).isFile() ? file : join(DIST, "index.html");
  res.writeHead(200, { "content-type": TYPES[extname(path)] ?? "application/octet-stream" });
  createReadStream(path).pipe(res);
}).listen(PORT, "127.0.0.1");
