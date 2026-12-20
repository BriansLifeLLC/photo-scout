"""
The image Worker: photographs out of a private bucket, only for visitors Ghost
would show the gallery to.

worker/images.js holds every decision and has no Cloudflare in it, so it runs
here under Node with a pretend Ghost, a pretend bucket and a pretend cache. The
last section runs it as a real server behind a real browser, with a gallery
this project builds, to show the page and the Worker agree end to end.

Checked here: which addresses are served at all; the signed pass and every way
it can be wrong; that Ghost's answer is what decides, for a signed-out visitor
and a member alike; that only Ghost's own cookies go to Ghost; that a cached
photograph still goes only to a visitor who passed; the request signature,
against botocore's own; and the failures - Ghost down, bucket refusing,
nothing configured - each saying no more than it has to.
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("image_worker")

ok = True
def check(label, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))


_tools.need("node")

WORK = SCRATCH
# A URL, because Node will not import a bare Windows path.
IMAGES_JS = (ROOT / "worker" / "images.js").as_uri()

# ---------------------------------------------------------------------------
# A harness: scenarios written in JavaScript, results back as JSON
# ---------------------------------------------------------------------------
HARNESS = WORK / "harness.mjs"
HARNESS.write_text(r"""
import * as W from '__IMAGES__';

const ID = '0123456789abcdef', FP = 'a1b2c3d4';
const IMG = `psc-${ID}-${FP}-t.jpg`;
const JPEG = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 1, 2, 3]);

function env(extra = {}) {
  return { S3_BUCKET: 'my-gallery', S3_FOLDER: 'photo-scout',
           S3_ENDPOINT: 'https://s3.us-west-004.backblazeb2.com',
           S3_KEY_ID: '004keyid', S3_SECRET: 'sekrit', PASS_SECRET: 'a-pass-secret-of-forty-characters-or-so!',
           GHOST_ORIGIN: 'https://example.com', ...extra };
}

// Ghost: 'open' shows its gallery to anyone, 'members' only with the right
// cookie. The pretend bucket holds one photograph and one check file.
function world(opts = {}) {
  const log = { ghost: [], bucket: [] };
  const store = new Map();
  const cache = {
    async match(req) { const r = store.get(typeof req === 'string' ? req : req.url);
                       return r ? r.clone() : undefined; },
    async put(req, resp) { store.set(typeof req === 'string' ? req : req.url, resp.clone()); },
    store,
  };
  async function fetch(input, init = {}) {
    const url = String(input);
    if (url.startsWith('https://example.com/')) {
      log.ghost.push({ url, cookie: (init.headers || {}).cookie || '' });
      if (opts.ghostDown) throw new Error('connect ECONNREFUSED');
      if (opts.ghost500) return new Response('oops', { status: 500 });
      const path = new URL(url).pathname;
      const cookie = (init.headers || {}).cookie || '';
      // path -> [who may see it, the gallery on it]. 'draft' exists only at
      // its preview address, as an unpublished page does.
      const pages = { '/open/': ['open', 'open'], '/members/': ['members', 'members'],
                      '/p/1234abcd-0000-4000-8000-000000000000/': ['members', 'members'],
                      '/p/5678abcd-0000-4000-8000-000000000000/': ['members', 'draft'] };
      if (!pages[path]) return new Response('not found', { status: 404 });
      const [kind, slug] = pages[path];
      const shown = kind === 'open' || cookie.includes('ghost-members-ssr=good');
      return new Response(shown
        ? `<html><div class="psc-wrap" data-psc-gallery="${slug}"></div></html>`
        : '<html><section class="gh-cta">Sign in</section></html>', { status: 200 });
    }
    log.bucket.push({ url, method: init.method, auth: (init.headers || {}).authorization || '' });
    if (opts.bucketStatus) return new Response('<Error>AccessDenied</Error>', { status: opts.bucketStatus });
    if (url.endsWith('/_check/psc-check-' + 'c'.repeat(32) + '.txt'))
      return new Response('check-body', { status: 200 });
    if (url.endsWith('/' + IMG))
      return new Response(JPEG, { status: 200, headers: {
        'content-type': opts.wrongType ? 'text/html' : 'image/jpeg', etag: '"abc123"',
        'content-length': String(JPEG.length) } });
    return new Response('<Error>NoSuchKey</Error>', { status: 404 });
  }
  let t = Date.UTC(2026, 10, 15, 12, 0, 0);
  const deps = { fetch, cache, waitUntil: null, now: () => t };
  return { log, deps, cache, advance: (s) => { t += s * 1000; } };
}

function req(path, { cookie = '', method = 'GET', inm = '', dest = '', accept = '' } = {}) {
  const headers = {};
  if (dest) headers['sec-fetch-dest'] = dest;
  if (accept) headers.accept = accept;
  if (cookie) headers.cookie = cookie;
  if (inm) headers['if-none-match'] = inm;
  return new Request('https://example.com' + path, { method, headers });
}

async function summary(resp) {
  const body = resp.body ? new Uint8Array(await resp.arrayBuffer()) : null;
  return { status: resp.status, type: resp.headers.get('content-type'),
           cc: resp.headers.get('cache-control'), setCookie: resp.headers.get('set-cookie') || '',
           etag: resp.headers.get('etag'), len: body ? body.length : 0,
           text: body ? new TextDecoder().decode(body).slice(0, 200) : '' };
}

function passFrom(setCookie) {
  const m = /^(psc-pass-[a-z0-9-]+)=([^;]+)/.exec(setCookie || '');
  return m ? `${m[1]}=${m[2]}` : '';
}

const out = {};
const P = '/psc-img';

// -- which addresses exist ----------------------------------------------------
out.parse = {};
for (const p of [`${P}/open/${IMG}`, `${P}/open/_pass`, `${P}/_check/psc-check-${'c'.repeat(32)}.txt`,
                 `${P}/../etc/passwd`, `${P}/open/../members/${IMG}`, `${P}/Open/${IMG}`,
                 `${P}/open/sub/${IMG}`, `${P}/open/psc-${ID}-${FP}-x.jpg`, `${P}/open/`,
                 `${P}/open/psc-${ID}-${FP}-t.jpg.html`, `/content/images/${IMG}`,
                 `${P}/_check/psc-check-short.txt`, `${P}/-open/${IMG}`, `${P}/open/index.html`,
                 `${P}/_pass/_pass`]) {
  out.parse[p] = W.parseTarget(p, '/psc-img');
}
out.parseCustom = W.parseTarget(`/photos-img/open/${IMG}`, 'photos-img/');
out.key = W.objectKey('photo-scout', { kind: 'image', slug: 'open', file: IMG });
out.keyNoFolder = W.objectKey('', { kind: 'image', slug: 'open', file: IMG });

out.pagePath = {};
for (const f of ['/p/1234abcd-0000-4000-8000-000000000000/', '//evil.example/', '/a/../b/',
                 'https://evil.example/', '', null, '/members', '/Members/', '/x/y/z/w/v/']) {
  out.pagePath[String(f)] = W.pagePath('members', f);
}

// -- the pass ---------------------------------------------------------------------
const now = 1_800_000_000;
const good = await W.signPass('s', 'open', now + 60);
out.pass = {
  good: await W.verifyPass('s', 'open', good, now),
  expired: await W.verifyPass('s', 'open', good, now + 61),
  otherGallery: await W.verifyPass('s', 'members', good, now),
  otherSecret: await W.verifyPass('t', 'open', good, now),
  laterExpiry: await W.verifyPass('s', 'open', good.replace(String(now + 60), String(now + 99999)), now),
  flipped: await W.verifyPass('s', 'open', good.slice(0, -1) + (good.endsWith('A') ? 'B' : 'A'), now),
  garbage: await W.verifyPass('s', 'open', 'hello', now),
  empty: await W.verifyPass('s', 'open', '', now),
  long: await W.verifyPass('s', 'open', good + 'x'.repeat(300), now),
};

out.memberCookie = W.memberCookie(
  'analytics=1; ghost-members-ssr=good; other=x; ghost-members-ssr.sig=abc; psc-pass-open=1.x');
out.memberCookieNone = W.memberCookie('analytics=1; theme=dark');

// -- signing ------------------------------------------------------------------
out.sigB2 = await W.signedObjectRequest(env(), `photo-scout/open/${IMG}`, 'GET', Date.UTC(2026, 10, 15, 12, 0, 0));
out.sigAws = await W.signedObjectRequest(env({ S3_ENDPOINT: '', S3_REGION: 'eu-west-2' }),
                                         `photo-scout/open/${IMG}`, 'GET', Date.UTC(2026, 10, 15, 12, 0, 0));
out.locDots = W.bucketLocation({ S3_BUCKET: 'my.bucket', S3_REGION: 'us-east-2' });

// -- end to end -----------------------------------------------------------------
const e2e = {};
{
  // A public gallery, signed out: Ghost says yes, a pass comes back with the image.
  const w = world();
  const r1 = await W.handle(req(`${P}/open/${IMG}`), env(), w.deps);
  const s1 = await summary(r1);
  e2e.publicFirst = { ...s1, ghost: w.log.ghost.length, bucket: w.log.bucket.length,
                      bucketUrl: w.log.bucket[0] && w.log.bucket[0].url,
                      bucketAuth: w.log.bucket[0] && w.log.bucket[0].auth.slice(0, 40) };
  const pass = passFrom(s1.setCookie);
  const r2 = await W.handle(req(`${P}/open/${IMG}`, { cookie: pass }), env(), w.deps);
  e2e.publicWithPass = { ...(await summary(r2)), ghost: w.log.ghost.length, bucket: w.log.bucket.length };
  // Another signed-out visitor: the cached answer, Ghost not asked again.
  const r3 = await W.handle(req(`${P}/open/${IMG}`), env(), w.deps);
  e2e.publicSecondVisitor = { status: r3.status, ghost: w.log.ghost.length };
  // The pass from 'open' is no good for 'members'.
  const r4 = await W.handle(req(`${P}/members/${IMG}`, { cookie: pass.replace('psc-pass-open', 'psc-pass-members') }), env(), w.deps);
  e2e.passOtherGallery = { status: r4.status, ghost: w.log.ghost.length };
  // After the hour the pass has run out and Ghost is asked again.
  w.advance(3601);
  const r5 = await W.handle(req(`${P}/open/${IMG}`, { cookie: pass }), env(), w.deps);
  e2e.passExpired = { status: r5.status, newCookie: !!r5.headers.get('set-cookie') };
}
{
  // A members-only gallery.
  const w = world();
  const anon = await summary(await W.handle(req(`${P}/members/${IMG}`), env(), w.deps));
  const wrong = await summary(await W.handle(req(`${P}/members/${IMG}`, { cookie: 'ghost-members-ssr=bad' }), env(), w.deps));
  const member = await summary(await W.handle(req(`${P}/members/${IMG}`,
      { cookie: 'tracker=zzz; ghost-members-ssr=good; ghost-members-ssr.sig=s1' }), env(), w.deps));
  e2e.members = { anon, wrong, member, bucket: w.log.bucket.length,
                  sentCookies: w.log.ghost.map((g) => g.cookie) };
  // The member's photograph is now in the cache. A signed-out visitor still
  // gets nothing from it.
  const after = await summary(await W.handle(req(`${P}/members/${IMG}`), env(), w.deps));
  e2e.cachedNotLeaked = { status: after.status, len: after.len, cacheEntries: w.cache.store.size };
  // Ghost's signed-out answer was cached as a no: a member still gets in.
  const member2 = await W.handle(req(`${P}/members/${IMG}`, { cookie: 'ghost-members-ssr=good' }), env(), w.deps);
  e2e.memberAfterAnonNo = member2.status;
}
{
  // The pass endpoint, from the page, including a draft preview address.
  const w = world();
  const ok = await summary(await W.handle(req(`${P}/open/_pass?from=/open/`), env(), w.deps));
  const no = await summary(await W.handle(req(`${P}/members/_pass?from=/members/`), env(), w.deps));
  const draft = await summary(await W.handle(req(`${P}/members/_pass?from=/p/1234abcd-0000-4000-8000-000000000000/`,
      { cookie: 'ghost-members-ssr=good' }), env(), w.deps));
  const hostile = await W.handle(req(`${P}/members/_pass?from=//evil.example/`, { cookie: 'ghost-members-ssr=good' }), env(), w.deps);
  e2e.pass = { ok, no, draft, hostileStatus: hostile.status,
               ghostUrls: w.log.ghost.map((g) => g.url), bucket: w.log.bucket.length };
}
{
  // Conditional requests and HEAD.
  const w = world();
  const first = await W.handle(req(`${P}/open/${IMG}`), env(), w.deps);
  const pass = passFrom(first.headers.get('set-cookie'));
  const r304 = await W.handle(req(`${P}/open/${IMG}`, { cookie: pass, inm: '"abc123"' }), env(), w.deps);
  const head = await summary(await W.handle(req(`${P}/open/${IMG}`, { cookie: pass, method: 'HEAD' }), env(), w.deps));
  e2e.cond = { s304: r304.status, head };
}
{
  const w = world({ wrongType: true });
  e2e.forcedType = (await summary(await W.handle(req(`${P}/open/${IMG}`), env(), w.deps))).type;
}
{
  const w = world({ ghostDown: true });
  const r = await summary(await W.handle(req(`${P}/members/${IMG}`), env(), w.deps));
  e2e.ghostDown = { status: r.status, text: r.text, cached: w.cache.store.size };
  const w2 = world({ ghost500: true });
  e2e.ghost500 = (await W.handle(req(`${P}/open/${IMG}`), env(), w2.deps)).status;
}
{
  const w = world({ bucketStatus: 403 });
  const r = await summary(await W.handle(req(`${P}/open/${IMG}`), env(), w.deps));
  e2e.bucketDenied = r;
  const w2 = world();
  e2e.missing = (await W.handle(req(`${P}/open/psc-${'f'.repeat(16)}-${FP}-p.jpg`), env(), w2.deps)).status;
}
{
  const w = world();
  e2e.notFound = (await W.handle(req(`${P}/open/index.html`), env(), w.deps)).status;
  e2e.notFoundTouched = w.log.ghost.length + w.log.bucket.length;
  e2e.post = (await W.handle(req(`${P}/open/${IMG}`, { method: 'POST' }), env(), w.deps)).status;
  e2e.unconfigured = (await W.handle(req(`${P}/open/${IMG}`), env({ PASS_SECRET: '' }), w.deps)).status;
  const chk = await summary(await W.handle(req(`${P}/_check/psc-check-${'c'.repeat(32)}.txt`), env(), w.deps));
  e2e.check = { ...chk, ghost: w.log.ghost.length };
}
{
  // Renewal. A member, so every answer from Ghost is a fresh one.
  const w = world();
  const cookie = 'ghost-members-ssr=good';
  const first = await W.handle(req(`${P}/members/_pass?from=/members/`, { cookie }), env(), w.deps);
  const pass = passFrom(first.headers.get('set-cookie'));
  const both = `${cookie}; ${pass}`;
  const g0 = w.log.ghost.length;
  w.advance(30 * 60);                // a reload half an hour in
  const mid = await summary(await W.handle(req(`${P}/members/_pass?from=/members/`, { cookie: both }), env(), w.deps));
  const gMid = w.log.ghost.length;
  w.advance(18 * 60);                // 48 minutes in, near the end
  const img = await summary(await W.handle(req(`${P}/members/${IMG}`, { cookie: both }), env(), w.deps));
  const gImg = w.log.ghost.length;
  const renew = await summary(await W.handle(req(`${P}/members/_pass?from=/members/`, { cookie: both }), env(), w.deps));
  const gRenew = w.log.ghost.length;
  w.advance(20 * 60);                // 68 minutes: the first pass is over
  const after = (await W.handle(req(`${P}/members/${IMG}`,
      { cookie: `${cookie}; ${passFrom(renew.setCookie)}` }), env(), w.deps)).status;
  e2e.renew = { g0, mid, gMid, img, gImg, renew, gRenew, after, gAfter: w.log.ghost.length };
}
{
  // A draft preview: the gallery is at its preview address and nowhere else,
  // so an expired pass could not be replaced by checking /<gallery>/.
  const w = world();
  const D = '/p/5678abcd-0000-4000-8000-000000000000/';
  const cookie = 'ghost-members-ssr=good';
  const first = await W.handle(req(`${P}/draft/_pass?from=${D}`, { cookie }), env(), w.deps);
  const pass = passFrom(first.headers.get('set-cookie'));
  w.advance(48 * 60);
  const renew = await W.handle(req(`${P}/draft/_pass?from=${D}`, { cookie: `${cookie}; ${pass}` }), env(), w.deps);
  const pass2 = passFrom(renew.headers.get('set-cookie'));
  w.advance(20 * 60);
  const img = await W.handle(req(`${P}/draft/${IMG}`, { cookie: `${cookie}; ${pass2 || pass}` }), env(), w.deps);
  e2e.draftRenew = { first: first.status, renew: renew.status, renewed: !!pass2, img: img.status,
                     ghostUrls: w.log.ghost.map((g) => g.url) };
}
{
  // Access withdrawn while a page is open: the renewal asks Ghost, which now
  // says no, and the pass is left to run out.
  const w = world();
  const cookie = 'ghost-members-ssr=good';
  const first = await W.handle(req(`${P}/members/_pass?from=/members/`, { cookie }), env(), w.deps);
  const pass = passFrom(first.headers.get('set-cookie'));
  w.advance(50 * 60);
  const renew = await summary(await W.handle(req(`${P}/members/_pass?from=/members/`, { cookie: pass }), env(), w.deps));
  const stillNow = (await W.handle(req(`${P}/members/${IMG}`, { cookie: pass }), env(), w.deps)).status;
  w.advance(11 * 60);
  const later = (await W.handle(req(`${P}/members/${IMG}`, { cookie: pass }), env(), w.deps)).status;
  e2e.revoked = { renew, stillNow, later };
}
{
  // Where a photograph is kept in the cache. Cloudflare's own cache looks a
  // request up by the address the browser asked for, so that address must
  // never find a copy - only the Worker's own key may.
  const w = world();
  const path = `${P}/open/${IMG}`;
  await W.handle(req(path), env(), w.deps);
  const keys = [...w.cache.store.keys()].filter((k) => !k.startsWith('https://psc-image-worker.invalid/'));
  const k1 = (await W.cacheKeyFor('a-pass-secret-of-forty-characters-or-so!', 'https://example.com', path)).url;
  const token = new URL(k1).searchParams.get('psc-cache');
  e2e.cacheKey = {
    keys, k1,
    publicHit: !!(await w.cache.match('https://example.com' + path)),
    publicHitQuery: !!(await w.cache.match('https://example.com' + path + '?x=1')),
    otherSecret: (await W.cacheKeyFor('other-secret', 'https://example.com', path)).url,
    otherPath: (await W.cacheKeyFor('a-pass-secret-of-forty-characters-or-so!', 'https://example.com', `${P}/members/${IMG}`)).url,
    again: (await W.cacheKeyFor('a-pass-secret-of-forty-characters-or-so!', 'https://example.com', path)).url,
    tokenAsPass: await W.verifyPass('a-pass-secret-of-forty-characters-or-so!', 'open', `${now + 60}.${token}`, now),
  };
  // And the second visitor with a pass is still served from it.
  const pass = passFrom((await W.handle(req(`${P}/open/_pass`), env(), w.deps)).headers.get('set-cookie'));
  const before = w.log.bucket.length;
  const r = await W.handle(req(path, { cookie: pass }), env(), w.deps);
  e2e.cacheKey.servedFromCache = r.status === 200 && w.log.bucket.length === before;
}
{
  // Someone opening a photograph's address in a tab, rather than a gallery
  // loading it.
  const w = world();
  const full = async (r) => {
    const text = await r.text();
    return { status: r.status, type: r.headers.get('content-type'), text,
             csp: r.headers.get('content-security-policy') || '', cc: r.headers.get('cache-control') };
  };
  const tab = await full(await W.handle(req(`${P}/members/${IMG}`, { dest: 'document' }), env(), w.deps));
  const older = await full(await W.handle(req(`${P}/members/${IMG}`,
      { accept: 'text/html,application/xhtml+xml,*/*;q=0.8' }), env(), w.deps));
  const img = await full(await W.handle(req(`${P}/members/${IMG}`,
      { dest: 'image', accept: 'image/avif,image/webp,*/*' }), env(), w.deps));
  const curl = await full(await W.handle(req(`${P}/members/${IMG}`, { accept: '*/*' }), env(), w.deps));
  const named = await full(await W.handle(req(`${P}/members/${IMG}`, { dest: 'document' }),
      env({ SITE_NAME: 'Sam\'s <b>Photos</b>', GHOST_ORIGIN: 'https://www.example.com' }), w.deps));
  const www = await full(await W.handle(req(`${P}/members/${IMG}`, { dest: 'document' }),
      env({ GHOST_ORIGIN: 'https://www.example.com' }), w.deps));
  const passTab = await full(await W.handle(req(`${P}/members/_pass`, { dest: 'document' }), env(), w.deps));
  const down = world({ ghostDown: true });
  const unavailable = await full(await W.handle(req(`${P}/members/${IMG}`, { dest: 'document' }), env(), down.deps));
  const unavailableImg = await full(await W.handle(req(`${P}/members/${IMG}`, { dest: 'image' }), env(), down.deps));
  const allowed = await full(await W.handle(req(`${P}/open/${IMG}`, { dest: 'document' }), env(), w.deps));
  e2e.notice = { tab, older, img, curl, named, www, passTab, unavailable, unavailableImg,
                 allowed: { status: allowed.status, type: allowed.type } };
}
out.e2e = e2e;
{
  const w = world();
  const ask = async (path, ip, cookie = '') => {
    const r = req(path, { cookie });
    r.headers.set('cf-connecting-ip', ip);
    return (await W.handle(r, env(), w.deps)).status;
  };
  const flood = [];
  for (let i = 0; i < 80; i++) flood.push(await ask(`${P}/made-up-${i}/_pass`, '203.0.113.9'));
  out.flood = { asked: w.log.ghost.length, codes: [...new Set(flood)], last: flood[79] };
  out.flood.other = await ask(`${P}/open/_pass`, '203.0.113.10');
  const v6 = [];
  for (let i = 0; i < 80; i++) v6.push(await ask(`${P}/six-${i}/_pass`, `2001:db8:1:2::${i}`));
  out.flood.v6 = v6[79];
  w.advance(61);
  out.flood.later = await ask(`${P}/open/_pass`, '203.0.113.9');
  out.shortSecret = (await W.handle(req(`${P}/open/${IMG}`), env({ PASS_SECRET: 'x'.repeat(31) }), w.deps)).status;
}
console.log(JSON.stringify(out));
""".replace("__IMAGES__", IMAGES_JS), encoding="utf-8")

res = subprocess.run(["node", str(HARNESS)], capture_output=True, encoding="utf-8",  # nosec B603
                     timeout=120)
if res.returncode != 0:
    print(res.stderr[-2000:])
    check("the harness ran", False)
    sys.exit(1)
R = json.loads(res.stdout)
IMG = "psc-0123456789abcdef-a1b2c3d4-t.jpg"
P = "/psc-img"

print("=== which addresses are served at all ===")
parse = R["parse"]
check("a photograph", parse[f"{P}/open/{IMG}"] == {"kind": "image", "slug": "open", "file": IMG})
check("a pass", parse[f"{P}/open/_pass"] == {"kind": "pass", "slug": "open", "file": None})
check("a setup-check file", (parse[f"{P}/_check/psc-check-{'c' * 32}.txt"] or {}).get("kind") == "check")
for bad in (f"{P}/../etc/passwd", f"{P}/open/../members/{IMG}", f"{P}/Open/{IMG}",
            f"{P}/open/sub/{IMG}", f"{P}/open/psc-0123456789abcdef-a1b2c3d4-x.jpg",
            f"{P}/open/", f"{P}/open/{IMG}.html", f"/content/images/{IMG}",
            f"{P}/_check/psc-check-short.txt", f"{P}/-open/{IMG}", f"{P}/open/index.html",
            f"{P}/_pass/_pass"):
    check(f"refused: {bad}", parse[bad] is None)
check("the path prefix is a setting", (R["parseCustom"] or {}).get("slug") == "open")
check("the bucket key is folder/gallery/file", R["key"] == f"photo-scout/open/{IMG}", R["key"])
check("and without a folder, gallery/file", R["keyNoFolder"] == f"open/{IMG}")

print("\n=== which page a pass is checked against ===")
pp = R["pagePath"]
check("a draft preview address is used", pp["/p/1234abcd-0000-4000-8000-000000000000/"]
      == "/p/1234abcd-0000-4000-8000-000000000000/")
for bad in ("//evil.example/", "/a/../b/", "https://evil.example/", "", "null", "/members",
            "/Members/", "/x/y/z/w/v/"):
    check(f"anything else falls back to /<gallery>/: {bad!r}", pp[bad] == "/members/", pp[bad])

print("\n=== the pass ===")
p = R["pass"]
check("a good pass is accepted", p["good"] is True)
for k in ("expired", "otherGallery", "otherSecret", "laterExpiry", "flipped", "garbage", "empty", "long"):
    check(f"refused: {k}", p[k] is False)

print("\n=== only Ghost's cookies go to Ghost ===")
check("both Ghost cookies, nothing else",
      R["memberCookie"] == "ghost-members-ssr=good; ghost-members-ssr.sig=abc", R["memberCookie"])
check("and none when there are none", R["memberCookieNone"] == "")

print("\n=== the request signature matches botocore's ===")
try:
    from botocore.auth import S3SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    have_botocore = True
except ImportError:
    have_botocore = False
    print("SKIP  botocore is not installed")
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
if have_botocore:
    for name, sig, region in (("B2", R["sigB2"], "us-west-004"), ("AWS", R["sigAws"], "eu-west-2")):
        ts = sig["headers"]["x-amz-date"]
        ar = AWSRequest(method="GET", url=sig["url"],
                        headers={"X-Amz-Content-SHA256": EMPTY, "X-Amz-Date": ts})
        ar.context["timestamp"] = ts
        auth = S3SigV4Auth(Credentials("004keyid", "sekrit"), "s3", region)
        theirs = auth.signature(auth.string_to_sign(ar, auth.canonical_request(ar)), ar)
        ours = sig["headers"]["authorization"].rsplit("Signature=", 1)[1]
        check(f"{name}: identical signature", ours == theirs, f"{ours[:12]} vs {theirs[:12]}")
check("B2 is addressed path-style at its endpoint",
      R["sigB2"]["url"] == f"https://s3.us-west-004.backblazeb2.com/my-gallery/photo-scout/open/{IMG}",
      R["sigB2"]["url"])
check("with the region read from the endpoint", "/us-west-004/s3/aws4_request" in R["sigB2"]["headers"]["authorization"])
check("AWS is addressed virtual-hosted",
      R["sigAws"]["url"].startswith("https://my-gallery.s3.eu-west-2.amazonaws.com/"), R["sigAws"]["url"])
check("except a bucket name with dots, which goes path-style",
      R["locDots"]["base"] == "https://s3.us-east-2.amazonaws.com/my.bucket", R["locDots"])

print("\n=== a public gallery ===")
e = R["e2e"]
pf = e["publicFirst"]
check("a signed-out visitor gets the photograph", pf["status"] == 200 and pf["len"] == 7, pf)
check("as a JPEG, kept by their browser only", pf["type"] == "image/jpeg"
      and pf["cc"] == "private, max-age=31536000, immutable", f"{pf['type']} / {pf['cc']}")
check("with a pass for this gallery alone",
      pf["setCookie"].startswith("psc-pass-open=") and "Path=/psc-img/open/" in pf["setCookie"]
      and "HttpOnly" in pf["setCookie"] and "Secure" in pf["setCookie"]
      and "SameSite=Lax" in pf["setCookie"] and "Max-Age=3600" in pf["setCookie"], pf["setCookie"])
check("Ghost asked once, the bucket once", pf["ghost"] == 1 and pf["bucket"] == 1)
check("the bucket request is signed with the Worker's key",
      pf["bucketAuth"].startswith("AWS4-HMAC-SHA256 Credential=004keyid/"), pf["bucketAuth"])
pw = e["publicWithPass"]
check("with the pass: no Ghost, no bucket - the cache", pw["status"] == 200
      and pw["ghost"] == 1 and pw["bucket"] == 1 and not pw["setCookie"], pw)
check("a second signed-out visitor reuses Ghost's answer",
      e["publicSecondVisitor"] == {"status": 200, "ghost": 1}, e["publicSecondVisitor"])
check("a pass for one gallery does nothing for another",
      e["passOtherGallery"]["ghost"] == 2, e["passOtherGallery"])
check("an expired pass sends the visitor back to Ghost, and they get a new one",
      e["passExpired"] == {"status": 200, "newCookie": True}, e["passExpired"])

print("\n=== a members-only gallery ===")
m = e["members"]
check("signed out: forbidden", m["anon"]["status"] == 403 and m["anon"]["len"] < 20
      and not m["anon"]["setCookie"], m["anon"])
check("a cookie Ghost does not accept: forbidden", m["wrong"]["status"] == 403)
check("a member: the photograph, and a pass", m["member"]["status"] == 200
      and m["member"]["setCookie"].startswith("psc-pass-members="))
check("the bucket was touched only for the member", m["bucket"] == 1, m["bucket"])
check("Ghost saw its own cookies and nothing else",
      m["sentCookies"][-1] == "ghost-members-ssr=good; ghost-members-ssr.sig=s1"
      and all("tracker" not in c for c in m["sentCookies"]), m["sentCookies"])
check("the cached photograph is not handed to a signed-out visitor",
      e["cachedNotLeaked"]["status"] == 403 and e["cachedNotLeaked"]["len"] < 20, e["cachedNotLeaked"])
check("a cached signed-out 'no' does not shut a member out", e["memberAfterAnonNo"] == 200)

print("\n=== asking for a pass from the page ===")
ps_ = e["pass"]
check("allowed: 200 with the pass and its lifetime", ps_["ok"]["status"] == 200
      and json.loads(ps_["ok"]["text"]) == {"ttl": 3600} and ps_["ok"]["setCookie"]
      and ps_["ok"]["cc"] == "no-store", ps_["ok"])
check("refused: 403", ps_["no"]["status"] == 403)
check("a draft preview is checked at its own address",
      ps_["draft"]["status"] == 200
      and "https://example.com/p/1234abcd-0000-4000-8000-000000000000/" in ps_["ghostUrls"], ps_["ghostUrls"])
check("an address that is not a page on this site is never fetched",
      not any("evil" in u for u in ps_["ghostUrls"]), ps_["ghostUrls"])
check("asking for a pass never touches the bucket", ps_["bucket"] == 0)

print("\n=== a person opening a photograph's address ===")
n = e["notice"]
t = n["tab"]
check("a tab gets a page, still refused", t["status"] == 403 and t["type"].startswith("text/html"), t["type"])
check("saying it is for members, naming the site from GHOST_ORIGIN",
      "This photograph is for members" in t["text"] and "a gallery on example.com" in t["text"],
      t["text"][:200])
check("with a link to sign in at the gallery's own page",
      '<a href="https://example.com/members/">Sign in to view the gallery' in t["text"])
check("and nothing about the photograph, its file or the bucket",
      "psc-" not in t["text"] and "my-gallery" not in t["text"] and "photo-scout" not in t["text"])
check("the page can run nothing and fetch nothing",
      "default-src 'none'" in t["csp"] and "<script" not in t["text"] and t["cc"] == "no-store", t["csp"])
check("an older browser asking for HTML gets the same page", n["older"]["status"] == 403
      and "This photograph is for members" in n["older"]["text"])
check("a gallery's image request still gets the plain refusal",
      n["img"]["status"] == 403 and n["img"]["text"] == "Forbidden")
check("so does a tool asking for anything, like curl",
      n["curl"]["status"] == 403 and n["curl"]["text"] == "Forbidden")
check("SITE_NAME, when set, is shown instead - escaped",
      "a gallery on Sam&#39;s &lt;b&gt;Photos&lt;/b&gt; that" in n["named"]["text"]
      and "<b>Life" not in n["named"]["text"], n["named"]["text"][:300])
check("a www. host is shown without the www.",
      "a gallery on example.com" in n["www"]["text"]
      and 'href="https://www.example.com/members/"' in n["www"]["text"])
check("the pass address opened in a tab is not dressed up",
      n["passTab"]["status"] == 403 and n["passTab"]["text"] == "Forbidden")
check("site unreachable: a tab is told to try again, with a 503",
      n["unavailable"]["status"] == 503 and "try again in a moment" in n["unavailable"]["text"])
check("while an image request gets the plain 503",
      n["unavailableImg"]["status"] == 503 and n["unavailableImg"]["type"].startswith("text/plain"))
check("a photograph the visitor may see opens as a photograph",
      n["allowed"] == {"status": 200, "type": "image/jpeg"}, n["allowed"])

print("\n=== renewing a pass ===")
rn = e["renew"]
check("a reload with plenty of pass left: no new pass, and Ghost is not asked",
      rn["mid"]["status"] == 200 and not rn["mid"]["setCookie"] and rn["gMid"] == rn["g0"], rn["mid"])
check("and the page is told how long its pass has left, not a fresh hour",
      json.loads(rn["mid"]["text"]) == {"ttl": 1800}, rn["mid"]["text"])
check("a photograph near the end of a pass is served without asking Ghost or renewing",
      rn["img"]["status"] == 200 and not rn["img"]["setCookie"] and rn["gImg"] == rn["gMid"])
check("the page's renewal near the end gets a fresh pass",
      rn["renew"]["status"] == 200 and rn["renew"]["setCookie"].startswith("psc-pass-members=")
      and json.loads(rn["renew"]["text"]) == {"ttl": 3600}, rn["renew"])
check("after asking Ghost again, exactly once", rn["gRenew"] == rn["gImg"] + 1)
check("and the renewed pass carries on after the first one would have ended",
      rn["after"] == 200 and rn["gAfter"] == rn["gRenew"], rn)
dr = e["draftRenew"]
check("a draft preview renews at its own address and keeps loading past the hour",
      dr["first"] == 200 and dr["renew"] == 200 and dr["renewed"] and dr["img"] == 200, dr)
check("without ever checking an address the draft is not at",
      all("/p/5678abcd" in u for u in dr["ghostUrls"]), dr["ghostUrls"])
rv = e["revoked"]
check("a renewal after access was withdrawn is refused, with no new pass",
      rv["renew"]["status"] == 403 and not rv["renew"]["setCookie"], rv["renew"])
check("the pass already held runs out on time, and then the photographs stop",
      rv["stillNow"] == 200 and rv["later"] == 403, rv)

print("\n=== where the cache keeps a photograph ===")
ck = e["cacheKey"]
check("one copy, under an address carrying the Worker's own key",
      ck["keys"] == [ck["k1"]] and "?psc-cache=" in ck["k1"], ck["keys"])
check("the photograph's public address finds nothing in the cache",
      ck["publicHit"] is False and ck["publicHitQuery"] is False)
check("so a request that skipped the Worker could not be served a copy",
      not any(k.split("?")[0] == k for k in ck["keys"]))
check("the same photograph always gets the same key, so caching still works",
      ck["again"] == ck["k1"] and ck["servedFromCache"] is True)
check("another photograph gets another key", ck["otherPath"] != ck["k1"])
check("a new PASS_SECRET moves every key", ck["otherSecret"] != ck["k1"])
check("the key does not contain the secret", "a-pass-secret-of-forty-characters-or-so!" not in ck["k1"])
check("and cannot be passed off as a pass", ck["tokenAsPass"] is False)

print("\n=== conditional requests ===")
check("an unchanged photograph is a 304", e["cond"]["s304"] == 304)
check("HEAD has headers and no body", e["cond"]["head"]["status"] == 200
      and e["cond"]["head"]["len"] == 0 and e["cond"]["head"]["etag"] == '"abc123"')
check("whatever type the bucket claims, a photograph goes out as a JPEG",
      e["forcedType"] == "image/jpeg", e["forcedType"])

print("\n=== failures ===")
check("Ghost unreachable: 503, nothing cached", e["ghostDown"]["status"] == 503
      and e["ghostDown"]["cached"] == 0, e["ghostDown"])
check("Ghost erroring: 503 too, not a refusal", e["ghost500"] == 503, e["ghost500"])
bd = e["bucketDenied"]
check("the bucket refusing: 502, and nothing of its reply passed on",
      bd["status"] == 502 and "AccessDenied" not in bd["text"]
      and "my-gallery" not in bd["text"], bd)
check("a photograph not in the bucket: 404", e["missing"] == 404)
check("an address outside the three shapes: 404 without asking anyone",
      e["notFound"] == 404 and e["notFoundTouched"] == 0)
check("POST: 405", e["post"] == 405)
check("a missing setting: 500 rather than serving unchecked", e["unconfigured"] == 500)
check("the setup-check file is served without a pass",
      e["check"]["status"] == 200 and e["check"]["text"] == "check-body" and e["check"]["ghost"] == 0)

# ---------------------------------------------------------------------------
# End to end: a gallery this project builds, in a browser, through the Worker
# ---------------------------------------------------------------------------
print("\n=== in a browser, through the Worker ===")
sync_playwright = _tools.browser(ok)

import photo_scout_ghost as pg  # noqa: E402
from PIL import Image  # noqa: E402

BUCKET = WORK / "bucket"
SITEDIR = WORK / "site"
SITEDIR.mkdir()


def gallery_page(slug, n):
    items = []
    for i in range(n):
        pid, fp = f"{i + 1:016x}", f"{i + 1:08x}"
        for kind, suffix, size in (("thumb", "t", (300, 200)), ("preview", "p", (900, 600))):
            name = f"psc-{pid}-{fp}-{suffix}.jpg"
            dest = BUCKET / "photo-scout" / slug / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", size, (40 + i * 20, 90, 140)).save(dest, "JPEG")
        items.append({"photo_id": pid, "verdict": "TOP PICK" if i == 0 else "STRONG",
                      "score": 80 - i, "filename": f"DSC_{i:04d}.JPG", "folder": "2011 Wyoming",
                      "taken_at": "2011-06-28 10:00:00", "resolution": "6000 x 4000 - 24.0 MP",
                      "note": "Aesthetic 70",
                      "thumb_url": f"/psc-img/{slug}/psc-{pid}-{fp}-t.jpg",
                      "preview_url": f"/psc-img/{slug}/psc-{pid}-{fp}-p.jpg"})
    body = pg.build_gallery_html(items, view="all", gate_url=f"/psc-img/{slug}/_pass",
                                 gallery_slug=slug)
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{slug}</title></head><body style='margin:0;background:#111'>"
            + body + "</body></html>")


(SITEDIR / "open.html").write_text(gallery_page("open", 4), encoding="utf-8")
(SITEDIR / "members.html").write_text(gallery_page("members", 3), encoding="utf-8")

SERVER = WORK / "server.mjs"
SERVER.write_text(r"""
import http from 'node:http';
import { readFileSync, existsSync } from 'node:fs';
import { handle } from '__IMAGES__';

const SITE = '__SITE__', BUCKET = '__BUCKET__';
const state = { ghostDown: false, log: [] };

// Ghost: /open/ for anyone, /members/ only with the member cookie.
function ghostPage(path, cookie) {
  if (path === '/open/') return readFileSync(SITE + '/open.html', 'utf8');
  if (path === '/members/')
    return /ghost-members-ssr=good/.test(cookie || '')
      ? readFileSync(SITE + '/members.html', 'utf8')
      : '<!doctype html><html><body><section class="gh-cta">Sign in to see this</section></body></html>';
  return null;
}

let origin = '';
const deps = {
  now: () => Date.now(),
  cache: null,
  waitUntil: null,
  async fetch(input, init = {}) {
    const url = new URL(String(input));
    if (url.origin === origin) {
      if (state.ghostDown) throw new Error('down');
      const html = ghostPage(url.pathname, (init.headers || {}).cookie);
      return html === null ? new Response('nf', { status: 404 }) : new Response(html, { status: 200 });
    }
    // The bucket, path-style: /<bucket>/<key>
    const key = decodeURIComponent(url.pathname.split('/').slice(2).join('/'));
    const file = BUCKET + '/' + key;
    if (!existsSync(file)) return new Response('NoSuchKey', { status: 404 });
    return new Response(readFileSync(file), { status: 200, headers: { etag: '"x"' } });
  },
};

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, origin);
  if (url.pathname === '/__ghost_down') { state.ghostDown = true; res.end('ok'); return; }
  if (url.pathname === '/__ghost_up') { state.ghostDown = false; res.end('ok'); return; }
  if (url.pathname === '/__log') { res.end(JSON.stringify(state.log)); return; }
  if (url.pathname.startsWith('/psc-img/')) {
    state.log.push(url.pathname + url.search);
    const env = { S3_BUCKET: 'b', S3_FOLDER: 'photo-scout', S3_ENDPOINT: 'http://bucket.invalid',
                  S3_KEY_ID: 'k', S3_SECRET: 's', PASS_SECRET: 'p'.repeat(40), GHOST_ORIGIN: origin };
    const request = new Request(origin + req.url, { method: req.method, headers: req.headers });
    const resp = await handle(request, env, deps);
    const headers = {};
    resp.headers.forEach((v, k) => { headers[k] = v; });
    res.writeHead(resp.status, headers);
    res.end(resp.body ? Buffer.from(await resp.arrayBuffer()) : undefined);
    return;
  }
  const html = ghostPage(url.pathname, req.headers.cookie);
  res.writeHead(html === null ? 404 : 200, { 'content-type': 'text/html; charset=utf-8' });
  res.end(html === null ? 'not found' : html);
});
server.listen(0, '127.0.0.1', () => {
  origin = 'http://localhost:' + server.address().port;
  console.log(server.address().port);
});
""".replace("__IMAGES__", IMAGES_JS).replace("__SITE__", SITEDIR.as_posix())
   .replace("__BUCKET__", BUCKET.as_posix()), encoding="utf-8")

proc = subprocess.Popen(["node", str(SERVER)], stdout=subprocess.PIPE,  # nosec B603
                        stderr=subprocess.PIPE, encoding="utf-8")
try:
    port = int(proc.stdout.readline().strip())
    BASE = f"http://localhost:{port}"
    import urllib.request

    def worker_log():
        return json.loads(urllib.request.urlopen(BASE + "/__log").read())  # nosec B310

    def loaded(page):
        return page.evaluate("""() => [...document.querySelectorAll('.psc-grid img')]
            .filter(i => i.getAttribute('src')).map(i => i.complete && i.naturalWidth > 0)""")

    with sync_playwright() as pw:
        br = pw.chromium.launch()

        # A public gallery, signed out.
        ctx = br.new_context(viewport={"width": 1300, "height": 900})
        page = ctx.new_page()
        page.goto(BASE + "/open/")
        page.wait_for_function("document.querySelectorAll('.psc-grid img').length > 0")
        page.wait_for_timeout(600)
        imgs = loaded(page)
        check("a public gallery's photographs load through the Worker",
              imgs and all(imgs), imgs)
        first = [p for p in worker_log() if p.startswith("/psc-img/open/")]
        check("the pass is asked for before any photograph",
              first and first[0].startswith("/psc-img/open/_pass?from=%2Fopen%2F"), first[:2])
        cookies = {c["name"]: c for c in ctx.cookies()}
        pc = cookies.get("psc-pass-open")
        check("the browser holds a pass for this gallery, out of reach of scripts",
              pc and pc["httpOnly"] and pc["path"] == "/psc-img/open/", pc)
        check("and no toast about photographs failing",
              "could not be loaded" not in page.inner_text(".psc-toast"))
        page.click(".psc-grid .psc-shot")
        page.wait_for_timeout(500)
        check("the lightbox's full-size photograph loads too", page.evaluate(
            "() => { const i = document.querySelector('.psc-lb img'); "
            "return i.complete && i.naturalWidth === 900; }"))
        ctx.close()

        # A members-only gallery: a member sees it, a signed-out visitor
        # cannot fetch a photograph even with its exact address.
        ctx = br.new_context()
        ctx.add_cookies([{"name": "ghost-members-ssr", "value": "good",
                          "url": BASE + "/"}])
        page = ctx.new_page()
        page.goto(BASE + "/members/")
        page.wait_for_function("document.querySelectorAll('.psc-grid img').length > 0")
        page.wait_for_timeout(600)
        imgs = loaded(page)
        check("a member sees a members-only gallery's photographs", imgs and all(imgs), imgs)
        addr = page.evaluate("document.querySelector('.psc-grid img').src")
        ctx.close()
        ctx = br.new_context()
        page = ctx.new_page()
        resp = page.goto(addr)
        check("the same address, signed out: 403", resp.status == 403, resp.status)
        check("shown as a page saying why, with a way to sign in",
              "This photograph is for members" in page.inner_text("h1")
              and page.get_attribute("a", "href").endswith("/members/"),
              page.inner_text("body")[:200])
        page.goto(BASE + "/members/")
        check("and the page itself shows no gallery at all",
              page.query_selector(".psc-wrap") is None)
        ctx.close()

        # The Worker unable to reach Ghost: the visitor is told, not left
        # looking at empty frames.
        urllib.request.urlopen(BASE + "/__ghost_down")  # nosec B310
        ctx = br.new_context()
        page = ctx.new_page()
        page.goto(BASE + "/open/")
        page.wait_for_timeout(800)
        check("when the pass cannot be had, the visitor is told",
              "could not be loaded" in page.inner_text(".psc-toast"),
              page.inner_text(".psc-toast"))
        check("and the gallery still lays itself out",
              page.evaluate("document.querySelectorAll('.psc-grid .psc-card').length") == 4)
        urllib.request.urlopen(BASE + "/__ghost_up")  # nosec B310
        ctx.close()
        br.close()
finally:
    proc.terminate()

print("\n=== limits ===")
f = R["flood"]
check("one address cannot make it ask Ghost without end", f["asked"] == 60 and f["last"] == 429, str(f))
check("another visitor is unaffected", f["other"] == 200, str(f))
check("an IPv6 visitor's addresses count as one", f["v6"] == 429, str(f))
check("and it passes within a minute", f["later"] == 200, str(f))
check("a PASS_SECRET too short to be safe is refused", R["shortSecret"] == 500, str(R["shortSecret"]))

print("\nALL CHECKS PASSED" if ok else "\nSOME CHECKS FAILED")
sys.exit(0 if ok else 1)
