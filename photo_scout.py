#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Brian's Life LLC
# Part of Photo Scout. See the LICENSE file for terms.
"""
photo_scout.py - Local, zero-cost quality scoring for a photo and video library.

Scores every photo with three models, then blends them into one quality score
you can sort and cull by:

  1. LAION      - LAION-Aesthetic V2 (CLIP ViT-L/14 + linear head trained on
                  human aesthetic ratings). "Would a person call this beautiful?"
  2. MUSIQ      - Google's Multi-scale Image Quality Transformer, trained on the
                  AVA photography-contest ratings. Sees the whole frame at
                  1024px, so it judges composition and finish, not a thumbnail.
  3. SUBJECT    - CLIP zero-shot match against YOUR subject matter described in
                  plain language (western landscape, desert, mountains, etc.),
                  with a secondary tier for other subjects worth surfacing and a
                  distractor tier that drags down snapshots/test frames.

Then checks for faults the models are soft on: missed focus or motion blur,
judged by how wide the cleanest edges in the frame are, and blown highlights or
crushed blacks.

Video is handled in the SAME pass as stills: clips are sampled with ffmpeg, each
frame is scored exactly like a photograph (minus a handicap for compression and
motion blur), near-identical frames collapse, and the survivors that score well
are re-extracted at full native resolution as real still files.

Resolution is reported, never scored. Pixel dimensions appear on every card and
in the CSV so you can judge whether a frame is big enough for the job, but they
never move a score: the models rank composition, light, focus and exposure, and
how many megapixels a file has is a fact about the file rather than a quality of
the photograph. The one thing resolution does decide is admission - anything
whose shorter side falls below --min-edge (500px by default) is not scored at
all, which keeps icons, emoji, memes and web thumbnails out of the report.

Everything runs on your machine. No API calls, no per-image cost.

THE PHOTO LIBRARY IS READ-ONLY. RAW files and video clips are opened for reading
only. Nothing is created, modified or deleted anywhere under --root: every byte
this script writes goes into its output directory, which defaults to a
'_photo_scout' folder beside the script and is refused outright if you point it
inside the library.

Usage
-----
  # First run against one folder, to sanity-check before committing to the library
  python photo_scout.py --root /path/to/photos --folder "2011-06-28 Yellowstone"

  # All output lands beside this script by default. Override with --out:
  python photo_scout.py --root /path/to/photos --out ./_photo_scout

  # Whole library, photos and video together (resumable - Ctrl+C any time).
  # --root is only needed the first time: the output folder remembers its library
  python photo_scout.py

  # Stills only
  python photo_scout.py --no-video

  # Rebuild the master report from what has already been scored, without scoring more
  python photo_scout.py --report-only

  # Only the top picks and strong photographs, in a report of their own
  python photo_scout.py --report-only --strong-top

  # Windows paths work the same way, quoted:  --root "D:\\Photos"

See INSTALL.md for install steps.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import contextlib
import csv
import errno
import functools
import hashlib
import html
import importlib.metadata
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

import numpy as np
from PIL import Image, ImageFile
from PIL import features as _pil_features

# Some RAW-embedded JPEGs are slightly truncated; don't let that kill a run.
ImageFile.LOAD_TRUNCATED_IMAGES = True
# HEIC and HEIF - iPhone photographs, and the .heif/.hif files some Canon, Sony
# and Fujifilm cameras write - are read through pillow-heif, which requirements.txt
# installs. 10-bit files are brought down to 8 bits, like everything else here.
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_SUPPORT = True
except ImportError:
    HEIF_SUPPORT = False
# Pillow reads AVIF itself, from 11.3 on.
AVIF_SUPPORT = bool(_pil_features.check("avif"))

# Pillow picks a decoder by a file's contents, not its name, and knows dozens of
# formats - including PostScript, which it hands to Ghostscript to run. Only the
# ones this script claims to read are ever tried. (JPEG includes MPO, the
# multi-picture JPEG some cameras write.)
IMAGE_FORMATS = (["JPEG", "PNG", "TIFF", "WEBP"]
                 + (["HEIF"] if HEIF_SUPPORT else []) + (["AVIF"] if AVIF_SUPPORT else []))

# Pillow's guard against decompression bombs defaults to 89 megapixels, which
# real panoramas exceed. Raised, not removed: a crafted file claiming billions of
# pixels still fails as that one image's error instead of exhausting memory.
# Pillow refuses outright at twice this, so anything up to a gigapixel loads.
Image.MAX_IMAGE_PIXELS = 500_000_000


# ---------------------------------------------------------------------------
# CONFIGURATION - edit this block to retune the pipeline for your own work.
# The shipped prompt lists target western landscape work; replacing them with
# descriptions of your own subject matter is the highest-leverage change here.
# ---------------------------------------------------------------------------

RAW_EXTENSIONS = {
    ".nef", ".nrw",                  # Nikon
    ".cr2", ".cr3", ".crw",          # Canon
    ".arw", ".srf", ".sr2",          # Sony
    ".raf",                          # Fujifilm
    ".orf",                          # Olympus, OM System
    ".rw2",                          # Panasonic
    ".pef",                          # Pentax
    ".srw",                          # Samsung
    ".rwl",                          # Leica
    ".3fr", ".fff",                  # Hasselblad
    ".iiq",                          # Phase One
    ".mrw",                          # Minolta
    ".kdc", ".dcr",                  # Kodak
    ".erf",                          # Epson
    ".mef",                          # Mamiya
    ".mos",                          # Leaf
    ".dng",                          # Adobe, and many cameras and phones
}
HEIF_EXTENSIONS = {".heic", ".heif", ".hif"}
STD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".avif"} | HEIF_EXTENSIONS
IMAGE_EXTENSIONS = RAW_EXTENSIONS | STD_EXTENSIONS

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".mts", ".m2ts", ".wmv",
                    ".mpg", ".mpeg", ".mxf", ".3gp", ".mod", ".tod"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

# --- Video sampling --------------------------------------------------------
# One frame every N seconds is pulled out and scored exactly like a photograph.
VIDEO_SAMPLE_SECONDS = 3.0
VIDEO_MAX_SAMPLES = 400          # safety cap per clip (400 x 3s = 20 min of footage)

# A flat handicap on every video frame, applied after the three axes combine.
#
# What it stands for: 8-bit depth instead of 12 or 14, chroma subsampling,
# inter-frame compression, and motion blur from a shutter angle chosen to make
# movement look smooth rather than to freeze an instant. None of that is
# reliably visible in a downscaled proxy, so the models cannot see it - the
# penalty is the part of the judgment they structurally cannot make.
#
# What it does NOT stand for, deliberately: resolution. Pixel count is reported
# beside each frame and left out of every score, here as everywhere else, so
# that you decide whether a frame is big enough for the job. Clips too small to
# be worth considering at all are dropped by MIN_IMAGE_EDGE instead.
#
# Flat rather than proportional, because the deficit belongs to the medium, not
# to the individual frame: a great frame and a poor frame off the same clip
# share a bit depth and a codec. A constant leaves the ordering of frames
# against each other untouched and shifts the whole population relative to
# stills, which is exactly the intent.
#
# 6.0 is half a verdict band (the bands sit 12 points apart), and less than
# BLUR_PENALTY - so being video costs less than being out of focus, which is the
# right ordering.
VIDEO_FRAME_PENALTY = 6.0

# Frames scoring at or above this get re-extracted from the source at FULL
# resolution as a real, usable still. Default matches the STRONG band.
VIDEO_EXTRACT_MIN_SCORE = 66.0
VIDEO_EXTRACT_MAX_PER_VIDEO = 12   # keep the best N per clip, after dedup
VIDEO_EXTRACT_FORMAT = "png"       # png = lossless; use "jpg" to save disk

# An iPhone Live Photo is a still plus a 3-second .mov of the same name beside
# it. The clip is the still with motion either side, so scoring it only adds
# near-copies. A .mov this short with a same-named photograph next to it is
# skipped; set this to 0 to score those clips like any other video.
LIVE_PHOTO_MAX_SECONDS = 4.0
LIVE_PHOTO_STILLS = {".heic", ".heif", ".jpg", ".jpeg"}

# Put a folder with this name anywhere in the library and everything inside it,
# at any depth, is left out of the reports. Nothing is deleted or moved: the
# photographs stay exactly where they are, and renaming the folder back brings
# them straight into the next report with no rescore needed.
HIDE_DIR_NAME = "hide_from_photo_scout"


# Folders video editing software fills with preview renders and cached media:
# temporary files the app recreates whenever it needs them, usually copies of
# footage that is already in the library, and sometimes in formats ffmpeg
# cannot read. They are skipped like the folders below, and anything scored
# from one by an earlier run is left out of the reports. Exact names only - an
# ordinary folder must never be caught by accident - plus Premiere's per-project
# preview folders, which are named after the project and end in .PRV.
EDITOR_CACHE_DIRS = {
    # Adobe Premiere Pro
    "adobe premiere pro preview files", "adobe premiere pro video previews",
    "adobe premiere pro audio previews", "adobe premiere pro auto-save",
    # Adobe apps generally
    "media cache files", "media cache", "peak files",
    # Adobe After Effects
    "adobe after effects disk cache",
    # DaVinci Resolve
    "cacheclip",
}


def is_editor_cache_dir(name: str) -> bool:
    """True for a folder a video editor keeps its caches in, by name."""
    n = str(name).strip().lower()
    return n in EDITOR_CACHE_DIRS or (n.endswith(".prv") and len(n) > 4)


def is_apple_double(name: Optional[str]) -> bool:
    """
    A macOS metadata file: copying to a drive macOS does not fully understand
    (exFAT, FAT, a Windows share) leaves a hidden '._' twin beside each file,
    carrying the same extension but no picture.
    """
    return bool(name) and Path(str(name).replace("\\", "/")).name.startswith("._")


def is_hidden(path: Optional[str]) -> bool:
    """
    True when any folder along this path is the hide folder, or a video
    editor's cache folder.

    Checked against the whole path rather than only the parent, so hiding a
    folder hides its subfolders too. Case-insensitive and separator-agnostic:
    Windows says HIDE_FROM_PHOTO_SCOUT and a\\b, other systems say
    hide_from_photo_scout and /a/b, and both must behave identically. Cache
    folders are matched against the folders only, never the file's own name.
    """
    if not path:
        return False
    parts = str(path).replace("\\", "/").split("/")
    return (any(part.strip().lower() == HIDE_DIR_NAME for part in parts)
            or any(is_editor_cache_dir(part) for part in parts[:-1]))


# Folders to skip entirely (sync scratch dirs, previous script output, etc.)
SKIP_DIR_NAMES = {".tmp.drivedownload", "_photo_scout", "photo_scout", "_to_delete",
                  ".picasaoriginals", "originals",
                  ".thumbnails", "$recycle.bin", "system volume information",
                  "__pycache__", ".git", "node_modules", ".ipynb_checkpoints"}

# Standard subdirectories of a Python virtual environment. These are pruned ONLY
# from a directory that also contains a pyvenv.cfg, so a photo folder that happens
# to be called "Scripts" is never affected. Without this, creating a venv inside
# the library means site-packages ships dozens of icons, test fixtures and sample
# images that get scored as if they were your photographs.
VENV_SUBDIRS = {"lib", "lib64", "include", "scripts", "bin", "share", "etc"}

# How the three models combine into the headline number. Must sum to 1.0.
#
# LAION and MUSIQ were weighted from photographers' own picks: across 55 shoots,
# which frames were published against the rest of the same shoot. The two did
# about equally well alone and better together, and this mix was among the best.
# A technical-quality model (NIMA, KonIQ, HyperIQA, LIQE) added nothing on
# curated work and made portraits worse, so there is no technical axis - focus
# and exposure faults are caught by DEFECT_RULES instead.
#
# Subject weight is deliberately low. CLIP recognizes almost any competent
# landscape as on-subject, so on a western-landscape library the subject score
# saturates near 100 (observed median 96.6, p75 99.7) and adds roughly the same
# constant to every photograph. It still earns its 0.15 by pushing snapshots,
# test frames and documents down - but it cannot separate one good landscape
# from another, so the weight belongs on the models that actually vary.
#
# Raise WEIGHT_SUBJECT_CLIP toward 0.30 if your library is mixed enough that
# "is this even the right subject?" is a real question. Lower it further if
# nearly everything you shoot is already on-subject.
WEIGHT_AESTHETIC_LAION = 0.40
WEIGHT_AESTHETIC_MUSIQ = 0.45
WEIGHT_SUBJECT_CLIP = 0.15

# Observed practical range of each raw model output, used to stretch scores to 0-100.
# Both nominally span 1-10, but real photo libraries cluster far tighter.
# Calibration replaces these with the spread of your own library.
AESTHETIC_RANGE_LAION = (4.0, 7.5)
AESTHETIC_RANGE_MUSIQ = (3.7, 5.6)

# Near-duplicate detection. Two images whose 64-bit perceptual hashes differ by
# <= this many bits are treated as the same shot. 0 = only exact matches.
# 5 is a good default: it collapses bracketed exposures and burst frames while
# keeping genuinely different compositions apart.
PHASH_HAMMING_THRESHOLD = 5
# Two frames of one shoot may differ by this much instead if they were taken
# within NEAR_DUP_MINUTES of each other: a burst drifts as the train comes closer.
PHASH_HAMMING_BURST = 8
NEAR_DUP_MINUTES = 10

# Blur is judged by edge width: how many pixels the cleanest edges take to go from
# dark to light, in whichever direction they are widest (see edge_widths()). It is
# measured on a BLUR_SIZE canvas; a smaller one hides slight blur. About 0.5 for a
# crisp photograph. A score penalty, not a hard reject, so you can still review what
# it flags. Set on 335 hand-labeled photographs.
BLUR_SIZE = 1600           # px, longest side; smaller images are measured as they are
BLUR_STRONG = 1.10         # wider than this: "looks soft or out of focus"
BLUR_PENALTY = 10.0        # points subtracted from the composite
BLUR_SLIGHT = 0.89         # wider than this, a photograph is a little soft
BLUR_SOFT_PENALTY = 5.0

# Straight-line blur - camera shake, a moving car - smears the edges that lie
# across the movement and leaves the rest crisper. When the widest direction is
# this many times the narrowest, blur is put down to motion, unless the camera
# recorded a shutter much faster than 1 / (35mm focal length).
MOTION_UNEVEN = 1.3
MOTION_FAST_SHARE = 0.25   # faster than a quarter of 1 / focal length: not motion
MOTION_PENALTY = 5.0

# At this exposure and longer - silky water, light trails, streaking clouds - blur
# is usually a choice, so it is noted but costs no points.
LONG_EXPOSURE_S = 1.0

# Faults worth naming on the card, as (wording, test, points off). Kept in one
# place because the score, the note and the report's highlighting all need to
# agree on which photographs trip which flag. A photograph with no edges to judge
# is never called soft.
#
# The blur rules exclude one another, so a soft photograph loses points once.
DEFECT_RULES = (
    ("looks soft or out of focus", lambda m: blur_fault(m) == "soft", BLUR_PENALTY),
    ("possible camera shake", lambda m: blur_fault(m) == "shake", MOTION_PENALTY),
    ("possible motion blur", lambda m: blur_fault(m) == "motion", MOTION_PENALTY),
    ("may be slightly soft", lambda m: blur_fault(m) == "slight", BLUR_SOFT_PENALTY),
    ("highlights are blown", lambda m: m.hi > 0.12, 6.0),
    ("large crushed-black areas", lambda m: m.lo > 0.35, 4.0),
)
DEFECT_TEXTS = tuple(t for t, _, _ in DEFECT_RULES)
BLUR_TEXTS = DEFECT_TEXTS[:4]

# Separates the facts on a card's feedback line. The report splits on it to pick
# the defect out for highlighting, so it must not appear inside a fact.
NOTE_SEP = " \u00b7 "

# Each entry is (clip_prompt, short_label). The prompt is what CLIP compares the
# image against; the short label is what appears in your report sentence.
#
# PRIMARY subjects: what you are trying to surface. Shipped tuned for western
# landscape work - replace these with your own.
PRIMARY_PROMPTS = [
    ("a dramatic fine art landscape photograph of red rock desert canyons", "red rock canyon country"),
    ("a fine art photograph of snow capped mountain peaks at golden hour",  "golden-hour mountain peaks"),
    ("a wide open western american landscape with big sky",                 "wide-open western vista"),
    ("a fine art photograph of desert sand dunes and stark terrain",        "stark desert terrain"),
    ("a sweeping vista of a national park wilderness",                      "national park wilderness"),
    ("an alpine lake reflecting mountains, fine art landscape print",       "alpine lake reflection"),
    ("a dramatic sunset over a vast salt flat or lake",                     "sunset over open water or salt flat"),
    ("a long exposure night photograph of the milky way over desert terrain", "night sky over desert"),
    ("a moody atmospheric landscape with dramatic storm clouds",            "moody storm-light landscape"),
    ("a scenic photograph of a beach or rugged ocean coastline",            "beach or coastline"),
]

# SECONDARY subjects: worth flagging when strong, but not the main target. Scored
# slightly lower than primary so landscapes float to the top, while a genuinely
# strong outlier still surfaces.
SECONDARY_PROMPTS = [
    ("a striking architectural photograph with strong geometry",        "strong architectural geometry"),
    ("an evocative environmental portrait of a person",                 "an environmental portrait"),
    # Names some animals on purpose: "an animal in natural habitat" also matched
    # people, blimps and bottles standing alone in a landscape.
    ("a wildlife photograph of a deer, bird or other wild animal",      "wildlife"),
    ("a botanical macro photograph of a flower with beautiful light",   "a botanical macro"),
    ("an intimate close up of tree bark texture and natural detail",    "an intimate nature detail"),
    ("a fine art black and white photograph with strong tonal contrast", "high-contrast black and white"),
    ("an abstract photograph of natural patterns and textures",         "an abstract natural texture"),
    ("a nostalgic photograph of americana roadside infrastructure",     "roadside americana"),
    ("an automotive photograph of a car or truck",                      "a vehicle"),
    ("an event photograph of a crowd at a festival, parade or concert", "an event or crowd"),
]
SECONDARY_DISCOUNT = 0.80  # secondary matches score at 80% of a primary match

# Below this subject score the distractors below outweigh the subjects above, so
# the closest subject is only a weak guess and the card says "No clear subject"
# instead of naming it. Changes the wording only, never the score, and takes
# effect on the next run of any kind. 0 always names the closest subject.
SUBJECT_LABEL_MIN = 50.0

# DISTRACTORS: things that should NOT surface at all. Their similarity competes
# with the targets, so a snapshot scores low on subject.
DISTRACTOR_PROMPTS = [
    ("a blurry out of focus accidental photograph",                     "an accidental frame"),
    ("a casual snapshot of friends at a party",                         "a casual snapshot"),
    ("a photograph of a parking lot or an ordinary street with nothing of interest", "an unremarkable scene"),
    ("a test shot of a wall, floor, or lens cap",                       "a test shot"),
    ("an underexposed dark frame with no visible subject",              "an underexposed frame"),
    ("a cluttered indoor snapshot with poor lighting",                  "a cluttered indoor snapshot"),
    ("a screenshot or a photograph of a document or sign",              "a document or sign"),
    ("a photograph of food on a table",                                 "a food photo"),
]

# Verdict bands applied to the final composite score.
VERDICT_BANDS = [
    (78.0, "TOP PICK"),
    (66.0, "STRONG"),
    (54.0, "MAYBE"),
    (0.0, "LOW"),
]
SHORTLIST_VERDICTS = ("TOP PICK", "STRONG")     # shortlist.csv, --strong-top and Ghost

# Floors on the raw aesthetic scores - each model's own rating, roughly 1-10,
# before any calibration. Calibration grades on a curve: a library's top 5% are
# TOP PICK however good that library is, so a weak batch would still have its
# best crowned. A photograph is held one verdict lower - TOP PICK becomes
# STRONG, STRONG becomes MAYBE - only when it misses the floor of BOTH models,
# so the top verdicts mean a model rated it well in its own right, and neither
# model's blind spots can veto a photograph the other rates highly. Without a
# MUSIQ score, LAION's floor decides alone.
#
# Raise a floor to make that verdict stricter, lower it to relax it, or set it
# to None to leave that model out of it (both None switches the floor off).
# For scale: a typical personal library centers around 4.5-5.0 on LAION and
# 4.5 on MUSIQ, and LAION's own "good aesthetics" image sets start at 5, 6 and
# 6.5. The MUSIQ floors are set to be as strict as LAION's. A change takes
# effect on the next run of any kind; nothing is rescored.
TOP_PICK_MIN_AESTHETIC_LAION = 5.4
TOP_PICK_MIN_AESTHETIC_MUSIQ = 5.25
STRONG_MIN_AESTHETIC_LAION = 5.0
STRONG_MIN_AESTHETIC_MUSIQ = 4.9

# Tunables that --calibrate may override, written to calibration.json in the
# output directory. Delete that file to return to the defaults above.
CALIBRATABLE = ("AESTHETIC_RANGE_LAION", "AESTHETIC_RANGE_MUSIQ", "VERDICT_BANDS",
                "WEIGHT_AESTHETIC_LAION", "WEIGHT_AESTHETIC_MUSIQ", "WEIGHT_SUBJECT_CLIP")
# The values above as the script sets them, for a library with no calibration.
SHIPPED = {k: globals()[k] for k in CALIBRATABLE}
CALIBRATION_FILE = "calibration.json"

# Everything this script produces goes in ONE directory, and by default that
# directory sits next to the script - never inside your photo library. The
# library is treated as strictly read-only input: originals are opened 'rb' and
# nothing is ever created, modified or deleted underneath --root.
OUTPUT_DIRNAME = "_photo_scout"
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = SCRIPT_DIR / OUTPUT_DIRNAME

# --- Tagging ---------------------------------------------------------------
# Tags you type into the report are hand-authored data, not derived output, so
# they live in their own file and --reset preserves them.
TAGS_FILE = "tags.json"
# The list of photographs hidden with the hide box, inside tags.json. Every other
# key in that file is a full path, so the two cannot be confused.
HIDDEN_KEY = "hidden_photos"
# Which photographs tags.json hid last time, so that a tags.json which would
# bring some back is noticed. Kept by --reset along with tags.json.
HIDDEN_FILE = "hidden_photos.json"
# What this library is, and what has been renamed in it. Kept by --reset too: it
# is what ties photographs to their hearts and uploads on Ghost.
LIBRARY_FILE = "library.json"
LOCK_FILE = ".photo_scout.lock"         # held by the run that is using the output folder
# How far apart two modified times can be and still be the same: memory cards and
# some external drives keep them to the nearest two seconds.
MOVED_MTIME_SLACK = 2.5
# A folder holding at least this share of the scored photographs is the same
# library in a new place. Less, and it is another one, or a typing mistake.
MOVED_LIBRARY_SHARE = 0.5
# What the save button on a Ghost page made with --show-hidden downloads. A browser adds ' (1)' to a
# second copy, so anything of this shape is taken. Renamed once it has been used.
WEB_HIDES_GLOB = "psc-web-hidden*.json"
WEB_HIDES_DONE = ".done"
TAG_MAX_LEN = 40
# Alphanumerics, space, underscore, hyphen. Nothing else is allowed through, in
# the browser or here. That restriction is also what makes tags safe to render:
# with no angle brackets, quotes or ampersands there is nothing to inject.
TAG_ALLOWED_RE = re.compile(r"[^A-Za-z0-9 _-]")
THUMB_SIZE = 400                  # long edge, px, for the review contact sheet
SCORING_SIZE = 512                # long edge fed to CLIP (it downsamples further)
DETAIL_SIZE = 1024                # long edge for MUSIQ

# --- Practical size floor ---------------------------------------------------
# This tool judges photographs and video stills. A real library always contains
# images that are neither: app icons, emoji, sprite sheets, saved memes, GIF
# reactions, downloaded web thumbnails, screenshots of thumbnails. Scoring them
# costs time and puts junk in the report, and no aesthetic model will reliably
# tell you a meme is not a landscape.
#
# The filter is dimensional rather than by file type, because a JPEG can be
# either. Anything whose SHORTER side falls below MIN_IMAGE_EDGE is skipped
# without being scored at all.
#
# Why the shorter side: it is the dimension that survives cropping. A legitimate
# 3:1 panorama is still comfortably over 500 pixels tall, whereas a 480x360 meme
# is not. Measuring the longer side would let almost every meme through.
#
# Why 500: it sits in the empty gap between the two populations. The smallest
# export any camera or phone produces is around 1024 on the long edge, so no
# real photograph comes near it; icons, emoji and reaction GIFs are almost all
# under 500 on at least one side. It is a floor, not a quality bar - see
# --min-edge to move it, and --min-edge 0 to switch the filter off and score
# everything.
#
# NOTE this is the ONLY place resolution is allowed to influence anything. It
# decides whether a file is a photograph worth looking at; it never adjusts a
# score. See _score_one().
MIN_IMAGE_EDGE = 500

# Browsers cannot display a NEF, so the report's lightbox shows a JPEG rendered
# from the RAW at this size. 1600px is enough to judge a photograph full-screen
# on a normal display and costs roughly 250 KB each - about 900 MB across 3,500
# photos. Drop to 1200 to halve that, or pass --no-previews to skip it entirely.
PREVIEW_SIZE = 1600
PREVIEW_QUALITY = 85

LAION_WEIGHTS_URL = (
    "https://github.com/christophschuhmann/improved-aesthetic-predictor/"
    "raw/main/sac%2Blogos%2Bava1-l14-linearMSE.pth"
)
# A checkpoint is not inert data - it is loaded into a model. Pinning the digest
# means a compromised host, a hijacked repository or a proxy rewriting the
# response is caught before torch reads a byte of it.
#
# Confirmed against two mirrors that carry the same upstream file:
# huggingface.co/spaces/Geonmo/laion-aesthetic-predictor and
# huggingface.co/chaofengc/IQA-PyTorch-Weights.
#
# The URL still points at the branch rather than a commit. That is deliberate:
# once the bytes are checked, a mutable URL cannot deliver anything unexpected -
# it can only stop working, which is loud rather than dangerous.
#
# If upstream ever republishes the file, this needs updating. Set
# PHOTO_SCOUT_LAION_SHA256 to work around it in the meantime; nobody should be
# stuck because a constant in here went stale.
LAION_WEIGHTS_SHA256 = "21dd590f3ccdc646f0d53120778b296013b096a035a2718c9cb0d511bff0f1e0"
# A ceiling on the download, so a redirect to something enormous cannot fill the
# disk before the digest gets a chance to reject it. The real file is under 4 MB.
LAION_WEIGHTS_MAX_BYTES = 64 * 1024 * 1024
# MUSIQ's AVA checkpoint, as Google Research publishes it (Apache 2.0). A plain
# NumPy archive, read with pickling refused, and pinned like the LAION head.
# PHOTO_SCOUT_MUSIQ_SHA256 overrides the digest.
MUSIQ_WEIGHTS_FILE = "musiq_ava_ckpt.npz"
MUSIQ_WEIGHTS_URL = "https://storage.googleapis.com/gresearch/musiq/ava_ckpt.npz"
MUSIQ_WEIGHTS_SHA256 = "707f2718e0d546ad9da82ac6190b2989650dc752721de80c563322f59a8c5f37"
MUSIQ_WEIGHTS_MAX_BYTES = 256 * 1024 * 1024      # the real file is 163 MB
# https for the real thing; file for the test suite, which verifies the
# checksum machinery without going near a network.
DOWNLOAD_SCHEMES = ("https", "file")
# Linked from the report footer.
PROJECT_URL = "https://github.com/BriansLifeLLC/photo-scout/"

CLIP_MODEL_ID = "openai/clip-vit-large-patch14"
# The exact commit in that repository. Unchanged upstream since 2023, so
# pinning it costs nothing and closes the door on the repository changing
# under a future run.
CLIP_MODEL_REVISION = "32bd64288804d66eefd0ccbe215aa642df71cc41"
CLIP_EMBED_DIM = 768   # ViT-L/14 projection width; the LAION head's input size


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

MAX_WORKERS = 8            # photographs prepared at a time, at most, unless --workers says more
LOG_DIR = "logs"           # in the output folder: one file per run
LOGS_KEPT = 20
_log_file = None


def log(msg: str) -> None:
    """One line on the screen, and in this run's log file."""
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    log_only(line)


def log_only(text: str) -> None:
    global _log_file
    if _log_file is None:
        return
    try:
        _log_file.write(text + "\n")
        _log_file.flush()          # readable during the run, and after a crash
    except OSError as exc:         # a full disk, say: not worth stopping a run for
        _log_file = None
        print(f"The log file could not be written ({exc}); carrying on without it.")


def log_traceback(on_screen: bool) -> None:
    """The error being handled, in full: always in the log file, on screen if asked."""
    text = traceback.format_exc().rstrip()
    log_only(text)
    if on_screen:
        print(text, file=sys.stderr, flush=True)


def printable_output() -> None:
    """
    Windows gives output sent to a file an old encoding with no room for most of
    the world's scripts. Print what it lacks as an escape, rather than stopping.
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


@contextlib.contextmanager
def logging_to(folder: Path, argv: list[str]):
    """Keep a copy of what this run prints, and of whatever stops it."""
    global _log_file
    opened = None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for old in sorted(folder.glob("photo-scout-*.log"))[:-(LOGS_KEPT - 1)]:
            old.unlink()
        path = folder / f"photo-scout-{time.strftime('%Y%m%d-%H%M%S')}.log"
        _log_file = opened = open(path, "a", encoding="utf-8", errors="backslashreplace")
        log_only(f"Options: {' '.join(argv)}")
        log(f"Log:                 {path}")
    except OSError as exc:
        log(f"No log file for this run: {exc}")
    try:
        yield
    except Exception:
        log_traceback(on_screen=False)      # it reaches the screen by itself
        raise
    finally:
        _log_file = None
        if opened:
            with contextlib.suppress(OSError):
                opened.close()


# ---------------------------------------------------------------------------
# What the run is running on, and how long it took
# ---------------------------------------------------------------------------

def cpu_name() -> str:
    """
    The processor's marketing name, e.g. 'AMD Ryzen 9 7950X 16-Core Processor'.

    platform.processor() would be simpler, but on Windows it gives a family
    and model number ('Intel64 Family 6 Model 151 ...') rather than a name.
    Each system keeps the name somewhere different; anything unexpected falls
    back to the architecture rather than failing the run over a label.
    """
    import platform
    name = ""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                name = str(winreg.QueryValueEx(key, "ProcessorNameString")[0])
        elif sys.platform == "darwin":
            import subprocess
            name = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"],
                                  capture_output=True, text=True, timeout=5).stdout
        else:
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.lower().startswith(("model name", "hardware", "cpu model")):
                        name = line.split(":", 1)[1]
                        break
    except Exception:
        name = ""
    name = re.sub(r"\((?:R|TM|tm)\)", "", name)
    name = " ".join(name.split())
    return name or platform.machine() or "unknown processor"


def describe_device(device: str) -> str:
    """'GPU - NVIDIA GeForce RTX 4080' or 'CPU - AMD Ryzen 9 7950X ...'."""
    dev = str(device or "cpu")
    if dev.startswith("cuda"):
        try:
            import torch
            index = int(dev.split(":", 1)[1]) if ":" in dev else torch.cuda.current_device()
            return f"GPU - {torch.cuda.get_device_name(index)}"
        except Exception:
            return "GPU - CUDA device"
    if dev.startswith("mps"):
        return "GPU - Apple Silicon (Metal)"
    if dev == "cpu":
        return f"CPU - {cpu_name()}"
    return dev


def format_duration(seconds: float) -> str:
    """'7.2 s', '18 s', '16 min 54 s', '1 h 46 min 51 s'."""
    if seconds < 10:
        return f"{seconds:.1f} s"
    total = int(round(seconds))
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h} h {m} min {s} s"
    if m:
        return f"{m} min {s} s"
    return f"{s} s"


# The steps of scoring, in the order the summary lists them.
PART_READ = "Reading photos"
PART_VIDEO = "Sampling videos"
PART_SAVE_IMAGES = "Previews and thumbs"
PART_MEASURE = "Blur and exposure"
PART_RESIZE = "Resizing for models"
PART_WAIT = "Waiting for photos"
PART_CLIP_PREP = "Preparing for CLIP"
PART_CLIP = "CLIP"
PART_MUSIQ = "MUSIQ"
PART_SAVE_SCORES = "Saving scores"
# Photographs are prepared several at a time, while the models score one at a time.
PREPARING_PARTS = (PART_READ, PART_VIDEO, PART_SAVE_IMAGES, PART_MEASURE, PART_RESIZE)
SCORING_PARTS = (PART_WAIT, PART_CLIP_PREP, PART_CLIP, PART_MUSIQ, PART_SAVE_SCORES)


class RunSummary:
    """
    Times each stage of a run and prints what ran on what, and for how long,
    at the end - or at Ctrl+C, with the time so far.
    """

    def __init__(self):
        self.started = time.monotonic()
        self.device = None        # set when the models load, e.g. 'GPU - ...'
        self.idle = None          # why no models were loaded, when they weren't
        self.stages = []          # [label, seconds, note]
        self.scored = 0           # images scored, counting each video frame
        self.scoring_secs = 0.0   # time spent scoring them, models already loaded
        self.parts = {}           # step of scoring -> [seconds, seconds of it on the CPU]
        self.workers = 0          # how many photographs are prepared at a time
        self._lock = threading.Lock()

    def stage(self, label: str):
        """Time a stage: `with RUN.stage("Reports"): ...`"""
        run = self

        class _Stage:
            def __enter__(self):
                self.t = time.monotonic()
                self.entry = [label, 0.0, ""]
                run.stages.append(self.entry)
                return self.entry

            def __exit__(self, *exc):
                self.entry[1] = time.monotonic() - self.t
                return False
        return _Stage()

    @contextlib.contextmanager
    def part(self, label: str):
        """Time one step of scoring, added up over every image: `with RUN.part("MUSIQ"): ...`"""
        wall, cpu = time.perf_counter(), time.thread_time()
        try:
            yield
        finally:
            wall, cpu = time.perf_counter() - wall, time.thread_time() - cpu
            with self._lock:
                entry = self.parts.setdefault(label, [0.0, 0.0])
                entry[0] += wall
                entry[1] += cpu

    def part_lines(self, stage_secs: float) -> list[str]:
        """Where the scoring time went, a line per step."""
        def line(label, secs, total, note="", indent=4):
            return (f"{'':{indent}}{label:<{26 - indent}}{format_duration(secs):>14}  "
                    f"{100 * secs / max(total, 1e-6):3.0f}%" + (f"   {note}" if note else ""))

        mine = {p: v[0] for p, v in self.parts.items() if p in SCORING_PARTS}
        # Stopped partway through an image, its steps are timed but it is not counted.
        scoring = max(self.scoring_secs, sum(mine.values()))
        total = max(stage_secs, scoring)
        out = [line("Getting ready", total - scoring, total, "finding files, loading models")]
        out += [line(p, mine[p], total) for p in SCORING_PARTS if p in mine]
        out.append(line("Everything else", scoring - sum(mine.values()), total))

        theirs = {p: self.parts[p] for p in PREPARING_PARTS if p in self.parts}
        work = sum(secs for secs, _ in theirs.values())
        if work:
            out.append("    Meanwhile, preparing photos: " + (
                f"about {format_duration(work / self.workers)} for each of {self.workers} workers"
                if self.workers > 1 else format_duration(work)))
            if self.workers > 1:
                out.append(f"      (the times below are all {self.workers} added together)")
        for p, (secs, cpu) in theirs.items():
            # Time that passed without the processor working went to the drive, to
            # whatever scans files as they are opened, or to waiting for a turn.
            idle = format_duration(max(secs - cpu, 0.0))
            out.append(line(p, secs, work, f"about {idle} of it waiting for the drive"
                            + (" or the processor" if self.workers > 1 else "")
                            if p == PART_READ else "", indent=6))
        return out

    def drop(self, label: str) -> None:
        """Leave a stage out of the summary - it turned out to have nothing to do."""
        self.stages = [st for st in self.stages if st[0] != label]

    def log(self, stopped: bool = False) -> None:
        total = time.monotonic() - self.started
        rule = "-" * 60
        log(rule)
        head = "Stopped early." if stopped else "Done."
        log(f"{head} Running on: {self.device}" if self.device
            else f"{head} No models loaded{f' - {self.idle}' if self.idle else ''}.")
        log(f"Total runtime: {format_duration(total)}" + (" (stopped early)" if stopped else ""))
        for label, secs, note in self.stages:
            log(f"  {label:<14}{format_duration(secs):>16}" + (f"   {note}" if note else ""))
            if label == "Scoring" and self.scored and self.parts:
                for line in self.part_lines(secs):
                    log(line)
        log(rule)


RUN = RunSummary()


def open_image(source) -> Image.Image:
    """Image.open(), limited to IMAGE_FORMATS."""
    return Image.open(source, formats=IMAGE_FORMATS)


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


class ModelUnavailable(RuntimeError):
    """A model could not be downloaded or verified, so scoring cannot start."""


class ChecksumMismatch(ModelUnavailable):
    pass


def model_cache_dir() -> Path:
    return Path.home() / ".cache" / "photo_scout"


def musiq_weights(cache_dir: Optional[Path] = None) -> Path:
    """
    MUSIQ's checkpoint, verified in full before it is read.

    A copy that fails the check is discarded and fetched again; a second
    failure stops MUSIQ from loading at all.
    """
    cache_dir = cache_dir or model_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / MUSIQ_WEIGHTS_FILE
    want = os.environ.get("PHOTO_SCOUT_MUSIQ_SHA256") or MUSIQ_WEIGHTS_SHA256
    if path.exists() and sha256_file(path) != want:
        log("The cached MUSIQ checkpoint does not match its expected checksum - "
            "discarding and fetching again")
        path.unlink()
    if not path.exists():
        log("Downloading the MUSIQ checkpoint (~165 MB, one time)")
        download_verified(MUSIQ_WEIGHTS_URL, path, want, MUSIQ_WEIGHTS_MAX_BYTES,
                          timeout=300, override="PHOTO_SCOUT_MUSIQ_SHA256")
    return path


def load_musiq_model(device: str, cache_dir: Optional[Path] = None):
    """MUSIQ, ready to score, or None (with the reason logged) if it cannot load."""
    try:
        import musiq
        log("Loading MUSIQ (AVA)")
        return musiq.load_musiq(musiq_weights(cache_dir), device)
    except ChecksumMismatch as exc:
        log(f"MUSIQ was not loaded: its checkpoint failed verification.\n{exc}")
    except Exception as exc:
        log(f"Could not load MUSIQ ({exc}).")
    log("Continuing without MUSIQ: scores lean on LAION alone until it loads.")
    return None


def download_verified(url: str, dest: Path, expected_sha256: str,
                      max_bytes: int, timeout: int = 120,
                      override: str = "PHOTO_SCOUT_LAION_SHA256") -> None:
    """
    Fetch a file and refuse to keep it unless its digest matches.

    Written to a temporary name first, so a failed or tampered download can
    never be left behind looking like a good one. Nothing lands at `dest` that
    has not already been verified.
    """
    import http.client
    import urllib.request

    scheme = urllib.parse.urlsplit(url).scheme
    if scheme not in DOWNLOAD_SCHEMES:
        raise ValueError(f"refusing to download over {scheme!r}")

    # A name of its own, since two runs can be fetching the same file.
    for old in dest.parent.glob(f"{dest.name}*.part"):
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()            # left by a run that was cut short
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}-{secrets.token_hex(3)}.part")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "photo-scout"})
        # The scheme was checked above, which is what B310 asks for.
        resp = urllib.request.urlopen(req, timeout=timeout)  # nosec B310
        with resp, open(tmp, "wb") as out:
            written = 0
            while True:
                block = resp.read(1 << 16)
                if not block:
                    break
                written += len(block)
                if written > max_bytes:
                    raise ChecksumMismatch(
                        f"{url} is larger than the {max_bytes} byte ceiling - "
                        f"this is not the file it should be.")
                out.write(block)
        got = sha256_file(tmp)
        if got != expected_sha256:
            raise ChecksumMismatch(
                f"Checksum mismatch on {url}\n"
                f"  expected {expected_sha256}\n"
                f"  got      {got}\n"
                f"The file was discarded. Either the download was corrupted, or "
                f"what is being served is not what this script was written "
                f"against. If upstream has legitimately republished it, set "
                f"{override} to the new digest.")
        try:
            tmp.replace(dest)
        except PermissionError:
            # Windows won't replace a file another run has just fetched and opened.
            if not dest.exists() or sha256_file(dest) != expected_sha256:
                raise
    except (OSError, http.client.HTTPException) as exc:
        raise ModelUnavailable(f"could not download {url}\n  {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)


def rescale(value: float, lo: float, hi: float) -> float:
    """
    Map a raw model score onto 0-100, clamped.

    A zero-width range would divide by zero. That is reachable in practice: if a
    model returns near-identical values across a library, calibration can derive
    lo == hi. Treat it as "no information" and return the midpoint rather than
    crashing - the axis then contributes a constant, which is the truth.
    """
    if value is None:
        return 0.0
    if hi - lo < 1e-9:
        return 50.0
    return float(np.clip((value - lo) / (hi - lo) * 100.0, 0.0, 100.0))


def verdict_for(score: float) -> str:
    for threshold, label in VERDICT_BANDS:
        if score >= threshold:
            return label
    return "LOW"


def hamming64(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


# ---------------------------------------------------------------------------
# STAGE 1 - Image loading. RAW files are decoded read-only.
# ---------------------------------------------------------------------------

def _exif_taken(img) -> Optional[str]:
    """
    Capture timestamp as 'YYYY-MM-DD HH:MM:SS', or 'YYYY-MM-DD' when the camera
    recorded no usable clock time, or None when there is no date at all.

    Prefers EXIF DateTimeOriginal (when the shutter fired) over DateTime (when
    the file was last written), because editing software rewrites the latter.
    Stored in this shape because it sorts correctly as plain text - two frames
    from the same morning order by the minute they were taken - and a date-only
    value sorts ahead of any timed one on the same day, which is the only
    sensible place to put it.
    """
    try:
        exif = img.getexif()
        if not exif:
            return None
        # 0x8769 is the Exif sub-IFD, where the interesting timestamps live.
        try:
            sub = exif.get_ifd(0x8769)
        except Exception:
            sub = {}
        raw = (sub.get(36867)          # DateTimeOriginal
               or sub.get(36868)       # DateTimeDigitized
               or exif.get(306))       # DateTime (file modification)
        if not raw or not isinstance(raw, str):
            return None
        # EXIF format is 'YYYY:MM:DD HH:MM:SS'; the time half is optional and
        # some cameras write placeholder zeros into it.
        chunks = raw.strip().split()
        head = chunks[0].replace(":", "-")
        parts = head.split("-")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            return None
        y, m, d = (int(p) for p in parts)
        if not (1900 <= y <= 2200 and 1 <= m <= 12 and 1 <= d <= 31):
            return None
        stamp = f"{y:04d}-{m:02d}-{d:02d}"

        if len(chunks) > 1:
            tparts = chunks[1].split(":")
            if len(tparts) >= 2 and all(p.isdigit() for p in tparts[:3]):
                hh, mm = int(tparts[0]), int(tparts[1])
                ss = int(tparts[2]) if len(tparts) > 2 else 0
                if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
                    stamp += f" {hh:02d}:{mm:02d}:{ss:02d}"
        return stamp
    except Exception:
        return None


_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def pretty_date(stamp: Optional[str]) -> str:
    """
    '2026-08-24 14:03:22' -> 'August 24, 2026'. Empty string for anything
    unusable. Accepts a bare date too, for cameras that record no clock time.
    """
    if not stamp or len(stamp) < 10:
        return ""
    try:
        y, m, d = int(stamp[0:4]), int(stamp[5:7]), int(stamp[8:10])
        # Range-check before indexing: _MONTHS[m-1] with m=0 silently wraps to
        # December, which would render a malformed row as "December 0, 0".
        if not (1900 <= y <= 2200 and 1 <= m <= 12 and 1 <= d <= 31):
            return ""
        return f"{_MONTHS[m - 1]} {d}, {y}"
    except Exception:
        return ""


def pretty_time(stamp: Optional[str]) -> str:
    """
    '2026-08-24 14:03:22' -> '14:03'. Empty string when the camera recorded no
    time. 24-hour, because that is what was asked for and it sorts.
    """
    if not stamp or len(stamp) < 16:
        return ""
    try:
        hh, mm = int(stamp[11:13]), int(stamp[14:16])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return ""
        return f"{hh:02d}:{mm:02d}"
    except Exception:
        return ""


def _exif_shot(img) -> tuple[Optional[float], Optional[float]]:
    """
    Exposure time in seconds and the 35mm-equivalent focal length, or None for
    either one the camera did not record. Only the equivalent focal length is
    used: the real one says nothing about shake without knowing the sensor size.
    """
    try:
        sub = img.getexif().get_ifd(0x8769)
    except Exception:
        return None, None

    def num(v):
        try:
            v = float(v[0] if isinstance(v, (tuple, list)) else v)
        except (TypeError, ValueError, ZeroDivisionError, IndexError):
            return None
        return v if v > 0 else None
    return num(sub.get(0x829A)), num(sub.get(0xA405))   # ExposureTime, FocalLengthIn35mmFilm


@dataclass
class Measures:
    """What DEFECT_RULES test."""
    edge: Optional[float]                 # edge width in the widest direction, px
    hi: float
    lo: float
    uneven: Optional[float] = None        # widest direction / narrowest
    exposure_s: Optional[float] = None
    focal_35mm: Optional[float] = None


def blur_fault(m: Measures) -> Optional[str]:
    """'soft', 'shake', 'motion', 'slight' or None. At most one, so blur costs points once."""
    if m.edge is None or m.edge <= BLUR_SLIGHT:
        return None
    shutter = m.exposure_s * m.focal_35mm if m.exposure_s and m.focal_35mm else None
    uneven = m.uneven or 1
    if m.edge / uneven > BLUR_STRONG:
        return "soft"   # whichever way you look
    if uneven > MOTION_UNEVEN and (shutter is None or shutter >= MOTION_FAST_SHARE):
        # Nobody handholds a long exposure, so shake is not the likely cause there.
        return "shake" if shutter is not None and not is_long_exposure(m.exposure_s) else "motion"
    return "soft" if m.edge > BLUR_STRONG else "slight"


def is_long_exposure(exposure_s: Optional[float]) -> bool:
    return (exposure_s or 0) >= LONG_EXPOSURE_S


def defects(edge: Optional[float], clip_hi: float, clip_lo: float,
            uneven: Optional[float] = None, exposure_s: Optional[float] = None,
            focal_35mm: Optional[float] = None) -> list[str]:
    """Which quality flags a photograph trips, in order of seriousness."""
    m = Measures(edge, clip_hi, clip_lo, uneven, exposure_s, focal_35mm)
    return [t for t, test, _ in DEFECT_RULES if test(m)]


def shutter_text(exposure_s: float, focal_35mm: float) -> str:
    """'1/15 s at 200 mm' - the settings behind a camera-shake note."""
    return f"1/{round(1 / exposure_s)} s at {focal_35mm:.0f} mm"


def split_note(note: Optional[str]) -> tuple[str, str]:
    """
    Separate a feedback line into (facts, defect).

    Matched against the known wordings rather than by splitting on the last
    separator, so a subject label containing one cannot be mistaken for a fault.
    """
    note = note or ""
    for text in DEFECT_TEXTS:
        # A fault may carry its evidence in brackets: "possible camera shake (1/15 s at 200 mm)".
        m = re.search(re.escape(NOTE_SEP + text) + r"( \([^()]*\))?$", note)
        if m:
            return note[: m.start()], m.group(0)[len(NOTE_SEP):]
    return note, ""


def pretty_resolution(w: Optional[int], h: Optional[int]) -> str:
    """
    '6000 × 4000 · 24.0 MP', or '' when the dimensions were never recorded.

    Shown on every card precisely because resolution is kept out of the score.
    The models rank composition, light, focus and exposure; whether 2.1 MP is
    enough for the license you have in mind is a judgment about the job, not
    about the photograph, so it is put in front of you rather than guessed at.
    """
    if not w or not h:
        return ""
    return f"{w} × {h} · {(w * h) / 1e6:.1f} MP"


def spec_atoms(stamp: Optional[str], w: Optional[int], h: Optional[int]) -> list[str]:
    """
    The facts shown under a photograph, as pieces that must never be broken
    across a line: ['June 28, 2011', '07:00', '6000 × 4000', '24.0 MP'].

    Returned separately rather than as one string so the report can wrap between
    them and not inside them. A date split over two lines reads as a typo.
    """
    out = [b for b in (pretty_date(stamp), pretty_time(stamp)) if b]
    if w and h:
        out.append(f"{w} × {h}")
        out.append(f"{(w * h) / 1e6:.1f} MP")
    return out


# A date at the start or the end of a folder name: a four-digit year followed by
# a month, optionally a day, in any of the usual separator styles -
# "2011-07-05", "2011 6 28", "2011.07.05", "20110705".
_FOLDER_DATE_BODY = r"((?:19|20)\d{2})[-_.\s/]*(\d{1,2})(?:[-_.\s/]*(\d{1,2}))?(?!\d)"
_FOLDER_DATE_LEAD = re.compile(r"^\s*" + _FOLDER_DATE_BODY)
_FOLDER_DATE_TRAIL = re.compile(r"(?<!\d)" + _FOLDER_DATE_BODY + r"\s*$")
# Separators left stranded once the date is gone: "2011-07-05 - Wyoming".
_STRANDED = " -_.,/\\\t"


def strip_folder_date(name: Optional[str]) -> str:
    """
    Folder name with a leading or trailing date removed, for display.

    '2011-07-05 - Wyoming'  -> 'Wyoming'
    '2011 6 28 Tetons'      -> 'Tetons'
    'Arches 2010.03.12'     -> 'Arches'
    '2011 Wyoming'          -> '2011 Wyoming'   (a bare year is not a date)
    '2011-07-05'            -> '2011-07-05'     (nothing else left, so keep it)

    A month is required, so a year on its own is left alone - plenty of people
    name a folder just '2011' and mean it. Month and day are range-checked, so
    '1998 500 Photos' keeps its 500.
    """
    if not name:
        return ""
    # Nested folders are cleaned a component at a time, so
    # '2011-07-05 - Wyoming\\Publish' keeps its 'Publish'. The original
    # separators are preserved by splitting on them and putting them back.
    parts = re.split(r"([\\/])", name.strip())
    for i in range(0, len(parts), 2):
        parts[i] = _strip_one_component(parts[i])
    out = "".join(parts).strip()
    # If the folder was nothing but a date, there is no name to show, so the
    # original is better than a blank line.
    return out or name.strip()


def _strip_one_component(part: str) -> str:
    out = part.strip()
    for pattern in (_FOLDER_DATE_LEAD, _FOLDER_DATE_TRAIL):
        m = pattern.search(out)
        if not m:
            continue
        month = int(m.group(2))
        day = int(m.group(3)) if m.group(3) else None
        if not (1 <= month <= 12) or (day is not None and not (1 <= day <= 31)):
            continue                      # a number that merely looks like a date
        stripped = (out[:m.start()] + out[m.end():]).strip(_STRANDED).strip()
        if stripped:                      # never blank out a whole component
            out = stripped
    return out


def read_dimensions(path: Path) -> Optional[tuple[int, int]]:
    """
    (width, height) read from the file header, without decoding any pixels.

    Returns None when the size cannot be established cheaply. None means "let it
    through and decide later", never "reject" - a filter that guesses would be
    worse than no filter.

    RAW is the deliberate None case. Pillow cannot open a NEF or a CR2, and
    parsing one with libraw costs far more than the check saves on a run that
    walks the whole library every time. It is also unnecessary: no camera has
    ever written a RAW file anywhere near MIN_IMAGE_EDGE. Should one somehow
    exist, the backstop in _score_one() catches it after the decode.
    """
    if path.suffix.lower() in RAW_EXTENSIONS:
        return None
    try:
        # Image.open parses the header only; .load() is what would decode.
        with open_image(path) as im:
            return im.size
    except Exception:
        return None


def below_size_floor(size: Optional[tuple[int, int]], floor: int) -> bool:
    """
    True when an image is too small to be worth scoring.

    An unknown size passes, and a floor of 0 or less disables the check
    entirely. Note that EXIF orientation is irrelevant here: rotating an image
    swaps its two dimensions and min() is unchanged either way.
    """
    if floor <= 0 or not size:
        return False
    return min(size) < floor


def probe_video_size(path: Path) -> Optional[tuple[int, int]]:
    """
    (width, height) of a clip's first video stream, via ffprobe.

    The source clip's own resolution is what matters, not the downscaled proxy
    frames sampled for scoring: an extracted still comes out at native size.
    """
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "csv=s=x:p=0", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        w, h = out.stdout.strip().split("x")[:2]
        return int(w), int(h)
    except Exception:
        return None


def _demosaic(raw) -> Image.Image:
    return Image.fromarray(raw.postprocess(use_camera_wb=True, half_size=True,
                                           no_auto_bright=False, output_bps=8))


def load_image(path: Path, max_edge: int = SCORING_SIZE) -> Image.Image:
    """
    Return a downscaled RGB PIL image for `path`.

    For RAW files this prefers the camera's own embedded JPEG preview, which is
    typically 1-2 MP and decodes in ~30ms. Full Bayer demosaicing of a 12MP NEF
    takes 1-2 seconds - about 40x slower - and makes no difference once the
    image is resized to 512px for scoring. If no usable preview exists we fall
    back to a half-resolution demosaic.

    A preview smaller than BLUR_SIZE is fine for everything except judging
    blur - some editors store a small, heavily compressed one - so the demosaic
    is then carried along for that, as info["psc_blur"].

    The original file is opened read-only and never written to.
    """
    suffix = path.suffix.lower()

    taken = None
    shot = (None, None)
    for_blur = None
    if suffix in RAW_EXTENSIONS:
        import rawpy  # imported lazily so non-RAW users don't need libraw

        with rawpy.imread(str(path)) as raw:
            img = None
            try:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    import io
                    img = open_image(io.BytesIO(thumb.data))
                    img.load()
                    # The camera's embedded preview carries the full EXIF block,
                    # so the capture date comes free with the decode we already do.
                    taken, shot = _exif_taken(img), _exif_shot(img)
                elif thumb.format == rawpy.ThumbFormat.BITMAP:
                    img = Image.fromarray(thumb.data)
            except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError, AttributeError):
                img = None

            # Reject previews too small to score reliably, and re-demosaic instead.
            if img is None or max(img.size) < 512:
                img = _demosaic(raw)
            elif max(img.size) < BLUR_SIZE:
                try:
                    for_blur = _demosaic(raw)
                except rawpy.LibRawError:
                    pass   # the preview will do
    else:
        img = open_image(path)
        img.load()
        taken, shot = _exif_taken(img), _exif_shot(img)

    img = img.convert("RGB")

    # Honor the EXIF orientation flag so portrait shots aren't scored sideways.
    try:
        from PIL import ImageOps
        img = ImageOps.exif_transpose(img)
    except Exception:
        # A broken Orientation tag is not worth failing an image over.
        pass  # nosec B110

    # Captured BEFORE the downscale below, because after it every image is the
    # same size and the file's real resolution is gone. It is reported beside
    # the photograph so you can judge whether the resolution suits your use; it
    # is never fed into a score.
    native = img.size

    if max(img.size) > max_edge:
        img.thumbnail((max_edge, max_edge), Image.LANCZOS)
    # Carried on the image so callers get it without a second decode.
    img.info["psc_taken"] = taken
    img.info["psc_shot"] = shot
    img.info["psc_native"] = native
    img.info["psc_blur"] = for_blur
    return img


# ---------------------------------------------------------------------------
# STAGE 1b - Video. ffmpeg is called as a subprocess; nothing is re-encoded and
#            the source clip is only ever read.
# ---------------------------------------------------------------------------

VIRTUAL_SEP = "#t="   # a sampled frame is addressed as  C:\path\clip.mp4#t=12.000


def make_virtual_path(video: Path, ts: float) -> str:
    return f"{video}{VIRTUAL_SEP}{ts:.3f}"


def split_virtual_path(p: str) -> tuple[str, Optional[float]]:
    """Inverse of make_virtual_path. Returns (real_path, timestamp_or_None)."""
    if VIRTUAL_SEP in p:
        base, ts = p.rsplit(VIRTUAL_SEP, 1)
        try:
            return base, float(ts)
        except ValueError:
            return p, None
    return p, None


def hhmmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:d}:{(s % 3600) // 60:02d}:{s % 60:02d}" if s >= 3600 \
        else f"{s // 60:d}:{s % 60:02d}"


def have_ffmpeg() -> bool:
    import shutil as _sh
    return bool(_sh.which("ffmpeg") and _sh.which("ffprobe"))


def probe_duration(path: Path) -> Optional[float]:
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float(out.stdout.strip())
    except Exception:
        return None


# A camera writes the moment it started recording into the container. Several
# spellings exist; these are the ones that appear in practice, most specific
# first. The Apple tag is preferred because it carries a real UTC offset and so
# says what the clock on the wall read; the others are nominally UTC and in
# practice are whatever the camera felt like writing.
VIDEO_DATE_TAGS = (
    "format_tags=com.apple.quicktime.creationdate",
    "format_tags=creation_time",
    "format_tags=date",
    "stream_tags=creation_time",
)


def _parse_video_date(raw: str) -> Optional[str]:
    """
    'YYYY-MM-DD HH:MM:SS' from whatever spelling the container used, or None.

    Deliberately NOT converted between time zones. An EXIF capture time is a
    naive local reading and is displayed as one, so a clip has to be treated the
    same way or the two would disagree about the same afternoon. Where the tag
    carries an offset it is dropped rather than applied, for the same reason:
    'the camera's clock said 18:23' is the useful fact, and shifting it to UTC
    would put an evening shoot in the small hours of the next day.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    # 2019-07-04T18:23:11.000000Z, 2019-07-04T18:23:11-0600, 2019-07-04 18:23:11
    m = re.match(r"(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2}):(\d{2})", raw)
    if not m:
        return None
    y, mo, d, hh, mi, ss = (int(x) for x in m.groups())
    # A camera with a dead clock writes 1904 or 1970; neither is a date anybody
    # wants sorted in among real ones.
    if not (1970 < y < 2200 and 1 <= mo <= 12 and 1 <= d <= 31 and
            hh < 24 and mi < 60 and ss < 60):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d} {hh:02d}:{mi:02d}:{ss:02d}"


def probe_video_created(path: Path) -> Optional[str]:
    """
    When the clip was recorded, as 'YYYY-MM-DD HH:MM:SS', or None.

    One ffprobe call, once per clip - not per sampled frame - so the cost is a
    few milliseconds against a scoring run measured in minutes. Nothing is
    decoded; only the container header is read.
    """
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", ":".join(VIDEO_DATE_TAGS),
             "-of", "default=noprint_wrappers=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        return None
    found = {}
    for line in out.stdout.splitlines():
        key, _, val = line.partition("=")
        key = key.strip()
        # ffprobe prints tags as 'TAG:creation_time=...', and prints the same
        # prefix whether the tag came from the container or from the stream, so
        # the two are told apart by name rather than by section.
        if key[:4].upper() == "TAG:":
            key = key[4:]
        if val.strip():
            found.setdefault(key.lower(), val)
    # Same precedence as the list above: the first spelling that parsed wins.
    for spec in VIDEO_DATE_TAGS:
        got = _parse_video_date(found.get(spec.split("=", 1)[1].lower(), ""))
        if got:
            return got
    return None


def frame_taken_at(created: Optional[str], offset_s: float) -> Optional[str]:
    """
    When a frame `offset_s` into a clip was actually shot.

    The clip's start plus the frame's own position, so two stills pulled from
    one long clip sort apart rather than sharing a timestamp. None in, None out:
    a date is never invented for a clip that did not record one.
    """
    if not created:
        return None
    try:
        base = datetime.strptime(created, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (base + timedelta(seconds=max(0.0, offset_s))).strftime("%Y-%m-%d %H:%M:%S")


def sample_video_frames(video: Path, work_dir: Path,
                        every: float = VIDEO_SAMPLE_SECONDS,
                        max_samples: int = VIDEO_MAX_SAMPLES) -> list[tuple[float, Path]]:
    """
    Pull one small JPEG every `every` seconds in a single decode pass.

    Uses the fps filter rather than one seek-per-frame: a single sequential
    decode beats hundreds of process spawns, and these frames only exist to be
    scored at 512px. Anything worth keeping is re-extracted at full resolution
    later by extract_still().

    Returns [(timestamp_seconds, jpeg_path), ...].
    """
    import subprocess

    work_dir.mkdir(parents=True, exist_ok=True)
    for stale in work_dir.glob("f_*.jpg"):
        stale.unlink()

    cmd = [
        "ffmpeg", "-v", "error", "-nostdin",
        "-i", os.path.abspath(video),
        "-vf", f"fps=1/{every},scale='min({PREVIEW_SIZE},iw)':-2",
        "-frames:v", str(max_samples),
        "-q:v", "3",
        "f_%05d.jpg",           # run from work_dir, so a % in its own path is not a pattern
    ]
    done = subprocess.run(cmd, capture_output=True, timeout=3600, cwd=work_dir)
    duration = probe_duration(video)
    # ffmpeg 8 treats a pass that wrote no frames as a failure. For a clip
    # shorter than one interval that is expected - the midpoint is taken
    # below - so only a failure on a longer clip, or with frames written, counts.
    if done.returncode != 0 and (any(work_dir.glob("f_*.jpg"))
                                 or not duration or duration >= every):
        raise subprocess.CalledProcessError(done.returncode, cmd, done.stdout, done.stderr)

    frames = []
    for jpg in sorted(work_dir.glob("f_*.jpg")):
        idx = int(jpg.stem.split("_")[1])
        # fps=1/every emits output frame i at source time i*every (i is 1-based here)
        frames.append(((idx - 1) * every, jpg))

    # Some ffmpeg versions emit an extra frame as the clip ends, numbered as if
    # it came one interval later - past the end of a short clip. That moment
    # does not exist in the clip, so it can be neither dated nor extracted.
    if duration and duration > 0 and len(frames) > 1:
        frames = [f for f in frames if f[0] < duration] or frames[:1]

    # The fps filter only emits a frame once a full interval has elapsed, so two
    # gaps need closing by hand:
    #
    #  1. A clip shorter than one interval yields NOTHING - a 1-second clip would
    #     silently disappear from the report entirely.
    #  2. The tail after the last emitted frame is never sampled: a 25s clip at
    #     one frame per 3s stops at t=21 and ignores the final 4 seconds.
    if duration and duration > 0:
        if not frames:
            mid = duration / 2.0
            dest = work_dir / "f_00001.jpg"
            if _grab_scoring_frame(video, mid, dest):
                frames = [(mid, dest)]
        else:
            last_ts = frames[-1][0]
            tail = duration - last_ts
            if tail >= every:
                ts = max(0.0, duration - min(0.5, duration * 0.02))
                dest = work_dir / f"f_{len(frames) + 1:05d}_tail.jpg"
                if _grab_scoring_frame(video, ts, dest):
                    frames.append((ts, dest))

    return frames


def _grab_scoring_frame(video: Path, ts: float, dest: Path) -> bool:
    """One downscaled frame at `ts`, for scoring only. Output-seeks for accuracy."""
    import subprocess
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(video),
             "-ss", f"{ts:.3f}", "-frames:v", "1",
             "-vf", f"scale='min({PREVIEW_SIZE},iw)':-2", "-q:v", "3",
             "-update", "1", str(dest)],
            capture_output=True, timeout=600, check=True,
        )
        return dest.exists() and dest.stat().st_size > 0
    except Exception:
        return False


def extract_still(video: Path, ts: float, dest: Path) -> bool:
    """
    Write the frame at `ts` to `dest` at the clip's native resolution.

    Seeks in two stages - a fast keyframe jump to 2s before the target, then an
    accurate decode forward. Input-only seeking is fast but lands on a keyframe
    (wrong frame); output-only seeking is exact but decodes the whole clip from
    zero. The hybrid is both fast and frame-accurate.
    """
    import subprocess

    dest.parent.mkdir(parents=True, exist_ok=True)
    pre = max(0.0, ts - 2.0)
    fine = ts - pre
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y",
           "-ss", f"{pre:.3f}", "-i", str(video), "-ss", f"{fine:.3f}",
           "-frames:v", "1", "-update", "1"]    # -update: the name is a name, not a pattern
    if dest.suffix.lower() in (".jpg", ".jpeg"):
        cmd += ["-q:v", "1"]
    cmd.append(str(dest))
    try:
        subprocess.run(cmd, capture_output=True, timeout=300, check=True)
        return dest.exists() and dest.stat().st_size > 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# STAGE 2 - Cheap numeric quality checks (no ML, runs in ~2ms)
# ---------------------------------------------------------------------------

def sharpness_variance(img: Image.Image) -> float:
    """
    Variance of the Laplacian - the standard cheap focus metric. A sharp image
    has lots of high-frequency edge energy and therefore high variance; a blurry
    one is smooth and has low variance.

    The fixed 512x512 resize is what makes the number comparable between images.
    Laplacian variance rises with pixel count, so measuring at native size would
    report a soft 45 MP frame as sharper than a crisp 12 MP one - resolution
    masquerading as focus. Callers already hand this a normalized canvas (see
    _score_one); the resize here squares it up and guarantees the invariant
    even if some future caller forgets.

    See Pech-Pacheco et al. (2000) in docs/references.bib.
    """
    g = np.asarray(img.convert("L").resize((512, 512), Image.BILINEAR), dtype=np.float32)
    # 3x3 Laplacian kernel applied by slicing (avoids a scipy/cv2 dependency)
    lap = (
        -4.0 * g[1:-1, 1:-1]
        + g[:-2, 1:-1] + g[2:, 1:-1]
        + g[1:-1, :-2] + g[1:-1, 2:]
    )
    return float(lap.var())


EDGE_MIN_STEPS = (0.12, 0.06, 0.03)   # Sobel gradient an edge must reach; fainter ones
                                      # are used in directions with too few strong ones
EDGE_MIN_COUNT = 150       # edge pixels needed in a direction
EDGE_PROBE = 1.5           # px, the known blur each edge is compared against
EDGE_CLEANEST = 0.10       # the cleanest 10% of edges decide


def _gaussian_blur(g: np.ndarray, sigma: float) -> np.ndarray:
    r = max(1, int(np.ceil(3 * sigma)))
    k = np.exp(-np.arange(-r, r + 1, dtype=np.float32) ** 2 / (2 * sigma ** 2))
    k /= k.sum()
    p = np.pad(g, r, mode="edge")
    h, w = g.shape
    rows = sum(k[i] * p[:, i:i + w] for i in range(2 * r + 1))
    return sum(k[i] * rows[i:i + h] for i in range(2 * r + 1))


def _sobel(a: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Horizontal and vertical gradients."""
    p = np.pad(a, 1, mode="edge")
    rows = p[:-2] + 2 * p[1:-1] + p[2:]
    cols = p[:, :-2] + 2 * p[:, 1:-1] + p[:, 2:]
    return rows[:, 2:] - rows[:, :-2], cols[2:] - cols[:-2]


def edge_widths(img: Image.Image) -> tuple[Optional[float], Optional[float]]:
    """
    (edge width in the widest direction, in pixels; how many times the narrowest
    that is). Both None when there are too few edges to judge.

    An edge is a place where brightness changes faster than on either side of it.
    Blurring it by a known amount flattens a narrow edge a lot and a wide one
    hardly at all, and the ratio gives the width it already had. Only the cleanest
    edges count, so a sharp subject against a soft background reads as sharp, and
    their number does not matter, so a bare silhouette is judged as fairly as a
    busy street. Contrast cancels out too, for dim night scenes. Measured in four
    directions, because motion widens only the edges lying across it.

    Working out the width from a known blur is the approach of Zhuo and Sim,
    "Defocus map estimation from a single image" (2011). See docs/references.bib.
    """
    g = img.convert("L")
    g.thumbnail((BLUR_SIZE, BLUR_SIZE), Image.LANCZOS)
    a = np.asarray(g, dtype=np.float32) / 255.0
    m = 8   # px, clear of the frame's own border
    if min(a.shape) < 4 * m:
        return None, None
    gx, gy = _sobel(_gaussian_blur(a, 1.0))
    mag = np.hypot(gx, gy)
    way = np.round(np.arctan2(gy, gx) / (np.pi / 4)).astype(int)[m:-m, m:-m] % 4
    here = mag[m:-m, m:-m]
    h, w = mag.shape
    edge = np.zeros(here.shape, bool)
    for k, (dy, dx) in enumerate(((0, 1), (1, 1), (1, 0), (1, -1))):
        ahead = mag[m + dy:h - m + dy, m + dx:w - m + dx]
        behind = mag[m - dy:h - m - dy, m - dx:w - m - dx]
        edge |= (way == k) & (here >= ahead) & (here > behind)
    edge &= here >= EDGE_MIN_STEPS[-1]
    before = np.hypot(*_sobel(a))[m:-m, m:-m][edge]
    after = np.hypot(*_sobel(_gaussian_blur(a, EDGE_PROBE)))[m:-m, m:-m][edge]
    ratio = before / np.maximum(after, 1e-6)
    width = EDGE_PROBE / np.sqrt(np.maximum(ratio ** 2 - 1.0, 0.02))
    way, step = way[edge], here[edge]
    dirs = []
    for k in range(4):
        for least in EDGE_MIN_STEPS:
            some = width[(way == k) & (step >= least)]
            if some.size >= EDGE_MIN_COUNT:
                dirs.append(float(np.quantile(some, EDGE_CLEANEST)))
                break
    return (max(dirs), max(dirs) / min(dirs)) if dirs else (None, None)


def clipping_fraction(img: Image.Image) -> tuple[float, float]:
    """Fraction of pixels blown to pure white / crushed to pure black."""
    a = np.asarray(img.convert("L"), dtype=np.uint8)
    total = a.size
    return float((a >= 253).sum()) / total, float((a <= 2).sum()) / total


def perceptual_hash(img: Image.Image) -> int:
    """
    64-bit difference hash. Resize to 9x8 grayscale, then emit one bit per
    horizontal neighbor comparison. Robust to exposure shifts and light crops,
    which is exactly what we want for collapsing bracketed and burst frames.

    Neal Krawetz's dHash, from "Kind of Like That" (2013). See docs/references.bib.
    """
    g = np.asarray(img.convert("L").resize((9, 8), Image.LANCZOS), dtype=np.int16)
    bits = (g[:, 1:] > g[:, :-1]).flatten()
    out = 0
    for b in bits:
        out = (out << 1) | int(b)
    return out


# ---------------------------------------------------------------------------
# STAGE 3 - The models
# ---------------------------------------------------------------------------

def check_torchvision_compat() -> None:
    """
    torchvision ships compiled C++ operators pinned to one exact torch version.
    When they disagree, the failure surfaces far away - deep inside a transformers
    lazy import - as:

        RuntimeError: operator torchvision::nms does not exist
        ModuleNotFoundError: Could not import module 'CLIPModel'

    which points at CLIP and says nothing about the real cause. Detect it here,
    before any model loading, and say precisely what to do.

    This script does not need torchvision: transformers falls back to PIL for
    image preprocessing when it is absent.
    """
    import importlib.util
    if importlib.util.find_spec("torchvision") is None:
        return  # not installed at all - fine, PIL handles preprocessing

    import torch
    try:
        import torchvision
        torch.ops.torchvision.nms  # force the C++ op table to resolve
    except Exception as exc:
        try:
            tv_version = importlib.metadata.version("torchvision")
        except Exception:
            tv_version = "unknown"
        raise SystemExit(
            f"\n"
            f"torchvision {tv_version} is incompatible with torch {torch.__version__}.\n"
            f"  ({type(exc).__name__}: {exc})\n\n"
            f"torchvision bundles compiled operators tied to one exact torch build,\n"
            f"so the two must be installed as a matched pair.\n\n"
            f"This script does NOT need torchvision - transformers uses PIL instead.\n"
            f"The fix leaves your torch install completely untouched:\n\n"
            f"    pip uninstall -y torchvision\n\n"
            f"If something else you use needs torchvision, install the one matching\n"
            f"your torch (torchvision 0.X pairs with torch 2.(X-15): 0.28 with 2.13,\n"
            f"0.29 with 2.14) using --no-deps so torch is not replaced:\n\n"
            f"    pip install --no-deps --force-reinstall \"torchvision==0.29.*\" \\\n"
            f"        --index-url https://download.pytorch.org/whl/cu130\n"
        )


def clip_features(out, expect_dim: Optional[int] = None):
    """
    Pull the projected embedding tensor out of a CLIP get_text_features() /
    get_image_features() call, across transformers versions.

    transformers v4 returns a plain tensor. transformers v5 returns a
    BaseModelOutputWithPooling instead, and the embedding lives in
    `.pooler_output` - verified post-projection, since its width equals
    config.projection_dim rather than the encoder's hidden_size.

    The width is checked rather than trusted: a wrong-width vector would still
    multiply cleanly against the text embeddings and feed the aesthetic head,
    producing confident-looking scores that mean nothing. Better to stop.
    """
    import torch

    tensor = None
    if torch.is_tensor(out):
        tensor = out
    else:
        for attr in ("text_embeds", "image_embeds", "embeds", "pooler_output"):
            value = getattr(out, attr, None)
            if torch.is_tensor(value):
                tensor = value
                break
        if tensor is None and isinstance(out, (tuple, list)) and out and torch.is_tensor(out[0]):
            tensor = out[0]

    if tensor is None:
        raise TypeError(
            f"Could not find a feature tensor in CLIP output of type "
            f"{type(out).__name__}. This usually means the installed transformers "
            f"version changed its return format again - please report it."
        )
    if tensor.dim() != 2:
        raise ValueError(f"Expected a 2-D CLIP embedding, got shape {tuple(tensor.shape)}")
    if expect_dim is not None and tensor.shape[-1] != expect_dim:
        raise ValueError(
            f"CLIP returned {tensor.shape[-1]}-d embeddings but {expect_dim}-d were "
            f"expected for {CLIP_MODEL_ID}. The LAION aesthetic head requires "
            f"{expect_dim}-d input, so scoring would be meaningless."
        )
    return tensor


def normalise_head_state_dict(state: dict) -> dict:
    """
    Make the published LAION-Aesthetic checkpoint loadable into a bare
    nn.Sequential.

    The upstream weights were saved from a PyTorch Lightning module whose
    Sequential lives in an attribute called `layers`, so every key arrives as
    "layers.0.weight" rather than "0.weight". Some redistributions also wrap the
    whole thing in a {"state_dict": ...} envelope. Handle all three shapes, and
    fail loudly with a useful message if a fourth turns up.
    """
    if isinstance(state, dict) and "state_dict" in state and isinstance(state["state_dict"], dict):
        state = state["state_dict"]

    keys = list(state.keys())
    if not keys:
        raise ValueError("LAION weights file contained no tensors")

    # Strip a single common leading component if every key shares one and the
    # remainder looks like a Sequential index ("0.weight", "7.bias", ...).
    first = keys[0].split(".")[0]
    if not first.isdigit() and all(k.startswith(first + ".") for k in keys):
        state = {k[len(first) + 1:]: v for k, v in state.items()}

    if not all(k.split(".")[0].isdigit() for k in state):
        raise ValueError(
            "Unexpected key layout in the LAION-Aesthetic checkpoint: "
            f"{list(state)[:4]}. Expected Sequential-style keys like '0.weight'."
        )
    return state


class Scorer:
    """
    Holds the three models. Loaded once, reused for every image.

    - CLIP ViT-L/14 produces a 768-d embedding per image. That single embedding
      feeds BOTH the LAION aesthetic head and the zero-shot subject matcher, so
      the expensive part of the pipeline runs once per photo, not twice.
    - The LAION head is a small MLP (768 -> 1024 -> 128 -> 64 -> 16 -> 1)
      trained to regress human aesthetic ratings.
    - MUSIQ is a separate transformer that reads the whole frame at 1024px
      (--no-musiq skips it).
    """

    def __init__(self, device: Optional[str] = None, use_musiq: bool = True,
                 cache_dir: Optional[Path] = None):
        import torch
        from transformers import CLIPModel, CLIPProcessor

        self.torch = torch
        self.device = pick_device(device)
        built_with = getattr(torch.version, "cuda", None)
        log(f"Torch {torch.__version__} (built against CUDA {built_with or 'none - CPU-only wheel'})")
        RUN.device = describe_device(self.device)
        log(f"Running on: {RUN.device}")
        if self.device == "cpu":
            if built_with is None:
                log("  This is a CPU-only build of PyTorch, so the GPU cannot be used")
                log("  regardless of what hardware you have. Scoring still works at")
                log("  roughly 1-3s per photo. See INSTALL.md to switch builds.")
            else:
                log("  PyTorch has CUDA support but no usable GPU was found - check")
                log("  your NVIDIA driver with `nvidia-smi`. Running on CPU for now.")

        log(f"Loading CLIP: {CLIP_MODEL_ID}")
        # Pinned to a revision rather than tracking the branch. A model
        # repository is mutable, and a config file in one can change how
        # loading behaves - so the version this was tested against is the
        # version it loads. Hugging Face caches by revision, so an existing
        # cache is reused rather than re-downloaded.
        try:
            self.clip = CLIPModel.from_pretrained(
                CLIP_MODEL_ID, revision=CLIP_MODEL_REVISION).to(self.device).eval()
            self.clip_proc = CLIPProcessor.from_pretrained(
                CLIP_MODEL_ID, revision=CLIP_MODEL_REVISION)
        except OSError as exc:          # what transformers raises for a failed download
            raise ModelUnavailable(
                f"could not load {CLIP_MODEL_ID} from Hugging Face\n  {exc}") from exc

        self.aesthetic_head = self._load_laion_head(cache_dir)
        self.musiq = load_musiq_model(self.device, cache_dir) if use_musiq else None

        # Pre-compute the text embeddings once. They never change during a run.
        self.prompt_labels: list[str] = []
        self.prompt_tier: list[str] = []
        all_prompts: list[str] = []
        for tier, table in (("primary", PRIMARY_PROMPTS),
                            ("secondary", SECONDARY_PROMPTS),
                            ("distractor", DISTRACTOR_PROMPTS)):
            for prompt, label in table:
                all_prompts.append(prompt)
                self.prompt_tier.append(tier)
                self.prompt_labels.append(label)

        with torch.no_grad():
            tok = self.clip_proc(text=all_prompts, return_tensors="pt", padding=True).to(self.device)
            tfeat = clip_features(self.clip.get_text_features(**tok), CLIP_EMBED_DIM)
            self.text_features = tfeat / tfeat.norm(dim=-1, keepdim=True)
        log(f"Encoded {len(all_prompts)} subject prompts "
            f"({tuple(self.text_features.shape)})")

    def _load_laion_head(self, cache_dir: Optional[Path]):
        import torch
        import torch.nn as nn

        cache_dir = cache_dir or model_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        weights_path = cache_dir / "laion_aesthetic_l14_linearMSE.pth"

        want = os.environ.get("PHOTO_SCOUT_LAION_SHA256") or LAION_WEIGHTS_SHA256

        if weights_path.exists() and sha256_file(weights_path) != want:
            log("The cached LAION-Aesthetic weights do not match their expected "
                "checksum - discarding and fetching again")
            weights_path.unlink()

        if not weights_path.exists():
            log("Downloading LAION-Aesthetic weights (~4 MB, one time)")
            download_verified(LAION_WEIGHTS_URL, weights_path, want,
                              LAION_WEIGHTS_MAX_BYTES)

        head = nn.Sequential(
            nn.Linear(768, 1024), nn.Dropout(0.2),
            nn.Linear(1024, 128), nn.Dropout(0.2),
            nn.Linear(128, 64), nn.Dropout(0.1),
            nn.Linear(64, 16),
            nn.Linear(16, 1),
        )
        state = torch.load(weights_path, map_location="cpu", weights_only=True)
        head.load_state_dict(normalise_head_state_dict(state))
        return head.to(self.device).eval()

    def score(self, img: Image.Image, detail: Optional[Image.Image] = None) -> dict:
        """
        Every model's raw output for one photograph. `img` is the SCORING_SIZE
        canvas CLIP sees; `detail`, the DETAIL_SIZE one MUSIQ reads.
        """
        torch = self.torch
        out: dict = {}

        with torch.no_grad():
            with RUN.part(PART_CLIP_PREP):
                inputs = self.clip_proc(images=img, return_tensors="pt").to(self.device)
            # The GPU works in the background, so the clock stops only once the
            # results are back (.item() and .cpu() wait for them).
            with RUN.part(PART_CLIP):
                feats = clip_features(self.clip.get_image_features(**inputs), CLIP_EMBED_DIM)
                feats_n = feats / feats.norm(dim=-1, keepdim=True)

                # --- Aesthetic ---------------------------------------------
                out["laion_raw"] = float(self.aesthetic_head(feats_n.float()).item())

                # --- Subject match -----------------------------------------
                # Cosine similarities, temperature-scaled into a distribution.
                sims = (feats_n @ self.text_features.T).squeeze(0)
                probs = (sims * 100.0).softmax(dim=-1).cpu().numpy()

            best_primary = best_secondary = 0.0
            best_label = ""
            best_tier = "distractor"
            distractor_mass = 0.0
            for i, tier in enumerate(self.prompt_tier):
                p = float(probs[i])
                if tier == "primary" and p > best_primary:
                    best_primary = p
                    if p >= best_secondary * SECONDARY_DISCOUNT:
                        best_label, best_tier = self.prompt_labels[i], "primary"
                elif tier == "secondary" and p > best_secondary:
                    best_secondary = p
                    if p * SECONDARY_DISCOUNT > best_primary:
                        best_label, best_tier = self.prompt_labels[i], "secondary"
                elif tier == "distractor":
                    distractor_mass += p

            target_mass = best_primary + best_secondary * SECONDARY_DISCOUNT
            # Relevance = how much of the model's belief lands on target subjects
            # rather than on the distractor set.
            relevance = target_mass / max(target_mass + distractor_mass, 1e-6)
            out["subject_score"] = float(np.clip(relevance * 100.0, 0.0, 100.0))
            out["subject_label"] = best_label
            out["subject_tier"] = best_tier

        with RUN.part(PART_MUSIQ):
            out["musiq_raw"] = musiq_score(self.musiq, detail if detail is not None else img)
        return out


def pick_device(device: Optional[str] = None) -> str:
    import torch
    if device:
        return device
    return "cuda" if torch.cuda.is_available() else "cpu"


def musiq_score(model, img: Image.Image) -> Optional[float]:
    """MUSIQ's 1-10 rating of the image as given, or None without the model."""
    if model is None:
        return None
    return float(model.score(np.asarray(img.convert("RGB"))))


# ---------------------------------------------------------------------------
# STAGE 4 - Result assembly
# ---------------------------------------------------------------------------

@dataclass
class PhotoResult:
    path: str
    rel_path: str
    folder: str
    filename: str
    mtime: float
    size: int
    phash: int = 0
    laion_raw: Optional[float] = None
    musiq_raw: Optional[float] = None
    subject_score: float = 0.0
    subject_label: str = ""
    subject_tier: str = ""
    sharpness: float = 0.0
    edge_width: Optional[float] = None     # None: no edges to judge
    edge_uneven: Optional[float] = None
    exposure_s: Optional[float] = None     # from the camera, where recorded
    focal_35mm: Optional[float] = None
    clip_hi: float = 0.0
    clip_lo: float = 0.0
    composite: float = 0.0
    verdict: str = ""
    note: str = ""
    dup_of: Optional[str] = None
    error: Optional[str] = None
    # Native pixel dimensions of the source file (of the source CLIP, for a
    # video frame). Reported, never scored - see _score_one().
    width: Optional[int] = None
    height: Optional[int] = None
    # Video-frame fields. source_type is "photo" or "video_frame".
    taken_at: Optional[str] = None      # 'YYYY-MM-DD' from EXIF, or None
    source_type: str = "photo"
    source_video: Optional[str] = None
    timestamp_s: Optional[float] = None
    extracted_path: Optional[str] = None


def compose(res: PhotoResult) -> None:
    """Blend the models into the headline score, apply penalties, write the sentence."""
    laion = rescale(res.laion_raw, *AESTHETIC_RANGE_LAION)
    if res.musiq_raw is not None:
        musiq = rescale(res.musiq_raw, *AESTHETIC_RANGE_MUSIQ)
        aes = ((WEIGHT_AESTHETIC_LAION * laion + WEIGHT_AESTHETIC_MUSIQ * musiq)
               / (WEIGHT_AESTHETIC_LAION + WEIGHT_AESTHETIC_MUSIQ))
    else:
        # Without MUSIQ, LAION carries the aesthetic share alone.
        aes = laion
    score = (1.0 - WEIGHT_SUBJECT_CLIP) * aes + WEIGHT_SUBJECT_CLIP * res.subject_score

    problems = defects(res.edge_width, res.clip_hi, res.clip_lo,
                       res.edge_uneven, res.exposure_s, res.focal_35mm)
    long_exposure = is_long_exposure(res.exposure_s)
    for text, _, penalty in DEFECT_RULES:
        if text in problems and not (long_exposure and text in BLUR_TEXTS):
            score -= penalty
    if res.source_type == "video_frame":
        score -= VIDEO_FRAME_PENALTY

    res.composite = float(np.clip(score, 0.0, 100.0))
    res.verdict = verdict_for(res.composite)
    apply_floors(res)

    # --- the line under the thumbnail -----------------------------------
    # The aesthetic score, what the subject matcher saw, and any defect.
    # Nothing else: the verdict is already in the badge, the composite in the
    # number beside it, and a frame's timestamp in the VIDEO badge, so restating
    # them here just made every card read the same as every other one.
    label = res.subject_label if res.subject_score >= SUBJECT_LABEL_MIN else ""
    label = label or "no clear subject"
    bits = [f"Aesthetic {aes:.0f}", label[0].upper() + label[1:]]
    if problems:
        flag = problems[0]
        if flag == "possible camera shake":
            flag += f" ({shutter_text(res.exposure_s, res.focal_35mm)})"
        elif long_exposure and flag in BLUR_TEXTS:
            flag += f" ({res.exposure_s:.3g} s exposure)"
        bits.append(flag)
    res.note = NOTE_SEP.join(bits)


def clears_floor(res: PhotoResult, laion_floor: Optional[float],
                 musiq_floor: Optional[float]) -> bool:
    """True when either model rates the photograph at or above its floor."""
    checks = [(v, f) for v, f in ((res.laion_raw, laion_floor), (res.musiq_raw, musiq_floor))
              if v is not None and f is not None]
    return not checks or any(v >= f for v, f in checks)


def apply_floors(res: PhotoResult) -> None:
    """Hold the verdict when the photograph misses both models' floors."""
    if res.laion_raw is None:
        return
    if res.verdict == "TOP PICK" and not clears_floor(
            res, TOP_PICK_MIN_AESTHETIC_LAION, TOP_PICK_MIN_AESTHETIC_MUSIQ):
        res.verdict = "STRONG"
    if res.verdict == "STRONG" and not clears_floor(
            res, STRONG_MIN_AESTHETIC_LAION, STRONG_MIN_AESTHETIC_MUSIQ):
        res.verdict = "MAYBE"


# ---------------------------------------------------------------------------
# STAGE 4b - Calibration.
#
# The raw model outputs are stored in the database, so the composite score, the
# verdict and the feedback sentence can all be rebuilt WITHOUT re-running any
# models. That makes retuning a seconds-long operation instead of an hours-long
# one, which matters: the default AESTHETIC_RANGE_LAION and band cutoffs are guesses
# made before seeing anybody's photographs, and they will usually be wrong.
# ---------------------------------------------------------------------------

def sanitize_tag(raw: str) -> str:
    """
    Reduce a typed string to a safe tag, or "" if nothing survives.

    Allows letters, digits, spaces, underscores and hyphens. Everything else is
    dropped, runs of whitespace collapse to one, and the result is trimmed and
    length-capped. The browser applies exactly the same rule; this repeats it
    because tags.json is an editable file on disk and must never be trusted.
    """
    if not isinstance(raw, str):
        return ""
    # Whitespace becomes a single space BEFORE disallowed characters are
    # dropped. Doing it the other way round deletes newlines and tabs outright,
    # welding "Lake\nPhotos" into "LakePhotos".
    cleaned = re.sub(r"\s+", " ", raw)
    cleaned = TAG_ALLOWED_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_").strip()
    return cleaned[:TAG_MAX_LEN].strip(" -_").strip()


class TagsUnreadable(Exception):
    """tags.json is there but cannot be read, so what it hides is unknown."""


def read_tags_file(out_dir: Path) -> dict:
    """tags.json as it stands, {} if there is none. Raises TagsUnreadable."""
    path = out_dir / TAGS_FILE
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise TagsUnreadable(f"Could not read {TAGS_FILE} ({exc})") from exc
    if not isinstance(raw, dict):
        raise TagsUnreadable(f"{TAGS_FILE} is not a JSON object")
    if not isinstance(raw.get(HIDDEN_KEY, []), list):
        raise TagsUnreadable(f"The {HIDDEN_KEY} list in {TAGS_FILE} is damaged")
    return raw


def hide_keys(raw: dict) -> set[str]:
    """The photographs ticked to hide, from what read_tags_file() returned."""
    return {p for p in raw.get(HIDDEN_KEY, []) if isinstance(p, str)}


def photo_id_for(rel_path: str, code: str = "") -> str:
    """
    Stable 16-hex-character public identifier for a photograph.

    Normalized to forward slashes and lower case so a Windows-scored library and
    a Linux-scored one produce identical ids for the same photograph. code is the
    library's own. Use Library.photo_id(), which knows it, and knows what was
    renamed.
    """
    norm = rel_key(rel_path)
    return hashlib.sha256((f"{code}\n{norm}" if code else norm).encode("utf-8")).hexdigest()[:16]


def import_web_hides(out_dir: Path, rows) -> None:
    """
    Take in what was hidden and unhidden on a Ghost page (--show-hidden).

    A published page knows its photographs only by an id, so that no path is
    published; rows turns those back into paths. The result goes into tags.json,
    where everything else looks. Raises TagsUnreadable rather than write over a
    tags.json it cannot read.
    """
    found = sorted((f for f in out_dir.glob(WEB_HIDES_GLOB) if f.is_file()),
                   key=lambda f: f.stat().st_mtime)
    if not found:
        return
    ids = load_library(out_dir)
    by_id = {ids.photo_id(r["rel_path"] or r["filename"] or r["path"]): r["path"] for r in rows}
    raw = read_tags_file(out_dir)
    keys, unhidden = hide_keys(raw), load_unhidden(out_dir)
    used = []
    for f in found:
        try:
            said = json.loads(f.read_text(encoding="utf-8"))
            hide, show = ([str(i) for i in said[k]] for k in ("hidden", "unhidden"))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(f"WARNING:   could not read {f.name} ({exc!r}), so what it hides is NOT "
                f"hidden. Save it from the Ghost page again.")
            continue
        on = {by_id[i] for i in hide if i in by_id}
        off = with_near_duplicates(rows, {by_id[i] for i in show if i in by_id})
        keys = (keys - off) | (on - with_near_duplicates(rows, keys - off))
        unhidden = (unhidden | off) - with_near_duplicates(rows, on)
        used.append(f)
        log(f"From Ghost: {f.name}: {len(on)} photograph(s) hidden, "
            f"{sum(1 for i in show if i in by_id)} shown again. Saved in {TAGS_FILE}.")
        lost = sum(1 for i in hide + show if i not in by_id)
        if lost:
            log(f"           {lost} more are no longer in the library where they were.")
    if not used:
        return
    raw[HIDDEN_KEY] = sorted(keys)
    write_json(out_dir / TAGS_FILE, raw)
    hidden, returned = load_hide_record(out_dir)
    save_hide_record(out_dir, hidden, returned, unhidden)
    for f in used:
        try:
            os.replace(f, f.with_name(f.name + WEB_HIDES_DONE))
        except OSError as exc:
            log(f"WARNING:   {f.name} has been used but could not be renamed ({exc}). Move it "
                f"away, or it will be applied again on the next run.")


def with_near_duplicates(rows, keys: set[str]) -> set[str]:
    """
    The paths of these photographs and of all their near-duplicates.

    The whole group goes: otherwise hiding the best frame of a burst would only
    put the next one in its place.
    """
    def group(r):
        return r["dup_of"] or r["path"]
    groups = {group(r) for r in rows
              if r["path"] in keys or split_virtual_path(r["path"])[0] in keys}
    return {r["path"] for r in rows if group(r) in groups}


def load_hide_record(out_dir: Path) -> tuple[set[str], set[str]]:
    """
    (hidden, returned): what was hidden last time, near-duplicates included, and
    what was hidden before that but no longer is, and has not been confirmed for
    publishing.
    """
    try:
        raw = json.loads((out_dir / HIDDEN_FILE).read_text(encoding="utf-8"))
        return ({str(p) for p in raw["hidden"]}, {str(p) for p in raw["returned"]})
    except FileNotFoundError:
        return set(), set()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log(f"Could not read {HIDDEN_FILE} ({exc}) - can't tell whether photographs "
            f"hidden earlier are coming back.")
        return set(), set()


def load_unhidden(out_dir: Path) -> set[str]:
    """What was unhidden on a Ghost page, so that the reports let go of it too."""
    try:
        return set(json.loads((out_dir / HIDDEN_FILE).read_text(encoding="utf-8"))["unhidden"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def save_hide_record(out_dir: Path, hidden: set[str], returned: set[str],
                     unhidden: Optional[set[str]] = None) -> None:
    """unhidden is kept as it was if not given, less what has been hidden again."""
    path = out_dir / HIDDEN_FILE
    if unhidden is None:
        unhidden = load_unhidden(out_dir) - hidden
    if not (hidden or returned or unhidden or path.exists()):
        return                          # nobody has hidden anything
    path.write_text(json.dumps({"hidden": sorted(hidden), "returned": sorted(returned),
                                "unhidden": sorted(unhidden)}, indent=2), encoding="utf-8")


def current_hide_keys(out_dir: Path) -> set[str]:
    """What tags.json hides now. A broken file must not bring anything back, so
    then it is what was hidden last time."""
    try:
        return hide_keys(read_tags_file(out_dir))
    except TagsUnreadable:
        return load_hide_record(out_dir)[0]


def note_moved(keys: set[str]) -> None:
    """Say so when a hidden photograph is gone and no scan has found it elsewhere."""
    gone = 0
    for k in keys:
        real = Path(split_virtual_path(k)[0])
        try:
            # Only while its drive is there: unplugged is not the same as moved.
            gone += bool(real.anchor) and Path(real.anchor).exists() and not real.exists()
        except OSError:
            pass
    if gone:
        log(f"Note:      {gone} hidden photograph(s) in {TAGS_FILE} are no longer "
            f"where they were. If you moved or renamed them, run Photo Scout without "
            f"--report-only to look for them, and hide any it doesn't find again.")


def load_tags(out_dir: Path) -> dict:
    """
    Read the tags in tags.json: {"<absolute photo path>": ["Lake Photos", ...], ...}

    Unreadable or malformed content is reported and ignored rather than raised -
    losing a report build over a stray comma in a hand-edited file would be a
    poor trade. Tags are de-duplicated case-insensitively, keeping the first
    spelling seen.
    """
    try:
        raw = read_tags_file(out_dir)
    except TagsUnreadable as exc:
        log(f"{exc} - continuing without tags. The file has been left alone.")
        return {}

    out: dict = {}
    dropped = 0
    for key, values in raw.items():
        if key == HIDDEN_KEY:
            continue
        if not isinstance(key, str) or not isinstance(values, (list, tuple)):
            dropped += 1
            continue
        seen, keep = set(), []
        for v in values:
            tag = sanitize_tag(v)
            if tag and tag.lower() not in seen:
                seen.add(tag.lower())
                keep.append(tag)
            elif not tag:
                dropped += 1
        if keep:
            out[key] = keep
    if dropped:
        log(f"{TAGS_FILE}: ignored {dropped} malformed or empty tag entries")
    if out:
        total = sum(len(v) for v in out.values())
        log(f"Loaded {total} tags across {len(out)} images from {TAGS_FILE}")
    return out


def percentile(sorted_vals: list, q: float):
    if not sorted_vals:
        return None
    idx = int(round(q * (len(sorted_vals) - 1)))
    return sorted_vals[max(0, min(len(sorted_vals) - 1, idx))]


def apply_calibration(cal: dict) -> None:
    """Overwrite the module-level tunables with calibrated values."""
    g = globals()
    for key, value in cal.items():
        if key not in CALIBRATABLE:
            continue
        if key == "VERDICT_BANDS":
            # Only the cutoffs come from the file; the names are the script's.
            g[key] = [(float(t), name) for (t, _), (_, name) in zip(value, SHIPPED[key])]
        elif key.startswith("AESTHETIC_RANGE_"):
            g[key] = (float(value[0]), float(value[1]))
        else:
            g[key] = float(value)


def load_calibration(out_dir: Path, quiet: bool = False) -> Optional[dict]:
    """Apply this library's calibration, or the script's own values if it has none."""
    path = out_dir / CALIBRATION_FILE
    apply_calibration(SHIPPED)
    if not path.exists():
        return None
    try:
        cal = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"Ignoring unreadable {CALIBRATION_FILE}: {exc}")
        return None
    apply_calibration(cal)
    ar, mr = AESTHETIC_RANGE_LAION, AESTHETIC_RANGE_MUSIQ
    if not quiet:
        log(f"Using calibration from {path.name}: LAION {ar[0]:.2f}-{ar[1]:.2f}, "
            f"MUSIQ {mr[0]:.2f}-{mr[1]:.2f}, "
            f"bands {[f'{t:.0f}' for t, _ in VERDICT_BANDS[:-1]]}")
    return cal


def result_from_row(row) -> PhotoResult:
    """Rebuild a PhotoResult from a cached database row (no image decoding)."""
    res = PhotoResult(
        path=row["path"], rel_path=row["rel_path"] or "", folder=row["folder"] or "",
        filename=row["filename"] or "", mtime=row["mtime"] or 0.0, size=row["size"] or 0,
        laion_raw=row["laion_raw"], musiq_raw=row["musiq_raw"],
        subject_score=row["subject_score"] or 0.0,
        subject_label=row["subject_label"] or "", subject_tier=row["subject_tier"] or "",
        sharpness=row["sharpness"] or 0.0,
        edge_width=row["edge_width"], edge_uneven=row["edge_uneven"], exposure_s=row["exposure_s"],
        focal_35mm=row["focal_35mm"],
        clip_hi=row["clip_hi"] or 0.0, clip_lo=row["clip_lo"] or 0.0,
        taken_at=row["taken_at"],
        source_type=row["source_type"] or "photo",
        source_video=row["source_video"], timestamp_s=row["timestamp_s"],
        extracted_path=row["extracted_path"], dup_of=row["dup_of"],
    )
    res.phash = int(row["phash"], 16) if row["phash"] else 0
    return res


def run_regrade(cache: "Cache", quiet: bool = False) -> int:
    """
    Redo every score, verdict and card text from the stored results with the
    settings in force now. Arithmetic only - well under a second for a
    library of thousands - so every run does it.
    """
    rows = [r for r in cache.all_rows() if not r["error"] and r["laion_raw"] is not None]
    for row in rows:
        res = result_from_row(row)
        compose(res)
        cache.update_scores(res.path, res.composite, res.verdict, res.note)
    cache.commit()
    if not quiet:
        log(f"Regraded {len(rows)} photographs from their stored results (no models loaded)")
    return len(rows)


# What share of your keepers should land in each band. Top 5% become TOP PICK,
# the next 15% STRONG, the next 30% MAYBE, the bottom half LOW.
BAND_QUANTILES = [(0.95, "TOP PICK"), (0.80, "STRONG"), (0.50, "MAYBE")]

# Smallest range --calibrate will ever produce, on the models' ~1-10 scale.
MIN_RANGE_SPAN = 0.25

# Calibration happens by itself at the end of a scoring run. The shipped score
# ranges are guesses made before seeing any real library, so leaving them in
# place produces squashed scores and an empty top band - which is a bad default
# to hand someone. Re-fitting is cheap (no models load), so it just happens.
AUTO_CALIBRATE_MIN_KEEPERS = 30   # too few and the percentiles are meaningless
AUTO_CALIBRATE_GROWTH = 0.10      # re-fit once the scored pool moves by 10%


def run_calibrate(cache: "Cache", out_dir: Path) -> Optional[dict]:
    """
    Derive normalization ranges and band cutoffs from what this library actually
    scored, then write them to calibration.json and apply them.

    The shipped defaults assume model outputs spread across a range they rarely
    reach in practice - real LAION-Aesthetic values on a personal library cluster
    far tighter than its nominal 1-10. Stretching the observed spread across
    0-100 restores the discrimination that assumption throws away.
    """
    rows = [r for r in cache.all_rows()
            if not r["error"] and not r["dup_of"] and r["laion_raw"] is not None]
    if len(rows) < 30:
        log(f"Only {len(rows)} scored photographs - too few to fit a curve "
            f"(it needs 30). Score more folders first.")
        return None

    aes = sorted(r["laion_raw"] for r in rows)
    musiq = sorted(r["musiq_raw"] for r in rows if r["musiq_raw"] is not None)

    def spread(values: list) -> list:
        """
        2nd-99th percentile, widened if degenerate.

        A library where a model returns nearly the same value everywhere would
        otherwise yield lo == hi, which makes the axis meaningless and, before
        the guard in rescale(), crashed every later run from the saved
        calibration file.
        """
        lo, hi = percentile(values, 0.02), percentile(values, 0.99)
        if hi - lo < MIN_RANGE_SPAN:
            mid = (hi + lo) / 2.0
            lo, hi = mid - MIN_RANGE_SPAN / 2.0, mid + MIN_RANGE_SPAN / 2.0
            log(f"  note: observed values span almost nothing; widening the range "
                f"to {lo:.2f}-{hi:.2f} so scores stay meaningful")
        return [lo, hi]

    cal: dict = {"AESTHETIC_RANGE_LAION": spread(aes)}
    if len(musiq) >= 30:
        cal["AESTHETIC_RANGE_MUSIQ"] = spread(musiq)

    log(f"Calibrating on {len(rows)} keepers")
    log(f"  LAION: was {AESTHETIC_RANGE_LAION[0]:.2f}-{AESTHETIC_RANGE_LAION[1]:.2f}, "
        f"observed {aes[0]:.2f}-{aes[-1]:.2f}, "
        f"now {cal['AESTHETIC_RANGE_LAION'][0]:.2f}-{cal['AESTHETIC_RANGE_LAION'][1]:.2f}")
    if "AESTHETIC_RANGE_MUSIQ" in cal:
        log(f"  MUSIQ: was {AESTHETIC_RANGE_MUSIQ[0]:.2f}-{AESTHETIC_RANGE_MUSIQ[1]:.2f}, "
            f"observed {musiq[0]:.2f}-{musiq[-1]:.2f}, "
            f"now {cal['AESTHETIC_RANGE_MUSIQ'][0]:.2f}-{cal['AESTHETIC_RANGE_MUSIQ'][1]:.2f}")

    # Apply the new ranges, then read off band cutoffs from the resulting spread.
    apply_calibration(cal)
    composites = sorted(_composite_only(result_from_row(r)) for r in rows)
    bands = [[float(percentile(composites, q)), label] for q, label in BAND_QUANTILES]
    bands.append([0.0, "LOW"])
    # Guard against ties collapsing two bands into one.
    for i in range(len(bands) - 2, -1, -1):
        if bands[i][0] <= bands[i + 1][0]:
            bands[i][0] = bands[i + 1][0] + 0.1
    cal["VERDICT_BANDS"] = bands
    apply_calibration(cal)

    log(f"  bands: TOP PICK >= {bands[0][0]:.1f}, STRONG >= {bands[1][0]:.1f}, "
        f"MAYBE >= {bands[2][0]:.1f}")

    # Remember how big the pool was, so later runs can tell when it has moved
    # enough to be worth re-fitting.
    cal["_keepers_at_calibration"] = len(rows)

    # JSON has no comments, so the explanation goes in as data. Keys the script
    # does not recognize are ignored by apply_calibration(), so this is inert -
    # it exists purely so the file explains itself when you open it in a year.
    described = {
        "_readme": [
            "Photo Scout's scoring scale, fitted to THIS library. Written",
            "automatically - you should not need to edit it by hand.",
            "",
            "AESTHETIC_RANGE_LAION / AESTHETIC_RANGE_MUSIQ: the low and high raw values LAION and",
            "  MUSIQ actually produce on your photographs. The shipped defaults",
            "  are guesses; on a real library they are usually too wide, which",
            "  squashes every score into the middle and can yield no TOP PICKs",
            "  at all. These map the real spread onto 0-100.",
            "",
            "VERDICT_BANDS: the composite score at which each verdict starts,",
            "  set by proportion - roughly the top 5% TOP PICK, next 15% STRONG,",
            "  next 30% MAYBE, the rest LOW.",
            "",
            "_keepers_at_calibration: how many photographs were scored when this",
            "  was fitted. A later run re-fits once the pool has moved by more",
            "  than 10%, and leaves it alone otherwise.",
            "",
            "Delete this file to go back to the shipped defaults; the next run",
            "will fit a fresh one. Deleting it changes nothing about your",
            "photographs or their raw scores - only how those scores are banded.",
        ],
    }
    described.update(cal)
    (out_dir / CALIBRATION_FILE).write_text(
        json.dumps(described, indent=2), encoding="utf-8")
    log(f"  written to {out_dir / CALIBRATION_FILE} (delete it to revert to defaults)")
    return cal


def _composite_only(res: PhotoResult) -> float:
    compose(res)
    return res.composite


def auto_calibrate(cache: "Cache", out_dir: Path, previous: Optional[dict]) -> bool:
    """
    Re-fit the scale automatically at the end of a scoring run, when it matters.

    Runs if there is no calibration yet, if the number of scored keepers has
    moved by more than AUTO_CALIBRATE_GROWTH since the last fit - which is the
    case that actually bites: bands fitted to 200 photos are wrong once 3,500
    are in the database.
    """
    keepers = cache.keeper_count()
    if keepers < AUTO_CALIBRATE_MIN_KEEPERS:
        log(f"Skipping calibration: only {keepers} scored keepers "
            f"(need {AUTO_CALIBRATE_MIN_KEEPERS}). Scores use the shipped defaults, "
            f"which tend to squash everything into the middle - score more folders.")
        return False

    was = (previous or {}).get("_keepers_at_calibration")
    if was:
        growth = abs(keepers - was) / max(was, 1)
        if growth < AUTO_CALIBRATE_GROWTH:
            log(f"Calibration still fits ({keepers} keepers vs {was} when last "
                f"fitted). Leaving it alone.")
            return False
        log(f"Re-calibrating: {keepers} keepers now, {was} when last fitted "
            f"({growth * 100:.0f}% change)")
    else:
        log("No calibration yet - fitting the score scale to this library")

    if run_calibrate(cache, out_dir) is None:
        return False
    run_regrade(cache)
    return True


# ---------------------------------------------------------------------------
# STAGE 4c - Which photograph is which, when files move.
#
# A photograph is known by its path: in the database, in tags.json, and to the
# public by an id made from its path inside the library. Renaming a file would
# therefore lose its scores, its tags, whether it is hidden, and its hearts.
# library.json remembers what this library is and what has moved in it, and the
# code below carries the rest over. Nothing here writes to the library itself.
# ---------------------------------------------------------------------------

class LibraryUnreadable(Exception):
    """library.json is there but cannot be read, so the public ids are unknown."""


def rel_key(rel_path: str) -> str:
    """A path inside the library, spelled one way on every system."""
    return rel_path.replace("\\", "/").strip("/").lower()


class Library:
    """
    What library.json holds. Kept by --reset, like tags.json.

    code     makes this library's public ids its own, so that 2024/IMG_0001.jpg in
             two libraries is two photographs. Empty for a library from before
             there were codes, whose published ids must stay as they are.
    ids      path now -> the path its id was made from, for photographs renamed.
    moved    path before -> path now, to follow tags saved with the old one.
    was_at   folders the whole library has been in before.
    """

    def __init__(self, out_dir: Path, code: str = "", ids: Optional[dict] = None,
                 moved: Optional[dict] = None, was_at: Optional[list] = None):
        self.file = out_dir / LIBRARY_FILE
        self.code, self.ids = code, dict(ids or {})
        self.moved, self.was_at = dict(moved or {}), list(was_at or [])
        self._taken = set(self.ids.values())

    def _origin(self, key: str) -> str:
        if key in self.ids:
            return self.ids[key]
        # Another photograph was here first and took its id along when it was
        # renamed, so the one here now needs an id of its own.
        n, origin = 2, key
        while origin in self._taken:
            origin, n = f"{key}#{n}", n + 1
        return origin

    def photo_id(self, rel_path: str) -> str:
        """The public id of a photograph, or of a sampled frame, from its path in the library."""
        real = split_virtual_path(rel_path)[0]
        return photo_id_for(self._origin(rel_key(real)) + rel_path[len(real):], self.code)

    def rename(self, pairs: dict[str, str]) -> None:
        """Note photographs as renamed, all at once: path in the library before -> now."""
        origins = {rel_key(new): self._origin(rel_key(old)) for old, new in pairs.items()}
        now = {rel_key(old): new for old, new in pairs.items()}
        for key in now:
            self.ids.pop(key, None)
        self.ids.update(origins)
        self.moved = {was: now.get(rel_key(at), at) for was, at in self.moved.items()} | now
        for was in [w for w, at in self.moved.items() if w == rel_key(at)]:
            del self.moved[was]         # back where it started
        self._taken = set(self.ids.values())

    def note_home(self, was: Path, now: Path) -> None:
        """The whole library has gone from one folder to another."""
        self.was_at = [w for w in self.was_at if w not in (str(was), str(now))] + [str(was)]

    def save(self) -> None:
        write_json(self.file, {
            "_about": "Keep this file. It ties your photographs to their hearts and uploads on "
                      "Ghost, and follows the ones you rename. Scoring the same library on another "
                      "computer? Copy it to the output folder there before the first run.",
            "code": self.code, "ids": self.ids, "moved": self.moved, "was_at": self.was_at})


def load_library(out_dir: Path) -> Library:
    """library.json, or the ids used before there was one. Raises LibraryUnreadable."""
    path = out_dir / LIBRARY_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        code, ids, moved, was_at = raw["code"], raw["ids"], raw["moved"], raw["was_at"]
        if not (isinstance(code, str) and isinstance(was_at, list)
                and all(isinstance(x, str) for d in (ids, moved) for kv in d.items() for x in kv)):
            raise ValueError("not what Photo Scout wrote")
    except FileNotFoundError:
        return Library(out_dir)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LibraryUnreadable(f"Could not read {LIBRARY_FILE} in {out_dir} ({exc!r})") from exc
    return Library(out_dir, code, ids, moved, [str(w) for w in was_at])


def explain_library_unreadable(exc: LibraryUnreadable) -> None:
    log(f"ERROR: {exc}.")
    log("       Nothing was changed. It ties your photographs to their hearts and uploads on")
    log("       Ghost. Put a good copy back from a backup if you have one. If you have never")
    log("       published this library to Ghost, you can delete the file instead.")


def write_json(path: Path, data) -> None:
    """Written beside it and swapped in, so a crash cannot leave half a file."""
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(fresh, path)


def rewrite_keys(out_dir: Path, new_path) -> int:
    """
    Carry tags, and what is hidden, to where the photographs are now.

    new_path(path) gives the new path of a photograph, or the same one. Returns
    how many entries changed. Raises TagsUnreadable, before changing anything.
    """
    def follow(key: str) -> str:
        real = split_virtual_path(key)[0]
        return new_path(real) + key[len(real):]

    raw = read_tags_file(out_dir)
    changed, tags = 0, {}
    for key, value in raw.items():
        if key == HIDDEN_KEY:
            paths = [follow(p) if isinstance(p, str) else p for p in value]
            changed += sum(a != b for a, b in zip(paths, value))
            tags[key] = list(dict.fromkeys(paths)) if all(isinstance(p, str) for p in paths) else paths
            continue
        at = follow(key)
        changed += at != key
        if isinstance(tags.get(at), list) and isinstance(value, list):
            value = tags[at] + [v for v in value if v not in tags[at]]
        tags[at] = value
    hidden, returned = load_hide_record(out_dir)
    unhidden = load_unhidden(out_dir)
    record = [{follow(p) for p in paths} for paths in (hidden, returned, unhidden)]
    if record != [hidden, returned, unhidden]:
        save_hide_record(out_dir, *record)
    if changed:
        write_json(out_dir / TAGS_FILE, tags)
    return changed


def follow_tags(out_dir: Path, root: Path, library: Library, here: set[str]) -> None:
    """
    Bring tags saved under an old path up to date: a browser still showing an
    earlier report saves them that way. here has the paths that are in use now,
    which are always taken at their word.
    """
    if not (library.moved or library.was_at):
        return
    now = folder_prefix(root)
    homes = [now] + sorted((folder_prefix(w) for w in library.was_at), key=len, reverse=True)

    def new_path(path: str) -> str:
        if path in here:
            return path
        for home in homes:
            if path.startswith(home):
                rel = path[len(home):]
                return now + (rel if now + rel in here else library.moved.get(rel_key(rel), rel))
        return path

    try:
        n = rewrite_keys(out_dir, new_path)
    except TagsUnreadable:
        return                          # whatever reads it next says so
    if n:
        log(f"Tags:      {n} entr{'y' if n == 1 else 'ies'} in {TAGS_FILE} brought up to date "
            "with where the photographs are now")


def folder_prefix(folder) -> str:
    """A folder with its separator at the end, as the start of every path in it."""
    text = str(folder)
    return text if text.endswith(("/", "\\")) else text + os.sep


@dataclass
class Scored:
    """One file the database has results for: a photograph, or a clip with its frames."""
    path: str
    rel: str
    mtime: float
    size: int
    phash: int
    video: bool


def scored_files(rows) -> dict[str, Scored]:
    """The files behind these rows. One that could not be scored has nothing to keep."""
    out = {}
    for r in rows:
        if r["error"] is None:
            path = r["source_video"] or r["path"]
            out.setdefault(path, Scored(
                path, split_virtual_path(r["rel_path"] or "")[0], r["mtime"] or 0.0,
                r["size"] or 0, int(r["phash"], 16) if r["phash"] else 0, bool(r["source_video"])))
    return out


def same_parts(a: str, b: str) -> int:
    """How many names two paths share, counting back from the file name."""
    n = 0
    for x, y in zip(reversed(rel_key(a).split("/")), reversed(rel_key(b).split("/"))):
        if x != y:
            break
        n += 1
    return n


def match_moved(lost: list[Scored], found: list[tuple[Path, str, os.stat_result]],
                new_dates: bool) -> tuple[list[tuple], int]:
    """
    Pair files that went missing with files that turned up.

    A rename keeps a file's size and modified time. Copying to another drive can
    lose the time, so after a whole library has moved (new_dates) the same size
    under the same name will do. Where several would fit, the one that shares
    most of its path wins, and a tie is left alone: a wrong guess would hand one
    photograph's hearts to another. Returns the pairs, and how many were ties.
    """
    by_size: dict[int, list[Scored]] = {}
    for s in lost:
        by_size.setdefault(s.size, []).append(s)
    links = []
    for i, (p, rel, st) in enumerate(found):
        for s in by_size.get(st.st_size, ()):
            dated = abs(s.mtime - st.st_mtime) < MOVED_MTIME_SLACK
            named = new_dates and not s.video and s.path != str(p) \
                and Path(s.path).name.lower() == p.name.lower()
            if s.video == is_video(p) and (dated or named or (new_dates and s.path == str(p))):
                links.append(((dated, same_parts(s.rel, rel)), i, s))
    links.sort(key=lambda x: x[0], reverse=True)
    pairs, ties, used_i, used_s = [], set(), set(), set()
    at = 0
    while at < len(links):
        # Everything that fits equally well, less what is already settled.
        rank = links[at][0]
        level = []
        while at < len(links) and links[at][0] == rank:
            level.append(links[at])
            at += 1
        level = [x for x in level if x[1] not in used_i and x[2].path not in used_s]
        for _, i, s in level:
            if (sum(x[1] == i for x in level) > 1) or (sum(x[2].path == s.path for x in level) > 1):
                ties.add(i)
            else:
                pairs.append((s, *found[i], rank[0]))
            used_i.add(i)
            used_s.add(s.path)
    return pairs, len(ties)


def same_picture(s: Scored, p: Path, dated: bool) -> bool:
    """Whether the file really holds the photograph that was scored."""
    try:
        seen = perceptual_hash(scoring_canvas(load_image(p, max(PREVIEW_SIZE, BLUR_SIZE))))
    except Exception:
        return False                    # scoring it says what is wrong with it
    return hamming64(seen, s.phash) <= (PHASH_HAMMING_THRESHOLD if dated else 0)


def still_gone(old: str, new: Path) -> bool:
    """
    Whether a photograph has left its old path. Windows and macOS find IMG.jpg
    when asked for img.JPG, so a change of case alone looks like both are there.
    """
    try:
        if not os.path.exists(old):
            return True
        return old != str(new) and old.casefold() == str(new).casefold() and os.path.samefile(old, new)
    except OSError:
        return False                    # unreadable is not the same as gone


class Stopped(Exception):
    """The answer was no. Nothing has been changed."""


def ask(question: str) -> Optional[str]:
    """What was typed, or None with nobody at the keyboard."""
    try:
        return input(question).strip().lower()
    except EOFError:
        return None


def follow_renames(cache: "Cache", out_dir: Path, root: Path, paths: list[Path],
                   new_dates: bool = False, yes: bool = False,
                   workers: int = 1) -> dict[Path, os.stat_result]:
    """
    Recognize photographs that were renamed or moved inside the library since
    they were scored, and carry everything about them to their new path.

    paths is every photograph and clip there now. Returns what it learned about
    each, so that nobody has to ask the drive twice. Asks first, unless yes.
    Raises Stopped if the answer is no.
    """
    rows = cache.all_rows()
    known = scored_files(rows)
    in_db = {r["source_video"] or r["path"] for r in rows}
    stats, found, settled = {}, [], set()
    for p in paths:
        try:
            st = stats[p] = p.stat()
        except OSError:
            continue                    # the scan that follows says so
        s = known.get(str(p))
        if s and s.size == st.st_size and abs(s.mtime - st.st_mtime) < 1.0:
            settled.add(s.path)
        elif s or str(p) not in in_db:
            found.append((p, str(p.relative_to(root)), st))
    if not found or not known:
        return stats

    here = {str(p) for p in stats}
    names = {str(p).casefold(): p for p, _, _ in found}
    lost = [s for s in known.values() if s.path not in settled
            and (s.path in here or still_gone(s.path, names.get(s.path.casefold(), root)))]
    matches, ties = match_moved(lost, found, new_dates)
    check = [m for m in matches if not m[0].video and not (m[4] and m[0].path == str(m[1]))]
    if len(check) >= 50:
        log(f"Renamed:   checking {len(check):,} photographs that look like ones scored before")
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        right = pool.map(lambda m: same_picture(m[0], m[1], m[4]), check)
        wrong = {m[0].path for m, ok in zip(check, right) if not ok}
    matches = [m for m in matches if m[0].path not in wrong]
    if ties:
        log(f"Note:      {ties} photograph(s) could each be one of several scored before, all the "
            "same file, so they are treated as new.")
    if not matches:
        return stats

    moves = [Move(s, str(p), rel, st.st_mtime) for s, p, rel, st, _ in matches]
    renamed = [m for m in moves if m.was.path != m.path]
    if renamed:
        log(f"Renamed:   {len(renamed):,} photograph(s) and clip(s) scored before are in a new place:")
        folders: dict[tuple[str, str], int] = {}
        for m in renamed:
            pair = (str(Path(m.was.rel).parent), str(Path(m.rel).parent))
            if pair[0] == pair[1]:
                pair = (m.was.rel, m.rel)
            folders[pair] = folders.get(pair, 0) + 1
        for (a, b), n in sorted(folders.items())[:10]:
            log(f"             {a}  ->  {b}" + (f"  ({n})" if n > 1 else ""))
        if len(folders) > 10:
            log(f"             and {len(folders) - 10} more")
        if not yes:
            answer = ask("Type 'yes' to keep their scores, tags and hearts, 'new' to score them as new "
                         "photographs, or anything else to stop: ")
            if answer == "new":
                log("           Treated as new, as you asked. Hide any that should be hidden again.")
                moves, renamed = [m for m in moves if m.was.path == m.path], []
            elif answer != "yes":
                if answer is None:
                    log("           Nobody is here to answer. Add --yes to keep their scores, tags and "
                        "hearts without being asked.")
                raise Stopped
        # Stops here, before anything has changed, if tags.json cannot be read:
        # what it hides would come out of hiding.
        read_tags_file(out_dir)
    to = {m.was.path: m.path for m in renamed}

    def files_too():
        if renamed:
            library = load_library(out_dir)
            library.rename({m.was.rel: m.rel for m in renamed})
            rewrite_keys(out_dir, lambda path: to.get(path, path))
            library.save()
    move_rows(cache, out_dir, moves, files_too)
    if renamed:
        log("           Done. Their scores, tags and hearts are kept.")
    return stats


@dataclass
class Move:
    """One scored file, and the path, path in the library and time it has now."""
    was: Scored
    path: str
    rel: str
    mtime: float


def move_rows(cache: "Cache", out_dir: Path, moves: list[Move], files_too=lambda: None) -> None:
    """
    Give scored photographs new paths, with their thumbnails, previews and stills.

    All at once, because photographs can trade names. The pictures go first: if
    it is cut short, the next run does it again and finds them already there.
    files_too then writes what belongs with the new paths, and only after it has
    does the database keep them, so that neither is ahead of the other.
    """
    by_file: dict[str, list[sqlite3.Row]] = {}
    for r in cache.all_rows():
        by_file.setdefault(r["source_video"] or r["path"], []).append(r)
    path_of, updates, files = {}, [], []
    for m in moves:
        name = Path(m.path).name
        folder = str(Path(m.rel).parent)
        for r in by_file.get(m.was.path, ()):
            tail = r["path"][len(m.was.path):]          # #t=3.000, on a frame
            path = path_of[r["path"]] = m.path + tail
            still = r["extracted_path"]
            if still and m.was.video:
                dest = str(still_path(out_dir, m.path, m.mtime, r["timestamp_s"] or 0.0,
                                      r["composite"], Path(still).suffix[1:]))
                files.append((Path(still), Path(dest)))
                still = dest
            for sub in ("thumbs", "previews"):
                files.append((out_dir / sub / thumb_name(r["path"]), out_dir / sub / thumb_name(path)))
            updates.append((path, m.rel + tail, folder if folder != "." else "(root)",
                            f"{name} @ {hhmmss(r['timestamp_s'])}" if m.was.video else name,
                            m.mtime, m.path if m.was.video else None, still, r["path"]))
    move_files(files)
    cache.move(updates, path_of, {m.was.path: (m.path, m.mtime) for m in moves})
    files_too()
    cache.commit()


def move_files(files: list[tuple[Path, Path]]) -> None:
    """Rename files of ours, where they exist, even when they trade names."""
    files = [(a, b) for a, b in files if a != b]
    sources = {a for a, _ in files}
    waiting, stuck = [], 0
    for a, b in files:
        try:
            if a.exists():
                b.parent.mkdir(parents=True, exist_ok=True)
                to = b.with_name(b.name + ".moving") if b in sources else b
                os.replace(a, to)
                if to != b:
                    waiting.append((to, b))
        except OSError:
            stuck += 1
    for a, b in waiting:
        try:
            os.replace(a, b)
        except OSError:
            stuck += 1
    for folder in {a.parent for a in sources if a.parent.parent.name == "extracted_stills"}:
        with contextlib.suppress(OSError):
            folder.rmdir()              # only if it is empty
    if stuck:
        log(f"WARNING:   {stuck} thumbnails, previews or stills could not be renamed - is one "
            "open in another program? Run --rescore on that folder to make them again.")


def found_at(out_dir: Path, root: Path) -> tuple[int, int]:
    """How many of the files scored in out_dir are under root, and how many there are."""
    try:
        with contextlib.closing(sqlite3.connect(out_dir / "scores.sqlite3")) as conn:
            conn.row_factory = sqlite3.Row
            known = scored_files(conn.execute(
                "SELECT path, rel_path, mtime, size, phash, error, source_video FROM photos"))
    except sqlite3.Error:
        return 0, 0
    there: dict[int, list] = {}
    for p in iter_media(root, None, quiet=True):
        with contextlib.suppress(OSError):
            st = p.stat()
            there.setdefault(st.st_size, []).append((st.st_mtime, p.name.lower()))
    return sum(any(abs(t - s.mtime) < MOVED_MTIME_SLACK or n == Path(s.path).name.lower()
                   for t, n in there.get(s.size, ())) for s in known.values()), len(known)


def still_there(out_dir: Path) -> bool:
    """Whether any scored photograph is still where it was scored."""
    with contextlib.closing(sqlite3.connect(out_dir / "scores.sqlite3")) as conn:
        conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT path, source_video FROM photos"):
            with contextlib.suppress(OSError):
                if Path(r["source_video"] or r["path"]).exists():
                    return True
    return False


def move_library(cache: "Cache", out_dir: Path, was: Path, root: Path, library: Library) -> None:
    """The whole library is in another folder now: every path in it starts differently."""
    library.note_home(was, root)
    library.save()
    files = {}
    for r in cache.all_rows():          # those with errors as well, or two libraries would be left
        if library_root(r) is None:
            continue
        path = r["source_video"] or r["path"]
        files.setdefault(path, Scored(path, split_virtual_path(r["rel_path"] or "")[0],
                                      r["mtime"] or 0.0, r["size"] or 0, 0, bool(r["source_video"])))
    log(f"Moved:     from {was} to {root}")
    log(f"           Updating {len(files):,} photographs and clips. This can take a minute.")
    move_rows(cache, out_dir, [Move(s, folder_prefix(root) + s.rel, s.rel, s.mtime)
                               for s in files.values()])
    log("           Done. Their scores, tags and hearts are kept.")


# ---------------------------------------------------------------------------
# STAGE 5 - Resume cache. Re-running skips anything already scored.
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    path          TEXT PRIMARY KEY,
    rel_path      TEXT,
    folder        TEXT,
    filename      TEXT,
    mtime         REAL,
    size          INTEGER,
    phash         TEXT,          -- 16-char hex; SQLite INTEGER is signed 64-bit
                                 -- and a dhash can exceed its positive range
    laion_raw     REAL,
    musiq_raw     REAL,
    subject_score REAL,
    subject_label TEXT,
    subject_tier  TEXT,
    sharpness     REAL,
    edge_width    REAL,
    edge_uneven   REAL,
    exposure_s    REAL,
    focal_35mm    REAL,
    clip_hi       REAL,
    clip_lo       REAL,
    composite     REAL,
    verdict       TEXT,
    note          TEXT,
    dup_of        TEXT,
    error         TEXT,
    scored_at     REAL,
    source_type    TEXT DEFAULT 'photo',
    source_video   TEXT,
    timestamp_s    REAL,
    extracted_path TEXT,
    taken_at       TEXT,
    width          INTEGER,   -- native pixel dimensions of the source file.
    height         INTEGER    -- Reported to you; never used in a score.
);
"""

SCHEMA_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_folder    ON photos(folder);
CREATE INDEX IF NOT EXISTS idx_composite ON photos(composite DESC);
CREATE INDEX IF NOT EXISTS idx_source    ON photos(source_type);
"""

# Clip lengths, kept so a Live Photo clip that is skipped on every run is
# measured once rather than on every run.
DURATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS clip_durations (
    path     TEXT PRIMARY KEY,
    mtime    REAL,
    size     INTEGER,
    duration REAL
);
"""


class Cache:
    def __init__(self, db_path: Path):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.executescript(DURATION_SCHEMA)
        self.conn.executescript(SCHEMA_INDEXES)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def already_done(self, path: str, mtime: float, size: int) -> bool:
        row = self.conn.execute(
            "SELECT mtime, size, error FROM photos WHERE path = ?", (path,)
        ).fetchone()
        if row is None:
            return False
        # Re-score if the file changed on disk since last time.
        return abs(row["mtime"] - mtime) < 1.0 and row["size"] == size and row["error"] is None

    def upsert(self, r: PhotoResult) -> None:
        self.conn.execute(
            """INSERT INTO photos
               (path, rel_path, folder, filename, mtime, size, phash, laion_raw,
                musiq_raw, subject_score, subject_label, subject_tier, sharpness,
                clip_hi, clip_lo, composite, verdict, note, dup_of, error,
                scored_at, source_type, source_video, timestamp_s, extracted_path,
                taken_at, width, height, edge_width, edge_uneven, exposure_s, focal_35mm)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET
                 mtime=excluded.mtime, size=excluded.size, phash=excluded.phash,
                 laion_raw=excluded.laion_raw, musiq_raw=excluded.musiq_raw,
                 subject_score=excluded.subject_score, subject_label=excluded.subject_label,
                 subject_tier=excluded.subject_tier, sharpness=excluded.sharpness,
                 clip_hi=excluded.clip_hi, clip_lo=excluded.clip_lo,
                 composite=excluded.composite, verdict=excluded.verdict, note=excluded.note,
                 dup_of=excluded.dup_of, error=excluded.error, scored_at=excluded.scored_at,
                 source_type=excluded.source_type, source_video=excluded.source_video,
                 timestamp_s=excluded.timestamp_s, taken_at=excluded.taken_at,
                 width=excluded.width, height=excluded.height,
                 edge_width=excluded.edge_width, edge_uneven=excluded.edge_uneven,
                 exposure_s=excluded.exposure_s,
                 focal_35mm=excluded.focal_35mm
            """,
            (r.path, r.rel_path, r.folder, r.filename, r.mtime, r.size, f"{r.phash:016x}",
             r.laion_raw, r.musiq_raw, r.subject_score, r.subject_label, r.subject_tier,
             r.sharpness, r.clip_hi, r.clip_lo, r.composite, r.verdict, r.note,
             r.dup_of, r.error, time.time(),
             r.source_type, r.source_video, r.timestamp_s, r.extracted_path,
             r.taken_at, r.width, r.height, r.edge_width, r.edge_uneven,
             r.exposure_s, r.focal_35mm),
        )

    def forget(self, path: str) -> int:
        """
        Drop one row. Used when a file that was scored by an earlier run no
        longer qualifies - it fell below the size floor after --min-edge was
        raised, say. Without this its stale row would keep appearing in reports
        forever, since a skipped file is never re-scored and so never updated.
        """
        cur = self.conn.execute("DELETE FROM photos WHERE path = ?", (path,))
        return cur.rowcount

    def forget_video(self, video_path: str) -> int:
        """Drop every sampled frame belonging to one clip. Same reason as forget()."""
        cur = self.conn.execute(
            "DELETE FROM photos WHERE source_video = ? OR path = ?",
            (video_path, video_path))
        return cur.rowcount

    def clip_duration(self, path: Path, st: os.stat_result) -> Optional[float]:
        """A clip's length in seconds, measured once per version of the file."""
        row = self.conn.execute(
            "SELECT mtime, size, duration FROM clip_durations WHERE path = ?",
            (str(path),)).fetchone()
        if row and abs(row["mtime"] - st.st_mtime) < 1.0 and row["size"] == st.st_size:
            return row["duration"]
        duration = probe_duration(path)
        if duration is not None:
            self.conn.execute(
                "INSERT OR REPLACE INTO clip_durations (path, mtime, size, duration) "
                "VALUES (?,?,?,?)", (str(path), st.st_mtime, st.st_size, duration))
        return duration

    def commit(self):
        self.conn.commit()

    def all_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM photos ORDER BY composite DESC"
        ).fetchall()

    def hashes_for_dedup(self) -> list[tuple[str, int, float]]:
        return [
            (r["path"], int(r["phash"], 16), r["composite"] or 0.0)
            for r in self.conn.execute(
                "SELECT path, phash, composite FROM photos WHERE error IS NULL AND phash IS NOT NULL"
            )
        ]

    def clear_dups(self) -> None:
        self.conn.execute("UPDATE photos SET dup_of = NULL WHERE dup_of IS NOT NULL")

    def has_dups(self) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM photos WHERE dup_of IS NOT NULL LIMIT 1").fetchone() is not None

    def set_dup(self, path: str, dup_of: Optional[str]) -> None:
        self.conn.execute("UPDATE photos SET dup_of = ? WHERE path = ?", (dup_of, path))

    def update_scores(self, path: str, composite: float, verdict: str, note: str) -> None:
        self.conn.execute(
            "UPDATE photos SET composite = ?, verdict = ?, note = ? WHERE path = ?",
            (composite, verdict, note, path),
        )

    def move(self, updates: list[tuple], path_of: dict[str, str],
             clips: dict[str, tuple[str, float]]) -> None:
        """
        Put rows under new paths, all at once. updates has the new path, rel_path,
        folder, filename, mtime, source_video and extracted_path, then the old
        path; path_of is old path -> new; clips is old file -> (new file, mtime).
        Not committed.
        """
        dups = [(path_of[r["dup_of"]], path_of.get(r["path"], r["path"])) for r in self.conn.execute(
            "SELECT path, dup_of FROM photos WHERE dup_of IS NOT NULL") if r["dup_of"] in path_of]
        # Out of the way first, since one photograph can have another's old path.
        self.conn.executemany("UPDATE photos SET path = '*moving*' || path WHERE path = ?",
                              [(u[-1],) for u in updates])
        for file, _ in clips.values():
            self.forget_video(file)     # what was there is not there now
        self.conn.executemany(
            "UPDATE photos SET path = ?, rel_path = ?, folder = ?, filename = ?, mtime = ?, "
            "source_video = ?, extracted_path = ? WHERE path = '*moving*' || ?", updates)
        self.conn.executemany("UPDATE photos SET dup_of = ? WHERE path = ?", dups)
        lengths = [(new, mtime, r["size"], r["duration"]) for old, (new, mtime) in clips.items()
                   for r in self.conn.execute("SELECT * FROM clip_durations WHERE path = ?", (old,))]
        self.conn.executemany("DELETE FROM clip_durations WHERE path = ?", [(old,) for old in clips])
        self.conn.executemany("INSERT OR REPLACE INTO clip_durations (path, mtime, size, duration) "
                              "VALUES (?,?,?,?)", lengths)

    def set_extracted(self, path: str, dest: Optional[str]) -> None:
        self.conn.execute("UPDATE photos SET extracted_path = ? WHERE path = ?", (dest, path))

    def keeper_count(self) -> int:
        """Scored, non-duplicate, error-free rows - the pool calibration fits to."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM photos "
            "WHERE error IS NULL AND dup_of IS NULL AND laion_raw IS NOT NULL"
        ).fetchone()[0]

    def clip_done(self, video_path: str, mtime: float, size: int) -> bool:
        """Whether this version of the clip already has scored frames."""
        return self.conn.execute(
            "SELECT 1 FROM photos WHERE source_video = ? AND error IS NULL "
            "AND ABS(mtime - ?) < 1.0 AND size = ? LIMIT 1",
            (video_path, mtime, size)).fetchone() is not None

    def extraction_candidates(self) -> list[sqlite3.Row]:
        """Surviving (non-duplicate) video frames that scored well enough to export."""
        return self.conn.execute(
            """SELECT * FROM photos
               WHERE source_type = 'video_frame'
                 AND dup_of IS NULL AND error IS NULL
                 AND composite >= ?
               ORDER BY source_video, composite DESC""",
            (VIDEO_EXTRACT_MIN_SCORE,),
        ).fetchall()


# ---------------------------------------------------------------------------
# STAGE 6 - Walk, score, dedupe
# ---------------------------------------------------------------------------

def iter_media(root: Path, only_folder: Optional[str], include_video: bool = True,
               quiet: bool = False) -> Iterable[Path]:
    """Walk for stills and video together - one pass over the library."""
    wanted = MEDIA_EXTENSIONS if include_video else IMAGE_EXTENSIONS
    base = root / only_folder if only_folder else root
    warned_venv = False
    apple_double = 0
    for dirpath, dirnames, filenames in os.walk(base):
        # A directory holding pyvenv.cfg is the root of a Python virtual
        # environment. Prune its machinery but keep walking everything else -
        # people do sometimes create the venv inside the library itself.
        if "pyvenv.cfg" in filenames:
            venv_dirs = [d for d in dirnames if d.lower() in VENV_SUBDIRS]
            if venv_dirs:
                if not warned_venv and not quiet:
                    log(f"Note: a Python virtual environment lives in {dirpath} - "
                        f"skipping {', '.join(sorted(venv_dirs))} so package assets "
                        f"aren't scored as photographs.")
                    warned_venv = True
                dirnames[:] = [d for d in dirnames if d.lower() not in VENV_SUBDIRS]

        # Hidden folders are pruned here so nothing inside is ever opened, let
        # alone scored. The report also filters on the path (see build_reports),
        # which is what makes hiding work on photographs scored earlier.
        hidden = [d for d in dirnames if d.strip().lower() == HIDE_DIR_NAME]
        if hidden and not quiet:
            for d in hidden:
                log(f"Hidden:    skipping {Path(dirpath) / d} and everything in it")
        for d in dirnames:
            if is_editor_cache_dir(d) and not quiet:
                log(f"Skipped:   {Path(dirpath) / d} (video editor cache)")
        dirnames[:] = [d for d in dirnames
                       if d.lower() not in SKIP_DIR_NAMES
                       and d.strip().lower() != HIDE_DIR_NAME
                       and not is_editor_cache_dir(d)]
        # Folders in a fixed order, as files already are. os.walk hands them
        # over in whatever order the filesystem stores them, which differs
        # between machines, so without this a run's progress - and anything
        # that depends on which photograph is met first - varied by disk.
        dirnames.sort()
        for name in sorted(filenames):
            if Path(name).suffix.lower() in wanted:
                if is_apple_double(name):
                    apple_double += 1
                    continue
                yield Path(dirpath) / name
    if apple_double and not quiet:
        log(f"Skipped:   {apple_double} macOS metadata file(s) named '._...' - "
            "not photographs")


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def make_thumb(img: Image.Image, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    t = img.copy()
    t.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
    t.save(dest, "JPEG", quality=82, optimize=True)


def make_preview(img: Image.Image, dest: Path) -> None:
    """The image the lightbox displays. A browser cannot render a NEF."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = img.copy()
    if max(p.size) > PREVIEW_SIZE:
        p.thumbnail((PREVIEW_SIZE, PREVIEW_SIZE), Image.LANCZOS)
    p.save(dest, "JPEG", quality=PREVIEW_QUALITY, optimize=True)


def thumb_name(path) -> str:
    """Stable thumbnail filename. Accepts a real path or a virtual frame path."""
    return hashlib.sha1(str(path).encode("utf-8"),
                        usedforsecurity=False).hexdigest()[:20] + ".jpg"


def prepare(img: Image.Image, res: PhotoResult, out_dir: Path, want_thumb: bool,
            want_preview: bool) -> tuple[Image.Image, Image.Image]:
    """
    Run every measurement on one decoded image that needs no model, and write its
    derivatives. Returns the two images the models read. Several run at once, so
    it touches nothing shared.

    `img` arrives at PREVIEW_SIZE or more, so the lightbox has something worth
    looking at and slight blur is still visible to edge_widths().
    CLIP scores a SCORING_SIZE copy; MUSIQ reads a
    DETAIL_SIZE one. Both are made here, so every measurement is the same with
    or without previews.
    """
    with RUN.part(PART_SAVE_IMAGES):
        if want_preview:
            make_preview(img, out_dir / "previews" / thumb_name(res.path))
        if want_thumb:
            make_thumb(img, out_dir / "thumbs" / thumb_name(res.path))

    # --- Resolution is deliberately excluded from every measurement ---------
    # Each image below is normalized to the SAME canvas - longest side exactly
    # SCORING_SIZE - so that how many pixels a file happens to contain cannot
    # move its score. That is a policy, not an accident:
    #
    #   * MUSIQ is handed pixels directly and its output shifts with input
    #     size, so a 45 MP body would quietly out-score a 12 MP one on identical
    #     scenes. It gets its own, larger canvas below, fixed the same way.
    #   * Laplacian variance is scale-sensitive by nature: measure the same
    #     photograph at two sizes and you get two "sharpness" figures.
    #   * CLIP resizes to 224 internally and was already immune.
    #
    # Resolution is a hard fact about a file, not a component of how good the
    # photograph is. It is recorded and shown beside the image so the
    # photographer decides whether it is enough for the intended use; the models
    # keep judging what they are actually good at - composition, light, blur,
    # exposure, subject.
    #
    with RUN.part(PART_RESIZE):
        scoring, detail = scoring_canvas(img), detail_canvas(img)

    # img.info survives the copy/thumbnail above, but read it from the
    # original to be explicit about where the metadata came from.
    #
    # Only when there is one. A sampled video frame arrives with its date
    # already worked out from the clip it came from, and the proxy JPEG carries
    # no EXIF of its own - assigning unconditionally would wipe it.
    taken = img.info.get("psc_taken")
    if taken:
        res.taken_at = taken
    res.exposure_s, res.focal_35mm = img.info.get("psc_shot") or (None, None)
    native = img.info.get("psc_native")
    if native and not res.width:
        res.width, res.height = int(native[0]), int(native[1])
    with RUN.part(PART_MEASURE):
        res.phash = perceptual_hash(scoring)
        res.sharpness = sharpness_variance(scoring)
        raw = img.info.get("psc_blur")
        res.edge_width, res.edge_uneven = edge_widths(img if raw is None else raw)
        res.clip_hi, res.clip_lo = clipping_fraction(scoring)
    return scoring, detail


def _score_one(img: Image.Image, res: PhotoResult, scorer, out_dir: Path,
               want_thumb: bool, want_preview: bool) -> None:
    """Everything for one decoded image, start to finish."""
    score_prepared(prepare(img, res, out_dir, want_thumb, want_preview), res, scorer)


def score_prepared(ready: tuple[Image.Image, Image.Image], res: PhotoResult, scorer) -> None:
    """The models' part, and the verdict. One at a time: they share the GPU."""
    res.__dict__.update(scorer.score(*ready))
    compose(res)


class TooSmall(Exception):
    """Below the size floor, found out only by opening it. size is (width, height)."""

    def __init__(self, size: tuple[int, int]):
        super().__init__(size)
        self.size = size


def prepare_photo(p: Path, res: PhotoResult, out_dir: Path, min_edge: int, want_thumb: bool,
                  want_preview: bool) -> tuple[Image.Image, Image.Image]:
    """Open a photograph and prepare it. Raises TooSmall."""
    with RUN.part(PART_READ):
        img = load_image(p, max(PREVIEW_SIZE, BLUR_SIZE))
    # Backstop for the formats read_dimensions() cannot measure without
    # decoding - RAW, in practice. Reaching this is close to unheard of,
    # but a decoded size is authoritative and costs nothing to check.
    if below_size_floor(img.info.get("psc_native"), min_edge):
        raise TooSmall(img.info["psc_native"])
    return prepare(img, res, out_dir, want_thumb, want_preview)


def prepare_frame(jpg: Path, res: PhotoResult, out_dir: Path, want_thumb: bool,
                  want_preview: bool) -> tuple[Image.Image, Image.Image]:
    """Open a frame sampled from a clip and prepare it."""
    with RUN.part(PART_VIDEO):
        img = open_image(jpg).convert("RGB")
    return prepare(img, res, out_dir, want_thumb, want_preview)


@dataclass
class Sampled:
    """A clip, measured and sampled."""
    size: Optional[tuple[int, int]]
    duration: Optional[float]
    created: Optional[datetime]
    frames: list


def prepare_clip(p: Path, work_dir: Path, min_edge: int, every: float) -> Sampled:
    """Sample a clip's frames into work_dir. Raises TooSmall."""
    with RUN.part(PART_VIDEO):
        # The clip's own resolution, not the downscaled proxy frames': an
        # extracted still comes out at native size, so that is the number
        # the floor should judge and the number worth reporting.
        size = probe_video_size(p)
        if below_size_floor(size, min_edge):
            raise TooSmall(size)
        # Once per clip, before the frames are sampled. Every frame is dated
        # from this one reading plus its own offset.
        return Sampled(size, probe_duration(p), probe_video_created(p),
                       sample_video_frames(p, work_dir, every=every))


def memory_gb() -> Optional[float]:
    """How much memory the computer has, or None if it won't say."""
    try:
        if os.name != "nt":
            return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2 ** 30
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = ([("length", ctypes.c_ulong), ("load", ctypes.c_ulong)]
                        + [(f"n{i}", ctypes.c_ulonglong) for i in range(7)])
        status = Status(length=ctypes.sizeof(Status))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.n0 / 2 ** 30
    except (AttributeError, ValueError, OSError):
        pass
    return None


def default_workers(device: Optional[str]) -> int:
    """
    How many photographs to prepare at a time on this computer.

    Half of what the system calls processors is about one for each real core. A
    large RAW file can take a gigabyte to open, so memory has a say as well. With
    the models on the processor too, they are the slow part and need the cores.
    """
    n = min((os.cpu_count() or 2) // 2, MAX_WORKERS)
    gb = memory_gb()
    if gb:
        n = min(n, int(gb // 2))
    if device == "cpu":
        n = min(n, 2)
    return max(n, 1)


def in_order(pool, calls: Iterable, ahead: int):
    """
    Run calls on the pool, and yield a future for each in the order given.

    No more than `ahead` are started before their turn: finished photographs wait
    in memory until the models get to them.
    """
    waiting = collections.deque()
    calls = iter(calls)
    try:
        while True:
            while len(waiting) < ahead and (call := next(calls, None)):
                waiting.append(pool.submit(call))
            if not waiting:
                return
            yield waiting.popleft()
    finally:
        for job in waiting:
            job.cancel()


def outcome(job):
    """What a job returned or raised, once it is done."""
    with RUN.part(PART_WAIT):
        # A little at a time, because Windows holds Ctrl+C back during a long wait.
        while not job.done():
            concurrent.futures.wait([job], timeout=0.5)
    return job.result()




def scoring_canvas(img: Image.Image) -> Image.Image:
    """The image at exactly SCORING_SIZE on its long side."""
    if max(img.size) > SCORING_SIZE:
        small = img.copy()
        small.thumbnail((SCORING_SIZE, SCORING_SIZE), Image.LANCZOS)
        return small
    if max(img.size) < SCORING_SIZE:
        f = SCORING_SIZE / float(max(img.size))
        return img.resize((max(1, round(img.width * f)),
                           max(1, round(img.height * f))), Image.LANCZOS)
    return img


def detail_canvas(img: Image.Image) -> Image.Image:
    """The image at exactly DETAIL_SIZE on its long side, for MUSIQ."""
    if max(img.size) == DETAIL_SIZE:
        return img
    f = DETAIL_SIZE / float(max(img.size))
    return img.resize((max(1, round(img.width * f)), max(1, round(img.height * f))),
                      Image.LANCZOS)


def run_scoring(root: Path, out_dir: Path, cache: Cache, args,
                library_moved: bool = False) -> None:
    include_video = not args.no_video
    paths = list(iter_media(root, args.folder, include_video=include_video))
    stills = [p for p in paths if not is_video(p)]
    videos = [p for p in paths if is_video(p)]
    log(f"Found {len(stills)} images and {len(videos)} videos under {args.folder or root}")

    unreadable = [p for p in stills
                  if (p.suffix.lower() in HEIF_EXTENSIONS and not HEIF_SUPPORT)
                  or (p.suffix.lower() == ".avif" and not AVIF_SUPPORT)]
    if unreadable:
        log(f"Skipped {len(unreadable)} HEIC, HEIF or AVIF images: this Python is "
            f"missing what reads them. Run: pip install -r requirements.txt")
        skip = set(unreadable)
        paths = [p for p in paths if p not in skip]
        stills = [p for p in stills if p not in skip]

    if videos and not have_ffmpeg():
        log("ffmpeg/ffprobe not found on PATH - skipping video. "
            "Install from https://ffmpeg.org/download.html to enable it.")
        paths, videos = stills, []

    live_stills = {(p.parent, p.stem.lower()) for p in stills
                   if p.suffix.lower() in LIVE_PHOTO_STILLS}
    live_clips = 0

    min_edge = args.min_edge

    # Before anything is called new: a renamed photograph has its scores already.
    # One yes covers a library that moved and whatever was renamed on the way.
    stats = follow_renames(cache, out_dir, root, paths, new_dates=library_moved,
                           yes=args.yes or library_moved, workers=args.workers or default_workers(None))

    todo = []
    too_small = 0
    for p in paths:
        try:
            st = stats.get(p) or p.stat()
        except OSError as exc:
            log(f"  cannot stat {p}: {exc}")
            continue
        # The size floor is checked BEFORE the resume cache, and on every
        # run, so raising or lowering --min-edge takes effect immediately
        # instead of only for files that happen to be new. A header read is
        # a fraction of a millisecond, which is why it can afford to be
        # unconditional. Videos are probed later, in the scoring loop, where
        # the ffprobe call is already being paid for.
        if (is_video(p) and LIVE_PHOTO_MAX_SECONDS > 0
                and p.suffix.lower() == ".mov"
                and (p.parent, p.stem.lower()) in live_stills):
            duration = cache.clip_duration(p, st)
            if duration is not None and duration <= LIVE_PHOTO_MAX_SECONDS:
                live_clips += 1
                cache.forget_video(str(p))
                continue
        if not is_video(p) and below_size_floor(read_dimensions(p), min_edge):
            too_small += 1
            # A previous run with a lower floor may have scored it. Drop
            # that row, or it would haunt the report indefinitely.
            if cache.forget(str(p)):
                cache.commit()
            continue
        done = cache.clip_done if is_video(p) else cache.already_done
        if not args.rescore and done(str(p), st.st_mtime, st.st_size):
            continue
        todo.append((p, st))

    cache.commit()
    if live_clips:
        log(f"Skipped {live_clips} Live Photo clips - the photograph beside each one "
            f"is scored instead. Set LIVE_PHOTO_MAX_SECONDS = 0 to score them.")
    if too_small:
        log(f"Skipped {too_small} images under the {min_edge}px size floor "
            f"(icons, emoji, memes, web thumbnails). Pass --min-edge 0 to score them.")

    if args.limit:
        todo = todo[: args.limit]

    n_todo_videos = sum(1 for p, _ in todo if is_video(p))
    log(f"{len(paths) - len(todo) - too_small - live_clips} already scored, {len(todo)} to do "
        f"({n_todo_videos} of them videos)")
    if not todo:
        RUN.idle = "nothing new to score"
        log("Running on: no models loaded - nothing new to score")
        return

    # Fail fast and legibly on a torch/torchvision mismatch, rather than after
    # a minute of model loading with an error that blames CLIP.
    check_torchvision_compat()

    scorer = Scorer(device=args.device, use_musiq=not args.no_musiq)

    frame_work = out_dir / "_frame_tmp"
    workers = args.workers or default_workers(getattr(scorer, "device", None))
    RUN.workers = workers
    log(f"Preparing {workers} photograph{'s' if workers > 1 else ''} at a time")
    pool = concurrent.futures.ThreadPoolExecutor(workers, thread_name_prefix="prepare")
    try:
        score_all(todo, root, out_dir, cache, scorer, args, pool, workers * 3, frame_work)
    finally:
        # What has started finishes first, so no file is left half written.
        pool.shutdown(wait=True, cancel_futures=True)
        # Sampled frames were only ever scoring proxies; the real stills come later.
        if frame_work.exists():
            import shutil as _sh
            _sh.rmtree(frame_work, ignore_errors=True)


def score_all(todo: list, root: Path, out_dir: Path, cache: Cache, scorer, args, pool,
              ahead: int, frame_work: Path) -> None:
    """
    Score everything in todo, in order, writing each result to the database.

    The pool reads and measures photographs ahead of time; the models and the
    database are only ever used from here.
    """
    started = time.time()
    units_done = 0  # counts scored images, so video clips advance it by their frame count
    pictures = (not args.no_thumbs, not args.no_previews)

    def inside(p: Path) -> tuple[str, str]:
        rel = p.relative_to(root)
        return str(rel), str(rel.parent) if str(rel.parent) != "." else "(root)"

    def start(item):
        """The result a photograph will have, and the call that prepares it."""
        i, (p, st) = item
        if is_video(p):
            # Several clips are sampled at once, each into a folder of its own.
            return None, lambda: prepare_clip(p, frame_work / str(i), args.min_edge, args.video_every)
        rel, folder = inside(p)
        res = PhotoResult(path=str(p), rel_path=rel, folder=folder, filename=p.name,
                          mtime=st.st_mtime, size=st.st_size)
        return res, lambda: prepare_photo(p, res, out_dir, args.min_edge, *pictures)

    def count_one():
        nonlocal units_done
        units_done += 1
        RUN.scored = units_done
        RUN.scoring_secs = time.time() - started

    started_jobs = collections.deque()

    def calls():
        for item in enumerate(todo, 1):
            res, call = start(item)
            started_jobs.append(res)
            yield call

    for (i, (p, st)), job in zip(enumerate(todo, 1), in_order(pool, calls(), ahead)):
        res = started_jobs.popleft()

        # ---------------- video: score the sampled frames -------------------
        if is_video(p):
            rel, folder = inside(p)
            try:
                clip = outcome(job)
            except TooSmall as exc:
                if cache.forget_video(str(p)):
                    cache.commit()
                log(f"  [{i}/{len(todo)}] {p.name}: skipped, "
                    f"{exc.size[0]}x{exc.size[1]} is under the {args.min_edge}px floor")
                continue
            except Exception as exc:
                cache.forget_video(str(p))
                bad = PhotoResult(path=str(p), rel_path=rel, folder=folder,
                                  filename=p.name, mtime=st.st_mtime, size=st.st_size,
                                  source_type="video_frame", source_video=str(p),
                                  error=f"{type(exc).__name__}: {exc}")
                cache.upsert(bad); cache.commit()
                log(f"  [{i}/{len(todo)}] {p.name}: FAILED to sample - {exc}")
                log_traceback(args.verbose)
                continue

            log(f"  [{i}/{len(todo)}] {p.name}: "
                f"{hhmmss(clip.duration) if clip.duration else '?'} -> {len(clip.frames)} frames "
                f"every {args.video_every:g}s")

            # Frames from an earlier version of the clip go, not only the ones at
            # the same times.
            cache.forget_video(str(p))
            kept = 0
            shots = [(jpg, PhotoResult(
                path=make_virtual_path(p, ts),
                rel_path=f"{rel}{VIRTUAL_SEP}{ts:.3f}",
                folder=folder,
                filename=f"{p.name} @ {hhmmss(ts)}",
                mtime=st.st_mtime,
                size=st.st_size,
                source_type="video_frame",
                source_video=str(p),
                timestamp_s=ts,
                # When this frame was actually shot: the clip's start plus
                # how far into it this one sits. None when the camera
                # recorded no date, which sorts to the bottom like any
                # other undated photograph.
                taken_at=frame_taken_at(clip.created, ts),
                # The clip's dimensions, because that is what an extracted
                # still will be. The proxy JPEG being scored is smaller.
                width=clip.size[0] if clip.size else None,
                height=clip.size[1] if clip.size else None,
            )) for ts, jpg in clip.frames]
            jobs = in_order(pool, [functools.partial(prepare_frame, jpg, res, out_dir, *pictures)
                                   for jpg, res in shots], ahead)
            for (_, res), job in zip(shots, jobs):
                try:
                    score_prepared(outcome(job), res, scorer)
                    kept += 1
                except Exception as exc:
                    res.error = f"{type(exc).__name__}: {exc}"
                    log_traceback(args.verbose)
                cache.upsert(res)
                count_one()

            with RUN.part(PART_SAVE_SCORES):
                cache.commit()
            log(f"      scored {kept}/{len(clip.frames)} frames")
            for _, jpg in clip.frames:
                with contextlib.suppress(OSError):
                    jpg.unlink()        # a library of clips would fill the drive
            continue

        # ---------------- still photograph ----------------------------------
        try:
            score_prepared(outcome(job), res, scorer)
        except TooSmall as exc:
            log(f"  [{i}/{len(todo)}] {p.name}: skipped, "
                f"{exc.size[0]}x{exc.size[1]} is under the {args.min_edge}px floor")
            cache.forget(str(p))
            cache.commit()
            continue
        except Exception as exc:
            res.error = f"{type(exc).__name__}: {exc}"
            log_traceback(args.verbose)

        cache.upsert(res)
        count_one()

        if i % 25 == 0 or i == len(todo):
            with RUN.part(PART_SAVE_SCORES):
                cache.commit()
            elapsed = time.time() - started
            rate = units_done / max(elapsed, 1e-6)
            eta = (len(todo) - i) / max(i / max(elapsed, 1e-6), 1e-6)
            log(f"  {i}/{len(todo)}  {rate:.1f} img/s  ETA {eta/60:.1f} min  "
                f"last: {p.name} -> {res.verdict or 'ERROR'}")

    cache.commit()


def still_path(out_dir: Path, video: str, mtime: float, ts: float, score: float,
               fmt: str) -> Path:
    """Where a still from a clip goes."""
    # Cameras reuse names - every card has an MVI_0001 - so the folder also
    # says which clip, and which version of it, the still came from.
    which = hashlib.sha256(f"{video}|{mtime:.0f}".encode()).hexdigest()[:6]
    stem = Path(video).stem
    return (out_dir / "extracted_stills" / f"{stem}-{which}"
            / f"{stem}_{ts:08.2f}s_{score:.0f}.{fmt}")


def run_extraction(cache: Cache, out_dir: Path, fmt: str = VIDEO_EXTRACT_FORMAT) -> int:
    """
    Re-extract the surviving high-scoring video frames from their source clips at
    full native resolution, as real still files you can actually work with.

    Runs after dedup, so a locked-off tripod shot contributes its single best
    frame rather than forty copies of the same composition.
    """
    candidates = cache.extraction_candidates()
    if not candidates:
        return 0

    dest_root = out_dir / "extracted_stills"
    per_video: dict[str, int] = {}
    written = 0
    skipped_cap = 0

    for row in candidates:
        video = row["source_video"]
        n = per_video.get(video, 0)
        if n >= VIDEO_EXTRACT_MAX_PER_VIDEO:
            skipped_cap += 1
            continue

        ts = row["timestamp_s"] or 0.0
        vpath = Path(video)
        dest = still_path(out_dir, video, row["mtime"], ts, row["composite"], fmt)

        if dest.exists() and dest.stat().st_size > 0:
            cache.set_extracted(row["path"], str(dest))
            per_video[video] = n + 1
            continue

        if extract_still(vpath, ts, dest):
            cache.set_extracted(row["path"], str(dest))
            per_video[video] = n + 1
            written += 1
        else:
            log(f"  could not extract {vpath.name} @ {hhmmss(ts)}")

    cache.commit()
    log(f"Extracted {written} full-resolution stills to {dest_root}")
    if skipped_cap:
        log(f"  ({skipped_cap} further frames scored high enough but hit the "
            f"per-clip cap of {VIDEO_EXTRACT_MAX_PER_VIDEO}; raise "
            f"VIDEO_EXTRACT_MAX_PER_VIDEO to keep more)")
    return written


def near_duplicate_groups(rows: list[tuple[str, int, float]]) -> list[list[tuple[str, float]]]:
    """
    (path, hash, score) rows as chains of look-alikes, best score first.

    Chained: A like B and B like C puts A with C, however little they have in
    common. split_chain() sorts out which of them really belong together.
    """
    # Banded LSH so we don't do N^2 comparisons on 3500+ images.
    #
    # Split each 64-bit hash into BANDS equal slices. If two hashes differ by at
    # most T bits, then at most T bands can contain a differing bit, so with
    # BANDS > T at least one band must match exactly. Indexing on exact band
    # equality therefore cannot miss a true pair (pigeonhole principle) - which
    # a single high-bits bucket very much can.
    BANDS = max(PHASH_HAMMING_THRESHOLD + 3, 8)
    band_bits = 64 // BANDS
    band_mask = (1 << band_bits) - 1

    buckets: dict[tuple[int, int], list[tuple[str, int, float]]] = {}
    for path, ph, comp in rows:
        for b in range(BANDS):
            key = (b, (ph >> (b * band_bits)) & band_mask)
            buckets.setdefault(key, []).append((path, ph, comp))

    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    compared: set[tuple[str, str]] = set()
    for bucket in buckets.values():
        if len(bucket) > 400:
            # Pathological bucket (e.g. thousands of near-black frames). Comparing
            # it fully would be quadratic; say so rather than silently skipping.
            log(f"  note: skipping an oversized similarity bucket of {len(bucket)} "
                f"images - some near-duplicates there may not be grouped")
            continue
        for i in range(len(bucket)):
            for j in range(i + 1, len(bucket)):
                pa, pb = bucket[i][0], bucket[j][0]
                pair = (pa, pb) if pa < pb else (pb, pa)
                if pair in compared:
                    continue
                compared.add(pair)
                if hamming64(bucket[i][1], bucket[j][1]) <= PHASH_HAMMING_THRESHOLD:
                    parent.setdefault(pa, pa)
                    parent.setdefault(pb, pb)
                    union(pa, pb)

    found: dict[str, list[tuple[str, float]]] = {}
    score_by_path = {p: c for p, _, c in rows}
    for path in parent:
        found.setdefault(find(path), []).append((path, score_by_path.get(path, 0.0)))
    return [sorted(m, key=lambda x: x[1], reverse=True) for m in found.values()]


def capture_time(taken_at: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.strptime(taken_at or "", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def split_chain(chain: list[tuple[str, float]], hashes: dict[str, int],
                about: dict[str, tuple[str, Optional[datetime]]]) -> list[list[tuple[str, float]]]:
    """
    One chain of look-alikes as groups that each match their own best photograph.

    The hash sees only the broad pattern of light, so a sunset over one lake
    matches a sunset over another, and chains of them once joined 413
    photographs from a dozen shoots. So a photograph belongs with a better one
    only if it matches that one itself, and
      * they are from the same shoot (top-level folder), or
      * they are the same exposure filed twice, such as an edited copy: taken at
        the same second or, where a date is missing, with identical hashes.
    """
    def same(a: str, b: str) -> bool:
        apart = hamming64(hashes[a], hashes[b])
        (shoot_a, time_a), (shoot_b, time_b) = about[a], about[b]
        if shoot_a != shoot_b:
            if time_a and time_b:
                return time_a == time_b and apart <= PHASH_HAMMING_THRESHOLD
            return apart == 0
        return apart <= PHASH_HAMMING_THRESHOLD or bool(
            apart <= PHASH_HAMMING_BURST and time_a and time_b
            and abs((time_a - time_b).total_seconds()) <= NEAR_DUP_MINUTES * 60)

    groups: list[list[tuple[str, float]]] = []
    for member in chain:                        # best first
        for g in groups:
            if same(member[0], g[0][0]):
                g.append(member)
                break
        else:
            groups.append([member])
    return groups


def run_dedup(cache: Cache, root: Optional[Path] = None,
              min_edge: int = MIN_IMAGE_EDGE) -> int:
    """
    Group near-identical frames and keep only the highest-scoring one as the
    representative. Duplicates stay in the database (flagged) so nothing is
    hidden from you permanently - they're just filtered out of the main report.

    Worked out afresh each time, and, given the library, from the photographs a
    report can show: one that has been deleted or hidden must not go on standing
    for the ones still there.
    """
    cache.clear_dups()
    rows = cache.hashes_for_dedup()
    if root is not None:
        here = {r["path"] for r in filter_hidden(cache.all_rows(), root, min_edge, quiet=True)}
        rows = [r for r in rows if r[0] in here]
    log(f"Deduplicating {len(rows)} scored images (hamming <= {PHASH_HAMMING_THRESHOLD})")

    hashes = {p: h for p, h, _ in rows}
    about = {r["path"]: (top_folder(r["folder"]), capture_time(r["taken_at"]))
             for r in cache.all_rows()}
    groups = [g for chain in near_duplicate_groups(rows)
              for g in split_chain(chain, hashes, about)]
    dup_count = 0
    for members in groups:
        if len(members) < 2:
            continue
        keeper = members[0][0]
        for path, _ in members[1:]:
            cache.set_dup(path, keeper)
            dup_count += 1
    cache.commit()
    log(f"Flagged {dup_count} near-duplicate frames")
    return dup_count


# ---------------------------------------------------------------------------
# STAGE 7 - Reports
# ---------------------------------------------------------------------------

def _to_url_path(p: str) -> str:
    """
    Normalize a filesystem path into the path portion of a file:/// URL.

    Done with plain string ops rather than pathlib on purpose: the report may be
    generated on one OS and the paths may use the other's separator, and
    PurePath silently picks the wrong flavor when they disagree.
    """
    s = p.replace("\\", "/").lstrip("/")
    # Percent itself goes first, or the encodings added below would be encoded
    # a second time on the next pass.
    s = s.replace("%", "%25")
    # Then the characters that break an href, and the ones that would end the
    # attribute or the tag it sits in. A folder name is not something the
    # photographer typed: it arrives on a disk, and on Linux and macOS it may
    # legally contain quotes and angle brackets. The caller escapes this for
    # HTML as well - this is the first of the two, not the only one.
    for ch, enc in ((" ", "%20"), ("#", "%23"), ("?", "%3F"), ('"', "%22"),
                    ("'", "%27"), ("<", "%3C"), (">", "%3E"), ("`", "%60")):
        s = s.replace(ch, enc)
    return s


def win_folder_url(path: str) -> str:
    """file:/// URL for the containing folder - opens it in Explorer."""
    s = path.replace("\\", "/")
    parent = s.rsplit("/", 1)[0] if "/" in s else s
    return "file:///" + _to_url_path(parent)


def write_csv(rows, dest: Path, tags: Optional[dict] = None) -> None:
    cols = ["verdict", "composite", "folder", "filename", "taken_at", "note", "source_type",
            "width", "height",
            "timestamp_s", "extracted_path", "subject_tier", "subject_label",
            "laion_raw", "musiq_raw", "sharpness", "edge_width",
            "edge_uneven", "exposure_s", "focal_35mm", "dup_of", "path",
            "source_video", "error"]
    tags = tags or {}

    def cell(row, col):
        """A cell a spreadsheet will show rather than run: names can start with '='."""
        v = row[col]
        return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v

    with open(dest, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(cols + ["megapixels", "taken_date", "taken_time", "tags"])
        for r in rows:
            real = split_virtual_path(r["path"])[0]
            wpx, hpx = r["width"], r["height"]
            w.writerow([cell(r, c) for c in cols]
                       + [f"{(wpx * hpx) / 1e6:.1f}" if wpx and hpx else "",
                          pretty_date(r["taken_at"]),
                          pretty_time(r["taken_at"]),
                          "; ".join(tags.get(r["path"], tags.get(real, [])))])


# Raw string: the embedded JavaScript contains regexes like /\s+/g, and in a
# normal string Python reads \s as an invalid escape (a SyntaxWarning today,
# a SyntaxError in a future version).
HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<!-- Without this a phone lays the page out at 980px and then shrinks it, so
     the grid never reflows and every control is too small to hit. -->
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Photo Scout - __TITLE__</title>
<style>
 :root { color-scheme: dark; }
 body { background:#111; color:#e8e8e8; font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif; margin:0; }
 header { position:sticky; top:0; background:#181818; border-bottom:1px solid #333; padding:14px 20px; z-index:10; }
 h1 { margin:0 0 8px; font-size:18px; font-weight:600; }
 .stats { color:#9a9a9a; font-size:13px; margin-bottom:10px; }
 .stats b { color:#e8e8e8; }
 .controls { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
 /* The label is the target - clicking it toggles the box - so it is the
    label that has to be 24px tall, not the 13px box inside it. */
 .controls label { display:inline-flex; align-items:center; gap:6px;
   min-height:24px; }
 /* font-family:inherit because form controls do not inherit a font by
    default - they fall back to the browser's own, Arial on most systems,
    which sits visibly apart from the Segoe UI around it. */
 button, select, input { background:#242424; color:#e8e8e8; border:1px solid #3a3a3a;
   border-radius:6px; padding:6px 11px; font-size:13px; font-family:inherit;
   cursor:pointer; }
 button.on { background:#2f6f4f; border-color:#3f8f68; }
 :root { --colw: 300px; }
 #grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(var(--colw),1fr)); gap:14px; padding:18px; }
 /* On a phone the gutter, not the column width, is what keeps a third column
    off the screen: three 115px columns need 361px at 8px, 373px at 14px. */
 @media (max-width:600px) { #grid { gap:8px; padding:10px; } }
 /* Thumbnail size. Ctrl+scroll zooms the whole page; these reflow the grid,
    and give a touchscreen a way to do it at all. */
 #zoom { display:inline-flex; gap:4px; }
 #zoom button { min-width:34px; padding:6px 9px; font-size:15px; line-height:1; }
 /* Dimmer than an enabled button, but still readable: at .35 the label was
    2.8:1 and read as missing rather than unavailable. */
 #zoom button[disabled] { opacity:.55; cursor:default; }
 .card { background:#1b1b1b; border:1px solid #2c2c2c; border-radius:10px; overflow:hidden;
   display:flex; flex-direction:column; }
 .card img { width:100%; aspect-ratio:3/2; object-fit:cover; background:#000; display:block; }
 .body { padding:10px 12px 12px; }
 .top { display:flex; justify-content:space-between; align-items:baseline; gap:8px; margin-bottom:5px; }
 .name { font-weight:600; font-size:13px; word-break:break-all; }
 .score { font-variant-numeric:tabular-nums; font-weight:700; }
 .badge { display:inline-block; font-size:10px; letter-spacing:.06em; padding:2px 7px;
   border-radius:99px; font-weight:700; }
 .TOP-PICK { background:#1e5f3f; color:#8ff0bd; }
 .STRONG   { background:#1f4a63; color:#9fd8f5; }
 .MAYBE    { background:#5a4a1c; color:#f0d79a; }
 .LOW      { background:#3a3a3a; color:#a5a5a5; }
 .VIDEO    { background:#4a2a5c; color:#dcb0f5; margin-right:5px; }
 .note { color:#b6b6b6; font-size:12.5px; margin:6px 0 8px; }
 /* A named fault is the one part of the line that is not on every card, so it
    is colored to be scannable rather than read. */
 .note .flag { color:#d9a441; }
 /* Two muted lines, split by how long each field can get. The folder is
    unbounded free text, so it takes a line to itself and truncates. The facts
    below it wrap rather than clip, so none of them can be cut off. */
 .folder { color:#7fc4ff; font-size:11.5px; margin-bottom:2px;
   white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
   /* A button, since it opens the folder in the page. As wide as its text and
      no wider, so the empty end of the line is not a link. */
   display:block; max-width:100%; min-height:24px; padding:0; border:0;
   background:none; text-align:left; }
 .folder:hover { text-decoration:underline; }
 /* tabular-nums lines the figures up down a column of cards. */
 .specs { color:#858585; font-size:11px; margin-bottom:6px; line-height:1.45;
   font-variant-numeric:tabular-nums; }
 /* Each fact is atomic - a break may fall between them, never inside one. */
 .specs span { white-space:nowrap; }
 .card .folder:empty, .card .specs:empty { display:none; }
 .links a { color:#7fc4ff; text-decoration:none; font-size:12px; margin-right:12px;
   display:inline-block; padding:5px 0; min-height:14px; }
 .links a:hover { text-decoration:underline; }

 /* ---- tags ---------------------------------------------------------------
    Color comes from a hash of the tag text, so a tag looks the same on every
    card and in the search box, and stays the same between sessions. */
 .tagwrap { margin:8px 0 2px; padding-top:8px; border-top:1px solid #2a2a2a; }
 .taglist { display:flex; flex-wrap:wrap; gap:5px; align-items:center; }
 .tag { display:inline-flex; align-items:center; gap:5px; font-size:11.5px;
   line-height:1; padding:4px 7px; border-radius:99px; white-space:nowrap;
   background:var(--tagbg); color:var(--tagfg); border:1px solid var(--tagbd); }
 .tag button { all:unset; cursor:pointer; font-size:13px; line-height:1;
   opacity:.65; padding:0 1px; }
 .tag button:hover { opacity:1; }
 /* min-height, here and on #q and the checkbox label: a pointer target has
    to be 24px in both directions (WCAG 2.5.8). Each of these sits inside a
    taller container already, so nothing on the page moves. */
 .taginput { flex:1; min-width:96px; background:#141414; border:1px dashed #3a3a3a;
   color:#e8e8e8; border-radius:6px; padding:4px 7px; font-size:11.5px;
   min-height:24px; }
 .taginput:focus { border-color:#5a5a5a; border-style:solid; }
 /* A placeholder is text too: #6a6a6a was 3.4:1 on the field. The muted gray
    used elsewhere on the page clears 4.5:1 on every field background. */
 input::placeholder { color:#9a9a9a; opacity:1; }

 /* ---- tag search box ---------------------------------------------------- */
 #searchbox { position:relative; flex:1; min-width:260px; display:flex;
   flex-wrap:wrap; gap:5px; align-items:center; background:#242424;
   border:1px solid #3a3a3a; border-radius:6px; padding:4px 6px; }
 #searchbox.focus { border-color:#5a7f9a; }
 #chips { display:contents; }
 #q { flex:1; min-width:120px; background:transparent; border:none; padding:3px 2px;
   color:#e8e8e8; font-size:13px; min-height:24px; }

 #tagmenu { position:absolute; top:calc(100% + 4px); left:0; right:0; z-index:30;
   background:#1d1d1d; border:1px solid #3a3a3a; border-radius:8px;
   max-height:260px; overflow:auto; display:none;
   box-shadow:0 10px 30px rgba(0,0,0,.6); }
 #tagmenu.open { display:block; }
 #tagmenu div { padding:7px 10px; cursor:pointer; font-size:13px;
   display:flex; align-items:center; gap:8px; }
 #tagmenu div.sel, #tagmenu div:hover { background:#2c2c2c; }
 #tagmenu .count { margin-left:auto; color:#8a8a8a; font-size:11.5px; }
 #tagmenu .delall { background:none; border:1px solid #4a3a3a; color:#c98a8a;
   border-radius:6px; font-size:11px; line-height:1; padding:4px 7px; cursor:pointer;
   margin-left:6px; flex:0 0 auto; }
 #tagmenu .delall:hover { background:#3a2626; border-color:#7a4a4a; color:#f0b4b4; }
 #tagmenu .none { color:#8a8a8a; cursor:default; }
 #tagmenu .none:hover { background:transparent; }
 .dup { opacity:.45; }
 .links .hide { display:inline-flex; align-items:center; gap:5px; min-height:24px;
   vertical-align:middle;
   color:#b6b6b6; font-size:12px; cursor:pointer; }
 .links .hidebox { margin:0; }
 /* A hidden photograph, while the Hidden button is on. */
 .card.hid { border-color:#7a4a4a; }
 .card.hid .shot { opacity:.45; }
 /* With only the hidden ones showing every card is one, so nothing needs marking,
    and near-duplicates are all listed whatever the checkbox says. */
 .only-hidden .card { opacity:1; border-color:#2c2c2c; }
 .only-hidden .card .shot { opacity:1; }
 .only-hidden .card .name::before { display:none !important; }
 .only-hidden #duplabel { display:none !important; }
 .card.hid .name::before { content:"HIDDEN"; display:inline-block; font-size:10px;
   letter-spacing:.06em; font-weight:700; padding:1px 7px; margin-right:6px;
   border-radius:99px; background:#5c2a2a; color:#f5b8b8; }
 .hidden { display:none !important; }
 footer { padding:24px; color:#858585; font-size:12px; text-align:center; }
 footer a { color:#9a9a9a; text-decoration:none; border-bottom:1px solid #3a3a3a; }
 footer a:hover { color:#e8e8e8; border-bottom-color:#6a6a6a; }
 #toast { position:fixed; left:50%; bottom:26px; transform:translateX(-50%);
   background:#252525; border:1px solid #3d3d3d; color:#eee; padding:10px 16px;
   border-radius:8px; font-size:13px; opacity:0; pointer-events:none;
   transition:opacity .18s; max-width:78vw; z-index:120; }
 #toast.show { opacity:1; }
 /* The bar itself stays click-through so it never swallows a click meant for
    the page beneath it; only an action button inside it is clickable. */
 #toast button { pointer-events:auto; }
 .card img { cursor:zoom-in; }
 /* The thumbnail is a button so a photograph can be opened from the keyboard;
    stripped back to nothing, so the card looks as it always did. */
 .shot { display:block; width:100%; padding:0; border:0; background:none;
         cursor:zoom-in; font:inherit; color:inherit; }
 /* Where the keyboard is - a light ring with a dark halo, so it shows on the
    page and on top of a photograph alike. */
 :focus-visible { outline:2px solid #f2f6fb; outline-offset:2px;
                  box-shadow:0 0 0 4px rgba(0,0,0,.7); }
 /* The header is pinned, so a card tabbed to would otherwise be scrolled
    underneath it (WCAG 2.4.11). */
 .card, .fold { scroll-margin-top:150px; }

 /* ---- lightbox ---- */
 #lb { position:fixed; inset:0; background:#0b0b0b; display:none;
   flex-direction:column; z-index:100; }
 #lb.open { display:flex; }
 #lb-bar { display:flex; align-items:center; gap:12px; padding:10px 16px;
   background:#141414; border-bottom:1px solid #2a2a2a; flex:0 0 auto; }
 #lb-bar .grow { flex:1; min-width:0; }
 #lb-name { font-weight:600; font-size:14px; white-space:nowrap; overflow:hidden;
   text-overflow:ellipsis; }
 #lb-sub { color:#9a9a9a; font-size:12px; white-space:nowrap; overflow:hidden;
   text-overflow:ellipsis; }
 /* Outside .grow and flex:none, so a long folder name in #lb-sub cannot
    squeeze the resolution out of the bar. */
 #lb-dims { flex:none; color:#8a8a8a; font-size:12px; white-space:nowrap;
   font-variant-numeric:tabular-nums; }
 #lb-bar button, #lb-bar a { background:#242424; color:#e8e8e8; border:1px solid #3a3a3a;
   border-radius:6px; padding:6px 11px; font-size:13px; cursor:pointer;
   text-decoration:none; white-space:nowrap; }
 #lb-bar button:hover, #lb-bar a:hover { background:#2f2f2f; }
 /* Wide enough for "30s", so stepping the speed does not shuffle the bar. */
 #lb-speed { min-width:46px; font-variant-numeric:tabular-nums; }
 #lb-stage { flex:1; position:relative; overflow:auto; display:flex;
   align-items:center; justify-content:center; background:#0b0b0b; }
 #lb-img { display:block; max-width:100%; max-height:100%; object-fit:contain;
   cursor:zoom-in; }
 #lb-stage.actual { display:block; }
 #lb-stage.actual #lb-img { max-width:none; max-height:none; cursor:zoom-out; }
 #lb-note { padding:10px 16px; background:#141414; border-top:1px solid #2a2a2a;
   color:#c0c0c0; font-size:13px; flex:0 0 auto; }
 /* Buttons rather than divs, so the arrows are reachable from the keyboard
    as well as the mouse. font-family:inherit keeps them looking as they did. */
 .lb-nav { position:absolute; top:50%; transform:translateY(-50%);
   background:rgba(20,20,20,.72); border:1px solid #3a3a3a; color:#eee;
   font-family:inherit; font-size:26px; line-height:1; padding:14px 18px;
   border-radius:10px; cursor:pointer; user-select:none; z-index:2; }
 .lb-nav:hover { background:rgba(45,45,45,.92); }
 /* The outgoing photograph, held on top of the new one for the length of a
    cross-fade. Absolutely positioned, so it keeps its own shape on the way out
    rather than being resized to the shape of the one arriving. */
 #lb-fade { position:absolute; inset:0; margin:auto; max-width:100%;
   max-height:100%; object-fit:contain; z-index:1; opacity:0;
   pointer-events:none; transition:opacity .45s; }
 /* While a slideshow runs, everything but the photograph gets out of the way
    after a few still seconds, and returns on the first movement, tap or key.
    Focus keeps it up: the keyboard must never land on something invisible. */
 #lb-bar, .lb-nav, #lb-note { transition:opacity .35s; }
 #lb.idle { cursor:none; }
 #lb.idle #lb-bar, #lb.idle .lb-nav, #lb.idle #lb-note { opacity:0; pointer-events:none; }
 #lb.idle:has(:focus-visible) #lb-bar, #lb.idle:has(:focus-visible) .lb-nav,
 #lb.idle:has(:focus-visible) #lb-note { opacity:1; pointer-events:auto; }
 @media (prefers-reduced-motion:reduce) { #lb-fade { transition:none; } }
 #lb-prev { left:14px; } #lb-next { right:14px; }
 #lb-missing { color:#f0b0b0; font-size:14px; padding:40px; text-align:center;
   display:none; }
 #lb.no-image #lb-img { display:none; }
 #lb.no-image #lb-missing { display:block; }

 /* ==== the folder index ====================================================
    The same index the published gallery opens on. Tiles are shaped like
    folders: a tab up on the left, then the body, with the covers inset so a
    margin of the folder's own card shows around them. */
 #views, #shows { display:inline-flex; }
 #views button, #shows button { border-radius:0; margin:0; }
 #views button:first-child, #shows button:first-child { border-radius:6px 0 0 6px; }
 /* The two share an edge by overlapping it rather than dropping one border, so
    whichever is active can sit on top and show its outline all the way round. */
 #views button + button, #shows button + button { margin-left:-1px; }
 #views button:last-child, #shows button:last-child { border-radius:0 6px 6px 0; }
 /* Manila when active, matching the folder tiles, so the view switch reads as
    a different kind of control from the rating filters' green beside it. */
 #views button.on { position:relative; z-index:1; background:#54452a;
   border-color:#b09468; color:#f5e9d0; }
 /* Which photographs, rather than how they are laid out: two switches, each on
    or off by itself, so they are a color of their own. */
 #shows button.on { position:relative; z-index:1; background:#23435c;
   border-color:#5a8fb5; color:#dcedf9; }
 /* The folder picker says nothing in the folder view: on the index the tiles
    ARE the folders, and inside one you are already in a folder. It comes back
    in All photos, which is the only place it can narrow anything, and your
    choice there is remembered while you are away. */
 body.view-folders #folder { display:none; }

 #folders { display:none; gap:14px; padding:18px; --tab:13px;
   --fold-line:__FOLDLINE__; --fold-line-hover:__FOLDLINEHOVER__;
   /* The tab hangs above each tile, so the rows need that much more between
      them or one row's tab overlaps the tile above it. */
   row-gap:calc(14px + var(--tab));
   grid-template-columns:repeat(auto-fill,minmax(min(100%,var(--colw)),1fr)); }
 body.view-folders #folders { display:grid; }
 body.view-folders #grid { display:none; }
 /* Inside a folder the index goes away and the ordinary grid comes back. */
 body.view-folders.folder-open #folders { display:none; }
 body.view-folders.folder-open #grid { display:grid; }

 /* flex-column rather than block: a button centers its contents vertically by
    default, which leaves a gap above the mosaic on any tile shorter than its
    row and stops the covers lining up across the grid. */
 .fold { background:#1b1b1b; border:1px solid var(--fold-line);
   border-radius:0 10px 10px 10px; cursor:pointer; text-align:left;
   padding:0; color:inherit; font:inherit; width:100%; position:relative;
   margin-top:var(--tab); display:flex; flex-direction:column;
   align-items:stretch; }
 /* The tab ends exactly where the body's top edge does, covering that edge
    so the two read as one piece of card. border-box, so the height means the
    same thing whatever box-sizing rule a page applies to everything: any
    taller and the tab's side lines run on into the body. */
 .fold::before { content:''; position:absolute; left:-1px;
   top:calc(-1px - var(--tab)); width:46%; max-width:150px;
   box-sizing:border-box; height:calc(var(--tab) + 1px); background:#1b1b1b;
   border:1px solid var(--fold-line); border-bottom:none;
   border-radius:8px 8px 0 0;
   /* One more pixel of card below the tab, inset from its side lines. At a
      zoom that is not a whole number the tab's edge rounds to a pixel boundary
      and can stop a fraction short of covering the line beneath it; this
      covers that fraction without lengthening the tab's own sides. */
   box-shadow:0 2px 0 -1px #1b1b1b; }
 /* The overflow has to live here rather than on the tile: on the tile it
    would clip the tab away. */
 .fold > .mosaic { margin:6px 6px 0; border-radius:5px; overflow:hidden; }
 /* Only the edge catches the light. Lifting the whole card would make the tile
    flash, which is a lot of movement for a hover. */
 .fold:hover, .fold:hover::before { border-color:var(--fold-line-hover); }
 .fold:focus-visible { outline:2px solid #3f8f68; outline-offset:2px; }

 /* Four thumbnails on the same 3:2 footprint a single card image uses.

    minmax(0,1fr) rather than 1fr on every track, and min-width/min-height:0 on
    the images. A plain 1fr is minmax(auto,1fr), and that auto floor is the
    image's own min-content size - so one portrait photograph stretches its row
    to the full height of the photograph, the aspect-ratio is overruled, and
    the tile grows to several times the height of its neighbors. Zeroing the
    floor is what lets object-fit:cover crop instead. */
 .mosaic { display:grid; gap:2px; aspect-ratio:3/2; overflow:hidden;
   background:#1b1b1b;
   grid-template-columns:minmax(0,1fr) minmax(0,1fr);
   grid-template-rows:minmax(0,1fr) minmax(0,1fr); }
 .mosaic img { width:100%; height:100%; min-width:0; min-height:0;
   object-fit:cover; display:block; background:#1b1b1b; }
 /* One fills the tile, two stack as full-width bands, three put the odd one
    along the bottom. No cell is ever taller than it is wide, whatever shape
    the photographs are. */
 .mosaic.n1 img { grid-column:1/3; grid-row:1/3; }
 .mosaic.n2 img { grid-column:1/3; }
 .mosaic.n3 img:nth-child(3) { grid-column:1/3; }
 /* Two lines, then an ellipsis. Folder names run long and a tile that grew to
    fit one would drag its whole row with it; the full name is on the title. */
 .foldname { font-weight:600; font-size:13px; padding:9px 11px 0;
   overflow-wrap:anywhere; display:-webkit-box; -webkit-line-clamp:2;
   line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
 /* margin-top:auto pins the count to the bottom, so the counts across a row
    sit on one line however the names above them wrapped. */
 .foldmeta { color:#9a9a9a; font-size:11.5px; padding:3px 11px 11px;
   margin-top:auto; display:flex; align-items:baseline; gap:8px; }

 /* Inside a gallery, a card whose folder is just the gallery's own name has
    nothing to add by repeating it. A card from a merged subfolder keeps its
    label, because there the folder still says something. */
 body.view-folders.folder-open .card[data-samefolder="1"] .folder { display:none; }

 /* The header that replaces the index once a folder is open. */
 #crumb { display:none; align-items:center; gap:10px; padding:14px 20px 0; }
 body.view-folders.folder-open #crumb { display:flex; }
 #crumb h2 { margin:0; font-size:15px; font-weight:600; overflow-wrap:anywhere; }
 #crumb #back { flex:none; }
 #crumbn { color:#9a9a9a; font-size:12.5px; margin-left:auto; flex:none; }
 /* Shown instead of the tiles when a search matches nothing anywhere. */
 #empty { display:none; color:#9a9a9a; padding:26px 20px; text-align:center; }
 @media (max-width:600px) { #folders { gap:8px; padding:10px;
   row-gap:calc(8px + var(--tab)); } }

 /* Last in the sheet on purpose: a media query carries no extra specificity,
    so any of these declared later would win.
    iOS Safari zooms the whole page when a text field smaller than 16px takes
    focus, and there is no way to opt out without disabling pinch for everyone.
    Touch pointers only, so the desktop bar stays compact. */
 @media (pointer:coarse) {
   input, select, #q, .taginput, .controls select { font-size:16px; }
 }
 /* A phone in portrait. The header is pinned over the photographs, so every
    row it wraps onto is a row of photographs lost for as long as you scroll.
    Buttons stay 13px - only text fields make iOS zoom, so only they need 16px
    - and keep a comfortable height for a thumb; the saving comes from the
    padding around them and from fewer rows. The title and the stats scroll
    away on their own: see pinControlsOnly in the script. */
 @media (max-width:600px) {
   header { padding:8px 10px; }
   h1 { font-size:15px; margin:0 0 2px; }
   .stats { font-size:11.5px; margin-bottom:8px; }
   .controls { gap:6px; }
   .controls button { padding:5px 8px; font-size:12.5px; }
   .controls select { padding:4px 8px; }
   #zoom button { min-width:30px; padding:5px 8px; font-size:14px; }
   /* A 40% basis gives the search box a row of its own, shared with Save tags
      and Load tags, rather than letting it squeeze in after something else. */
   #searchbox { flex:1 1 40%; min-width:0; padding:2px 7px; }
   #q { min-width:0; }
   #folder { margin-left:0 !important; }
   /* Rows, in order: the rating bands; the view switch with the
      near-duplicates box and the zoom beside it; the folder picker (All photos
      only); sort and Photos/video; search; Save and Load tags. */
   #views, #shows, .controls label, #zoom { order:1; }
   #folder { order:2; }
   /* Visible and Hidden take the near-duplicates box's place on that row, and
      it moves down beside the folder picker, so no row is added there. */
   .has-hidden #duplabel { order:2; }
   .has-hidden #folder { flex:1 1 50%; min-width:0; }
   /* No picker in the folder view: the box takes the row, or sort and
      Photos/video would be split up to fill it. */
   .has-hidden.view-folders #duplabel { flex-basis:100%; }
   #sort, #kind { order:3; }
   #searchbox, #savetags, #loadtags { order:4; }
   /* Sort and Photos/video share a row, each taking half. A long choice is
      cut short rather than pushing the other onto a row of its own. */
   #sort, #kind { flex:1 1 40%; min-width:0; }
   .controls label { font-size:12px; }
 }
</style>
<header>
  <h1>Photo Scout &mdash; __HEADING__</h1>
  <div class="stats">__STATS__ &middot; <b id="shown" role="status" aria-live="polite"></b></div>
  <div class="controls">
    <button data-f="all" class="on">All</button>
    <button data-f="TOP PICK">Top picks</button>
    <button data-f="STRONG">Strong</button>__MORE_BANDS__
    <span id="views">
      <button type="button" data-view="folders">Folders</button>
      <button type="button" data-view="all">All photos</button>
    </span>
__SHOWS__    <select id="folder" aria-label="Folder" style="margin-left:10px;max-width:340px">__FOLDER_OPTIONS__</select>
    <select id="sort" title="Sort order" aria-label="Sort order">
      <option value="score-desc">Score, highest first</option>
      <option value="score-asc">Score, lowest first</option>
      <option value="date-desc">Date, newest first</option>
      <option value="date-asc">Date, oldest first</option>
      <option value="folder-asc">Folder A-Z</option>
      <option value="folder-desc">Folder Z-A</option>
      <option value="name-asc">File name A-Z</option>
      <option value="name-desc">File name Z-A</option>
    </select>
    <select id="kind" aria-label="Photos or video frames">
      <option value="all">Photos + video frames</option>
      <option value="photo">Photos only</option>
      <option value="video">Video frames only</option>
    </select>
    <label id="duplabel"><input type="checkbox" id="dups"> show near-duplicates</label>
    <span id="zoom">
      <button id="smaller" type="button" aria-label="Smaller thumbnails"
              title="Smaller thumbnails, more per row">&minus;</button>
      <button id="bigger" type="button" aria-label="Larger thumbnails"
              title="Larger thumbnails, fewer per row">+</button>
    </span>
    <div id="searchbox">
      <span id="chips"></span>
      <input type="search" id="q" autocomplete="off" aria-label="Filter photographs"
             placeholder="filter by folder, filename or tag">
      <div id="tagmenu"></div>
    </div>
    <button id="savetags" title="Download a copy of your tags__AND_HIDES__">
      Save tags</button>
    <button id="loadtags" title="Load tags from a file you saved">Load tags</button>
  </div>
</header>
<div id="toast" role="status" aria-live="polite"></div>

<div id="lb" role="dialog" aria-modal="true" tabindex="-1"
     aria-label="Photograph">
  <div id="lb-bar">
    <button id="lb-close" type="button" title="Esc" aria-label="Close">&times;</button>
    <span id="lb-count" style="color:#8a8a8a;font-size:12px"></span>
    <span class="grow">
      <div id="lb-name"></div>
      <div id="lb-sub"></div>
    </span>
    <span id="lb-dims"></span>
    <button id="lb-zoom" title="Toggle 1:1 (Z)">1:1</button>
    <button id="lb-full" title="Full screen (F)">Full screen</button>
    <button id="lb-play" type="button" aria-pressed="false" aria-label="Play slideshow"
            title="Play slideshow (P)">&#9654; Play</button>
    <button id="lb-speed" type="button" aria-label="Slideshow speed: 8 seconds per photo"
            title="Seconds per photo - press to change">8s</button>
    <a id="lb-folder" href="#">open folder</a>
    <button id="lb-copy" title="Copy the full path">copy path</button>
  </div>
  <div id="lb-stage">
    <button id="lb-prev" class="lb-nav" type="button" aria-label="Previous">&#8249;</button>
    <img id="lb-img" alt="">
    <div id="lb-missing">
      No preview was generated for this image.<br>
      Re-run without <code>--no-previews</code> to create one.
    </div>
    <button id="lb-next" class="lb-nav" type="button" aria-label="Next">&#8250;</button>
  </div>
  <div id="lb-note"></div>
</div>
<main>
<div id="crumb">
  <button id="back" type="button">&lsaquo; All folders</button>
  <h2></h2><span id="crumbn"></span>
</div>
<div id="folders"></div>
<div id="empty">Nothing matches. Clear the search or pick another band.</div>
<!-- Every card, written by Python exactly as it always was, but parked in a
     template rather than in the grid. A template's contents are parsed and
     nothing more: no styles are resolved and no layout is done for them, which
     is where the time went on a large report. Opening a folder moves that
     folder's cards out of here and into the grid, where they become real. -->
<template id="cardsrc">
__CARDS__
</template>
<div id="grid"></div>
</main>
<footer>Generated by <a href="__PROJECT_URL__" target="_blank" rel="noopener">Photo Scout</a> &middot; scores are model estimates, not verdicts &mdash; trust your eye.&trade;</footer>
<script>
 const grid = document.getElementById('grid');
 const qEl = document.getElementById('q');

 // ==== the pinned header on a phone ========================================
 // The whole header is sticky so the controls stay reachable a thousand
 // photographs down. On a narrow screen the title and the stats paragraph above
 // them take several lines that nobody needs while scrolling, so the header is
 // pinned by a negative offset instead: it sticks with those lines already
 // scrolled out of view, and only the controls stay on screen. At the top of
 // the page everything is still there.
 (function pinControlsOnly() {
   const header = document.querySelector('header');
   const controls = header && header.querySelector('.controls');
   if (!controls || !window.matchMedia) return;
   const narrow = matchMedia('(max-width:600px)');
   function fit() {
     header.style.top = narrow.matches ? -(controls.offsetTop - 8) + 'px' : '';
   }
   fit();
   window.addEventListener('resize', fit);
   if (narrow.addEventListener) narrow.addEventListener('change', fit);
 })();

 // ==== the model ============================================================
 // Every card is written by Python and parked in a template. A template's
 // contents are parsed and nothing else - no styles resolved, no layout - so a
 // four-thousand-photograph report costs a fraction of what it did to open.
 // Opening a folder MOVES that folder's cards out of the template and into the
 // grid, where they become real.
 //
 // Which means nothing may ask the grid what the library contains. The fields
 // the filters, the tiles and the counter need are read off the template once,
 // here, into plain arrays; from then on every pass runs on those.
 const SRC = [...document.getElementById('cardsrc').content.children];
 const GROUPS = __GROUPS_JSON__;
 const N = SRC.length;
 const F_VERDICT = [], F_DUP = [], F_KIND = [], F_TOP = [], F_GROUP = [],
       F_SEARCH = [], F_DATE = [], F_SCORE = [], F_NAME = [], F_FOLDER = [],
       F_THUMB = [], F_KEY = [], F_DUPGROUP = [];
 SRC.forEach((c, i) => {
   const d = c.dataset;
   d.idx = i;
   F_VERDICT.push(d.verdict); F_DUP.push(d.dup); F_KIND.push(d.kind);
   F_TOP.push(d.foldertop); F_GROUP.push(+d.group); F_SEARCH.push(d.search);
   F_DATE.push(d.date || ''); F_SCORE.push(parseFloat(d.sortscore) || 0);
   F_NAME.push(d.name || ''); F_FOLDER.push(d.folder || '');
   F_THUMB.push(d.thumb || ''); F_KEY.push(d.tagkey);
   F_DUPGROUP.push(d.dupgroup || '');
 });
 // 1 where the photograph passes the current filters.
 const MATCH = new Uint8Array(N);
 // Which photographs are in which gallery, as indices. Indices rather than
 // elements: a folder is counted, covered and sorted long before anybody opens
 // it, and until they do it has no card in the page.
 const byGroup = GROUPS.map(() => []);
 F_GROUP.forEach((g, i) => byGroup[g].push(i));

 // Whether card i has been moved into the grid yet.
 const built = new Uint8Array(N);
 // The cards that currently exist, in the order the grid shows them.
 const liveCards = () => [...grid.children];

 // Which view, and which gallery is open - an index into GROUPS, or -1 for the
 // index itself. Remembered per report file, the same as the tags are.
 const VIEW_KEY = '__STORAGE_KEY___view';
 let view = '__VIEW__', openGroup = -1;
 try {
   const s = localStorage.getItem(VIEW_KEY);
   if (s === 'all' || s === 'folders') view = s;
 } catch (e) {}
 const inIndex = () => view === 'folders' && openGroup < 0;
 // One sort box serves both views and each keeps its own choice, so moving
 // between them never quietly reorders the other. The index opens on A-Z
 // because that is the order folders are meant to read in; a folder opens on
 // the best photographs first, the same as the flat grid.
 let indexSort = 'folder-asc', photoSort = 'score-desc';

 function ensureCards(list) {
   const frag = document.createDocumentFragment();
   const made = [];
   for (const i of list) {
     if (built[i]) continue;
     built[i] = 1;
     frag.appendChild(SRC[i]);        // moved, not copied
     made.push(SRC[i]);
   }
   if (!made.length) return made;
   grid.appendChild(frag);
   for (const c of made) { renderCardTags(c); wireTagInput(c); }
   return made;
 }

 // The cards the current view actually needs. The index needs none: it is
 // drawn from the arrays above, and opening a folder is what brings that
 // folder's photographs into the page.
 let ALLIDX = null;
 function ensureView() {
   let list = null;
   if (view === 'all') list = (ALLIDX ||= [...Array(N).keys()]);
   else if (openGroup >= 0) list = byGroup[openGroup];
   if (list && ensureCards(list).length) sortCards(photoSort);
 }

 // ==== thumbnail size =======================================================
 // Ctrl+scroll zooms the page, which magnifies one column rather than showing
 // more. These reflow the grid, and are the only way to do it on a touchscreen.
 (function zoom(){
   const STEPS = [100, 115, 140, 160, 200, 240, 300, 380, 480, 620];
   const smaller = document.getElementById('smaller');
   const bigger = document.getElementById('bigger');
   const KEY = 'psc-colw:' + location.pathname;
   // One 300px column fills a phone, which is not a contact sheet. A narrow
   // screen therefore starts two-up, and any saved choice still wins.
   let at = STEPS.indexOf(innerWidth < 600 ? 160 : 300);
   if (at < 0) at = STEPS.indexOf(300);
   try {
     const saved = STEPS.indexOf(parseInt(localStorage.getItem(KEY), 10));
     if (saved >= 0) at = saved;
   } catch (e) {}
   function apply(){
     document.documentElement.style.setProperty('--colw', STEPS[at] + 'px');
     smaller.disabled = at === 0;
     bigger.disabled = at === STEPS.length - 1;
     try { localStorage.setItem(KEY, STEPS[at]); } catch (e) {}
   }
   smaller.addEventListener('click', () => { if (at > 0) { at--; apply(); } });
   bigger.addEventListener('click', () => {
     if (at < STEPS.length - 1) { at++; apply(); } });
   apply();
 })();

 // ==== tags =================================================================
 // State is { "<card key>": ["Lake Photos", ...] }, kept in localStorage on every
 // edit, so tags survive a reload and a report rebuild. The browser can clear
 // that, so "Save tags" downloads a copy.
 const TAGS = {};
 const STORE_KEY = '__STORAGE_KEY__';
 const TAG_MAX = 40;

 try {
   const saved = localStorage.getItem(STORE_KEY);
   if (saved) {
     const parsed = JSON.parse(saved);
     if (parsed && typeof parsed === 'object') {
       // localStorage is the newer copy: the file only changes when exported.
       for (const k in parsed) if (Array.isArray(parsed[k])) TAGS[k] = parsed[k];
     }
   }
 } catch (e) { /* private mode or file:// storage disabled - stay in memory */ }

 // ==== hidden photographs ====================================================
 // The paths ticked to hide. Kept beside the tags, and saved in the same file.
 const HIDES = new Set();
 const HIDDEN_KEY = '__HIDDEN_KEY__', HIDES_AT = STORE_KEY + '_hidden';
 try { for (const k of JSON.parse(localStorage.getItem(HIDES_AT) || '[]')) HIDES.add(k); }
 catch (e) {}
 // A report made with --omit-hidden: no boxes, no Hidden button, and none of the
 // hidden photographs in the file. What this browser has ticked since is left
 // showing, because anybody else opening the file would see it.
 const OMIT = __OMIT__;
 // What tags.json hides, written into the page so that a report opened in
 // another browser, or the shortlist report, hides the same photographs. Applied
 // once for each change to that list, so a photograph unhidden here stays
 // unhidden until a new tags.json says otherwise. Those not in this report are
 // kept as well, or saving from it would bring them back.
 const FILE_HIDES = __FILE_HIDES__;
 // And what was unhidden on a Ghost page, let go of here once as well.
 const FILE_SHOWS = __FILE_SHOWS__;
 (function applyFileHides() {
   if (OMIT) return;
   const mark = JSON.stringify([FILE_HIDES, FILE_SHOWS]), at = STORE_KEY + '_filehides';
   let last = '[[],[]]';
   try { last = localStorage.getItem(at) || last; } catch (e) {}
   if (last === mark) return;
   const shown = new Set(JSON.parse(last)[1]);
   FILE_SHOWS.forEach(k => { if (!shown.has(k)) HIDES.delete(k); });
   FILE_HIDES.forEach(k => HIDES.add(k));
   try {
     localStorage.setItem(HIDES_AT, JSON.stringify([...HIDES]));
     localStorage.setItem(at, mark);
   } catch (e) {}
 })();

 let storageWorks = true, dirty = false;
 const saveBtn = document.getElementById('savetags');
 function markDirty() {
   dirty = true;
   if (saveBtn) saveBtn.textContent = 'Save tags *';
 }
 function persist() {
   // tagsFor() creates an empty array for any card it is asked about, which is
   // harmless in memory but would otherwise litter localStorage and a saved
   // tags.json with one empty entry per photograph in the library.
   for (const k of Object.keys(TAGS)) if (!TAGS[k] || !TAGS[k].length) delete TAGS[k];
   try {
     localStorage.setItem(STORE_KEY, JSON.stringify(TAGS));
     localStorage.setItem(HIDES_AT, JSON.stringify([...HIDES]));
   }
   catch (e) {
     if (storageWorks) {
       storageWorks = false;
       toast('This browser will not store tags - use "Save tags" before closing');
     }
   }
   markDirty();
 }
 window.addEventListener('beforeunload', e => {
   if (!dirty) return;
   e.preventDefault(); e.returnValue = '';
 });

 // Same rule as the Python side: letters, digits, space, underscore, hyphen.
 function cleanTag(raw) {
   // Order matters and must match sanitize_tag() in the Python side exactly:
   // whitespace collapses to a space first, so newlines and tabs separate words
   // instead of being deleted and welding them together.
   return (raw || '').replace(/\s+/g, ' ')
                     .replace(/[^A-Za-z0-9 _-]/g, '')
                     .replace(/\s+/g, ' ')
                     .replace(/^[\s\-_]+|[\s\-_]+$/g, '')
                     .slice(0, TAG_MAX)
                     .replace(/^[\s\-_]+|[\s\-_]+$/g, '').trim();
 }

 // Deterministic color: the same text always gives the same hue, on every card
 // and in the search box, across sessions. Multiplying by the golden angle
 // spreads similar strings far apart on the color wheel.
 function tagHue(name) {
   let h = 0;
   const t = name.toLowerCase();
   for (let i = 0; i < t.length; i++) h = (h * 31 + t.charCodeAt(i)) >>> 0;
   return Math.round((h * 137.508) % 360);
 }
 function paintTag(el, name) {
   const hue = tagHue(name);
   el.style.setProperty('--tagbg', 'hsl(' + hue + ' 58% 24%)');
   el.style.setProperty('--tagfg', 'hsl(' + hue + ' 85% 82%)');
   el.style.setProperty('--tagbd', 'hsl(' + hue + ' 50% 38%)');
 }

 function tagsFor(key) { return TAGS[key] || (TAGS[key] = []); }
 function allTags() {
   const seen = new Map();            // lowercase -> display spelling
   for (const k in TAGS) for (const t of TAGS[k])
     if (!seen.has(t.toLowerCase())) seen.set(t.toLowerCase(), t);
   return [...seen.values()].sort((a, b) => a.localeCompare(b));
 }
 function tagCount(name) {
   const n = name.toLowerCase();
   let c = 0;
   for (const k in TAGS) if (TAGS[k].some(t => t.toLowerCase() === n)) c++;
   return c;
 }
 function makeChip(name, title, onRemove) {
   const el = document.createElement('span');
   el.className = 'tag';
   paintTag(el, name);
   el.appendChild(document.createTextNode(name));   // textContent, never innerHTML
   if (onRemove) {
     const x = document.createElement('button');
     x.textContent = '×';
     x.title = title;
     x.onclick = ev => { ev.stopPropagation(); onRemove(); };
     el.appendChild(x);
   }
   return el;
 }

 function renderCardTags(card) {
   const key = card.dataset.tagkey;
   const list = card.querySelector('.taglist');
   const input = list.querySelector('.taginput');
   list.querySelectorAll('.tag').forEach(n => n.remove());
   for (const name of tagsFor(key)) {
     const chip = makeChip(name, 'remove tag', () => {
       TAGS[key] = tagsFor(key).filter(t => t !== name);
       if (!TAGS[key].length) delete TAGS[key];
       persist(); renderCardTags(card); refreshTagUI();
     });
     list.insertBefore(chip, input);
   }
   reblob(key);
   card.dataset.tags = TAGBLOB[key] || '';
 }

 // The searchable form of each photograph's tags, kept beside TAGS so the
 // filter can read them for photographs whose cards are still in the template.
 // Pipe-delimited so an exact chip match cannot hit a substring: the chip
 // "Lake" must not match the tag "Lake Photos". A pipe can never appear in a
 // tag, since tags are restricted to letters, digits, space, _ and -.
 let TAGBLOB = {};
 function reblob(key) {
   const t = TAGS[key];
   if (t && t.length) TAGBLOB[key] = '|' + t.join('|').toLowerCase() + '|';
   else delete TAGBLOB[key];
 }
 function reblobAll() {
   TAGBLOB = {};
   for (const k in TAGS) reblob(k);
 }

 function addTagToCard(card, raw) {
   const name = cleanTag(raw);
   if (!name) return false;
   const cur = tagsFor(card.dataset.tagkey);
   if (cur.some(t => t.toLowerCase() === name.toLowerCase())) return false;
   cur.push(name);
   cur.sort((a, b) => a.localeCompare(b));
   persist(); renderCardTags(card); refreshTagUI();
   return true;
 }

 // The photographs that hide along with photograph i, itself included: its
 // near-duplicate group.
 const byDupGroup = new Map();
 F_DUPGROUP.forEach((g, i) => {
   if (g === '') return;
   if (!byDupGroup.has(g)) byDupGroup.set(g, []);
   byDupGroup.get(g).push(i);
 });
 const relatedTo = i => byDupGroup.get(F_DUPGROUP[i]) || [i];

 // The hide box on a card. Near-duplicates go and come back together, whichever
 // of them was ticked.
 function setHidden(card, on) {
   const i = +card.dataset.idx, group = relatedTo(i);
   if (on === group.some(j => HIDES.has(F_KEY[j]))) return false;
   if (on) HIDES.add(F_KEY[i]);
   else for (const j of group) HIDES.delete(F_KEY[j]);
   persist();
   const from = card.contains(document.activeElement) ? document.activeElement.className : '';
   apply();
   // The card has usually just gone, taking the keyboard with it: on to the
   // same control on the next one.
   if (from && card.classList.contains('hidden')) {
     let next = card.nextElementSibling;
     while (next && next.classList.contains('hidden')) next = next.nextElementSibling;
     const to = next && next.getElementsByClassName(from)[0];
     if (to) to.focus({preventScroll: true});
   }
   const others = group.length - 1;
   toast((on ? 'Hidden: ' : 'No longer hidden: ') + F_NAME[i] + (others ? ' and ' + others +
         (others === 1 ? ' near-duplicate' : ' near-duplicates') : '') +
         (on ? '. Save tags to keep it off Ghost too.' : '.'), 'Undo',
         () => setHidden(card, !on));
   return true;
 }

 // Wired when a card is moved into the grid, not at load: most of them are
 // still in the template, and a listener on an inert node earns nothing.
 function wireTagInput(card) {
   const input = card.querySelector('.taginput');
   const box = card.querySelector('.hidebox');
   if (box) box.addEventListener('change', () => setHidden(card, box.checked));
   // Comma and Enter both commit. Blur catches the half-typed tag people leave
   // behind when they click away, which is the most common way to lose one.
   input.addEventListener('keydown', e => {
     if (e.key === 'Enter' || e.key === ',') {
       e.preventDefault();
       // Emptied first: hiding the card takes the focus from this box, and the
       // blur below would otherwise commit the same text again.
       const typed = input.value;
       input.value = '';
       addTagToCard(card, typed);
     } else if (e.key === 'Backspace' && !input.value) {
       const cur = tagsFor(card.dataset.tagkey);
       if (cur.length) {
         cur.pop();
         if (!cur.length) delete TAGS[card.dataset.tagkey];
         persist(); renderCardTags(card); refreshTagUI();
       }
     } else if (e.key === 'Escape') { input.value = ''; input.blur(); }
   });
   input.addEventListener('input', () => {
     // Handles pasting "a, b, c" as well as typing a comma.
     if (input.value.includes(',')) {
       const parts = input.value.split(',');
       const tail = parts.pop();
       parts.forEach(p => addTagToCard(card, p));
       input.value = cleanTag(tail);
     }
   });
   input.addEventListener('blur', () => {
     if (input.value.trim()) { addTagToCard(card, input.value); input.value = ''; }
   });
 }

 // ---- tag chips inside the search box -------------------------------------
 const selected = [];                    // display spellings, kept alphabetical
 const chipBox = document.getElementById('chips');
 const menu = document.getElementById('tagmenu');
 const searchBox = document.getElementById('searchbox');

 function renderChips() {
   chipBox.textContent = '';
   selected.sort((a, b) => a.localeCompare(b));
   for (const name of selected) {
     chipBox.appendChild(makeChip(name, 'remove from search', () => {
       selected.splice(selected.indexOf(name), 1);
       renderChips(); apply();
     }));
   }
 }
 function selectTag(name) {
   if (!selected.some(t => t.toLowerCase() === name.toLowerCase())) selected.push(name);
   qEl.value = '';
   clearTimeout(qTimer); qTimer = null; query = '';
   closeMenu(); renderChips(); apply();
 }

 let menuItems = [], menuIdx = -1;
 function closeMenu() { menu.classList.remove('open'); menuItems = []; menuIdx = -1; }
 function openMenu(term) {
   const t = (term || '').trim().toLowerCase();
   const chosen = new Set(selected.map(x => x.toLowerCase()));
   const matches = allTags().filter(n => !chosen.has(n.toLowerCase()) &&
                                         (!t || n.toLowerCase().includes(t)));
   menu.textContent = '';
   menuItems = matches.slice(0, 40);
   menuIdx = menuItems.length ? 0 : -1;
   if (!menuItems.length) {
     if (!t) { closeMenu(); return; }
     const d = document.createElement('div');
     d.className = 'none';
     d.textContent = 'No tag matches - still filtering by name and folder';
     menu.appendChild(d);
     menu.classList.add('open');
     return;
   }
   menuItems.forEach((name, i) => {
     const d = document.createElement('div');
     if (i === menuIdx) d.className = 'sel';
     d.appendChild(makeChip(name, null, null));
     const c = document.createElement('span');
     c.className = 'count';
     const n = tagCount(name);
     c.textContent = n + (n === 1 ? ' photo' : ' photos');
     d.appendChild(c);
     const del = document.createElement('button');
     del.className = 'delall';
     del.type = 'button';
     del.textContent = 'remove';
     del.title = 'Remove "' + name + '" from ' + (n === 1 ? 'the 1 photograph' :
       'all ' + n + ' photographs') + ' that carry it, including any hidden by ' +
       'the current filters';
     // mousedown, not click: the row selects on mousedown, so the button has to
     // intercept the same event or the tag would be picked before it is deleted.
     del.onmousedown = e => { e.preventDefault(); e.stopPropagation();
                              removeTagEverywhere(name); };
     d.appendChild(del);
     d.onmousedown = e => { e.preventDefault(); selectTag(name); };
     menu.appendChild(d);
   });
   menu.classList.add('open');
 }
 function moveMenu(delta) {
   if (!menuItems.length) return;
   menuIdx = (menuIdx + delta + menuItems.length) % menuItems.length;
   [...menu.children].forEach((c, i) => c.classList.toggle('sel', i === menuIdx));
   const el = menu.children[menuIdx];
   if (el && el.scrollIntoView) el.scrollIntoView({block: 'nearest'});
 }
 // A tag survives as long as ONE photograph still carries it - and that
 // photograph may be hidden by the band buttons, the folder picker or the
 // near-duplicate toggle, so deleting every chip you can see is not always
 // enough to retire a tag. This does it in one action, from the search box
 // where you are when you notice the tag is still there.
 function removeTagEverywhere(name) {
   const needle = name.toLowerCase();
   const n = tagCount(name);
   if (!n) { refreshTagUI(); return; }
   const scope = n === 1 ? 'the 1 photo that uses it'
                         : 'all ' + n + ' photos that use it';
   if (!confirm('Delete the tag "' + name + '" from ' + scope + '?\n\n' +
                'This includes photos hidden by the current filters.')) return;
   const before = JSON.stringify(TAGS);
   let hit = 0;
   for (const k of Object.keys(TAGS)) {
     const kept = TAGS[k].filter(t => t.toLowerCase() !== needle);
     if (kept.length !== TAGS[k].length) hit++;
     if (kept.length) TAGS[k] = kept; else delete TAGS[k];
   }
   if (!hit) { refreshTagUI(); return; }
   persist();
   reblobAll();
   liveCards().forEach(c => renderCardTags(c));
   refreshTagUI();
   toast('Removed "' + name + '" from ' + hit + (hit === 1 ? ' photo' : ' photos'),
         'Undo', () => {
     const restored = JSON.parse(before);
     for (const k of Object.keys(TAGS)) delete TAGS[k];
     for (const k in restored) TAGS[k] = restored[k];
     persist();
     reblobAll();
     liveCards().forEach(c => renderCardTags(c));
     refreshTagUI();
     toast('Put "' + name + '" back');
   });
 }

 function refreshTagUI() {
   // A tag can disappear from the library entirely; drop it from the search too.
   const live = new Set(allTags().map(t => t.toLowerCase()));
   for (let i = selected.length - 1; i >= 0; i--)
     if (!live.has(selected[i].toLowerCase())) selected.splice(i, 1);
   renderChips();
   if (menu.classList.contains('open')) openMenu(qEl.value);
   apply();
 }

 if (saveBtn) saveBtn.onclick = () => {
   const all = {...TAGS};
   if (HIDES.size) all[HIDDEN_KEY] = [...HIDES].sort();
   const blob = new Blob([JSON.stringify(all, null, 2)], {type: 'application/json'});
   const a = document.createElement('a');
   a.href = URL.createObjectURL(blob);
   a.download = 'tags.json';
   document.body.appendChild(a); a.click(); a.remove();
   setTimeout(() => URL.revokeObjectURL(a.href), 2000);
   dirty = false;
   saveBtn.textContent = 'Save tags';
   toast('tags.json downloaded');
 };

 // Load tags: a file saved earlier takes the place of what is here, with Undo.
 // hides is left out for a file that has no such list, and then nothing changes.
 function setTags(next, hides) {
   if (hides) { HIDES.clear(); hides.forEach(k => HIDES.add(k)); }
   for (const k of Object.keys(TAGS)) delete TAGS[k];
   for (const k of Object.keys(next)) TAGS[k] = next[k];
   persist();
   reblobAll();
   liveCards().forEach(c => renderCardTags(c));
   refreshTagUI();
 }
 function loadTags(text, name) {
   let raw = null;
   try { raw = JSON.parse(text); } catch (e) {}
   if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
     toast(name + ' is not a tags file'); return; }
   const known = new Set([...liveCards(), ...document.getElementById('cardsrc').content.children]
                         .map(c => c.dataset.tagkey));
   const next = {};
   let hit = 0, other = 0;
   const hides = Array.isArray(raw[HIDDEN_KEY]) ?
     raw[HIDDEN_KEY].filter(k => typeof k === 'string') : null;
   for (const key of Object.keys(raw)) {
     if (key === HIDDEN_KEY) continue;
     if (!Array.isArray(raw[key]) || !raw[key].length) continue;
     if (!known.has(key)) { other++; continue; }
     const tags = new Map();
     for (const t of raw[key]) {
       const clean = typeof t === 'string' ? cleanTag(t) : '';
       if (clean && !tags.has(clean.toLowerCase())) tags.set(clean.toLowerCase(), clean);
     }
     if (tags.size) { next[key] = [...tags.values()].sort((a, b) => a.localeCompare(b)); hit++; }
   }
   if (!hit && !hides) {
     toast(other ? 'None of the photographs in ' + name + ' are in this report'
                 : 'No tags in ' + name);
     return;
   }
   const before = JSON.parse(JSON.stringify(TAGS)), beforeHides = [...HIDES];
   if ((allTags().length || (hides && HIDES.size)) &&
       !confirm('Replace the ' + (hides && !OMIT ? 'tags and hidden photographs' : 'tags') +
                ' in this report with the ones in ' + name + '?')) return;
   setTags(next, hides);
   dirty = false;
   if (saveBtn) saveBtn.textContent = 'Save tags';
   toast('Tags loaded for ' + hit + (hit === 1 ? ' photo' : ' photos') +
         (other ? ', ' + other + ' not in this report' : '') +
         (hides && !OMIT ? ', ' + hides.length + ' hidden' : ''),
         'Undo', () => { setTags(before, beforeHides); toast('Put the earlier tags back'); });
 }
 document.getElementById('loadtags').onclick = () => {
   const f = document.createElement('input');
   f.type = 'file'; f.accept = '.json,application/json';
   // In the page while the picker is open: Safari can discard one that is not.
   f.style.display = 'none'; document.body.appendChild(f);
   f.oncancel = () => f.remove();
   f.onchange = () => {
     const file = f.files[0]; f.remove();
     if (file) file.text().then(t => loadTags(t, file.name));
   };
   f.click();
 };

 // 1 where the photograph, or a near-duplicate of it, is ticked to hide.
 const HID = new Uint8Array(N);
 // Which photographs are on show: the visible ones, the hidden ones, or both.
 // Every view goes by these, and each report opens on the visible ones.
 const showsEl = document.getElementById('shows');
 const visBtn = document.getElementById('showvis'), hidBtn = document.getElementById('showhid');
 let seeVisible = true, seeHidden = false;
 function setShows(vis, hid) {
   seeVisible = vis; seeHidden = hid;
   apply();
 }
 if (!OMIT) {
   // Switching off the only one on turns the other on, rather than leaving
   // a page with nothing on it.
   visBtn.onclick = () => setShows(!seeVisible, seeVisible || seeHidden);
   hidBtn.onclick = () => setShows(seeVisible || seeHidden, !seeHidden);
 }
 function markHidden() {
   if (OMIT) return;
   HID.fill(0);
   for (let i = 0; i < N; i++)
     if (HIDES.has(F_KEY[i])) for (const j of relatedTo(i)) HID[j] = 1;
   const count = HID.reduce((n, h) => n + h, 0);
   // Until something is hidden there is nothing to choose between.
   showsEl.style.display = count ? '' : 'none';
   document.body.classList.toggle('has-hidden', count > 0);
   if (!count) { seeVisible = true; seeHidden = false; }
   hidBtn.textContent = 'Hidden (' + count + ')';
   for (const [b, on] of [[visBtn, seeVisible], [hidBtn, seeHidden]]) {
     b.classList.toggle('on', on);
     b.setAttribute('aria-pressed', on);
   }
 }
 // The ratings picked. None means all of them.
 let ratings = [];
 const rateBtns = [...document.querySelectorAll('button[data-f]')];
 function setRatings(list) {
   // Every rating picked is the same as All.
   ratings = list.length < rateBtns.length - 1 ? list : [];
   for (const b of rateBtns) {
     const on = b.dataset.f === 'all' ? !ratings.length : ratings.includes(b.dataset.f);
     b.classList.toggle('on', on);
     b.setAttribute('aria-pressed', on);
   }
 }
 let showDups = false, query = '', kindFilter = 'all', folderFilter = 'all';
 const shown = document.getElementById('shown');
 // Two passes, and the split is the point. The first runs over the arrays
 // harvested at load and decides what matches; it touches no elements, so it
 // costs the same whether one card has been built or four thousand. The second
 // only walks the cards that actually exist, which on the index is none.
 function apply() {
   let n = 0;
   const folderOpen = view === 'folders' && openGroup >= 0;
   // Lowercased and wrapped once rather than once per photograph.
   const chips = selected.map(t => '|' + t.toLowerCase() + '|');
   markHidden();
   // With only the hidden ones on show every near-duplicate is listed too: they
   // are all hidden, so they all belong in the list.
   const onlyHidden = seeHidden && !seeVisible;
   document.body.classList.toggle('only-hidden', onlyHidden);
   for (let i = 0; i < N; i++) {
     let ok = !ratings.length || ratings.includes(F_VERDICT[i]);
     if (ok) ok = HID[i] ? seeHidden : seeVisible;
     if (ok && !showDups) ok = F_DUP[i] === '0' || onlyHidden;
     if (ok && kindFilter !== 'all') ok = F_KIND[i] === kindFilter;
     // data-foldertop is the top-level folder, computed in Python, so selecting
     // a folder brings in its subfolders (Old Faithful, Publish) with a plain
     // equality test. The picker is put away on the index, where the tiles are
     // the folders, so it never competes with an open gallery.
     if (ok && folderFilter !== 'all' && view === 'all')
       ok = F_TOP[i] === folderFilter;
     const cardTags = TAGBLOB[F_KEY[i]] || '';
     // Chips are ORed: a photograph qualifies if it carries ANY selected tag,
     // so picking "Lake" and "Desert" shows both sets rather than only the
     // ones tagged with both. Each extra chip widens the results.
     if (ok && chips.length) {
       ok = false;
       for (const t of chips) if (cardTags.includes(t)) { ok = true; break; }
     }
     // Free text still matches folder and filename, and a tag name as well.
     if (ok && query) ok = F_SEARCH[i].includes(query) || cardTags.includes(query);
     // An open folder is the last word: whatever the filters allow, nothing
     // from another gallery appears, and the lightbox arrows - which walk
     // whatever is visible - therefore stop at the folder's edges.
     if (ok && folderOpen && F_GROUP[i] !== openGroup) ok = false;
     MATCH[i] = ok ? 1 : 0;
     if (ok) n++;
   }
   for (const c of grid.children) {
     const i = +c.dataset.idx;
     c.classList.toggle('hidden', !MATCH[i]);
     if (OMIT) continue;
     // Set even where nothing changed: a box ticked by hand is ahead of its class.
     c.classList.toggle('hid', !!HID[i]);
     c.querySelector('.hidebox').checked = !!HID[i];
   }
   if (inIndex()) {
     // n is every photograph that matched, across all the folders still
     // standing, so the two halves of this line answer different questions.
     const nf = refreshFolders();
     if (shown) shown.textContent =
       nf + (nf === 1 ? ' folder' : ' folders') + ' · ' + n + ' shown';
   } else {
     emptyEl.style.display = onlyHidden && !n ? 'block' : 'none';
     if (onlyHidden) emptyEl.textContent = folderOpen &&
       !byGroup[openGroup].some(i => HID[i]) ? 'Nothing is hidden in this folder.'
       : 'No hidden photograph matches. Clear the search or pick another band.';
     if (shown) shown.textContent = n + ' shown';
     if (folderOpen) {
       const all = byGroup[openGroup].filter(i => HID[i] ? seeHidden : seeVisible).length;
       crumbN.textContent = n === all
         ? n + (n === 1 ? ' photo' : ' photos') : n + ' of ' + all;
     }
   }
 }
 // ---- sorting --------------------------------------------------------------
 // Cards are reordered in the DOM rather than re-rendered, so tags, hearts and
 // every other bit of per-card state survive a sort untouched. The lightbox
 // walks visible cards in DOM order, so it follows the sort automatically.
 const collator = new Intl.Collator(undefined, {numeric: true, sensitivity: 'base'});
 function sortCards(mode) {
   const [key, dir] = mode.split('-');
   const sign = dir === 'desc' ? -1 : 1;
   const value = c => {
     if (key === 'score') return parseFloat(c.dataset.sortscore || '0');
     if (key === 'date') return c.dataset.date || '';
     if (key === 'folder') return c.dataset.folder || '';
     return c.dataset.name || '';
   };
   const ordered = liveCards().sort((a, b) => {
     const va = value(a), vb = value(b);
     let r;
     if (key === 'score') r = va - vb;
     else if (!va && !vb) r = 0;
     // Undated or unfoldered items always sink to the bottom rather than
     // clumping at whichever end the sort direction happens to favor.
     else if (!va) return 1;
     else if (!vb) return -1;
     // Timestamps are 'YYYY-MM-DD HH:MM:SS', so a plain string comparison is
     // already chronological to the second. The locale collator is deliberately
     // NOT used here: its numeric mode reads digit runs as numbers, which is the
     // right thing for file names and the wrong thing for a fixed-width date.
     else if (key === 'date') r = va < vb ? -1 : va > vb ? 1 : 0;
     else r = collator.compare(va, vb);
     // Ties fall back to score, so equal folders or dates stay meaningfully ordered.
     if (r === 0) return parseFloat(b.dataset.sortscore || '0') - parseFloat(a.dataset.sortscore || '0');
     return r * sign;
   });
   const frag = document.createDocumentFragment();
   ordered.forEach(c => frag.appendChild(c));
   grid.appendChild(frag);
 }

 // ==== the folder index =====================================================
 // Two ways through the same photographs: an index of folders to pick from, or
 // all of them on one page. Nothing is duplicated - a card is the same element
 // in both - and switching back and forth keeps the tags, the sort order and
 // the lightbox exactly where they were.
 const foldersEl = document.getElementById('folders');
 const crumbEl = document.getElementById('crumb');
 const crumbN = document.getElementById('crumbn');
 const emptyEl = document.getElementById('empty');
 const sortSel = document.getElementById('sort');

 // A-Z by name. Unfiled is not a folder anybody named, so it sits at the end
 // whatever it would collate as.
 const UNFILED = 'Unfiled';
 const folderOrder = GROUPS.map((_, i) => i).sort((a, b) => {
   const na = GROUPS[a], nb = GROUPS[b];
   if ((na === UNFILED) !== (nb === UNFILED)) return na === UNFILED ? 1 : -1;
   return collator.compare(na, nb);
 });

 // '2011' for a single year, '2010-2011' for a shoot that crossed one.
 const yearSpan = (a, b) => {
   const ya = a.slice(0, 4), yb = b.slice(0, 4);
   return ya === yb ? ya : ya + '–' + yb;
 };

 const tiles = folderOrder.map(gi => {
   // A real <button>, so it is focusable, reachable by keyboard and announced
   // as a control without any of that having to be reimplemented.
   const t = document.createElement('button');
   t.type = 'button'; t.className = 'fold'; t.dataset.group = gi;
   const mos = document.createElement('div');
   mos.className = 'mosaic';
   const imgs = [];
   for (let k = 0; k < 4; k++) {
     const im = document.createElement('img');
     im.loading = 'lazy'; im.alt = '';
     mos.appendChild(im); imgs.push(im);
   }
   const nm = document.createElement('div');
   nm.className = 'foldname'; nm.textContent = GROUPS[gi]; nm.title = GROUPS[gi];
   const mt = document.createElement('div');
   mt.className = 'foldmeta';
   const mc = document.createElement('span');
   mt.appendChild(mc);
   t.append(mos, nm, mt);
   t.onclick = () => openFolder(gi);
   foldersEl.appendChild(t);
   return {el: t, gi, mos, imgs, meta: mc};
 });

 // The cover shows the best of whatever currently passes the filters, so a
 // search for 'night' leaves every folder wearing its best night photograph
 // rather than a cover that no longer represents what is inside.
 function paintTile(t) {
   const live = [];
   let oldest = '', newest = '';
   for (const i of byGroup[t.gi]) {
     if (!MATCH[i]) continue;
     live.push(i);
     const d = F_DATE[i];
     if (d) { if (!oldest || d < oldest) oldest = d; if (d > newest) newest = d; }
   }
   t.el.style.display = live.length ? '' : 'none';
   if (!live.length) return;
   live.sort((a, b) => F_SCORE[b] - F_SCORE[a]);
   const pick = live.slice(0, 4);
   // The class drives the layout: one photograph fills the tile, two split it,
   // three put the best one along the top. Four is the plain 2x2.
   t.mos.className = 'mosaic n' + pick.length;
   t.imgs.forEach((im, k) => {
     if (pick[k] === undefined) { im.style.display = 'none'; im.removeAttribute('src'); return; }
     im.style.display = '';
     // Only touched when it actually changes, so typing in the search box does
     // not restart a download on every keystroke.
     const want = F_THUMB[pick[k]];
     if (im.getAttribute('src') !== want) im.setAttribute('src', want);
   });
   t.meta.textContent = live.length + (live.length === 1 ? ' photo' : ' photos') +
     (newest ? ' · ' + yearSpan(oldest || newest, newest) : '');
 }

 // What a folder is worth under each ordering, read off the photographs
 // currently passing the filters - so a search reorders the tiles by what
 // actually survived it rather than by what used to be inside.
 function folderKey(gi, key) {
   let best = null;
   for (const i of byGroup[gi]) {
     if (!MATCH[i]) continue;
     if (key === 'score') { if (best === null || F_SCORE[i] > best) best = F_SCORE[i]; }
     else if (key === 'date') { const d = F_DATE[i];
                                if (d && (best === null || d > best)) best = d; }
   }
   return best;
 }

 // Tiles are moved rather than rebuilt, so their mosaics keep the images they
 // have already downloaded.
 function sortFolders(mode) {
   const bits = mode.split('-');
   let key = bits[0];
   const sign = bits[1] === 'desc' ? -1 : 1;
   // A tile has no file name of its own, so File name orders it the only way
   // that means anything here - by the folder's name.
   if (key === 'name') key = 'folder';
   const order = folderOrder.slice().sort((a, b) => {
     const na = GROUPS[a], nb = GROUPS[b];
     if ((na === UNFILED) !== (nb === UNFILED)) return na === UNFILED ? 1 : -1;
     let r;
     if (key === 'folder') r = collator.compare(na, nb);
     else {
       const va = folderKey(a, key), vb = folderKey(b, key);
       // A folder with nothing showing sinks, whichever way the sort runs.
       if (va === null && vb === null) r = 0;
       else if (va === null) return 1;
       else if (vb === null) return -1;
       else if (key === 'date') r = va < vb ? -1 : va > vb ? 1 : 0;
       else r = va - vb;
     }
     if (r === 0) return collator.compare(na, nb);
     return r * sign;
   });
   const pos = {};
   order.forEach((gi, i) => { pos[gi] = i; });
   const frag = document.createDocumentFragment();
   tiles.slice().sort((a, b) => pos[a.gi] - pos[b.gi])
        .forEach(t => frag.appendChild(t.el));
   foldersEl.appendChild(frag);
 }

 // Called by apply() once the filters have decided what is visible.
 function refreshFolders() {
   let count = 0;
   for (const t of tiles) { paintTile(t); if (t.el.style.display !== 'none') count++; }
   // Score and date are read off what survived the filters, so the tiles are
   // reordered alongside being repainted.
   sortFolders(indexSort);
   emptyEl.textContent = 'Nothing matches. Clear the search or pick another band.';
   emptyEl.style.display = count ? 'none' : 'block';
   return count;
 }

 // Each view drops the orderings that say nothing in it.
 //
 // On the index: Score and File name. A folder is not a photograph - it has no
 // score and no file name of its own, so neither is a question anybody is
 // asking of a row of folders.
 // Inside a folder: Folder A-Z / Z-A. Every photograph in there shares it.
 // In All photos: none of them.
 //
 // Removed and reinserted rather than hidden: `hidden` on an <option> is not
 // honored everywhere, and a select that silently ignores it would offer an
 // option that does nothing.
 const allSortOpts = [...sortSel.options];
 function syncSortOptions() {
   const drop = inIndex() ? ['score-', 'name-']
              : (view === 'folders' && openGroup >= 0) ? ['folder-'] : [];
   const want = allSortOpts.filter(o => !drop.some(d => o.value.startsWith(d)));
   // Compared by value, not by count: the index drops two options and a folder
   // drops two different ones, so the lists are the same LENGTH in both and a
   // length check would skip the rebuild and leave the wrong two missing.
   const have = [...sortSel.options].map(o => o.value).join(',');
   if (have === want.map(o => o.value).join(',')) return;
   sortSel.textContent = '';
   want.forEach(o => sortSel.appendChild(o));
 }
 const offers = v => [...sortSel.options].some(o => o.value === v);

 function syncBar() {
   syncSortOptions();
   let wanted = inIndex() ? indexSort : photoSort;
   // A choice the box no longer carries falls back to the order that view
   // opens on - which differs, since the index cannot offer Score and a folder
   // cannot offer Folder.
   if (!offers(wanted)) {
     if (inIndex()) { indexSort = 'folder-asc'; wanted = indexSort; }
     else { photoSort = 'score-desc'; wanted = photoSort; sortCards(wanted); }
   }
   sortSel.value = wanted;
   if (inIndex()) sortFolders(indexSort);
   document.body.classList.toggle('view-folders', view === 'folders');
   document.body.classList.toggle('folder-open', view === 'folders' && openGroup >= 0);
   document.querySelectorAll('#views button').forEach(b =>
     b.classList.toggle('on', b.dataset.view === view));
 }

 // Both entering and leaving a folder put you at the top. Landing halfway down
 // a folder you have never seen is disorienting.
 const toTop = () => window.scrollTo({top: 0});

 // Focus after the browser has laid the new state out: setting it on an
 // element that is still display:none does nothing at all.
 function focusSoon(el) {
   if (!el) return;
   requestAnimationFrame(() => {
     if (el.isConnected && el.offsetParent !== null) el.focus();
   });
 }

 function openFolder(gi) {
   openGroup = gi;
   crumbEl.querySelector('h2').textContent = GROUPS[gi];
   ensureView();                 // this is where a folder's cards come in
   syncBar(); apply(); toTop();
   // The tile just activated has been hidden, which would drop the keyboard
   // back to the top of the document; the way out is where it belongs.
   focusSoon(document.getElementById('back'));
 }
 // The folder name on a card: that folder, and everything in it. Whatever was
 // narrowing the page is cleared. Near-duplicates stay behind their checkbox, and
 // the Visible and Hidden buttons stay as they are.
 function openWholeFolder(gi) {
   clearTimeout(qTimer); qTimer = null;
   qEl.value = ''; query = '';
   selected.length = 0; closeMenu(); renderChips();
   setRatings([]);
   document.getElementById('kind').value = kindFilter = 'all';
   view = 'folders';
   openFolder(gi);
 }
 grid.addEventListener('click', e => {
   const name = e.target.closest('.card .folder');
   if (name) openWholeFolder(+name.closest('.card').dataset.group);
 });
 function closeFolder() {
   const was = openGroup;
   openGroup = -1;
   syncBar(); apply(); toTop();
   focusSoon(document.querySelector('.fold[data-group="' + was + '"]'));
 }
 function setView(v) {
   view = v; openGroup = -1;
   try { localStorage.setItem(VIEW_KEY, v); } catch (e) {}
   // All photos is an explicit ask for everything at once, so it is the one
   // view that does build the whole grid.
   ensureView();
   syncBar(); apply();
 }
 document.querySelectorAll('#views button').forEach(b => {
   b.onclick = () => setView(b.dataset.view);
 });
 document.getElementById('back').onclick = closeFolder;

 sortSel.onchange = e => {
   // On the index the box orders the folder tiles; everywhere else it orders
   // the photographs. Each view remembers its own choice.
   if (inIndex()) { indexSort = e.target.value; sortFolders(indexSort); }
   else { photoSort = e.target.value; sortCards(photoSort); }
   apply();
 };

 document.getElementById('kind').onchange = e => { kindFilter = e.target.value; apply(); };
 document.getElementById('folder').onchange = e => { folderFilter = e.target.value; apply(); };
 setRatings([]);
 rateBtns.forEach(b => b.onclick = () => {
   const r = b.dataset.f;
   // A page with two ratings switches between them, since both would be All.
   setRatings(r === 'all' ? [] : rateBtns.length < 4 ? [r]
              : ratings.includes(r) ? ratings.filter(x => x !== r) : [...ratings, r]);
   apply();
 });
 document.getElementById('dups').onchange = e => { showDups = e.target.checked; apply(); };
 // The tag menu reopens on every keystroke - it is what you are watching while
 // you type - but the filter itself waits for a pause. Each pass reads every
 // card, and running one per keystroke is what makes a search box on a large
 // report feel like it is fighting back.
 let qTimer = null;
 function searchNow(value) {
   clearTimeout(qTimer); qTimer = null;
   query = (value || '').toLowerCase();
   apply();
 }
 qEl.addEventListener('input', e => {
   const raw = e.target.value;
   openMenu(raw);
   clearTimeout(qTimer);
   qTimer = setTimeout(() => searchNow(raw), 120);
 });
 qEl.addEventListener('focus', () => {
   searchBox.classList.add('focus');
   openMenu(qEl.value);
 });
 qEl.addEventListener('blur', () => {
   searchBox.classList.remove('focus');
   setTimeout(closeMenu, 120);          // let a click on an option land first
 });
 qEl.addEventListener('keydown', e => {
   if (e.key === 'ArrowDown') { e.preventDefault(); moveMenu(1); }
   else if (e.key === 'ArrowUp') { e.preventDefault(); moveMenu(-1); }
   else if (e.key === 'Enter') {
     if (menuIdx >= 0 && menuItems[menuIdx]) { e.preventDefault(); selectTag(menuItems[menuIdx]); }
   } else if (e.key === 'Escape') {
     if (menu.classList.contains('open')) { e.stopPropagation(); closeMenu(); }
     else { qEl.value = ''; searchNow(''); }
   } else if (e.key === 'Backspace' && !qEl.value && selected.length) {
     selected.pop(); renderChips(); apply();
   }
 });
 searchBox.addEventListener('mousedown', e => {
   if (e.target === searchBox || e.target === chipBox) { e.preventDefault(); qEl.focus(); }
 });
 reblobAll();
 ensureView();
 syncBar();
 apply();

 // ---- lightbox -------------------------------------------------------------
 // A browser cannot decode a NEF, so the overlay shows the preview JPEG the
 // script rendered from the RAW. Everything here is local to the page: no
 // server, no network, just the files already sitting next to this report.
 const toastEl = document.getElementById('toast');
 let toastTimer;
 // Keep the tag dropdown from being closed by the lightbox's global Escape.
 document.addEventListener('keydown', e => {
   if (e.key === 'Escape' && menu.classList.contains('open')) {
     closeMenu();
     e.stopPropagation();
   }
 }, true);

 function toast(msg, actionLabel, onAction) {
   toastEl.textContent = msg;
   if (actionLabel && onAction) {
     const b = document.createElement('button');
     b.textContent = actionLabel;
     b.style.cssText = 'margin-left:12px;background:#333;border:1px solid #555;' +
       'color:#eee;border-radius:6px;padding:3px 9px;font-size:12px;cursor:pointer';
     b.onclick = () => { toastEl.classList.remove('show'); onAction(); };
     toastEl.appendChild(b);
   }
   toastEl.classList.add('show');
   clearTimeout(toastTimer);
   // An undoable message lingers: an Undo that vanishes in two seconds is not
   // an Undo. Everything else keeps the short, unobtrusive timing.
   toastTimer = setTimeout(() => toastEl.classList.remove('show'),
                           (actionLabel && onAction) ? 9000 : 2400);
 }

 const lb = document.getElementById('lb'), stage = document.getElementById('lb-stage');
 const lbImg = document.getElementById('lb-img');
 let idx = -1;
 let lbReturn = null;                   // where the keyboard came from

 // Queried from the grid, NOT filtered out of the `cards` snapshot: that array
 // keeps the order the cards were created in, so after a sort it no longer
 // matches what is on screen and the arrows would walk to the wrong photograph.
 // querySelectorAll returns document order, which is what the eye sees.
 const visible = () => [...grid.querySelectorAll('.card:not(.hidden)')];

 function show(i) {
   const wasOpen = lb.classList.contains('open');
   if (!wasOpen) lbReturn = document.activeElement;
   const list = visible();
   if (!list.length) return;
   idx = (i + list.length) % list.length;
   const c = list[idx];
   const prev = c.dataset.preview;
   lb.classList.toggle('no-image', !prev);
   lbImg.src = prev || '';
   lbImg.alt = c.dataset.name || '';
   document.getElementById('lb-name').textContent = c.dataset.name;
   document.getElementById('lb-sub').textContent =
     [c.dataset.folder, c.dataset.verdicttext + '  ' + c.dataset.score]
       .filter(Boolean).join('  ·  ');
   // Its own slot: at the end of the subtitle a long folder name would push
   // it past the ellipsis.
   document.getElementById('lb-dims').textContent = c.dataset.res || '';
   document.getElementById('lb-note').textContent = c.dataset.note;
   document.getElementById('lb-count').textContent = (idx + 1) + '/' + list.length;
   document.getElementById('lb-folder').href = c.dataset.folderurl;
   stage.classList.remove('actual');
   stage.scrollTop = stage.scrollLeft = 0;
   lb.classList.add('open');
   if (playing()) armSlide();
   if (!wasOpen) focusSoon(document.getElementById('lb-close'));
   // Warm the neighbors so arrow-key paging feels instant.
   [list[(idx + 1) % list.length], list[(idx - 1 + list.length) % list.length]]
     .forEach(n => { if (n && n.dataset.preview) new Image().src = n.dataset.preview; });
 }
 // ---- slideshow -----------------------------------------------------------
 // The overlay already walks a list of photographs; a slideshow is that list on
 // a timer. Kept deliberately in step with the published gallery's version, so
 // the two behave the same way.
 // A quick run through a shortlist, comfortable viewing, and two for leaving
 // it running on a screen. The speed button steps through them in order.
 const SLIDE_PRESETS = [4000, 8000, 15000, 30000];
 let SLIDE_MS = 8000;              // the default, until you pick another
 const IDLE_MS = 2500;             // stillness before the controls fade
 const SPEED_KEY = 'psc-slide-ms';
 // Your choice is remembered in this browser. Only a value that is still one of
 // the presets is honored, so a changed list cannot strand anybody.
 try {
   const savedMs = parseInt(localStorage.getItem(SPEED_KEY), 10);
   if (SLIDE_PRESETS.includes(savedMs)) SLIDE_MS = savedMs;
 } catch (e) {}
 const playBtn = document.getElementById('lb-play');
 const speedBtn = document.getElementById('lb-speed');
 let slideTimer = null, idleTimer = null, wakeLock = null;
 const fadeImg = document.createElement('img');
 fadeImg.id = 'lb-fade'; fadeImg.alt = '';
 stage.appendChild(fadeImg);
 const calm = window.matchMedia && matchMedia('(prefers-reduced-motion:reduce)');

 const playing = () => !!slideTimer;

 function crossFade(advance) {
   if ((calm && calm.matches) || !lbImg.src) { advance(); return; }
   fadeImg.src = lbImg.src;
   fadeImg.style.transition = 'none';
   fadeImg.style.opacity = '1';
   advance();
   requestAnimationFrame(() => requestAnimationFrame(() => {
     fadeImg.style.transition = '';
     fadeImg.style.opacity = '0';
   }));
 }

 // Each tick re-arms its own successor rather than repeating on an interval,
 // so a slow photograph cannot stack ticks up behind it. show() re-arms too,
 // which is what gives a photograph reached by hand its full turn.
 function armSlide() {
   clearTimeout(slideTimer);
   slideTimer = setTimeout(() => crossFade(() => show(idx + 1)), SLIDE_MS);
 }

 function wake() {
   lb.classList.remove('idle');
   clearTimeout(idleTimer);
   if (playing()) idleTimer = setTimeout(() => lb.classList.add('idle'), IDLE_MS);
 }

 // The screen sleeping halfway through is the one failure a slideshow cannot
 // recover from. Silently unsupported where it is unsupported.
 function holdScreen(on) {
   try {
     if (on && navigator.wakeLock && !wakeLock)
       navigator.wakeLock.request('screen').then(l => { wakeLock = l; }, () => {});
     else if (!on && wakeLock) { wakeLock.release(); wakeLock = null; }
   } catch (e) {}
 }

 function syncPlay() {
   if (!playBtn) return;
   const on = playing();
   playBtn.innerHTML = on ? '&#10074;&#10074; Pause' : '&#9654; Play';
   playBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
   playBtn.setAttribute('aria-label', on ? 'Pause slideshow' : 'Play slideshow');
   playBtn.title = (on ? 'Pause slideshow' : 'Play slideshow') + ' (P)';
 }

 function startSlide() {
   if (playing() || visible().length < 2) return;
   armSlide(); holdScreen(true); syncPlay(); wake();
 }
 function stopSlide() {
   clearTimeout(slideTimer); slideTimer = null;
   clearTimeout(idleTimer); idleTimer = null;
   lb.classList.remove('idle');
   holdScreen(false); syncPlay();
 }
 const toggleSlide = () => playing() ? stopSlide() : startSlide();

 if (playBtn) playBtn.addEventListener('click', ev => { ev.stopPropagation(); toggleSlide(); });

 const seconds = ms => Math.round(ms / 100) / 10;
 function syncSpeed() {
   if (!speedBtn) return;
   const s = seconds(SLIDE_MS);
   speedBtn.textContent = s + 's';
   speedBtn.setAttribute('aria-label',
     'Slideshow speed: ' + s + (s === 1 ? ' second' : ' seconds') + ' per photo');
 }
 // The next preset along, wrapping back to the fastest. Mid-slideshow the
 // photograph on screen starts its new, full interval from now.
 if (speedBtn) speedBtn.addEventListener('click', ev => {
   ev.stopPropagation();
   const at = SLIDE_PRESETS.indexOf(SLIDE_MS);
   SLIDE_MS = SLIDE_PRESETS[(at + 1) % SLIDE_PRESETS.length];
   try { localStorage.setItem(SPEED_KEY, String(SLIDE_MS)); } catch (e) {}
   syncSpeed();
   if (playing()) armSlide();
 });
 syncSpeed();

 // Anything from the visitor brings the controls back, and restarts the
 // countdown to their leaving again.
 // Pointer events cover touch as well, so there is no separate touch listener.
 ['pointermove', 'keydown', 'focusin']
   .forEach(ev => lb.addEventListener(ev, wake, { passive: true }));
 // Whether the controls were still hidden when the press landed. This matters
 // on a touchscreen and only there: a mouse wakes them on the way to the click,
 // so by then a click on the backdrop means what it always meant. A finger
 // cannot hover first, so its first tap brings the controls back instead.
 let pressedHidden = false;
 lb.addEventListener('pointerdown', () => {
   pressedHidden = playing() && lb.classList.contains('idle');
   wake();
 }, { passive: true });

 // A slideshow left in a background tab would run through a whole folder
 // unseen, so it holds its place instead.
 document.addEventListener('visibilitychange', () => {
   if (!lb.classList.contains('open') || !playing()) return;
   if (document.hidden) clearTimeout(slideTimer);
   else { armSlide(); holdScreen(true); }
 });

 function close() {
   // Leave the page on the photograph being looked at, not the one that was
   // clicked several arrow presses ago.
   const list = visible();
   const c = idx >= 0 ? list[idx] : null;
   stopSlide();
   fadeImg.src = ''; fadeImg.style.opacity = '0';
   lb.classList.remove('open');
   if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
   if (c) c.scrollIntoView({ block: 'center' });
   // Back to where the keyboard was, or to this photograph's own thumbnail.
   const back = (lbReturn && lbReturn.isConnected && lbReturn.offsetParent !== null)
     ? lbReturn : (c && c.querySelector('.shot'));
   lbReturn = null;
   focusSoon(back);
 }

 // Tab stays inside the overlay while it is open, rather than walking off
 // into the page behind it.
 lb.addEventListener('keydown', e => {
   if (e.key !== 'Tab' || !lb.classList.contains('open')) return;
   const stops = [...lb.querySelectorAll('button,[href],[tabindex]:not([tabindex="-1"])')]
     .filter(el => el.offsetParent !== null);
   if (!stops.length) return;
   const first = stops[0], last = stops[stops.length - 1];
   if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
   else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
 });

 // A two-finger sideways flick on a trackpad arrives as wheel events carrying
 // deltaX. Momentum fires dozens of them, so the accumulator locks after one
 // step and only rearms once the flick has died down.
 let wacc = 0, wlock = false, wtimer = null;
 lb.addEventListener('wheel', e => {
   if (!lb.classList.contains('open')) return;
   if (stage.classList.contains('actual')) return;   // at 1:1 the stage pans
   if (Math.abs(e.deltaX) <= Math.abs(e.deltaY)) return;
   clearTimeout(wtimer);
   wtimer = setTimeout(() => { wacc = 0; wlock = false; }, 240);
   if (wlock) return;
   wacc += e.deltaX;
   if (Math.abs(wacc) < 60) return;
   const dir = wacc < 0 ? -1 : 1;
   wacc = 0; wlock = true;
   show(idx + dir);
 }, { passive: true });

 // Swipe between photographs. Only a decisively sideways drag counts: a mostly
 // vertical one is someone scrolling, and a short one is a tap that wandered.
 // Skipped at 1:1, where dragging is how you pan around the photograph.
 let tx = 0, ty = 0, tracking = false;
 lb.addEventListener('touchstart', e => {
   tracking = e.touches.length === 1 && !stage.classList.contains('actual');
   if (tracking) { tx = e.touches[0].clientX; ty = e.touches[0].clientY; }
 }, { passive: true });
 lb.addEventListener('touchend', e => {
   if (!tracking) return;
   tracking = false;
   const t = e.changedTouches[0];
   const dx = t.clientX - tx, dy = t.clientY - ty;
   if (Math.abs(dx) < 45 || Math.abs(dx) < Math.abs(dy) * 1.5) return;
   show(idx + (dx < 0 ? 1 : -1));
 }, { passive: true });
 function toggleZoom() {
   stage.classList.toggle('actual');
   document.getElementById('lb-zoom').textContent =
     stage.classList.contains('actual') ? 'Fit' : '1:1';
 }
 function toggleFull() {
   if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
   else lb.requestFullscreen().catch(() => toast('Full screen was refused by the browser'));
 }

 grid.addEventListener('click', ev => {
   const shot = ev.target.closest('.card .shot, .card a[data-view]');
   if (!shot) return;
   ev.preventDefault();
   const card = shot.closest('.card');
   const list = visible();
   const at = list.indexOf(card);
   if (at >= 0) show(at);
 });
 document.getElementById('lb-close').onclick = close;
 document.getElementById('lb-prev').onclick = () => show(idx - 1);
 document.getElementById('lb-next').onclick = () => show(idx + 1);
 document.getElementById('lb-zoom').onclick = toggleZoom;
 document.getElementById('lb-full').onclick = toggleFull;
 lbImg.onclick = toggleZoom;
 document.getElementById('lb-copy').onclick = async () => {
   const p = visible()[idx].dataset.path;
   try { await navigator.clipboard.writeText(p); toast('Path copied to clipboard'); }
   catch { window.prompt('Copy this path:', p); }
 };
 stage.addEventListener('click', ev => {
   if (ev.target !== stage) return;
   // Mid-slideshow, with the controls faded out, a click is far more likely to
   // mean "show me the buttons" than "close this".
   if (pressedHidden) { pressedHidden = false; return; }
   close();
 });

 document.addEventListener('keydown', ev => {
   if (!lb.classList.contains('open')) return;
   if (ev.key === 'Escape' && !document.fullscreenElement) { close(); }
   else if (ev.key === 'ArrowRight' || ev.key === ' ') { ev.preventDefault(); show(idx + 1); }
   else if (ev.key === 'ArrowLeft') { ev.preventDefault(); show(idx - 1); }
   else if (ev.key === 'f' || ev.key === 'F') { toggleFull(); }
   else if (ev.key === 'z' || ev.key === 'Z') { toggleZoom(); }
   else if (ev.key === 'p' || ev.key === 'P') { ev.preventDefault(); toggleSlide(); }
 });
</script>
"""


def top_folder(folder: Optional[str]) -> str:
    """First path component of a folder, e.g. 'A/Publish' -> 'A'. Used to group
    subfolders under their parent in the report's folder picker."""
    return re.split(r"[\\/]", folder or "(root)")[0] or "(root)"


UNFILED_GROUP = "Unfiled"


def folder_group(folder: Optional[str]) -> str:
    """
    Which gallery a photograph belongs to.

    Only the top level counts, so a shoot filed as

        2010-03-12 - Arches National Park
        2010-03-12 - Arches National Park\\Publish

    is one gallery rather than two. Splitting those apart would show the same
    afternoon twice and put the keepers in a gallery of their own, away from
    the frames they were chosen from.

    The date comes off the front for the same reason it comes off a card: the
    capture date is already on every photograph inside.
    """
    name = strip_folder_date(top_folder(folder)) if folder else ""
    # top_folder answers '(root)' for a photograph sitting loose in the library.
    # That is a fine word for a report you read yourself and a poor one for a
    # gallery, so it gets a name anybody can make sense of.
    return name if name and name != "(root)" else UNFILED_GROUP


# ---------------------------------------------------------------------------
# The folder tiles' color scheme, worked out rather than chosen
# ---------------------------------------------------------------------------

DEFAULT_FOLDER_OUTLINE = "#b09468"

# The tile keeps the page's own dark card; only its outline is manila. That
# color is measured against the card it sits on, because a line is the one
# thing on a tile that has no fallback - too dark and the folder shape simply
# is not there.
#
# 3:1 is the WCAG bar for a non-text interface element, which is what a border
# is. The shipped default lands near 6:1 - deliberately the same weight as the
# muted gray the page already uses for dates and counts, so the outline reads
# as part of the same family rather than as a highlight.
OUTLINE_MIN_CONTRAST = 3.0
TILE_BG = "#1b1b1b"          # the tile's background, the same dark card in both reports


def _hex_rgb(value: str) -> tuple[float, float, float]:
    v = value.strip().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if len(v) != 6 or any(c not in "0123456789abcdefABCDEF" for c in v):
        raise ValueError(f"{value!r} is not a color like #b09468")
    return tuple(int(v[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _rgb_hex(rgb) -> str:
    return "#" + "".join(f"{max(0, min(255, round(c * 255))):02x}" for c in rgb)


def _relative_luminance(rgb) -> float:
    def channel(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b) -> float:
    """WCAG contrast ratio between two rgb triples, 1.0 to 21.0."""
    la, lb = _relative_luminance(a), _relative_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def outline_ok(value: str) -> bool:
    """Whether a --folder-outline value is a color this can use at all."""
    try:
        _hex_rgb(value)
    except ValueError:
        return False
    return True


def folder_palette(outline_hex: str) -> dict:
    """
    Outline color in, the tile's two line colors out.

    Only the outline is yours to choose. The card behind it stays the page's
    own, so the tiles sit in the same family as every other panel on the page
    and the text on them keeps the colors it has everywhere else - which is
    what makes a colored folder shape read as a folder rather than as a
    colored box.

    A color too dark to see against that card is lifted until it clears the
    3:1 floor, measured on the quantized value rather than the floating-point
    one: rounding to eight bits per channel moves the ratio, and a line chosen
    at exactly 3.0 can land at 2.99 once it is a hex string.
    """
    import colorsys
    rgb = _hex_rgb(outline_hex)
    card = _hex_rgb(TILE_BG)
    hue, light, sat = colorsys.rgb_to_hls(*rgb)

    line = _rgb_hex(rgb)
    # Walk toward the light until the border is actually visible. Hue and
    # saturation are left alone, so a lifted color is recognizably the one
    # that was asked for.
    while contrast(_hex_rgb(line), card) < OUTLINE_MIN_CONTRAST and light < 0.99:
        light = min(0.99, light + 0.01)
        line = _rgb_hex(colorsys.hls_to_rgb(hue, light, sat))

    return {
        "line": line,
        # Hover lifts the outline rather than the card, so the whole tile does
        # not flash - the folder's edge catches the light and that is all.
        "hover": _rgb_hex(colorsys.hls_to_rgb(
            hue, min(1.0, light + 0.14), max(0.0, sat * 0.95))),
    }


def script_json(obj, ensure_ascii: bool = True) -> str:
    """
    JSON safe to drop inside a <script> block.

    An HTML parser stops reading a script at the first `</`, and `<!--` puts it
    into a state where a later `<script` changes where it stops. Neither
    sequence can appear in valid JSON except inside a string, and both survive
    the escaping as the same string, so this is a rewrite rather than a
    restriction on the data.

    It matters because the strings here are file and folder names. `<` and `>`
    are legal in those on Linux and macOS, so they can't be assumed harmless.
    """
    return (json.dumps(obj, separators=(",", ":"), ensure_ascii=ensure_ascii)
            .replace("</", "<\\/")
            .replace("<!--", "<\\u0021--"))


def fill_template(template: str, values: dict) -> str:
    """
    Put each value in place of its __NAME__, in one pass over the template.

    One pass because the values hold file and folder names: replacing one name at
    a time would search text already filled in, so a photograph called
    __GROUPS_JSON__.jpg would have that data written into the middle of its card.
    """
    return re.sub(r"__([A-Z_]+?)__", lambda m: values[m.group(1)], template)


def write_html(rows, dest: Path, stats: dict,
               view: str = "folders",
               folder_outline: str = DEFAULT_FOLDER_OUTLINE,
               strong_top: bool = False, hide: Iterable[str] = (),
               unhide: Iterable[str] = (), omit_hidden: bool = False) -> None:
    previews_dir = dest.parent / "previews"
    # Which gallery each photograph belongs to. The order here is the order the
    # tiles are numbered in; the page sorts them for display.
    groups: list[str] = []
    group_idx: dict[str, int] = {}
    for r in rows:
        if r["error"]:
            continue
        g = folder_group(r["folder"])
        if g not in group_idx:
            group_idx[g] = len(groups)
            groups.append(g)
    # Near-duplicates share a number, so the page can hide a whole group at once.
    dup_idx: dict[str, int] = {}
    for r in rows:
        if r["dup_of"]:
            dup_idx.setdefault(r["dup_of"], len(dup_idx))
    cards = []
    for r in rows:
        if r["error"]:
            continue
        verdict = r["verdict"] or "LOW"
        is_dup = 1 if r["dup_of"] else 0
        thumb = f"thumbs/{thumb_name(r['path'])}"
        is_vid = (r["source_type"] == "video_frame")
        # Capture timestamp. Held as 'YYYY-MM-DD HH:MM:SS' so it sorts as plain
        # text down to the minute; rendered as "June 28, 2011 - 09:14".
        iso = r["taken_at"]
        # A date baked into the folder name is dropped from the display: the
        # capture date beside it already says when, so "2011-07-05 - Wyoming"
        # would just print the same information twice.
        folder_shown = strip_folder_date(r["folder"])
        wpx, hpx = r["width"], r["height"]
        res_txt = pretty_resolution(wpx, hpx)
        # The folder takes a line to itself, being the one field of unbounded
        # length. Its title attribute carries the full name when it is elided.
        folder_html = (f'<button type="button" class="folder" '
                       f'title="{html.escape(folder_shown, quote=True)}">'
                       f'{html.escape(folder_shown)}</button>') if folder_shown else ""
        # Date, time and resolution below it, each wrapped so a break can fall
        # between facts but never inside one.
        atoms = spec_atoms(iso, wpx, hpx)
        note_main, note_flag = split_note(r["note"])
        note_html = html.escape(note_main) + (
            f'{NOTE_SEP}<span class="flag">{html.escape(note_flag)}</span>'
            if note_flag else "")
        specs_html = ('<div class="specs">'
                      + " &middot; ".join(f"<span>{html.escape(a)}</span>" for a in atoms)
                      + "</div>") if atoms else ""
        # Everything searchable in one blob: filename, folder (as shown AND as
        # named on disk), every date form, the verdict and the written feedback,
        # so "august 2026", "wyoming", "2011-07-05", "top pick" and "moody
        # landscape" all work. Lowercased here and the query is lowercased in the
        # browser, so every search is case-insensitive in both directions.
        search_blob = html.escape(
            f"{r['folder']} {folder_shown} {r['filename']} {iso or ''} "
            f"{pretty_date(iso)} {pretty_time(iso)} {verdict} "
            f"{res_txt} {r['note'] or ''}".lower(), quote=True)

        # The real file on disk, for the folder link and the copy-path button.
        real = (r["source_video"] or split_virtual_path(r["path"])[0]) if is_vid else r["path"]
        preview = f"previews/{thumb_name(r['path'])}"
        if not (previews_dir / thumb_name(r["path"])).exists():
            preview = ""

        # Escaped like every other attribute. The URL builder percent-encodes
        # the quote as well, so this is the second of two guards rather than
        # the only one - a folder name arrives from a disk, and neither guard
        # is somewhere a future edit should have to remember.
        folder_url = html.escape(win_folder_url(real), quote=True)
        hide_box = "" if omit_hidden else (
                 f'<label class="hide" title="Keep this photograph and its near-duplicates '
                 f'out of the report, the CSV files and Ghost"><input type="checkbox" '
                 f'class="hidebox" aria-label="Hide {html.escape(r["filename"], quote=True)}">'
                 f'hide</label>')
        links = (f'<a href="#" data-view="1">view</a>'
                 f'<a href="{folder_url}">open folder</a>{hide_box}')
        if is_vid:
            vid_badge = ('<span class="badge VIDEO">VIDEO '
                         f'{html.escape(hhmmss(r["timestamp_s"] or 0))}</span>')
            if r["extracted_path"]:
                still_url = html.escape(
                    win_folder_url(r["extracted_path"]), quote=True)
                links += (f'<a href="{still_url}"'
                          f' style="color:#8ff0bd">extracted still</a>')
        else:
            vid_badge = ""

        cards.append(f"""<div class="card{' dup' if is_dup else ''}"
   data-verdict="{html.escape(verdict)}" data-dup="{is_dup}"
   data-dupgroup="{dup_idx.get(r['dup_of'] or r['path'], '')}"
   data-kind="{'video' if is_vid else 'photo'}" data-search="{search_blob}"
   data-date="{html.escape(iso or '', quote=True)}"
   data-sortscore="{(r['composite'] or 0):.4f}"
   data-preview="{html.escape(preview, quote=True)}"
   data-path="{html.escape(real, quote=True)}"
   data-tagkey="{html.escape(r['path'], quote=True)}"
   data-folderurl="{folder_url}"
   data-name="{html.escape(r['filename'], quote=True)}"
   data-folder="{html.escape(folder_shown, quote=True)}"
   data-foldertop="{html.escape(top_folder(r['folder']), quote=True)}"
   data-group="{group_idx[folder_group(r['folder'])]}"
   data-samefolder="{1 if folder_shown == folder_group(r['folder']) else 0}"
   data-thumb="{html.escape(thumb, quote=True)}"
   data-verdicttext="{html.escape(verdict, quote=True)}"
   data-res="{html.escape(res_txt, quote=True)}"
   data-score="{(r['composite'] or 0):.0f}"
   data-note="{html.escape(r['note'] or '', quote=True)}">
  <button class="shot" type="button" aria-label="Open {html.escape(r['filename'], quote=True)}">
    <img loading="lazy" src="{html.escape(thumb)}" alt=""></button>
  <div class="body">
    <div class="top">
      <span>{vid_badge}<span class="badge {verdict.replace(' ', '-')}">{html.escape(verdict)}</span></span>
      <span class="score">{(r['composite'] or 0):.0f}</span>
    </div>
    <div class="name">{html.escape(r['filename'])}{' &middot; near-dup' if is_dup else ''}</div>
    {folder_html}{specs_html}
    <div class="note">{note_html}</div>
    <div class="links">{links}</div>
    <div class="tagwrap"><div class="taglist">
      <input class="taginput" type="text" autocomplete="off" spellcheck="false"
             aria-label="Add a tag to {html.escape(r['filename'], quote=True)}"
             placeholder="add tag, comma or Enter">
    </div></div>
  </div>
</div>""")

    if strong_top:
        stats_html = (
            f"<b>{stats['top']}</b> top picks + <b>{stats['strong']}</b> strong "
            f"= <b>{stats['top'] + stats['strong']}</b> photographs &middot; "
            f"selected from {stats['total']} scored across "
            f"{stats['folders']} folders &middot; "
            f"<b>{stats['extracted']}</b> stills extracted from video"
        )
    else:
        stats_html = (
            f"<b>{stats['total']}</b> scored "
            f"({stats['photos']} photos, {stats['video_frames']} frames from "
            f"{stats['videos']} videos) &middot; "
            f"<b>{stats['top']}</b> top picks &middot; "
            f"<b>{stats['strong']}</b> strong &middot; "
            f"<b>{stats['maybe']}</b> maybe &middot; "
            f"<b>{stats['extracted']}</b> stills extracted from video &middot; "
            f"<b>{stats['dups']}</b> near-duplicates hidden &middot; "
            f"<b>{stats['folders']}</b> folders &middot; "
            f"<b>{stats['errors']}</b> errors"
        )

    # Folder picker. Subfolders are folded into their parent, so choosing
    # "2011-06-28 - Wyoming..." also shows its Old Faithful and Publish frames.
    tops: dict[str, int] = {}
    for r in rows:
        if r["error"]:
            continue
        top = top_folder(r["folder"])
        tops[top] = tops.get(top, 0) + 1
    options = ['<option value="all">All folders '
               f'({len(tops)} folders, {sum(tops.values())} images)</option>']
    # The value stays the real directory name so filtering is exact; only the
    # label loses its date, matching what the cards show.
    for name in sorted(tops, key=lambda n: (strip_folder_date(n).lower(), n)):
        options.append(f'<option value="{html.escape(name, quote=True)}">'
                       f'{html.escape(strip_folder_date(name))} ({tops[name]})</option>')

    # Scope browser storage to this exact report file. Chrome treats every
    # file:// page as one origin, so without this the full report and the
    # shortlist report would fight over the same localStorage entry.
    store_key = "photo_scout_tags_" + hashlib.sha1(
        str(dest.resolve()).encode("utf-8"),
        usedforsecurity=False).hexdigest()[:16]

    pal = folder_palette(folder_outline)
    out = fill_template(HTML_TEMPLATE, {
        "TITLE": ("shortlist (top picks &amp; strong)" if strong_top
                  else "photograph quality report"),
        "HEADING": ('shortlist <span style="font-weight:400;color:#9a9a9a">'
                    '(top picks &amp; strong only)</span>' if strong_top
                    else "photograph quality"),
        "MORE_BANDS": "" if strong_top else (
            '\n    <button data-f="MAYBE">Maybe</button>'
            '\n    <button data-f="LOW">Low</button>'),
        "CARDS": "\n".join(cards),
        "STATS": stats_html,
        "FOLDER_OPTIONS": "\n".join(options),
        "GROUPS_JSON": script_json(groups),
        "HIDDEN_KEY": HIDDEN_KEY,
        "OMIT": "true" if omit_hidden else "false",
        # A report made to leave them out must not list them either.
        "FILE_HIDES": script_json([] if omit_hidden else sorted(hide)),
        "FILE_SHOWS": script_json([] if omit_hidden else sorted(unhide)),
        "SHOWS": "" if omit_hidden else
            '    <span id="shows" role="group" aria-label="Photographs shown" style="display:none">'
            '\n      <button type="button" id="showvis">Visible</button>'
            '\n      <button type="button" id="showhid">Hidden</button>\n    </span>\n',
        "AND_HIDES": "" if omit_hidden else " and hidden photographs",
        "FOLDLINE": pal["line"],
        "FOLDLINEHOVER": pal["hover"],
        "VIEW": "all" if view == "all" else "folders",
        "STORAGE_KEY": store_key,
        "PROJECT_URL": PROJECT_URL,
    })
    dest.write_text(out, encoding="utf-8")


def filter_hidden(rows, root: Path, min_edge: int = MIN_IMAGE_EDGE, quiet: bool = False):
    """
    Drop rows that should not appear in a report: photographs under a hidden
    folder, photographs that are no longer on disk at all, and images below the
    size floor.

    The size check reads the dimensions recorded at scoring time rather than
    reopening every file, so it is free. A row without dimensions is always kept.

    Two mechanisms for the hidden half, because one is not enough:

    * The recorded path is checked against HIDE_DIR_NAME. That catches a folder
      that was already hidden when its contents were scored.
    * The file's existence is checked. This is what makes RENAMING a folder to
      hide_from_photo_scout work. The database stores the path as it was at
      scoring time, so after a rename those rows point at a location that no
      longer exists - there is no text in the row that mentions the new name.
      A row whose file has gone is stale either way, and a report that lists
      photographs which are not in the library is simply wrong.

    If the library root is unreachable - an external drive not plugged in, a
    network share not mounted - the existence half is skipped entirely rather
    than reporting that every photograph has vanished.
    """
    # macOS metadata files an earlier run tried to score: never photographs.
    rows = [r for r in rows if not is_apple_double(r["filename"] or r["path"])]
    by_path = [r for r in rows if not is_hidden(r["rel_path"] or r["path"])]
    hidden_n = len(rows) - len(by_path)
    # Of those, how many came from a video editor's cache rather than a folder
    # someone hid, so the log can say which is which.
    cache_n = sum(1 for r in rows if is_hidden(r["rel_path"] or r["path"])
                  and not any(part.strip().lower() == HIDE_DIR_NAME for part in
                              str(r["rel_path"] or r["path"]).replace("\\", "/").split("/")))

    sized = [r for r in by_path if not (r["width"] and r["height"] and
                                        below_size_floor((r["width"], r["height"]), min_edge))]
    small_n = len(by_path) - len(sized)
    by_path = sized

    root_ok = True
    try:
        root_ok = root.exists()
    except OSError:
        root_ok = False

    missing_n = 0
    if root_ok:
        kept = []
        for r in by_path:
            # Video frames are virtual paths into a clip; judge them by the
            # clip, which is the thing that actually exists on disk.
            real = r["source_video"] or split_virtual_path(r["path"])[0]
            try:
                if Path(real).exists():
                    kept.append(r)
                else:
                    missing_n += 1
            except OSError:
                kept.append(r)          # unreadable is not the same as absent
        by_path = kept
    elif not quiet:
        log(f"Note:      {root} is not reachable, so the report is built from "
            f"the database alone - photographs that have moved or been hidden "
            f"since the last scan may still appear. If you moved the library, give "
            f"its new place with --root.")

    if quiet:
        return by_path
    if hidden_n - cache_n:
        log(f"Hidden:    {hidden_n - cache_n} photographs under {HIDE_DIR_NAME} left out")
    if cache_n:
        log(f"Hidden:    {cache_n} images from video editor cache folders left out")
    if small_n:
        log(f"Hidden:    {small_n} images under the {min_edge}px size floor left out")
    if missing_n:
        log(f"Hidden:    {missing_n} photographs are no longer where they were "
            f"scored (moved, renamed or deleted) and were left out")
    return by_path


def build_reports(cache: Cache, out_dir: Path, root: Path,
                  min_edge: int = MIN_IMAGE_EDGE, view: str = "folders",
                  folder_outline: str = DEFAULT_FOLDER_OUTLINE,
                  strong_top: bool = False, omit_hidden: bool = False) -> None:
    """
    The full report, or with strong_top only the shortlist, under its own file
    names so that neither report replaces the other. omit_hidden leaves the
    photographs hidden in the report out of it altogether, for sharing.
    """
    every = cache.all_rows()
    try:
        import_web_hides(out_dir, every)
    except TagsUnreadable as exc:
        log(f"WARNING:   {exc}, so the choices from your Ghost page were not taken in.")
    rows = filter_hidden(every, root, min_edge)
    tags = load_tags(out_dir)
    was_hidden, returned = load_hide_record(out_dir)
    keys = current_hide_keys(out_dir)
    hidden = with_near_duplicates(rows, keys)
    if hidden:
        log(f"Hidden:    {len(hidden)} photographs hidden in the report are left out of the "
            f"CSV files, near-duplicates included. " + (
                f"They are not in the report either (--omit-hidden), but their images are "
                f"still in {out_dir / 'thumbs'} and previews." if omit_hidden else
                "The Hidden button in the report shows them."))
    elif omit_hidden:
        log(f"NOTE:      --omit-hidden had nothing to leave out: {TAGS_FILE} hides no "
            f"photographs. Tick hide in the report, save the tags and put the file in "
            f"{out_dir} first.")
    # What was unhidden on a Ghost page was unhidden on purpose.
    unhidden = load_unhidden(out_dir) - hidden
    back = {r["path"] for r in rows if r["path"] in was_hidden} - hidden - unhidden
    if back:
        log(f"WARNING:   {len(back)} photographs that were hidden no longer are, "
            f"because {TAGS_FILE} or the near-duplicates have changed:")
        for p in sorted(back)[:10]:
            log(f"             {p}")
        if len(back) > 10:
            log(f"             and {len(back) - 10} more")
        log("           If you didn't mean to show them, hide them again and save the tags. "
            "Publishing to Ghost will ask before it includes them.")
    if root.is_dir():                   # otherwise none of them can be found, moved or not
        note_moved(keys)
    save_hide_record(out_dir, hidden | keys, (returned | was_hidden) - hidden - keys - unhidden)

    # The reports carry every row, so that a photograph can be unhidden there.
    # Everything counted or exported works from what is left.
    page_rows = rows
    rows = [r for r in rows if r["path"] not in hidden]
    if omit_hidden:
        page_rows = rows
    stats = {
        "total": sum(1 for r in rows if not r["error"]),
        "top": sum(1 for r in rows if r["verdict"] == "TOP PICK" and not r["dup_of"]),
        "strong": sum(1 for r in rows if r["verdict"] == "STRONG" and not r["dup_of"]),
        "maybe": sum(1 for r in rows if r["verdict"] == "MAYBE" and not r["dup_of"]),
        "dups": sum(1 for r in rows if r["dup_of"]),
        "folders": len({r["folder"] for r in rows}),
        "errors": sum(1 for r in rows if r["error"]),
        "photos": sum(1 for r in rows if r["source_type"] != "video_frame" and not r["error"]),
        "video_frames": sum(1 for r in rows if r["source_type"] == "video_frame" and not r["error"]),
        "videos": len({r["source_video"] for r in rows if r["source_video"]}),
        "extracted": sum(1 for r in rows if r["extracted_path"]),
    }
    # A shortlisted photograph's near-duplicates stay in the --strong-top report,
    # hidden behind its checkbox as in the full one.
    def listed(some):
        return [r for r in some if not r["error"] and r["verdict"] in SHORTLIST_VERDICTS]
    strong = listed(rows)
    shortlist = [r for r in strong if not r["dup_of"]]

    if strong_top:
        page, table = (out_dir / f"report_strong_top.{ext}" for ext in ("html", "csv"))
        write_html(listed(page_rows), page, stats, view=view, folder_outline=folder_outline,
                   strong_top=True, hide=keys, unhide=unhidden,
                   omit_hidden=omit_hidden)
        write_csv(strong, table, tags)
        log(f"Shortlist report: {page}")
        log(f"  {stats['top']} top picks + {stats['strong']} strong = {len(shortlist)} "
            f"photographs, selected from {stats['total']} scored across "
            f"{stats['folders']} folders.")
        if not shortlist:
            log("  Nothing reached STRONG yet. If the library is fully scored, the "
                "bands may need fitting - run with --calibrate.")
        log(f"CSV:              {table}")
        log("  (report.html, report.csv and shortlist.csv are left as they were)")
        return

    write_html(page_rows, out_dir / "report.html", stats,
               view=view, folder_outline=folder_outline, hide=keys, unhide=unhidden,
               omit_hidden=omit_hidden)
    write_csv(rows, out_dir / "report.csv", tags)
    write_csv(shortlist, out_dir / "shortlist.csv", tags)

    log(f"Report:    {out_dir / 'report.html'}")
    log(f"  NB the report is library-wide: it covers all {stats['folders']} folders "
        f"scored so far, not only the one just processed. It opens on an index "
        f"of your folders; pick one to narrow it.")
    log(f"CSV:       {out_dir / 'report.csv'}")
    log(f"Shortlist: {out_dir / 'shortlist.csv'}  ({len(shortlist)} images)")
    log(f"Stats: {stats}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def overlaps(a: Path, b: Path) -> bool:
    """Whether one folder is the other, or holds it."""
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def library_root(row) -> Optional[str]:
    """The library folder a row was scored under: its path, less its path within it."""
    path, rel = row["path"] or "", row["rel_path"] or ""
    if rel and path.endswith(rel) and path[:-len(rel)].endswith(("/", "\\")):
        return path[: -len(rel)]
    return None


def libraries_in(out_dir: Path) -> list[Path]:
    """The photo libraries an output folder holds scores for. There should be one."""
    db = out_dir / "scores.sqlite3"
    if not db.exists():
        return []
    try:
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            roots = {library_root(r) for r in conn.execute("SELECT path, rel_path FROM photos")}
    except sqlite3.Error:
        return []                       # opening it for the run says what is wrong
    return sorted(Path(r) for r in roots if r)


def has_scores(out_dir: Path) -> bool:
    """Whether anything has been scored in an output folder."""
    db = out_dir / "scores.sqlite3"
    if not db.exists():
        return False
    try:
        with contextlib.closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT 1 FROM photos LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return True                     # unsure, so its ids stay as they are


def mixed_libraries(out_dir: Path) -> bool:
    """Whether an output folder holds more than one library, having named them."""
    known = libraries_in(out_dir)
    if len(known) < 2:
        return False
    log(f"ERROR: {out_dir} holds the scores of more than one library:")
    for k in known:
        log(f"         {k}")
    return True


def from_older_version(out_dir: Path) -> bool:
    """Whether the scores there lack a column this version needs, having said so."""
    def columns(conn):
        return {r[1] for r in conn.execute("PRAGMA table_info(photos)")}

    db = out_dir / "scores.sqlite3"
    if not db.exists():
        return False
    try:
        with contextlib.closing(sqlite3.connect(db)) as conn, \
                contextlib.closing(sqlite3.connect(":memory:")) as fresh:
            fresh.executescript(SCHEMA)
            have = columns(conn)
            if not have or columns(fresh) <= have:
                return False
    except sqlite3.Error:
        return False                    # opening it for the run says what is wrong
    log(f"ERROR: the scores in {out_dir} are from an older version of Photo Scout.")
    log("       Run photo_scout.py with --reset, and the same --out if you use one, to score")
    log(f"       your library once more. Your photographs and {TAGS_FILE} are not touched.")
    return True


class InUse(Exception):
    """Another run is using the output folder."""


@contextlib.contextmanager
def only_run(out_dir: Path):
    """
    Keep an output folder to one run at a time. Raises InUse.

    The operating system holds the lock and lets go of it when the run ends,
    however it ends, so a crash never leaves a folder locked. The file stays: to
    delete it could take it from under a run that is just starting.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    fh = None
    try:
        fh = open(out_dir / LOCK_FILE, "a+b")
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if fh and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            fh.close()
            raise InUse from exc
        # Some network drives have no locks. Go on, as before there were any.
        log(f"Note:      can't tell whether another run is using this output folder ({exc})")
    try:
        yield
    finally:
        if fh:
            fh.close()


def same_folder(a: Path, b: Path) -> bool:
    if os.path.normcase(a) == os.path.normcase(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def is_moved(out_dir: Path, was: Path, root: Path) -> bool:
    """Whether root holds the library scored in out_dir from another folder."""
    # A folder inside the library holds some of its photographs, and one around
    # it all of them, without anything having moved.
    if was.is_dir() and overlaps(was, root):
        return False
    # Paths from another operating system can't be rewritten for this one.
    if ("\\" in str(was)) != ("\\" in str(root)):
        return False
    found, scored = found_at(out_dir, root)
    return scored > 0 and found / scored >= MOVED_LIBRARY_SHARE


def confirm_moved(out_dir: Path, was: Path, root: Path, yes: bool) -> bool:
    """Ask before taking up the library in its new place."""
    log(f"Moved:     this output folder's library was {was}.")
    log(f"           {root} has the same photographs.")
    if still_there(out_dir):
        log("           The old folder still has some too, and only one of them can be used from now on.")
    if yes:
        return True
    answer = ask(f"Type 'yes' to use {root}, keeping scores, tags and hearts: ")
    if answer is None:
        log("           Nobody is here to answer. Add --yes to go on without being asked.")
    return answer == "yes"


def choose_library(given: Optional[str], out_dir: Path, reset: bool,
                   needs_photos: bool, yes: bool = False) -> Optional[Path]:
    """
    The library this run works on, or None, having said why, if it can't go on.

    An output folder holds one library, and remembers which, so --root is only
    needed the first time. Another library is never added to it: its photographs
    would join the report, and the next gallery published, unasked. The same one
    in a new place is welcome, after asking, unless yes.
    """
    known = libraries_in(out_dir)
    if not given and not known:
        log(f"ERROR: nothing has been scored in {out_dir} yet, so --root is needed to say where")
        log(r'       your photographs are, e.g. --root "D:\Photos".')
        return None
    if not (given and reset) and mixed_libraries(out_dir):
        log("       Nothing was changed. An output folder is for one library. To start this one")
        log("       again with one of them, add --root and --reset, which erases the scores in it.")
        log("       Give each of the others its own folder with --out.")
        return None
    root = Path(given).expanduser().resolve() if given else known[0]
    if given and known and not reset and not same_folder(root, known[0]):
        if not root.is_dir():
            log(f"ERROR: root not found: {root}")
            log(f"       This output folder's library is {known[0]}. Leave out --root to use it.")
            return None
        if is_moved(out_dir, known[0], root):
            if confirm_moved(out_dir, known[0], root, yes):
                return root
            log("       Nothing was changed.")
            return None
        inside = known[0] in root.parents
        log(f"ERROR: this output folder already holds the scores for {known[0]}.")
        log(f"       You asked for {root}. Nothing was changed.")
        log(f"       - To score only that folder, use --folder \"{root.relative_to(known[0])}\" "
            "instead of --root." if inside else
            f"       - To score a folder inside {known[0]}, use --folder.")
        log("       - To keep both libraries, add --out with another folder.")
        log(f"       - To replace {known[0]} with this one, add --reset. This erases its scores.")
        if not known[0].is_dir():
            log(f"       {known[0]} is not there any more. If this is the same library in a new place,")
            log("       fewer than half of its photographs are in it, so check the folder.")
        return None
    if not root.is_dir() and (needs_photos or reset or not known):
        log(f"ERROR: root not found: {root}")
        if known:
            log("       Is the drive connected? If you moved the library, give its new place with")
            log("       --root. Its scores, tags and hearts are kept.")
        return None
    return root


# Everything Photo Scout ever writes to its output folder, and so everything
# --reset removes. Anything else in there, tags.json included, is left alone.
OUTPUT_DIRS = ("thumbs", "previews", "extracted_stills", "_frame_tmp", LOG_DIR)
OUTPUT_FILES = ("report.html", "report.csv", "shortlist.csv",
                "report_strong_top.html", "report_strong_top.csv", CALIBRATION_FILE,
                "ghost_dryrun.html", "ghost-quarantine.sh",
                "scores.sqlite3-journal", "scores.sqlite3-wal", "scores.sqlite3-shm",
                "scores.sqlite3")


def run_reset(root: Path, out_dir: Path, assume_yes: bool) -> bool:
    """
    Delete everything this script has produced, so the next run starts clean.

    Deliberately narrow: it works only in an output directory that holds
    scores.sqlite3 and neither contains --root nor sits inside it, never in a
    drive or home root, and removes only the files and folders Photo Scout
    itself makes. A mistyped --out must never become a delete of something else.
    """
    import shutil as _sh

    resolved = out_dir.resolve()
    if overlaps(root, out_dir):
        log(f"Refusing to reset: {out_dir} and the photo library {root} are the same "
            f"folder, or one is inside the other. The library is read-only.")
        return False
    if resolved.parent == resolved or resolved == Path.home().resolve():
        log(f"Refusing to reset: {out_dir} is a filesystem or home root.")
        return False

    if not out_dir.exists() or [p.name for p in out_dir.iterdir()] == [LOCK_FILE]:
        log(f"Nothing to reset - {out_dir} does not exist yet.")
        return True

    # Identify the directory by what's in it rather than by its name, so a custom
    # --out still works. Deleting a directory full of someone else's files because
    # they mistyped --out would be unforgivable, so anything unrecognised is
    # refused outright.
    contents = [p for p in out_dir.iterdir() if p.name != LOCK_FILE]
    ours = (out_dir / "scores.sqlite3").exists()
    if contents and not ours:
        log(f"Refusing to reset: {out_dir} exists but has no scores.sqlite3, so it "
            f"does not look like a photo_scout output directory.")
        log(f"  It contains: {', '.join(sorted(p.name for p in contents)[:6])}"
            f"{' ...' if len(contents) > 6 else ''}")
        log("  Delete it yourself if you're sure, or point --out somewhere else.")
        return False

    scored = thumbs = previews = stills = 0
    total_bytes = 0
    db = out_dir / "scores.sqlite3"
    if db.exists():
        try:
            with contextlib.closing(sqlite3.connect(db)) as conn:
                scored = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        except Exception:
            # This feeds a summary line. No count is a fine answer.
            pass  # nosec B110
    for sub, name in ((out_dir / "thumbs", "thumbs"), (out_dir / "previews", "previews"),
                      (out_dir / "extracted_stills", "stills")):
        if sub.exists():
            n = sum(1 for _ in sub.rglob("*") if _.is_file())
            if name == "thumbs":
                thumbs = n
            elif name == "previews":
                previews = n
            else:
                stills = n
    # The database goes last: it is what marks this folder as ours if the reset
    # has to be run again.
    names = {p.name: p for p in contents}
    doomed = [names[n] for n in OUTPUT_DIRS + OUTPUT_FILES if n in names]
    for f in (f for p in doomed for f in ([p] if p.is_file() else p.rglob("*"))):
        try:
            total_bytes += f.stat().st_size if f.is_file() else 0
        except OSError:
            pass

    log(f"About to delete Photo Scout's results in {out_dir}")
    log(f"  {scored} scored results, {thumbs} thumbnails, {previews} previews, "
        f"{stills} extracted stills")
    log(f"  {total_bytes / 1e6:.0f} MB total, including any saved calibration")
    log("  Your photographs and video are NOT in this directory and are not affected.")

    keep = out_dir / TAGS_FILE
    if keep.exists():
        log(f"  {TAGS_FILE} will be PRESERVED - tags are your work, not output.")

    others = sorted(n for n, p in names.items()
                    if p not in doomed and n not in (TAGS_FILE, HIDDEN_FILE, LIBRARY_FILE)
                    and not n.startswith("psc-web-hidden"))
    if others:
        log(f"  Left alone, since Photo Scout did not make them: {', '.join(others[:6])}"
            f"{' ...' if len(others) > 6 else ''}")

    if not assume_yes:
        try:
            answer = input("Type 'yes' to delete and start over: ").strip().lower()
        except EOFError:
            answer = ""
        if answer != "yes":
            log("Canceled - nothing was deleted.")
            return False

    # Windows will not delete a file another program has open - a run still in
    # progress, or report.csv in Excel. Renaming a file to its own name fails the
    # same way but changes nothing, so that is found before anything is gone.
    # tags.json is never touched, not even to put it back.
    doing = "nothing was deleted"
    try:
        for p in doomed:
            if p.is_file():
                os.replace(p, p)
        doing = "the reset is incomplete - run it again"
        for p in doomed:
            if p.is_dir() and not p.is_symlink():
                _sh.rmtree(p)
            else:
                p.unlink()
    except OSError as exc:
        log(f"Could not reset: {exc}")
        log(f"  Close whatever is using {out_dir}; {doing}.")
        return False

    if keep.exists():
        log(f"Deleted. {TAGS_FILE} kept; starting from scratch otherwise.")
    else:
        log("Deleted. Starting from scratch.")
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root",
                    help=r'Photo library to score, e.g. /path/to/photos or "D:\Photos". '
                         r'Needed the first time; after that the output folder remembers it. '
                         r'An output folder holds one library. READ-ONLY: nothing is ever written, changed or deleted '
                         r'inside it.')
    ap.add_argument("--out", metavar="DIR",
                    help="Where to keep scores, thumbnails, previews and reports, for one "
                         "library. "
                         "Defaults to a '_photo_scout' folder beside this script. "
                         "Must not be inside --root, or contain it.")
    ap.add_argument("--folder", help="Score only this subfolder of the library")
    ap.add_argument("--limit", type=int, help="Stop after N new images (for testing)")
    ap.add_argument("--rescore", action="store_true",
                    help="Run the models on every photograph again, even ones already "
                         "scored. Slow; uses the GPU if there is one.")
    ap.add_argument("--reset", action="store_true",
                    help="Delete all previous results (scores, thumbnails, previews, "
                         "calibration) and start over. Only ever removes the script's "
                         "own output directory; your photographs are untouched.")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="Answer yes to every question: deleting the results with --reset, and "
                         "keeping the scores of photographs that were renamed or moved")
    ap.add_argument("--workers", type=int, metavar="N",
                    help=f"How many photographs to read and measure at a time (default: about one "
                         f"for each processor core, up to {MAX_WORKERS}). Lower it to keep the "
                         f"computer free for other work. Scores are the same either way")
    ap.add_argument("--report-only", action="store_true", help="Rebuild reports, score nothing")
    ap.add_argument("--strong-top", action="store_true",
                    help="Write a report of only the TOP PICK and STRONG photographs, as "
                         "report_strong_top.html and .csv, instead of the full report. "
                         "Add --report-only to make it from what is already scored.")
    ap.add_argument("--omit-hidden", action="store_true",
                    help="Leave the photographs hidden in the report (saved in tags.json) out "
                         "of the report file altogether, along with the hide boxes and the "
                         "Visible and Hidden buttons, so it can be shared. Run again without it to get them "
                         "back.")
    ap.add_argument("--calibrate", action="store_true",
                    help="Refit the score curve to your library now, rather than when "
                         "it has next grown by 10%%. Use it after changing the weights "
                         "or BAND_QUANTILES. Seconds; loads no models.")
    ap.add_argument("--no-calibrate", action="store_true",
                    help="Do not calibrate automatically after scoring. Scores will "
                         "use the shipped defaults, which squash most libraries.")
    ap.add_argument("--no-musiq", action="store_true",
                    help="Skip the MUSIQ model and score on LAION and subject alone "
                         "(faster on a CPU)")
    ap.add_argument("--no-thumbs", action="store_true", help="Skip contact-sheet thumbnails")
    ap.add_argument("--no-previews", action="store_true",
                    help="Skip the larger JPEGs the lightbox displays (saves disk, "
                         "but clicking a photo will have nothing to show)")
    ap.add_argument("--view", choices=("folders", "all"), default="folders",
                    help="Which view the report opens on: an index of folders "
                         "(default) or every photograph on one page. Whichever "
                         "you pick in the report itself is remembered after that")
    ap.add_argument("--folder-outline", default=DEFAULT_FOLDER_OUTLINE,
                    metavar="HEX",
                    help=f"Outline color of the folder tiles, a hex value like "
                         f"{DEFAULT_FOLDER_OUTLINE} (the default). A color too "
                         f"dark to see against the card is lifted until it is")
    ap.add_argument("--min-edge", type=int, default=MIN_IMAGE_EDGE, metavar="PX",
                    help=f"Ignore any image or clip whose shorter side is under PX "
                         f"pixels - icons, emoji, memes, web thumbnails and the like "
                         f"(default {MIN_IMAGE_EDGE}). Use 0 to score everything. "
                         f"This is a filter, not a scoring factor: resolution never "
                         f"changes a photograph's score.")
    ap.add_argument("--no-dedup", action="store_true", help="Skip near-duplicate grouping")
    ap.add_argument("--no-video", action="store_true", help="Stills only; ignore video files")
    ap.add_argument("--video-every", type=float, default=VIDEO_SAMPLE_SECONDS,
                    metavar="SEC", help=f"Sample one video frame every SEC seconds "
                                        f"(default {VIDEO_SAMPLE_SECONDS:g})")
    ap.add_argument("--no-extract", action="store_true",
                    help="Score video frames but don't export full-resolution stills")
    ap.add_argument("--device", help="Force torch device: cuda / cpu")
    ap.add_argument("--verbose", action="store_true", help="Print full tracebacks on error")
    args = ap.parse_args(argv)
    printable_output()

    # This value is written into the report's stylesheet, so it is checked
    # before anything else happens rather than throwing from inside the
    # report writer after a long scoring run. Nothing but a hex color gets
    # through: folder_palette rebuilds the string from parsed numbers, so a
    # value carrying CSS of its own cannot survive the trip.
    if not outline_ok(args.folder_outline):
        log(f"ERROR: --folder-outline {args.folder_outline!r} is not a color.")
        log("       Wanted a hex value like #b09468 or #b96, and nothing else.")
        return 2

    if args.workers is not None and args.workers < 1:
        log("ERROR: --workers needs to be 1 or more.")
        return 2

    out_dir = Path(args.out).expanduser().resolve() if args.out else DEFAULT_OUT_DIR
    # Reports and calibration work from what is saved, so the drive can be away.
    root = choose_library(args.root, out_dir, args.reset,
                          needs_photos=not (args.report_only or args.calibrate), yes=args.yes)
    if root is None or (not args.reset and from_older_version(out_dir)):
        return 2

    # The photo library is read-only input. Refuse to put working files in it,
    # so scores, thumbnails and previews can never end up among the originals.
    # Nor may the library sit inside the output folder, where --reset works.
    if overlaps(root, out_dir):
        log(f"ERROR: the output directory {out_dir} and the photo library {root}")
        log("       overlap: they are the same folder, or one is inside the other. The")
        log("       library is treated as read-only. Pass --out with a location outside")
        log("       it, or omit --out to use the default:")
        log(f"       {DEFAULT_OUT_DIR}")
        return 2

    try:
        with only_run(out_dir):
            return run_in(root, out_dir, args, sys.argv[1:] if argv is None else argv)
    except InUse:
        log(f"ERROR: another run of Photo Scout is using {out_dir}.")
        log("       Nothing was changed. Wait for it to finish. To work on another library at the")
        log("       same time, give that one an output folder of its own with --out.")
        return 2


def run_in(root: Path, out_dir: Path, args, argv: list[str]) -> int:
    """The run itself, with the output folder to itself."""
    known = libraries_in(out_dir)
    was = known[0] if known and not same_folder(root, known[0]) else None
    try:
        library = load_library(out_dir)
    except LibraryUnreadable as exc:
        explain_library_unreadable(exc)
        return 2
    fresh = not library.file.exists()
    followed = bool(args.reset and was and is_moved(out_dir, was, root))
    if (fresh and not has_scores(out_dir)) or (args.reset and was and not followed):
        # Nothing of this library has been published, so its ids can be its own.
        library, fresh = Library(out_dir, secrets.token_hex(4)), True
    if args.reset:
        if not run_reset(root, out_dir, args.yes):
            return 1
        if followed:
            library.note_home(was, root)
            fresh = True
    global RUN
    with logging_to(out_dir / LOG_DIR, argv):
        log(f"Library (read-only): {root}")
        log(f"Output:              {out_dir}")
        if fresh:
            library.save()
        cache = Cache(out_dir / "scores.sqlite3")
        # The run is timed from here, and summarized at the end - or at Ctrl+C,
        # with the time so far, before the "progress is saved" message.
        RUN = RunSummary()
        moved = bool(was and not args.reset)
        if moved:
            with RUN.stage("Library move"):
                move_library(cache, out_dir, was, root, library)
        follow_tags(out_dir, root, library,
                    {r["source_video"] or r["path"] for r in cache.all_rows()})

        # A saved calibration applies to every mode, so newly scored photos are
        # judged on the same scale as everything already in the database.
        existing_cal = None if args.calibrate else load_calibration(out_dir)

        try:
            rc = run_modes(args, root, out_dir, cache, existing_cal, moved)
        except KeyboardInterrupt:
            RUN.log(stopped=True)
            raise
        except ModelUnavailable as exc:
            for line in f"ERROR: {exc}".splitlines():
                log(line)
            log("Photo Scout downloads its models the first time it scores. Check your")
            log("internet connection, then run the same command again. Anything already")
            log("scored is saved.")
            return 1
        except Stopped:
            log("Stopped. Nothing was changed.")
            return 1
        except TagsUnreadable as exc:
            log(f"ERROR: {exc}.")
            log("       Photographs have been renamed, and without that file there's no telling which")
            log("       are hidden. Nothing was changed. Fix it, or remove it if you hide nothing, then")
            log("       run the same command again.")
            return 1
        finally:
            cache.close()             # Windows cannot delete or move an open file
        if rc == 0:
            RUN.log()
        return rc


def run_modes(args, root: Path, out_dir: Path, cache: "Cache",
              existing_cal: Optional[dict], library_moved: bool = False) -> int:
    """The work itself, one stage at a time, each timed into RUN."""
    def reports():
        with RUN.stage("Reports"):
            build_reports(cache, out_dir, root, args.min_edge,
                          view=args.view, folder_outline=args.folder_outline,
                          strong_top=args.strong_top, omit_hidden=args.omit_hidden)

    def stills():
        if not args.no_extract and not args.no_video and root.is_dir() and have_ffmpeg():
            with RUN.stage("Video stills"):
                written = run_extraction(cache, out_dir)
            if not written:
                RUN.drop("Video stills")

    if (args.calibrate or args.report_only) and not args.no_dedup and cache.has_dups():
        run_dedup(cache, root, args.min_edge)

    if args.calibrate:
        RUN.idle = "refitting the score curve"
        log("Running on: no models loaded - refitting the score curve")
        with RUN.stage("Calibration"):
            if run_calibrate(cache, out_dir) is None:
                log("The " + ("curve already saved" if load_calibration(out_dir)
                              else "default scale") + " stays in use.")
            run_regrade(cache)
        stills()
        reports()
        return 0

    # Scores, verdicts and card text follow the script's settings as they are
    # now - weights, penalties, floors, bands - so a change to any of them
    # takes effect on this run, with nothing to remember to do.
    run_regrade(cache, quiet=True)

    if args.report_only:
        RUN.idle = "reports only"
        log("Running on: no models loaded - reports only")
    else:
        with RUN.stage("Scoring") as entry:
            try:
                run_scoring(root, out_dir, cache, args, library_moved)
            finally:
                # Filled in on the way out either way, so a run stopped with
                # Ctrl+C still says how far it got. The rate is over the
                # scoring itself, not the model loading before it, so it
                # means the same on a run of ten as of ten thousand.
                if RUN.scored:
                    entry[2] = (f"{RUN.scored:,} image{'s' if RUN.scored != 1 else ''}, "
                                f"{RUN.scored / max(RUN.scoring_secs, 1e-6):.1f} per second")
                elif RUN.idle:
                    entry[0], entry[2] = "Library check", "nothing new to score"
        if not args.no_dedup:
            with RUN.stage("Duplicates"):
                run_dedup(cache, root, args.min_edge)
        # Calibrate before extraction, not after: which video frames are worth
        # pulling out at full resolution depends on the scores, so they need to
        # be on the final scale first.
        if not args.no_calibrate:
            with RUN.stage("Calibration"):
                refit = auto_calibrate(cache, out_dir, existing_cal)
            if not refit:
                RUN.drop("Calibration")
        stills()

    reports()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Interrupted - progress is saved. Re-run the same command to continue.")
        sys.exit(130)
