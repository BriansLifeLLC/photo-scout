# Installing Photo Scout

Every step from a bare computer to a first report, on the command line.

> **These instructions are in beta.** They still need testing on more computers,
> especially new Windows installs, Debian and macOS. So far, the only NVIDIA card
> Photo Scout has been tested on is an RTX 3080, so reports from other cards, and from
> anyone using the `cu126` build, are especially helpful. Whether it worked or not,
> please [open an issue](https://github.com/BriansLifeLLC/photo-scout/issues) with your
> operating system, graphics card, the command you ran and what it printed.

| | |
|---|---|
| [Before you start](#before-you-start) | what you need |
| [Windows](#windows) | step by step, in PowerShell |
| [Debian and Ubuntu](#debian-and-ubuntu) | step by step, in a terminal |
| [macOS](#macos) | what differs |
| [Which PyTorch build?](#which-pytorch-build) | matching it to your graphics card |
| [Your first run](#your-first-run) | scoring one folder |
| [Coming back later](#coming-back-later) | after closing the terminal |
| [Updating](#updating) | newer versions |
| [Optional parts](#optional-parts) | S3 hosting, hearts, Workers, tests |
| [Versions and checksums](#versions-and-checksums) | why the version floors exist |
| [Troubleshooting](#troubleshooting) | when a step fails |
| [Uninstalling](#uninstalling) | removing everything |

---

## Before you start

| | |
|---|---|
| Python | 3.11 or newer. 3.12 is the version the tests run on |
| System | Windows, Linux or macOS, 64-bit |
| Graphics card | Optional. An NVIDIA card is roughly 6x faster; without one it runs on the processor |
| Memory | 8 GB of RAM. Scoring uses about 3 GB, or 4 GB with 200-megapixel photographs |
| Graphics card memory | 4 GB or more (estimated). It doesn't depend on photograph size |
| Disk | ~2 GB for the models, 1 GB for the Python packages (several more for an NVIDIA build), plus ~300 KB per photograph |
| Internet | For the install, and for the first run, which downloads the models |

Four things get installed:

- **Python**, which runs Photo Scout.
- **pip**, which installs Python packages. It comes with Python.
- **Git**, which downloads Photo Scout and its updates.
- **ffmpeg**, which reads video. Without it, only photographs are scored.

The Python packages go in a **virtual environment**: a folder, `.venv`, that keeps
them apart from everything else on the computer.

**Keep Photo Scout outside your photo library.** Otherwise gigabytes of packages
land in a folder that is probably backed up or synced.

---

## Windows

### 1. Open PowerShell

Press Start, type `PowerShell`, press Enter. It does not need to run as
administrator; Windows may ask for approval during step 2.

### 2. Install Python, Git and ffmpeg

```powershell
winget install --exact --id Python.Python.3.12
winget install --exact --id Git.Git
winget install --exact --id Gyan.FFmpeg
```

**Close PowerShell and open it again**, so it can find them.

No `winget`? Download them from [python.org](https://www.python.org/downloads/windows/)
(tick **Add python.exe to PATH**), [git-scm.com](https://git-scm.com/download/win)
and [ffmpeg.org](https://ffmpeg.org/download.html). Avoid the Microsoft Store build
of Python: it is sandboxed, which causes odd file-permission behavior with large
libraries.

### 3. Check them

```powershell
py -3.12 --version
git --version
ffmpeg -version
ffprobe -version
```

Each should print a version. ffprobe comes with ffmpeg, and both are needed.

### 4. Download Photo Scout

```powershell
cd $HOME
git clone https://github.com/BriansLifeLLC/photo-scout.git
cd photo-scout
```

### 5. Create the virtual environment and turn it on

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
```

The prompt now starts with `(.venv)`. If PowerShell says **running scripts is
disabled on this system**, allow them for this window and activate again:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.venv\Scripts\Activate.ps1
```

### 6. Check and update pip

```powershell
python -m pip --version
python -m pip install --upgrade pip
```

If it says `No module named pip`, run `python -m ensurepip --upgrade`, then repeat.

### 7. Install PyTorch

PyTorch runs the models. Do this before step 8. Run **one** of these:

```powershell
# NVIDIA card, driver 580 or newer
pip install torch --index-url https://download.pytorch.org/whl/cu130

# Older NVIDIA card or driver
pip install torch --index-url https://download.pytorch.org/whl/cu126

# No NVIDIA card
pip install torch
```

`nvidia-smi` shows the card and driver version; see
[Which PyTorch build?](#which-pytorch-build)

### 8. Install everything else

```powershell
pip install -r requirements.txt
```

### 9. Check the result

```powershell
python -c "import torch; print(torch.__version__, '| built for CUDA:', torch.version.cuda, '| GPU usable:', torch.cuda.is_available())"
python photo_scout.py --help
```

The first line should match your computer; the version number may be newer:

| It prints | Meaning |
|---|---|
| `2.14.1+cu130 ... GPU usable: True` | The NVIDIA card will be used |
| `2.14.1+cpu ... GPU usable: False` | The processor will be used. With an NVIDIA card, see [GPU usable: False](#gpu-usable-false) |

The second prints the list of options. Continue with
[Your first run](#your-first-run).

---

## Debian and Ubuntu

For Debian 12 or newer, Ubuntu 24.04 or newer, and systems based on them.

### 1. Install Python, pip, Git and ffmpeg

```bash
sudo apt update
sudo apt install python3 python3-venv python3-pip git ffmpeg
```

### 2. Check them

```bash
python3 --version
python3 -m pip --version
git --version
ffmpeg -version
ffprobe -version
```

Python must be 3.11 or newer. Ubuntu 22.04 comes with 3.10, which is too old; see
[Python is older than 3.11](#python-is-older-than-311).

### 3. Download Photo Scout

```bash
cd ~
git clone https://github.com/BriansLifeLLC/photo-scout.git
cd photo-scout
```

### 4. Create the virtual environment and turn it on

```bash
python3 -m venv .venv
source .venv/bin/activate
```

The prompt now starts with `(.venv)`, and `python` and `pip` mean the ones in it.
Never use `sudo` with pip.

### 5. Check and update pip

```bash
python -m pip --version
python -m pip install --upgrade pip
```

### 6. Install PyTorch

PyTorch runs the models. Do this before step 7. Run **one** of these:

```bash
# NVIDIA card, driver 580 or newer
pip install torch --index-url https://download.pytorch.org/whl/cu130

# Older NVIDIA card or driver, including the driver Debian 12 and 13 supply
pip install torch --index-url https://download.pytorch.org/whl/cu126

# No NVIDIA card
pip install torch --index-url https://download.pytorch.org/whl/cpu
```

`nvidia-smi` shows the driver version; see
[Which PyTorch build?](#which-pytorch-build) On Linux, a plain `pip install torch`
downloads several gigabytes of NVIDIA files whether or not you have the card.

### 7. Install everything else

```bash
pip install -r requirements.txt
```

### 8. Check the result

```bash
python -c "import torch; print(torch.__version__, '| built for CUDA:', torch.version.cuda, '| GPU usable:', torch.cuda.is_available())"
python photo_scout.py --help
```

With an NVIDIA card, the first line must end in `GPU usable: True`. If not, see
[GPU usable: False](#gpu-usable-false). Without one, `False` is correct. The second
prints the list of options. Continue with [Your first run](#your-first-run).

---

## macOS

With [Homebrew](https://brew.sh):

```bash
brew install python@3.12 git ffmpeg
```

Then follow [Debian and Ubuntu](#debian-and-ubuntu) from step 3, with two changes:
create the environment with `python3.12 -m venv .venv`, and install PyTorch with a
plain `pip install torch`. Scoring runs on the processor, including on Apple Silicon.

---

## Which PyTorch build?

- **`cu130`** if your card and driver support it.
- **`cu126`** for older cards, or drivers that can't run CUDA 13.
- **Not `cu128`**, which stops at torch 2.11. Photo Scout needs 2.13 or newer.

To find out which applies, run `nvidia-smi`. It shows the card and the **Driver
Version**.

| You have | Use |
|---|---|
| GTX 16 series, or RTX 20 series or newer, with driver 580 or newer | `cu130` |
| A driver from 525 to 579 | `cu126`, or update the driver and use `cu130` |
| RTX 50 series | `cu130`; update the driver if it is older than 580 |
| GTX 900 or GTX 10 series | `cu126` |
| `nvidia-smi` not found | Install the driver if you have an NVIDIA card; otherwise the build for no NVIDIA card |

The name goes at the end of the address:
`pip install torch --index-url https://download.pytorch.org/whl/cu126`.

- **Photo Scout works with either.** It needs a recent enough torch, not a particular
  CUDA version. Only `cu130` has been tried on a real card so far.
- **The CUDA Toolkit is not needed.** PyTorch brings the CUDA libraries it uses.
- **Keep the NVIDIA driver up to date**, whichever build you use. Driver updates
  include security fixes.
- To see which versions a build offers:
  `pip index versions torch --index-url https://download.pytorch.org/whl/cu130`

**Installing the driver**

- **Windows:** from [nvidia.com/drivers](https://www.nvidia.com/drivers).
- **Ubuntu:** `sudo ubuntu-drivers install`, then restart.
- **Debian:** follow the [Debian wiki](https://wiki.debian.org/NvidiaGraphicsDrivers).
  The driver is in the `non-free` section, which has to be turned on first.
  `nvidia-smi` is a separate package of that name.

---

## Your first run

From the `photo-scout` folder with `(.venv)` showing, try 50 photographs from one
folder. `--root` is your whole library, and `--folder` is a folder inside it.

Windows:

```powershell
python photo_scout.py --root "D:\Photos" --folder "2011-06-28 Yellowstone" --limit 50
start _photo_scout\report.html
```

Linux:

```bash
python photo_scout.py --root ~/Pictures --folder "2011-06-28 Yellowstone" --limit 50
xdg-open _photo_scout/report.html
```

The first run downloads the models, about 2 GB, and keeps them. After that, scoring
works offline. Your photographs are only ever read; everything is written to
`_photo_scout` beside the script. That folder remembers your library, so later runs don't
need `--root`.

If the results look reasonable, score the whole library by leaving off `--folder`
and `--limit`. Ctrl+C stops it, and the same command resumes.

Without an NVIDIA card, `--no-musiq` saves about a third of the time. MUSIQ is one of
the two models that rate how good a photograph looks: it reads the whole frame in
detail, and was trained on ratings from a photography contest site. Without it, the
other model, LAION, sets that part of the score alone. The README
[explains both](README.md#aesthetic-default-weight-85-laion-40-musiq-45).

The README covers the rest, starting with [Use](README.md#5-use).

---

## Coming back later

The virtual environment is on only in the terminal where you activated it. In a new
one:

```powershell
# Windows
cd $HOME\photo-scout
.venv\Scripts\Activate.ps1
```

```bash
# Linux and macOS
cd ~/photo-scout
source .venv/bin/activate
```

`deactivate` turns it off.

---

## Updating

With the environment on:

```bash
git pull
pip install -r requirements.txt
```

Then repeat the check from the last install step. With an NVIDIA card, if it no
longer says `GPU usable: True`, the update replaced PyTorch. Put the right build
back (`cu126` if that is the one you use), **after** `requirements.txt` rather than
before:

```bash
pip uninstall -y torch
pip install torch --index-url https://download.pytorch.org/whl/cu130
```

Uninstall first, or pip may decide that the build you have is good enough and keep it.

---

## Optional parts

None of these are needed to score photographs.

| Part | Install | Guide |
|---|---|---|
| Gallery images on S3 or B2 | `pip install -r requirements-s3.txt` | [README, section 12](README.md#hosting-images-on-s3-or-b2) and [worker/IMAGES.md](worker/IMAGES.md) |
| Heart buttons | Docker, on your server | [DEPLOY_hearts.md](DEPLOY_hearts.md) |
| Link previews | A Cloudflare Worker | [worker/README.md](worker/README.md) |
| Running the tests | Extra packages | [CONTRIBUTING.md](CONTRIBUTING.md#running-the-tests) |

**Publishing to Ghost** needs no extra packages, but it does need a
[Ghost](https://ghost.org) site that allows Admin API access, also known as "Custom integrations" in Ghost parlance: one you host yourself, or
a Ghost(Pro) plan that includes it, which means Publisher or higher, not Starter. Plans
change, so check [Ghost's pricing page](https://ghost.org/pricing/) first. See
[README, section 12](README.md#12-publishing-to-the-web).

---

## Versions and checksums

**The minimum versions in `requirements.txt` are for security.** Photo Scout opens
files it did not create, so the packages that read them need to be current. Each
minimum is the lowest release with no known advisory against it.

- **Pillow 13:** every earlier release has more open advisories. One,
  CVE-2026-137940, has no fix yet. It is in ImageMath, which Photo Scout does not
  use, but `pip-audit` will list it.
- **rawpy 0.28 and pillow-heif 1.8.1:** each includes its own copy of a C decoder
  (LibRaw, and libheif with libde265), and earlier releases include copies with
  published CVEs. `pip-audit` can't see those, so these two are checked by hand.
- **transformers 5.25:** the first release clear of open advisories.

To check your own environment:

```bash
pip install pip-audit
pip-audit
```

Keep ffmpeg up to date too: `winget upgrade Gyan.FFmpeg` on Windows, or
`sudo apt upgrade` on Debian and Ubuntu.

**The models are pinned.** CLIP is loaded from one exact commit, and the LAION and
MUSIQ files are checked against a SHA-256 before they are loaded. If LAION does not
match, the run stops; if MUSIQ does not, the run continues without it. Either way it
says so. If a file is ever legitimately republished, `PHOTO_SCOUT_LAION_SHA256` or
`PHOTO_SCOUT_MUSIQ_SHA256` overrides the expected value.

---

## Troubleshooting

### `python` opens the Microsoft Store, or is not recognized

Windows has a placeholder named `python`. Use `py -3.12` to create the environment;
once it is on, `python` means the right one. If `py` is not recognized either, close
and reopen PowerShell, then install Python again from python.org.

### `running scripts is disabled on this system`

See [Windows, step 5](#5-create-the-virtual-environment-and-turn-it-on).

### `externally-managed-environment`

The virtual environment is not on, so pip is trying to change the system's own
Python. Run `source .venv/bin/activate` and try again. Don't use
`--break-system-packages`.

### `ensurepip is not available`

`python3-venv` is missing. Install it, delete the half-made environment, and create
it again:

```bash
sudo apt install python3-venv
rm -r .venv
python3 -m venv .venv
```

### Python is older than 3.11

Often seen as `No matching distribution found` for rawpy or Pillow. Upgrading the
system is the cleanest fix. On Ubuntu 22.04, the deadsnakes archive, run by
volunteers rather than by Ubuntu, has newer versions:

```bash
sudo add-apt-repository ppa:deadsnakes/ppa
sudo apt update
sudo apt install python3.12 python3.12-venv
python3.12 -m venv .venv
```

### GPU usable: False

With an NVIDIA card, look at the rest of the line:

- **`built for CUDA: None`:** this is the build for the processor, which is what a
  plain `pip install torch` gives you on Windows. Replace it, with `cu126` in place
  of `cu130` for an older card or driver:

  ```bash
  pip uninstall -y torch
  pip install torch --index-url https://download.pytorch.org/whl/cu130
  ```

- **`built for CUDA: 13.0`:** the build is right, but the driver is missing or too
  old. Run `nvidia-smi` and see [Which PyTorch build?](#which-pytorch-build)

Let the address choose the version: the newest PyTorch release often has no NVIDIA
build yet, so an older number than PyPI's is expected.

Photo Scout still works without the card, only slower.

### `AssertionError: Torch not compiled with CUDA enabled`

Not a hardware fault. It is the build for the processor; see
[GPU usable: False](#gpu-usable-false).

### `RuntimeError: operator torchvision::nms does not exist`

torch and torchvision don't match. Photo Scout doesn't need torchvision:

```bash
pip uninstall -y torchvision
```

If something else does, install both together so pip can match them:

```bash
pip uninstall -y torch torchvision
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu130
```

### `ffmpeg/ffprobe not found on PATH`

Install ffmpeg, then open a new terminal. Both `ffmpeg -version` and
`ffprobe -version` must work. Photographs are scored either way.

Problems after the install are in the README's
[Troubleshooting](README.md#13-troubleshooting).

---

## Uninstalling

1. Delete the `photo-scout` folder. This includes your scores and reports, in
   `_photo_scout`. Your photographs are not in it.
2. Delete the models: the `.cache/photo_scout` folder in your home folder, and
   `models--openai--clip-vit-large-patch14` in `.cache/huggingface/hub`.
