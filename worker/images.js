// Photo Scout image Worker: the logic, with no Cloudflare in it.
//
// Serves a gallery's photographs out of a private S3-compatible bucket, and
// only to visitors Ghost would show the gallery to. images-worker.js is the
// Cloudflare part; everything here runs the same under Node, which is how
// tests/_selftest_image_worker.py exercises it.
//
// The rule is Ghost's own. A visitor without a pass is checked by fetching the
// gallery page from Ghost with their sign-in cookie: if Ghost includes the
// gallery, the visitor may see its photographs, and gets a signed pass for that
// gallery so the rest of the visit costs one HMAC per image. Members, paid,
// tiers, and any change made later in Ghost admin all follow, because none of
// it is decided here.

export const DEFAULT_PREFIX = '/psc-img';
const DEFAULT_TTL = 3600;          // seconds a pass lasts
const ANON_TTL = 300;              // seconds a signed-out answer is reused
const EMPTY_SHA256 = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855';

const SLUG = '[a-z0-9](?:[a-z0-9-]{0,189}[a-z0-9])?';
const IMAGE_FILE = /^psc-[0-9a-f]{16}-[0-9a-f]{8}-[tp]\.jpg$/;
const CHECK_FILE = /^psc-check-[0-9a-f]{32}\.txt$/;
// A page address a pass may be checked against: lower-case path segments with
// a trailing slash, the shape of every Ghost page and draft preview.
const PAGE_PATH = /^\/(?:[a-z0-9_-]{1,100}\/){1,4}$/;
const MEMBER_COOKIES = ['ghost-members-ssr', 'ghost-members-ssr.sig'];

const enc = new TextEncoder();

// ---------------------------------------------------------------------------
// What was asked for
// ---------------------------------------------------------------------------

function cleanPrefix(prefix) {
  const p = '/' + String(prefix || DEFAULT_PREFIX).replace(/^\/+|\/+$/g, '');
  return p === '/' ? '' : p;
}

// { kind: 'image' | 'pass' | 'check', slug, file } or null for anything else.
// Everything this Worker will ever serve matches one of three shapes; the rest
// is a 404 without reaching the bucket, so it cannot be asked to list or fetch
// anything the publisher did not put there.
export function parseTarget(pathname, prefix) {
  const base = cleanPrefix(prefix);
  if (!pathname.startsWith(base + '/')) return null;
  const rest = pathname.slice(base.length + 1);
  const parts = rest.split('/');
  if (parts.length !== 2) return null;
  const [dir, file] = parts;
  if (dir === '_check') {
    return CHECK_FILE.test(file) ? { kind: 'check', slug: null, file } : null;
  }
  if (!new RegExp('^' + SLUG + '$').test(dir)) return null;
  if (file === '_pass') return { kind: 'pass', slug: dir, file: null };
  if (IMAGE_FILE.test(file)) return { kind: 'image', slug: dir, file };
  return null;
}

export function objectKey(folder, target) {
  const f = String(folder || '').replace(/^\/+|\/+$/g, '');
  const tail = target.kind === 'check' ? `_check/${target.file}`
                                       : `${target.slug}/${target.file}`;
  return f ? `${f}/${tail}` : tail;
}

// The page to check a pass against. The gallery says where it is open, which
// covers a draft preview or a custom route; anything not shaped like a Ghost
// page address falls back to /<slug>/.
export function pagePath(slug, from) {
  if (from && from.length <= 400 && PAGE_PATH.test(from) && !from.includes('//'))
    return from;
  return `/${slug}/`;
}

// ---------------------------------------------------------------------------
// The pass
// ---------------------------------------------------------------------------

function b64url(bytes) {
  let s = '';
  for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function unb64url(text) {
  const s = text.replace(/-/g, '+').replace(/_/g, '/');
  const bin = atob(s + '='.repeat((4 - (s.length % 4)) % 4));
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function hmacKey(secret) {
  return crypto.subtle.importKey('raw', enc.encode(secret),
                                 { name: 'HMAC', hash: 'SHA-256' }, false,
                                 ['sign', 'verify']);
}

// "<expiry seconds>.<signature>". The signature covers the gallery as well as
// the time, so a pass for one gallery is worthless against another.
export async function signPass(secret, slug, expires) {
  const sig = await crypto.subtle.sign('HMAC', await hmacKey(secret),
                                       enc.encode(`${slug}.${expires}`));
  return `${expires}.${b64url(sig)}`;
}

export async function verifyPass(secret, slug, value, nowSeconds) {
  if (!value || value.length > 200) return false;
  const m = /^(\d{1,12})\.([A-Za-z0-9_-]{43})$/.exec(value);
  if (!m) return false;
  if (Number(m[1]) <= nowSeconds) return false;
  let sig;
  try { sig = unb64url(m[2]); } catch (e) { return false; }
  // subtle.verify compares in constant time.
  return crypto.subtle.verify('HMAC', await hmacKey(secret), sig,
                              enc.encode(`${slug}.${m[1]}`));
}

export function passCookieName(slug) { return `psc-pass-${slug}`; }

// Where a photograph is kept in Cloudflare's cache: its own path plus a value
// only this Worker can compute. Cloudflare's ordinary cache answers by the
// address a browser asked for, so if the Worker were ever skipped - a request
// limit set to fail open, a route disabled or mistyped - no browser's address
// would match a stored copy, and nothing would be served without a pass.
//
// The value is an HMAC of the path, labeled so it can never equal anything a
// pass signs (a pass signs "<gallery>.<expiry>", and a gallery name cannot
// contain "|"). It reveals nothing about the secret, and it never leaves the
// Worker. Changing PASS_SECRET moves every copy to a new address, which also
// empties this cache.
export async function cacheKeyFor(secret, origin, pathname) {
  const sig = await crypto.subtle.sign('HMAC', await hmacKey(secret),
                                       enc.encode(`cache|${pathname}`));
  return new Request(`${origin}${pathname}?psc-cache=${b64url(sig)}`);
}

export function readCookie(header, name) {
  for (const part of String(header || '').split(';')) {
    const i = part.indexOf('=');
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return '';
}

// Only Ghost's own sign-in cookies go to Ghost, and nothing else the browser
// happens to hold for the site.
export function memberCookie(header) {
  return MEMBER_COOKIES
    .map((n) => [n, readCookie(header, n)])
    .filter(([, v]) => v && /^[\x21-\x7e]{1,4096}$/.test(v) && !v.includes(';'))
    .map(([n, v]) => `${n}=${v}`)
    .join('; ');
}

// Whether a page Ghost served carries this gallery. Ghost leaves the card out
// entirely for a visitor who may not see the page, so the marker is present
// exactly when the photographs are meant to be.
export function galleryShown(html, slug) {
  return typeof html === 'string' && html.includes(`data-psc-gallery="${slug}"`);
}

// ---------------------------------------------------------------------------
// Fetching from the bucket (AWS Signature Version 4, GET and HEAD only)
// ---------------------------------------------------------------------------

function hex(bytes) {
  return [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

async function sha256Hex(text) {
  return hex(await crypto.subtle.digest('SHA-256', enc.encode(text)));
}

async function hmacRaw(key, text) {
  const k = await crypto.subtle.importKey('raw', key, { name: 'HMAC', hash: 'SHA-256' },
                                          false, ['sign']);
  return crypto.subtle.sign('HMAC', k, enc.encode(text));
}

// RFC 3986 encoding, segment by segment, as S3 wants it.
function encodePath(key) {
  return key.split('/').map((seg) => encodeURIComponent(seg)
    .replace(/[!'()*]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase()))
    .join('/');
}

// Where the bucket is and how to address it. No endpoint means AWS.
export function bucketLocation(env) {
  const bucket = String(env.S3_BUCKET || '');
  const endpoint = String(env.S3_ENDPOINT || '').replace(/\/+$/, '');
  let region = String(env.S3_REGION || '');
  if (!endpoint) {
    region = region || 'us-east-1';
    // Virtual-hosted, except for a bucket name with dots, which would not
    // match the wildcard certificate.
    return bucket.includes('.')
      ? { base: `https://s3.${region}.amazonaws.com/${bucket}`, region }
      : { base: `https://${bucket}.s3.${region}.amazonaws.com`, region };
  }
  if (!region) {
    const m = /^https?:\/\/s3\.([a-z0-9-]+)\.backblazeb2\.com$/i.exec(endpoint);
    region = m ? m[1].toLowerCase() : 'us-east-1';
  }
  return { base: `${endpoint}/${bucket}`, region };
}

export async function signedObjectRequest(env, key, method, now) {
  const { base, region } = bucketLocation(env);
  const url = new URL(base + '/' + encodePath(key));
  const amzDate = new Date(now).toISOString().replace(/[-:]/g, '').replace(/\.\d{3}/, '');
  const day = amzDate.slice(0, 8);
  const scope = `${day}/${region}/s3/aws4_request`;
  const signed = 'host;x-amz-content-sha256;x-amz-date';
  const canonical = [
    method, url.pathname, '',
    `host:${url.host}`, `x-amz-content-sha256:${EMPTY_SHA256}`, `x-amz-date:${amzDate}`, '',
    signed, EMPTY_SHA256,
  ].join('\n');
  const toSign = ['AWS4-HMAC-SHA256', amzDate, scope, await sha256Hex(canonical)].join('\n');
  let k = await hmacRaw(enc.encode('AWS4' + env.S3_SECRET), day);
  k = await hmacRaw(k, region);
  k = await hmacRaw(k, 's3');
  k = await hmacRaw(k, 'aws4_request');
  const signature = hex(await hmacRaw(k, toSign));
  return {
    url: url.toString(),
    headers: {
      'x-amz-content-sha256': EMPTY_SHA256,
      'x-amz-date': amzDate,
      authorization: `AWS4-HMAC-SHA256 Credential=${env.S3_KEY_ID}/${scope}, ` +
                     `SignedHeaders=${signed}, Signature=${signature}`,
    },
  };
}

// ---------------------------------------------------------------------------
// The request
// ---------------------------------------------------------------------------

function plain(status, text, extra = {}) {
  return new Response(text, {
    status,
    headers: { 'content-type': 'text/plain; charset=utf-8', 'cache-control': 'no-store',
               'x-content-type-options': 'nosniff', ...extra },
  });
}

// ---------------------------------------------------------------------------
// What a person sees who opens a photograph's address in a tab
// ---------------------------------------------------------------------------

// A tab asking for a page, rather than a gallery asking for an image. Browsers
// say which with Sec-Fetch-Dest; anything older is judged by what it accepts.
export function wantsPage(request) {
  const dest = request.headers.get('sec-fetch-dest');
  if (dest) return dest === 'document';
  const accept = request.headers.get('accept') || '';
  return accept.includes('text/html');
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}

// The site's name as visitors know it: SITE_NAME if set, otherwise the host
// of GHOST_ORIGIN without a leading www.
export function siteName(env) {
  if (env.SITE_NAME) return String(env.SITE_NAME).slice(0, 80);
  try {
    return new URL(String(env.GHOST_ORIGIN)).hostname.replace(/^www\./, '');
  } catch (e) {
    return 'this site';
  }
}

// A small page in place of a bare status, for a person rather than a gallery.
// It names the site and links to the gallery, and nothing else: no photograph,
// no file name, nothing about the bucket. The gallery's address is built from
// its name in the path, which parseTarget has already limited to a-z, 0-9 and
// hyphens, and every other value on the page is escaped.
export function notice(env, status, slug, kind) {
  const origin = String(env.GHOST_ORIGIN).replace(/\/+$/, '');
  const site = escapeHtml(siteName(env));
  const gallery = `${escapeHtml(origin)}/${slug}/`;
  const [title, body, link] = kind === 'denied'
    ? ['This photograph is for members',
       `It\u2019s part of a gallery on ${site} that\u2019s only open to members.`,
       `<a href="${gallery}">Sign in to view the gallery \u2192</a>`]
    : ['This photograph couldn\u2019t be loaded',
       `We couldn\u2019t load this photograph from ${site} just now. Please try again in a moment.`,
       `<a href="${gallery}">Go to the gallery \u2192</a>`];
  const html = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>${title}</title>
<style>
:root{color-scheme:light dark;--bg:#f6f6f4;--fg:#1d1d1b;--mut:#5c5c58;--link:#1c4f8f}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--fg:#ececea;--mut:#a5a5a0;--link:#8cb8f0}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);
color:var(--fg);font:17px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:30rem;padding:2rem 1.25rem}h1{font-size:1.4rem;margin:0 0 .6rem}
p{margin:0 0 1.2rem;color:var(--mut)}a{color:var(--link);font-weight:600}
a:focus-visible{outline:2px solid var(--link);outline-offset:3px}
</style></head><body><main><h1>${title}</h1><p>${body}</p><p>${link}</p></main></body></html>`;
  return new Response(html, {
    status,
    headers: {
      'content-type': 'text/html; charset=utf-8',
      'cache-control': 'no-store',
      'x-content-type-options': 'nosniff',
      'referrer-policy': 'same-origin',
      // No scripts, no images, nothing fetched: the page is the text above.
      'content-security-policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    },
  });
}

function ttlOf(env) {
  const n = Number(env.PASS_TTL);
  return Number.isFinite(n) && n >= 60 && n <= 86400 ? Math.floor(n) : DEFAULT_TTL;
}

// Every pass a visitor holds is signed with PASS_SECRET, so a short one could be
// guessed at home from a single pass.
const MIN_SECRET = 32;

function configured(env) {
  return env.S3_BUCKET && env.S3_KEY_ID && env.S3_SECRET && env.GHOST_ORIGIN &&
         String(env.PASS_SECRET || '').length >= MIN_SECRET;
}

// How many times a minute one address may make this Worker ask Ghost. A visitor
// needs one per gallery an hour; without a limit, made-up gallery names or
// sign-in cookies would each be another page for Ghost to build. Counted in this
// copy of the Worker's memory, so it slows a flood rather than stopping it.
const ASKS_PER_MINUTE = 60;
const asks = new Map();
let asksMinute = 0;

export function mayAsk(address, nowMs) {
  if (!address) return true;                 // not behind Cloudflare: a test
  const minute = Math.floor(nowMs / 60000);
  if (minute !== asksMinute) { asks.clear(); asksMinute = minute; }
  // An IPv6 visitor holds a whole /64, so it counts as one address.
  const who = address.includes(':') ? address.split(':').slice(0, 4).join(':') : address;
  const n = (asks.get(who) || 0) + 1;
  asks.set(who, n);
  return n <= ASKS_PER_MINUTE;
}

// Ask Ghost whether this visitor may open the page. A signed-out answer is the
// same for everyone, so it is kept for a few minutes rather than asked again
// for every visitor; a signed-in one is never stored.
async function ghostAllows(env, slug, path, cookie, deps, address) {
  const origin = String(env.GHOST_ORIGIN).replace(/\/+$/, '');
  const anonKey = cookie ? null
    : new Request(`https://psc-image-worker.invalid/anon/${slug}${path}`);
  if (anonKey && deps.cache) {
    const hit = await deps.cache.match(anonKey);
    if (hit) return (await hit.text()) === 'yes';
  }
  if (!mayAsk(address, deps.now())) throw new Error('too-many');
  let allowed = false;
  try {
    const headers = { 'user-agent': 'PhotoScout-ImageWorker', accept: 'text/html' };
    if (cookie) headers.cookie = cookie;
    const resp = await deps.fetch(origin + path, { headers, redirect: 'manual' });
    if (resp.status >= 500) throw new Error('ghost-error');
    allowed = resp.status === 200 && galleryShown(await resp.text(), slug);
  } catch (e) {
    // Not a refusal: the site could not answer. Nothing is cached, and the
    // visitor is told to try again rather than that they may not look.
    throw new Error('ghost-unreachable');
  }
  if (anonKey && deps.cache) {
    const put = deps.cache.put(anonKey, new Response(allowed ? 'yes' : 'no', {
      headers: { 'cache-control': `public, max-age=${ANON_TTL}` },
    }));
    deps.waitUntil ? deps.waitUntil(put) : await put;
  }
  return allowed;
}

function passCookie(env, slug, value) {
  return `${passCookieName(slug)}=${value}; Path=${cleanPrefix(env.PATH_PREFIX)}/${slug}/; ` +
         `Max-Age=${ttlOf(env)}; HttpOnly; Secure; SameSite=Lax`;
}

// A pass this request already carries, or a new one if Ghost agrees. Returns
// { ok, setCookie, left } - setCookie is empty when the pass was already good,
// and left is how many seconds the visitor's pass has to run.
//
// A photograph only ever checks the pass it is given. Renewing is the page's
// job: it asks for a pass again before the current one runs out, and that
// request - and only that one - is answered with a fresh pass once the current
// one is into its last quarter. Ghost is asked again first, so a renewal is
// exactly as strict as the first pass. Were photographs to renew too, a page
// loading dozens at once near the end of a pass would ask Ghost dozens of times.
async function admit(request, env, target, from, deps, renew = false) {
  const now = Math.floor(deps.now() / 1000);
  const ttl = ttlOf(env);
  const cookies = request.headers.get('cookie') || '';
  const held = readCookie(cookies, passCookieName(target.slug));
  if (await verifyPass(env.PASS_SECRET, target.slug, held, now)) {
    const left = Number(held.split('.')[0]) - now;
    if (!renew || left > ttl / 4) return { ok: true, setCookie: '', left };
  }
  const path = pagePath(target.slug, from);
  if (!(await ghostAllows(env, target.slug, path, memberCookie(cookies), deps,
                          request.headers.get('cf-connecting-ip'))))
    return { ok: false, setCookie: '', left: 0 };
  const value = await signPass(env.PASS_SECRET, target.slug, now + ttl);
  return { ok: true, setCookie: passCookie(env, target.slug, value), left: ttl };
}

async function fromBucket(env, key, method, deps) {
  const req = await signedObjectRequest(env, key, method === 'HEAD' ? 'HEAD' : 'GET', deps.now());
  return deps.fetch(req.url, { method: method === 'HEAD' ? 'HEAD' : 'GET', headers: req.headers });
}

function imageHeaders(upstream) {
  const h = new Headers();
  // Always a JPEG: the names this Worker accepts are only ever JPEGs, and a
  // type taken from the bucket could otherwise be anything.
  h.set('content-type', 'image/jpeg');
  h.set('x-content-type-options', 'nosniff');
  const etag = upstream.headers.get('etag');
  if (etag) h.set('etag', etag);
  const len = upstream.headers.get('content-length');
  if (len) h.set('content-length', len);
  return h;
}

export async function handle(request, env, deps) {
  if (request.method !== 'GET' && request.method !== 'HEAD')
    return plain(405, 'Method not allowed', { allow: 'GET, HEAD' });

  const url = new URL(request.url);
  const target = parseTarget(url.pathname, env.PATH_PREFIX);
  if (!target) return plain(404, 'Not found');
  if (!configured(env)) return plain(500, 'Image service is not configured');

  // The publisher's setup check: a short-lived test file, nothing to protect.
  if (target.kind === 'check') {
    const up = await fromBucket(env, objectKey(env.S3_FOLDER, target), 'GET', deps);
    if (up.status === 404) return plain(404, 'Not found');
    if (!up.ok) return plain(502, 'The bucket refused the request');
    return plain(200, await up.text());
  }

  let gate;
  try {
    gate = await admit(request, env, target, url.searchParams.get('from'), deps,
                       target.kind === 'pass');
  } catch (e) {
    if (e.message === 'too-many')
      return plain(429, 'Too many requests', { 'retry-after': '60' });
    if (target.kind === 'image' && wantsPage(request))
      return notice(env, 503, target.slug, 'unavailable');
    return plain(503, 'Could not reach the site to check access');
  }

  if (target.kind === 'pass') {
    if (!gate.ok) return plain(403, 'Forbidden');
    const extra = gate.setCookie ? { 'set-cookie': gate.setCookie } : {};
    // ttl is the time left on the pass the visitor now holds, new or not. The
    // page asks again after four fifths of it, which always lands in that
    // pass's last quarter, so the next answer is a fresh pass.
    return new Response(JSON.stringify({ ttl: gate.left }), {
      status: 200,
      headers: { 'content-type': 'application/json', 'cache-control': 'no-store', ...extra },
    });
  }

  if (!gate.ok) {
    // Someone who opened the photograph's address gets a page saying why and
    // where to sign in; a gallery's own image request, which nobody reads,
    // still gets the plain refusal.
    if (wantsPage(request)) return notice(env, 403, target.slug, 'denied');
    return plain(403, 'Forbidden');
  }

  // Cloudflare's cache sits behind the check, under an address no browser
  // asks for (see cacheKeyFor), so a cached photograph only ever goes to a
  // visitor who passed.
  const cacheKey = await cacheKeyFor(env.PASS_SECRET, url.origin, url.pathname);
  let resp = deps.cache ? await deps.cache.match(cacheKey) : null;
  if (!resp) {
    const up = await fromBucket(env, objectKey(env.S3_FOLDER, target), 'GET', deps);
    if (up.status === 404) return plain(404, 'Not found');
    if (!up.ok) return plain(502, 'The bucket refused the request');
    const h = imageHeaders(up);
    h.set('cache-control', 'public, max-age=31536000, immutable');
    resp = new Response(up.body, { status: 200, headers: h });
    if (deps.cache) {
      const put = deps.cache.put(cacheKey, resp.clone());
      deps.waitUntil ? deps.waitUntil(put) : await put;
    }
  }

  const headers = new Headers(resp.headers);
  // Each visitor's browser keeps its own copy; no shared cache in between does.
  headers.set('cache-control', 'private, max-age=31536000, immutable');
  if (gate.setCookie) headers.append('set-cookie', gate.setCookie);
  const etag = headers.get('etag');
  const inm = request.headers.get('if-none-match');
  if (etag && inm && inm.split(',').map((s) => s.trim()).includes(etag)) {
    headers.delete('content-length');
    return new Response(null, { status: 304, headers });
  }
  return new Response(request.method === 'HEAD' ? null : resp.body,
                      { status: 200, headers });
}
