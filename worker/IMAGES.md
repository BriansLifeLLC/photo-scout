# The image Worker

With `--s3-upload`, the Ghost publisher puts a gallery's photographs in a
private bucket — Backblaze B2, Amazon S3, or any other S3-compatible service —
instead of Ghost's storage. This Worker serves them from your own domain, and
only to visitors Ghost would show the gallery to.

| | |
|---|---|
| `images.js` | every decision: which addresses exist, the pass, asking Ghost, signing the bucket request. Plain JavaScript, no Cloudflare in it |
| `images-worker.js` | the Cloudflare part: hands the request to `images.js` with Cloudflare's `fetch` and cache |
| `wrangler-images.toml.example` | a starting configuration for deploying with Wrangler |

No build step and no dependencies. It is separate from the link-preview Worker
in `README.md`; you can run either, both, or neither.

## How it decides

1. The gallery page asks `/psc-img/<gallery>/_pass` for a pass before it loads
   a single photograph.
2. The Worker fetches the gallery page from Ghost, sending along only Ghost's
   own sign-in cookies. Ghost leaves the gallery out entirely for a visitor who
   may not see the page, so if the gallery is in what comes back, the visitor
   may see its photographs.
3. The visitor gets a signed pass for that gallery: an HttpOnly cookie, good for
   an hour, limited to that gallery's path. The page renews it while it stays
   open.
4. Every photograph checks the pass — one HMAC — and comes from Cloudflare's
   cache or the bucket. Without a valid pass, the answer is 403.

The Worker keeps its cached copies under addresses only it can work out, not
under the photographs' public addresses. If it were ever skipped — a route
disabled or mistyped, or a request limit set to fail open — a visitor's request
could not be answered from those copies.

A signed-out visitor's answer is the same for everyone, so it is reused for five
minutes instead of asking Ghost each time. A member's is never stored.

Because the decision is Ghost's, everything Ghost supports applies to the
photographs: public, members, paid, specific tiers, draft previews, custom
routes, and any change you make in Ghost admin later. A canceled member loses
access when their pass runs out, within the hour.

Someone without access who opens a photograph's address in a tab gets a short
page instead of a bare error: the photograph is for members, it is part of a
gallery on your site, and a link to sign in at the gallery. It names no
photograph and no file. A gallery's own image requests, and tools like `curl`,
still get the plain refusal.

What it protects: a copied image address opens for nobody without access, and
the bucket cannot be read directly. What it cannot stop: a member saving or
screenshotting a photograph they are allowed to see.

Only three shapes of address are ever answered — a pass, a gallery photograph
named the way the publisher names them, and the publisher's setup-check files.
Everything else is a 404 that never reaches Ghost or the bucket.

## Setup

About fifteen minutes. The examples use Backblaze B2; Amazon S3 is covered
after.

### 1. The bucket

In the Backblaze web console:

1. **Buckets → Create a Bucket.** Name it, and leave it **Private**.
2. **Lifecycle Settings → Keep only the last version of the file**, and save.
   This erases older and hidden copies a day after they're replaced or hidden.
   It covers the whole bucket and never touches the current version of a file.
   Without it, B2 keeps every deleted file as a hidden old version and goes on
   billing for it.
3. Note the bucket's **Endpoint**, for example `s3.us-west-004.backblazeb2.com`.
4. **Application Keys → Add a New Application Key**, twice, both limited to this
   bucket and to the folder you will publish into (File name prefix, for
   example `photo-scout/`):
   - one with **Read and Write** access, for publishing from your computer;
   - one with **Read Only** access, for the Worker.

   Each shows a keyID and an applicationKey once. Keep them somewhere safe.

### 2. Your computer

boto3 reads keys from the standard AWS files, so they never go on the command
line. On Windows they live in `%USERPROFILE%\.aws\`; on macOS and Linux in
`~/.aws/`. Create the folder if it is not there.

`credentials` — the **Read and Write** key:

```ini
[b2-gallery]
aws_access_key_id = <keyID>
aws_secret_access_key = <applicationKey>
```

`config`:

```ini
[profile b2-gallery]
endpoint_url = https://s3.us-west-004.backblazeb2.com
region = us-west-004
```

Then install boto3: `pip install -r requirements-s3.txt`.

### 3. The Worker

In the Cloudflare dashboard:

1. **Workers & Pages → Create → Start with Hello World → Deploy.** Name it
   something like `photo-images`.
2. **Edit code.** Add `images.js` and `images-worker.js` as two modules with
   those names, `images-worker.js` being the entry point, and deploy.
3. **Settings → Variables and Secrets.** Add:

   | Name | Type | Value |
   |---|---|---|
   | `S3_ENDPOINT` | Text | `https://s3.us-west-004.backblazeb2.com` (leave out for Amazon S3) |
   | `S3_BUCKET` | Text | your bucket's name |
   | `S3_FOLDER` | Text | the folder you publish into, e.g. `photo-scout` |
   | `GHOST_ORIGIN` | Text | your site, e.g. `https://example.com` |
   | `S3_KEY_ID` | Secret | the **Read Only** keyID |
   | `S3_SECRET` | Secret | the **Read Only** applicationKey |
   | `PASS_SECRET` | Secret | a random string of at least 32 characters, made once and never shared |

   For `PASS_SECRET`, this prints a suitable one:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   Changing it later signs everyone out of their passes and empties the
   Worker's cache, both harmlessly: the next photograph asks Ghost again and
   comes from the bucket.
4. **Settings → Domains & Routes → Add route:**

   ```
   example.com/psc-img/*
   ```

   Only that path, never `example.com/*`. It has to be your main domain rather
   than a subdomain, because that is the only place the browser sends Ghost's
   sign-in cookie. Set the request limit failure mode to **Fail closed**: past
   the free plan's daily limit, photographs then fail with Cloudflare's error
   instead of sending every request on to your site.

Optional settings, all plain text:

| Name | Default | |
|---|---|---|
| `S3_REGION` | read from a B2 endpoint; `us-east-1` for AWS | the bucket's region |
| `PATH_PREFIX` | `/psc-img` | the route's path, if you chose another — then pass the same to `--s3-image-url` |
| `PASS_TTL` | `3600` | seconds a pass lasts, 60 to 86400 |
| `SITE_NAME` | your site's host, from `GHOST_ORIGIN`, without `www.` | the name shown to someone who opens a photograph they may not see, e.g. `Example Photography` |

With Wrangler instead: copy `wrangler-images.toml.example` to
`wrangler-images.toml`, fill it in, set the three secrets with
`npx wrangler secret put S3_KEY_ID -c wrangler-images.toml` (and the same for
`S3_SECRET` and `PASS_SECRET`), and run `npx wrangler deploy -c wrangler-images.toml`.

### 4. Check it

```powershell
python photo_scout_ghost.py --site https://example.com `
  --s3-upload my-gallery/photo-scout --s3-profile b2-gallery --s3-check
```

This needs no Ghost key. It uploads a test file, fetches it back through the
Worker, deletes it, and reads the bucket's rules, saying at each step what to
fix if something is wrong.

### 5. Publish

Add `--s3-upload` and `--s3-profile` to your usual publish command. The first
run uploads every image to the bucket; later runs upload only what is new or
changed.

## Amazon S3

Create the bucket with **Block all public access** left on. The Worker reads it
with its own key, so nothing needs to be public. Leave `S3_ENDPOINT` unset and
set `S3_REGION` to the bucket's region; in the `config` file, set `region` and
leave out `endpoint_url`.

Two IAM users with access keys, or one each in your existing setup. For
publishing:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "s3:ListBucket",
     "Resource": "arn:aws:s3:::my-gallery",
     "Condition": {"StringLike": {"s3:prefix": "photo-scout/*"}}},
    {"Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
     "Resource": "arn:aws:s3:::my-gallery/photo-scout/*"},
    {"Effect": "Allow", "Action": "s3:ListBucketVersions",
     "Resource": "arn:aws:s3:::my-gallery",
     "Condition": {"StringLike": {"s3:prefix": "photo-scout/*"}}},
    {"Effect": "Allow", "Action": "s3:DeleteObjectVersion",
     "Resource": "arn:aws:s3:::my-gallery/photo-scout/*"},
    {"Effect": "Allow", "Action": ["s3:GetLifecycleConfiguration", "s3:GetBucketVersioning"],
     "Resource": "arn:aws:s3:::my-gallery"}
  ]
}
```

For the Worker, read only:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "s3:GetObject",
     "Resource": "arn:aws:s3:::my-gallery/photo-scout/*"}
  ]
}
```

Uploads go in as Standard storage. A lifecycle rule that later moves them to
Glacier or Deep Archive would stop the photographs loading, and Glacier Instant
Retrieval or the Infrequent Access classes bill every view; the publisher warns
when a rule would do either.

## Checking the bucket's lifecycle

`--s3-delete list` shows the bucket's versioning and lifecycle in plain words, so
you know what `soft` will do before you use it. On Backblaze, a Read and Write
application key limited to the bucket can read the rules; nothing extra needs
enabling. On Amazon S3 the publishing key needs `s3:GetLifecycleConfiguration` and
`s3:GetBucketVersioning`, which are in the policy above. If the key can't read them,
`list` says so, and you can check the setting in the console instead.

To test a key yourself, with your own profile and bucket names:

```powershell
python -c "import boto3; c=boto3.Session(profile_name='your-profile').client('s3'); print(c.get_bucket_lifecycle_configuration(Bucket='your-bucket'))"
```

This works for Backblaze B2, Amazon S3 and other S3-compatible services alike:

- **A `Rules` list:** the key can read them. On Backblaze, "Keep only the last
  version of the file" appears as `NoncurrentVersionExpiration` with
  `NoncurrentDays: 1`; on Amazon S3 the same field appears if you have a rule
  expiring old versions.
- **`NoSuchLifecycleConfiguration`:** the key can read them, but the bucket has no
  lifecycle rules.
- **`AccessDenied`:** the key can't read the rules.

## Cost

Every photograph a visitor's browser asks for is one Worker request, served
from cache or not; a gallery visit is typically 60 to 120. The free plan's
100,000 requests a day covers roughly a thousand visits a day. Past that,
photographs stop loading until the next day unless the account is on the $5
plan, which includes ten million requests a month.

Traffic from B2 to Cloudflare costs nothing. From Amazon S3 it is billed as
data transfer out, reduced by Cloudflare's cache.

## When something is wrong

- **Every photograph is a broken image.** Run `--s3-check`. A 404 from your
  theme means the route is missing; a 502 means the Worker's key cannot read
  the bucket; a 500 means a setting is missing, or `PASS_SECRET` is shorter than 32
  characters.
- **A 429, "Too many requests".** One address made the Worker ask Ghost more than 60
  times in a minute. It clears within the minute. A visitor needs one a gallery an
  hour, so this is normally a script.
- **Photographs load for you but not for a member, or the reverse.** Check
  `GHOST_ORIGIN` is exactly your site's address. Don't let Cloudflare cache the
  gallery page itself ("Cache Everything" on it): it could hand a member's view
  of the page to everyone, which is wrong whether or not the photographs load.
- **"Some photographs could not be loaded."** The Worker could not reach Ghost
  to check. Reloading usually fixes it; if it persists, check `GHOST_ORIGIN`.

## Removing it

Republish without `--s3-upload` and the images go back to Ghost's storage.
Then delete the route. The bucket's copies are no longer used and can be
deleted with it.

Day to day, `--s3-delete` on a publish removes the files a gallery no longer
uses; the README's "Removing unused files" section has the details. It only ever
looks in that gallery's folder, so a gallery you delete from Ghost leaves its
folder behind for you to remove in the bucket. `soft` leaves deleted files to the
bucket's lifecycle rule (setup step 1); `delete` and `force` erase them
immediately.

## Testing

`tests/_selftest_image_worker.py` runs `images.js` under Node against a
pretend Ghost and bucket — every refusal, the pass, the cache, the request
signature checked against botocore's own — and then in a real browser with a
gallery this project builds. `tests/_selftest_s3.py` covers the publisher's
side against a pretend S3 service. The first needs `node`; the second needs
boto3.
