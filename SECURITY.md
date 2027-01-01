# Security Policy

Photo Scout is a local tool with one optional network-facing part. This file
explains which is which, what a security report should cover, and how to send
one.

---

## Reporting a vulnerability

**Contact: <https://salisbury.social>**

Send a message there rather than opening a public issue. Include:

- what the flaw is and which file or endpoint it is in,
- how to reproduce it, ideally with the smallest input that shows it,
- what an attacker gets out of it.

You should get an acknowledgment within a week. Once a fix is out, credit goes
to you in the release notes unless you would rather it did not.

Please do not test against anyone else's published gallery. A local install and
a heart service you control are enough to demonstrate anything in scope.

---

## Supported versions

Photo Scout is in public beta. The latest release and the `main` branch are
supported. There is no release schedule and there are no long-term support
branches; fixes land on `main` and go out in the next release.

---

## What is in scope

**The heart service (`hearts/app.py`).** This is the only component that listens
on a network. Anything that lets a visitor read data the API does not mean to
expose, write outside their own votes, crash the service, or reach the host is
in scope.

**The publish path (`photo_scout_ghost.py`).** Anything that leaks the Ghost
Admin API key or the heart admin token, sends either over a channel that does
not protect it, uploads content the operator did not intend to publish, or
leaves a gallery with wider access than `--access` asked for. (That the images
themselves are reachable by direct link is documented in LIMITATIONS.md, not a
finding: Ghost serves uploaded media to anyone with the address, whatever the
page's access.)

**The generated gallery pages.** Both the local report and the published Ghost
page embed data derived from your file names, folder names and tags. Any input
that escapes into executable markup — script injection, event handlers, markup
breaking out of an attribute or a data block — is in scope.

**The image Worker (`worker/images.js`).** Optional, and only where it is
deployed, but it is the access control for galleries hosted with `--s3-upload`.
Anything that gets a photograph out of it for a visitor Ghost would not show
the gallery to, makes it fetch from the bucket anything other than a gallery
photograph or a setup-check file, forges or stretches a pass, carries cookies
to Ghost beyond Ghost's own, or reveals its keys is in scope.

**The S3 publish path (`photo_scout_s3.py`).** Anything that makes the publisher:

- leak the bucket key;
- write outside the bucket folder named by `--s3-upload`;
- upload content the operator did not intend to publish;
- delete or erase, through `--s3-delete`, anything outside the gallery's own folder
  and the `--s3-check` folder, anything the published gallery or another page shows, or
  anything at all without the operator's yes.

**Replacing pages (`photo_scout_galleries.py`).** Anything that makes the publisher replace a
page Photo Scout did not make, or replace a gallery without the operator's yes, is in scope.

**The Ghost cleanup (`photo_scout_ghost_cleanup.py`).** It writes a script run
on the server, sometimes with `sudo`. Anything that makes that script move or change a file
that is not one of Photo Scout's uploads, move one a post or page uses, delete
anything, write outside the folder it is run from and Ghost's content folder, or
act without the operator's yes is in scope.

**The link-preview Worker (`worker/`).** Optional, and only where it is
deployed, but it rewrites a response on its way to a visitor. Anything that
lets a crafted link inject markup into the page, make the Worker fetch or
disclose something other than the gallery page it fronts, or turn a working
page into a broken one is in scope.

**The read-only guarantee.** Photo Scout must never write, move or delete
anything under `--root`. Any input that causes it to is a security bug, not just
a defect. See CONTRIBUTING.md.

---

## What is not in scope

**Heart voting is not authenticated, by design.** A voter is identified by a
random token the browser mints and keeps in `localStorage`. Anyone can mint
another one. Clearing browser storage loses your hearts; a script can inflate a
count. This is a popularity signal on a photo gallery, not a ballot — the cost of
real identity was not worth what it buys. Reports that amount to "the counts can
be gamed" describe intended behavior and are already in LIMITATIONS.md. A way to
crash the service, exhaust its disk, or read the admin-only data through the
public endpoints is a different matter and *is* in scope. (Writes are capped at
1,000 an hour from everybody together for that reason.)

**Deployment mistakes.** Publishing the heart service on `0.0.0.0` instead of
loopback, leaving `HEARTS_ADMIN_TOKEN` unset, or committing a key to a repository
are operator errors. The shipped compose file, Dockerfile and proxy configs set
the safe defaults; if one of *those* is wrong, that is a bug and worth reporting.

**Scoring accuracy.** A model that misjudges a photograph is a limitation, not a
vulnerability.

**The decoders themselves.** Photo Scout hands your files to ffmpeg, Pillow,
LibRaw and libheif — hundreds of thousands of lines of native parsing code, and
the largest attack surface here by some distance. A malicious video or image
that exploits one of them runs with whatever privileges Photo Scout has. This is
inherent to processing media and is not something this project can fix; the
response is to keep them current, which is why the version floors are what they
are. If you are ever scoring files from someone you do not trust, run it
somewhere disposable. Photo Scout itself is not sandboxed and does not claim to
be. It does refuse images over a billion pixels, so a small file that claims
enormous dimensions can't exhaust memory. And it opens images only as the formats
it lists, whatever a file is called, so the rarer decoders Pillow knows, PostScript
among them, are never reached.

**Third-party code.** Report issues in PyTorch, Pillow, pillow-heif, rawpy, Flask,
ffmpeg or Ghost to those projects. If Photo Scout uses one of them in a way that makes an
otherwise harmless flaw exploitable, that part is ours — as is a version floor
in `requirements.txt` that is too low to be safe.

---

## Supply chain

Photo Scout downloads three models on first run and nothing else.

- **CLIP** is loaded from a pinned commit of `openai/clip-vit-large-patch14`
  rather than whatever the repository is currently serving. A model repository
  is mutable, and files in one can change how loading behaves.
- **The LAION-Aesthetic checkpoint** is verified against a SHA-256 before it is
  loaded, because a checkpoint is executed by the framework rather than merely
  read. A mismatch discards the file and stops the run.
- **The MUSIQ checkpoint** is verified the same way. It is a NumPy archive,
  read with pickling refused, so it can only ever hold arrays. A mismatch
  discards the file and the run continues without MUSIQ.
- **Bundled decoders.** rawpy and pillow-heif ship their own copies of LibRaw,
  libheif and libde265, and `pip-audit` only knows advisories filed against
  the Python packages. Their floors are set by the bundled versions instead,
  checked by hand against those libraries' CVEs. A floor that bundles a
  library with a published CVE is worth reporting.
- **Dependency floors** are set to the lowest release with no known advisory.
  Any exception is named in `requirements.txt` with the reason.
  CI audits both the floors and what a fresh install resolves to, on every push
  and weekly, so an advisory published after the last commit still surfaces.
  Every push also runs Bandit and the full test suite.

A tampered model that gets past a pin, or a floor that has gone stale against a
published advisory, is worth reporting.

---

## What the tool handles

Worth knowing when judging the impact of something you have found:

- **The photo library is read-only.** No cache, sidecar or thumbnail is ever
  written inside `--root`. Everything goes to `--out`, which may not overlap it, and
  `--reset` removes only files Photo Scout makes.
- **Credentials are never written to disk or logged.** The Ghost Admin API key
  and the heart admin token are read from `GHOST_ADMIN_KEY` and
  `HEARTS_ADMIN_TOKEN`, or from a flag, and only the length of a key is ever
  printed. Bucket keys for `--s3-upload` come only from the standard AWS
  credential files or environment variables, never a flag, and only the first
  few characters of the key ID are printed. Neither the Ghost key nor the heart token
  is sent on if the site redirects to another address. Prefer the environment variables: a
  flag lands in your shell history and in the process list.
- **The heart database stores no personal data.** No IP addresses, no raw
  visitor tokens — only `sha256(per-install salt + token)`, so the database
  cannot be correlated with anything outside the service.
- **Folder and file names ARE published; paths are not.** The Ghost gallery
  shows each photograph's file name and its folder with any leading date
  removed, and groups the photographs into galleries named after their
  top-level folder — so anyone who can see the page can read those names. If a
  folder is called after a client, a child or an address, that goes up with it.
  What never leaves your machine is the rest of the path: the drive, the
  directories above the library, and the location of the report. The public
  heart endpoints carry opaque photo ids only; the one endpoint that returns
  paths, `/api/hearts/top`, requires the admin token.
- **`report.html` is for you, not for the web.** It carries full paths, folder
  names, dates and `file://` links by design — that is what makes it useful
  locally, and it is why the Ghost publisher builds separate markup rather than
  uploading the report. Don't serve the local report publicly.
