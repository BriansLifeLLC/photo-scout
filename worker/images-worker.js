// Cloudflare Worker: serves Photo Scout photographs from a private bucket, and
// only to visitors Ghost would show the gallery to.
//
// Route it at the image path alone - for example example.com/psc-img/* - and
// never at the whole site. Setup, settings and secrets: worker/IMAGES.md.

import { handle } from './images.js';

export default {
  async fetch(request, env, ctx) {
    try {
      return await handle(request, env, {
        fetch: (input, init) => fetch(input, init),
        cache: caches.default,
        waitUntil: (p) => ctx.waitUntil(p),
        now: () => Date.now(),
      });
    } catch (e) {
      // Nothing about the bucket or the keys goes back to a visitor.
      console.log('psc-image-worker error:', e && e.message);
      return new Response('Image service error', {
        status: 502,
        headers: { 'content-type': 'text/plain; charset=utf-8', 'cache-control': 'no-store' },
      });
    }
  },
};
