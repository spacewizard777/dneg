#!/usr/bin/env python3
"""dneg - consistent digital negatives for alternative processes (cyanotype, pt/pd, ...).

  dneg make PROCESS IMAGE [--kind auto|neg-raw|pos-raw|pos] [--page letter] [--out DIR]
  dneg target PROCESS [--page letter] [--out DIR]   21-step calibration negative (through the current curve)
  dneg palette [--out DIR]                          ink-colour palette negative (pick a UV-blocking colour)
  dneg calibrate PROCESS SCAN [--box x,y,w,h] [--csv FILE] [--dry-run]
  dneg show PROCESS                                 print the process profile and curve

Pipeline (same every time, so results are repeatable):
  source -> gray positive G (gamma-2.2 gray, the B&S/Photoshop "Gray Gamma 2.2" working space)
         -> process curve (on the positive; or on the negative if the profile says so)
         -> invert -> ink colour -> mirror (emulsion-to-emulsion contact) -> page with 21-step wedge + label
Processes live in processes/<name>.json next to this script. Calibration rewrites the curve from a
scanned contact print of `dneg target`, and keeps the history.
"""
import argparse, datetime, glob, json, os, re, shutil, struct, subprocess, sys, tempfile
import numpy as np, cv2, tifffile
from scipy.interpolate import CubicSpline, PchipInterpolator

HERE = os.path.dirname(os.path.realpath(__file__))
PROC_DIR = os.environ.get("DNEG_PROCESSES") or os.path.join(HERE, "processes")
SRGB_ICC = "/usr/share/color/icc/colord/sRGB.icc"
RAW_EXT = {".arw", ".dng", ".nef", ".cr2", ".cr3", ".raf", ".orf", ".rw2", ".pef", ".srw"}
NEG_ROOT = os.path.expanduser(os.environ.get("DNEG_NEG_ROOT", "~/Pictures/negatives"))   # where film-negative camera scans live (for --kind auto)
PAGES = {"letter": (8.5, 11.0), "a4": (8.27, 11.69), "8x10": (8.0, 10.0), "4x6": (4.0, 6.0),
         "5x7": (5.0, 7.0), "11x14": (11.0, 14.0), "13x19": (13.0, 19.0)}
STEPS = 21

# ---------------------------------------------------------------- tone helpers
def srgb_to_lin(v):
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)

def lin_to_srgb(v):
    v = np.clip(v, 0, 1)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * v ** (1 / 2.4) - 0.055)

def Y_to_L(Y):
    Y = np.clip(Y, 0, None)
    return np.where(Y > 216 / 24389, 116 * np.cbrt(Y) - 16, Y * 24389 / 27)

def read_acv(path):
    """Photoshop .acv -> list of (input, output) in 0..255 for the composite curve."""
    d = open(path, "rb").read()
    _, n = struct.unpack(">HH", d[:4]); k = struct.unpack(">H", d[4:6])[0]
    pts = [struct.unpack(">HH", d[6 + 4 * j: 10 + 4 * j]) for j in range(k)]
    return [(x, y) for y, x in pts]          # acv stores (output, input)

class Curve:
    """kind 'spline' = Photoshop-style natural cubic through points (as Curves dialog);
       kind 'pchip' = monotone interpolation of dense calibrated samples."""
    def __init__(self, points, kind="spline"):
        p = np.array(sorted(points), float) / 255.0
        self.points, self.kind = points, kind
        if len(p) < 3 or kind == "pchip":
            self.f = PchipInterpolator(p[:, 0], p[:, 1], extrapolate=True)
        else:
            self.f = CubicSpline(p[:, 0], p[:, 1], bc_type="natural")
        x = np.linspace(0, 1, 4096)
        self.lut = np.clip(self.f(x), 0, 1)
    def __call__(self, v):
        return np.interp(v, np.linspace(0, 1, 4096), self.lut)

CURVE_DIRS = [os.environ.get("DNEG_CURVES", ""), os.path.expanduser("~/.config/dneg/curves"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "curves"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "curves", "bostick")]

def find_curve(name):
    for d in CURVE_DIRS:
        if d and os.path.exists(os.path.join(d, name)):
            return os.path.join(d, name)
    return None

def process_curve(proc):
    """Calibrated profiles carry their own points. Starting profiles point at a vendor .acv
    (e.g. Bostick & Sullivan's), which the user downloads and drops in a curves directory."""
    c = proc["curve"]
    if c.get("points"):
        return Curve(c["points"], c.get("kind", "spline"))
    acv = c.get("acv")
    path = find_curve(acv) if acv else None
    if not path:
        sys.exit(f"curve file '{acv}' not found. Download it (see README: Curves) and put it in one of:\n  "
                 + "\n  ".join(d for d in CURVE_DIRS if d) + "\n(or set DNEG_CURVES=/path/to/dir)")
    return Curve(read_acv(path), c.get("kind", "spline"))

def load_process(name):
    path = name if name.endswith(".json") else os.path.join(PROC_DIR, name + ".json")
    if not os.path.exists(path):
        sys.exit(f"no process '{name}'. Have: " + ", ".join(sorted(os.path.basename(p)[:-5] for p in glob.glob(PROC_DIR + "/*.json"))))
    return json.load(open(path)), path

# ---------------------------------------------------------------- sources -> gray positive G
def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode: sys.exit(f"failed: {' '.join(cmd)}\n{r.stderr[-800:]}")
    return r.stdout

def read_tiff_float(path):
    a = tifffile.imread(path).astype(np.float32)
    return a / (65535.0 if a.max() > 255 else 255.0)

def detect_kind(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in RAW_EXT:
        return "neg-raw" if os.path.realpath(path).startswith(NEG_ROOT) else "pos-raw"
    return "pos"

def load_positive(path):
    """Any 8/16-bit positive (JPEG/TIFF/PNG): colour-managed to sRGB, -> luminance -> gamma 2.2 gray."""
    tmp = tempfile.mktemp(suffix=".tif")
    prof = run(["magick", "identify", "-format", "%[profile:icc]", path]).strip()
    cmd = ["magick", path, "-auto-orient"]
    if prof and "srgb" not in prof.lower():
        cmd += ["-profile", SRGB_ICC]          # convert from embedded profile; untagged = sRGB
    run(cmd + ["+profile", "*", "-depth", "16", "-type", "TrueColor", tmp])
    rgb = read_tiff_float(tmp); os.unlink(tmp)
    lin = srgb_to_lin(rgb[..., :3])
    Y = lin @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    return Y ** (1 / 2.2), {"embedded_profile": prof or "none (assumed sRGB)"}

def load_pos_raw(path):
    """Camera raw of a scene: linear sRGB, camera WB -> straight render (no look). Edit first for art."""
    tmp = tempfile.mktemp(suffix=".tiff")
    run(["dcraw_emu", "-4", "-T", "-w", "-o", "1", "-q", "3", "-Z", tmp, path])
    lin = read_tiff_float(tmp); os.unlink(tmp)
    Y = lin[..., :3] @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    lo, hi = np.percentile(Y[::4, ::4], [0.05, 99.5])
    Y = np.clip((Y - lo) / (hi - lo), 0, 1)
    return Y ** (1 / 2.2), {"render": "linear, camera WB, black 0.05% / white 99.5% percentiles"}

def roll_geometry(path):
    """Crop/flop/rotation used for this frame's finished positive (negcraft final/<roll>/_manifest.txt)."""
    stem = os.path.splitext(os.path.basename(path))[0]
    roll = os.path.basename(os.path.dirname(path))
    for d in glob.glob(os.path.join(NEG_ROOT, "final", "*")):
        m = os.path.join(d, "_manifest.txt")
        if os.path.exists(m) and (os.path.basename(d) == roll or glob.glob(os.path.join(d, stem + "*"))):
            kv = dict(l.split("=", 1) for l in open(m).read().split("\n") if "=" in l)
            orient = {}
            o = os.path.join(d, "_orient.json")
            if os.path.exists(o): orient = json.load(open(o))
            return {"crop": kv.get("CROP"), "ops": kv.get("ops", ""), "rot90": orient.get(stem), "final_dir": d}
    return None

def load_neg_raw(path, channel="mean", geometry=True):
    """Camera scan of a NEGATIVE: linear transmittance -> density -> straight positive (paper density 2.0)."""
    tmp = tempfile.mktemp(suffix=".tif"); info = {}
    if shutil.which("dustclean") and glob.glob(os.path.join(NEG_ROOT, "_dust", "*_dustflat_*.tif")):
        run(["dustclean", path, tmp]); info["dust"] = "sensor dust flat divided out (dustclean)"
    else:
        run(["dcraw_emu", "-4", "-T", "-W", "-o", "0", "-q", "3", "-Z", tmp, path])
    T = read_tiff_float(tmp)[..., :3]; os.unlink(tmp)
    g = roll_geometry(path) if geometry else None
    if g and g["crop"]:
        w, h, x, y = map(int, re.match(r"(\d+)x(\d+)\+(\d+)\+(\d+)", g["crop"]).groups())
        T = T[y:y + h, x:x + w]
        if "-flop" in g["ops"]: T = T[:, ::-1]
        if "-rotate 180" in g["ops"]: T = T[::-1, ::-1]
        if g["rot90"] == 90: T = np.rot90(T, -1)
        elif g["rot90"] == -90: T = np.rot90(T, 1)
        info["geometry"] = f"crop {g['crop']} {g['ops']} rot90={g['rot90']} (from {g['final_dir']}/_manifest.txt)"
    t = {"mean": T.mean(-1), "green": T[..., 1], "red": T[..., 0], "blue": T[..., 2]}[channel]
    D = -np.log10(np.clip(t, 1e-5, None))
    d_lo, d_hi = np.percentile(D[::4, ::4], [0.5, 99.5])     # thinnest (shadows) .. densest (highlights)
    Pd = 2.0 * np.clip((d_hi - D) / (d_hi - d_lo), 0, 1)      # print density: highlights 0, shadows 2.0
    G = (10 ** -Pd) ** (1 / 2.2)
    info["density"] = f"neg D {d_lo:.2f}..{d_hi:.2f} (range {d_hi - d_lo:.2f}) -> print density 0..2.0, channel {channel}"
    return G.astype(np.float32), info

# ---------------------------------------------------------------- negative rendering + page layout
def to_negative(G, proc, curve):
    """G (positive, gamma 2.2 gray) -> n = ink amount on the film 0..1 (1 = densest).
    Bright positive -> dense negative. 'positive' profiles curve the positive, then invert (n = curve(G));
    'negative' profiles (e.g. kallitype) invert first, then curve the negative image (n = 1 - curve(1 - G))."""
    if proc["curve"].get("apply_to", "positive") == "positive":
        return curve(G)
    return 1.0 - curve(1.0 - G)

def ink(n, proc):
    c = np.array(proc.get("ink_rgb", [0, 0, 0]), np.float32) / 255.0
    return 1.0 - n[..., None] * (1.0 - c)        # RGB code values sent to the printer (No Color Adjustment)

def page_px(page, dpi, landscape):
    w, h = PAGES[page]
    if landscape: w, h = h, w
    return int(round(w * dpi)), int(round(h * dpi)), w, h

def put_text(img, text, org, scale, ink_rgb, thick=1):
    """Anti-aliased text on float images (cv2.putText only draws on 8-bit): draw a mask, blend."""
    m = np.zeros(img.shape[:2], np.uint8)
    cv2.putText(m, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, 255, thick, cv2.LINE_AA)
    a = (m.astype(np.float32) / 255.0)
    val = np.array(ink_rgb, np.float32)
    if img.ndim == 3: a = a[..., None]
    else: val = val[0]
    img[...] = img * (1 - a) + val * a

def wedge(proc, curve, w, h, steps=STEPS):
    """steps patches of positive v=0..1 through the same curve: what this negative should print."""
    G = np.repeat(np.linspace(0, 1, steps), 1)[None, :]
    cells = np.zeros((h, w), np.float32)
    edges = np.linspace(0, w, steps + 1).astype(int)
    for i in range(steps):
        cells[:, edges[i]:edges[i + 1]] = G[0, i]
    return to_negative(cells, proc, curve)

def layout(G, proc, curve, page, dpi, margin=0.4, strip=0.9, label="", fit=None):
    landscape = G.shape[1] > G.shape[0]
    W, H, wi, hi = page_px(page, dpi, landscape)
    m, s = int(margin * dpi), int(strip * dpi)
    boxw, boxh = W - 2 * m, H - 2 * m - s
    if fit:
        fw, fh = (max(fit), min(fit)) if landscape else (min(fit), max(fit))
        boxw, boxh = min(boxw, int(fw * dpi)), min(boxh, int(fh * dpi))
    sc = min(boxw / G.shape[1], boxh / G.shape[0])
    nw, nh = int(G.shape[1] * sc), int(G.shape[0] * sc)
    Gs = cv2.resize(G, (nw, nh), interpolation=cv2.INTER_AREA if sc < 1 else cv2.INTER_LANCZOS4)
    n = np.ones((H, W), np.float32)                       # outside the picture: full density (paper stays white)
    x0, y0 = (W - nw) // 2, m + (boxh - nh) // 2
    n[y0:y0 + nh, x0:x0 + nw] = to_negative(np.clip(Gs, 0, 1), proc, curve)
    ws_h = int(0.35 * dpi); ws_w = min(nw, int(STEPS * 0.38 * dpi))
    wy = y0 + nh + int(0.12 * dpi)
    n[wy:wy + ws_h, x0:x0 + ws_w] = wedge(proc, curve, ws_w, ws_h)
    # label below the wedge: CLEAR film text on the full-density margin, so it prints dark on white paper;
    # drawn before the mirror, so it reads correctly on the print
    ly = wy + ws_h + int(0.06 * dpi)
    lab = np.zeros((int(0.3 * dpi), nw), np.float32)
    put_text(lab, label, (0, int(0.2 * dpi)), dpi / 360 * 1.1, (1.0,), max(2, dpi // 180))
    n[ly:ly + lab.shape[0], x0:x0 + nw] = np.minimum(n[ly:ly + lab.shape[0], x0:x0 + nw], 1 - lab)
    rgb = ink(n, proc)
    info = {"page": f"{wi}x{hi} in {'landscape' if landscape else 'portrait'}", "dpi": dpi,
            "image_in": f"{nw / dpi:.2f}x{nh / dpi:.2f}", "image_px": [nw, nh]}
    return rgb, info, (x0, y0, nw, nh)

def save_rgb16(path, rgb, dpi):
    """16-bit RGB TIFF with the sRGB profile embedded (tag 34675), so the NCA print path is unambiguous."""
    icc = open(SRGB_ICC, "rb").read() if os.path.exists(SRGB_ICC) else None
    tifffile.imwrite(path, (np.clip(rgb, 0, 1) * 65535 + 0.5).astype(np.uint16), photometric="rgb",
                     resolution=(dpi, dpi), resolutionunit="INCH", compression="zlib",
                     extratags=[(34675, 7, len(icc), icc, True)] if icc else None)

def proof(G, proc):
    """Intended result (valid once the curve is calibrated): positive mapped into the process's colours."""
    pr = proc.get("proof", {"dark": [20, 20, 20], "paper": [245, 242, 235]})
    d, p = (np.array(pr[k], np.float32) / 255 for k in ("dark", "paper"))
    Lp = Y_to_L(G ** 2.2) / 100.0
    return lin_to_srgb(srgb_to_lin(d) + (srgb_to_lin(p) - srgb_to_lin(d)) * (Lp[..., None] ** 2.4))

# ---------------------------------------------------------------- commands
def cmd_make(a):
    proc, ppath = load_process(a.process); curve = process_curve(proc)
    kind = a.kind if a.kind != "auto" else detect_kind(a.image)
    if kind == "neg-raw": G, info = load_neg_raw(a.image, a.channel, not a.no_geometry)
    elif kind == "pos-raw": G, info = load_pos_raw(a.image)
    else: G, info = load_positive(a.image)
    stem = re.sub(r"\.negcraft$", "", os.path.splitext(os.path.basename(a.image))[0])
    out = os.path.expanduser(a.out or os.path.join(HERE, "out", stem)); os.makedirs(out, exist_ok=True)
    tag = f"{stem}.{proc['name']}.{kind}"
    date = datetime.date.today().isoformat()
    label = f"{stem} | {proc['name']} {proc['curve_version']} | {kind} | {date}"
    fit = tuple(float(x) for x in a.size.split("x")) if a.size else None
    rgb, linfo, box = layout(G, proc, curve, a.page, a.dpi, label=label, fit=fit)
    if not a.no_mirror: rgb = rgb[:, ::-1]
    neg = os.path.join(out, tag + ".neg.tif"); save_rgb16(neg, rgb, a.dpi)
    small = cv2.resize(rgb, (rgb.shape[1] // 4, rgb.shape[0] // 4), interpolation=cv2.INTER_AREA)
    cv2.imwrite(os.path.join(out, tag + ".neg-preview.jpg"), (small[..., ::-1] * 255).astype(np.uint8))
    pv = proof(cv2.resize(G, (G.shape[1] // 3, G.shape[0] // 3), interpolation=cv2.INTER_AREA), proc)
    cv2.imwrite(os.path.join(out, tag + ".intended.jpg"), (pv[..., ::-1] * 255).astype(np.uint8))
    side = {"tool": "dneg", "date": datetime.datetime.now().isoformat(timespec="seconds"),
            "source": os.path.realpath(a.image), "kind": kind, "source_info": info,
            "process": proc["name"], "process_file": ppath, "curve_version": proc["curve_version"],
            "curve_apply_to": proc["curve"].get("apply_to", "positive"), "ink_rgb": proc.get("ink_rgb"),
            "mirrored": not a.no_mirror, "layout": linfo, "print": proc.get("printer"),
            "outputs": {"negative": neg}}
    json.dump(side, open(os.path.join(out, tag + ".json"), "w"), indent=2)
    print(json.dumps(side, indent=2))

def cmd_target(a):
    """Calibration negative: 21 big steps through the current curve, inside a clear frame (prints dark)."""
    proc, _ = load_process(a.process); curve = process_curve(proc); dpi = a.dpi
    W, H, wi, hi = page_px(a.page, dpi, True)
    n = np.ones((H, W), np.float32)
    pw, ph, fr = int(0.42 * dpi), int(1.6 * dpi), int(0.3 * dpi)
    sw = STEPS * pw; x0 = (W - sw) // 2; y0 = int(1.2 * dpi)
    n[y0 - fr:y0 + ph + fr, x0 - fr:x0 + sw + fr] = 0.0     # clear frame -> solid dark border on the print
    n[y0:y0 + ph, x0:x0 + sw] = wedge(proc, curve, sw, ph)
    # orientation notch: small full-density square in the frame at the v=0 end, top
    n[y0 - fr + fr // 4:y0 - fr // 4, x0 - fr + fr // 4:x0 - fr // 4] = 1.0
    lab = f"dneg target | {proc['name']} {proc['curve_version']} | ink {proc.get('ink_rgb')} | {datetime.date.today()}"
    txt = np.zeros_like(n)                      # clear-film text -> prints dark on the white margin
    put_text(txt, lab, (x0 - fr, y0 + ph + fr + int(0.4 * dpi)), dpi / 360 * 1.3, (1.0,), max(2, dpi // 180))
    put_text(txt, "Expose for your standard printing time (min time for max black through clear film). Scan the dry print flat, no auto-levels.",
             (x0 - fr, y0 + ph + fr + int(0.8 * dpi)), dpi / 360 * 0.9, (1.0,), 2)
    n = np.minimum(n, 1 - txt)
    rgb = ink(n, proc)[:, ::-1]
    out = os.path.expanduser(a.out or os.path.join(HERE, "out", "targets")); os.makedirs(out, exist_ok=True)
    p = os.path.join(out, f"target-{proc['name']}-{proc['curve_version']}.neg.tif"); save_rgb16(p, rgb, dpi)
    print(p)

def cmd_palette(a):
    """Ink-colour test: full-density patches of candidate colours (contact-print, pick the one that
    gives max paper white with smooth half-density separation)."""
    dpi = a.dpi; W, H, _, _ = page_px(a.page, dpi, True)
    cols = [(0, 0, 0), (0, 64, 0), (0, 128, 0), (64, 128, 0), (128, 128, 0), (255, 128, 0), (255, 192, 0),
            (255, 255, 0), (192, 255, 0), (128, 255, 0), (0, 255, 0), (0, 192, 64), (0, 128, 128), (128, 64, 0),
            (64, 0, 0), (128, 0, 0), (255, 64, 64), (255, 0, 0), (0, 0, 128), (0, 0, 255)]
    rgb = np.ones((H, W, 3), np.float32); pw = int(0.9 * dpi); ph = int(0.9 * dpi); gap = int(0.15 * dpi)
    per_row = 10; x0 = (W - per_row * (pw + gap)) // 2; y0 = int(0.8 * dpi)
    for i, c in enumerate(cols):
        r, k = divmod(i, per_row); x = x0 + k * (pw + gap); y = y0 + r * (2 * ph + 3 * gap)
        cc = np.array(c, np.float32) / 255
        rgb[y:y + ph, x:x + pw] = cc                           # full density
        rgb[y + ph + gap // 2:y + 2 * ph + gap // 2, x:x + pw] = 1 - 0.5 * (1 - cc)   # half density
        put_text(rgb, f"{c[0]},{c[1]},{c[2]}", (x, y + 2 * ph + gap + int(0.12 * dpi)), dpi / 360 * 0.4, (0, 0, 0), 1)
    rgb[y0 + 4 * ph + 7 * gap: y0 + 4 * ph + 7 * gap + ph, x0:x0 + pw] = 1.0  # clear film reference
    put_text(rgb, "clear", (x0, y0 + 5 * ph + 8 * gap), dpi / 360 * 0.4, (0, 0, 0), 1)
    put_text(rgb, f"dneg palette | {datetime.date.today()} | top row of each pair = full density, below = half",
             (x0, H - int(0.5 * dpi)), dpi / 360 * 0.55, (0, 0, 0), 1)
    rgb = rgb[:, ::-1]
    out = os.path.expanduser(a.out or os.path.join(HERE, "out", "targets")); os.makedirs(out, exist_ok=True)
    p = os.path.join(out, "palette.neg.tif"); save_rgb16(p, rgb, dpi); print(p)

def find_frame(gray):
    """Largest dark rectangle (the target's clear frame printed solid)."""
    g = cv2.GaussianBlur(gray, (0, 0), 3)
    _, th = cv2.threshold((g * 255).astype(np.uint8), 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    cs, _ = cv2.findContours(th, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    c = max(cs, key=cv2.contourArea)
    return cv2.boundingRect(c)

def measure_scan(path, box=None):
    img = cv2.imread(path, cv2.IMREAD_UNCHANGED).astype(np.float32)
    img /= 65535.0 if img.max() > 255 else 255.0
    if img.ndim == 2: img = np.repeat(img[..., None], 3, -1)
    Y = srgb_to_lin(img[..., :3][..., ::-1]) @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    x, y, w, h = box or find_frame(Y ** (1 / 2.2))
    if w < h:                                   # scanned rotated 90
        Y = np.rot90(Y); x, y, w, h = y, Y.shape[0] - (x + w), h, w
    fr = h * 0.3 / (1.6 + 0.6)                 # frame thickness relative to target geometry
    ix, iy, iw, ih = x + fr, y + fr, w - 2 * fr, h - 2 * fr
    L = []
    for i in range(STEPS):
        cx0 = int(ix + (i + 0.25) * iw / STEPS); cx1 = int(ix + (i + 0.75) * iw / STEPS)
        cy0 = int(iy + 0.2 * ih); cy1 = int(iy + 0.8 * ih)
        L.append(float(Y_to_L(np.median(Y[cy0:cy1, cx0:cx1]))))
    L = np.array(L)
    if L[0] > L[-1]: L = L[::-1]                # print is darkest at v=0
    vis = (lin_to_srgb(Y)[..., None].repeat(3, -1) * 255).astype(np.uint8)
    cv2.rectangle(vis, (int(x), int(y)), (int(x + w), int(y + h)), (0, 0, 255), 3)
    for i in range(STEPS):
        cv2.rectangle(vis, (int(ix + (i + 0.25) * iw / STEPS), int(iy + 0.2 * ih)),
                      (int(ix + (i + 0.75) * iw / STEPS), int(iy + 0.8 * ih)), (0, 200, 0), 2)
    return L, vis

def cmd_calibrate(a):
    proc, ppath = load_process(a.process); curve = process_curve(proc)
    if a.csv:
        L = np.array([float(l.split(",")[-1]) for l in open(a.csv) if l.strip() and not l[0].isalpha()])
        vis = None
    else:
        L, vis = measure_scan(a.scan, tuple(int(v) for v in a.box.split(",")) if a.box else None)
    assert len(L) == STEPS, f"need {STEPS} readings, got {len(L)}"
    v = np.linspace(0, 1, STEPS)
    Lm = np.maximum.accumulate(L)               # enforce monotone response
    Lmin, Lmax = Lm[0], Lm[-1]
    tol = 0.5
    merged_sh = int(np.sum(Lm - Lmin < tol)) - 1
    merged_hi = int(np.sum(Lmax - Lm < tol)) - 1
    want = Lmin + (Lmax - Lmin) * Y_to_L(v ** 2.2) / 100.0       # print L* proportional to the positive's L*
    # inverse: for each wanted L find chart input v' that produced it (strictly increasing helper)
    Lu = Lm + np.linspace(0, 1e-3, STEPS)
    vprime = np.interp(want, Lu, v)
    xs = np.linspace(0, 1, 65)
    new = curve(np.interp(xs, v, vprime))       # new curve = old curve after input remap
    new = np.maximum.accumulate(new)
    pts = [[round(float(x) * 255, 3), round(float(y) * 255, 3)] for x, y in zip(xs, new)]
    err = float(np.max(np.abs(Lm - want)))
    report = {"measured_L": [round(float(x), 2) for x in L], "wanted_L": [round(float(x), 2) for x in want],
              "paper_white_L": round(float(Lmax), 2), "max_black_L": round(float(Lmin), 2),
              "merged_shadow_steps": merged_sh, "merged_highlight_steps": merged_hi, "max_error_L": round(err, 2)}
    advice = []
    if merged_hi > 2: advice.append("highlights merge: negative not dense enough for this process -> stronger UV-blocking ink colour (dneg palette) or more ink; then recalibrate")
    if merged_sh > 2: advice.append("shadows merge: exposure longer than needed -> re-find standard printing time, or the clear film already prints max black early (fine)")
    if Lmax < 80: advice.append("paper white is grey: max-density areas leak UV (fog) or the paper is fogged; check ink density/colour and the coating")
    report["advice"] = advice
    # calibration history lives next to the processes/ directory the profile came from
    calib_dir = os.path.join(os.path.dirname(os.path.realpath(PROC_DIR))
                             if os.path.dirname(os.path.realpath(ppath)) == os.path.realpath(PROC_DIR)
                             else os.path.dirname(ppath), "calibration", proc["name"])
    os.makedirs(calib_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    if vis is not None: cv2.imwrite(os.path.join(calib_dir, f"{ts}-measure.jpg"), vis)
    json.dump(report, open(os.path.join(calib_dir, f"{ts}-report.json"), "w"), indent=2)
    print(json.dumps(report, indent=2))
    if a.dry_run: return
    shutil.copy(ppath, os.path.join(calib_dir, f"{ts}-before-{os.path.basename(ppath)}"))
    proc.setdefault("history", []).append({"date": ts, "from_version": proc["curve_version"], "scan": a.scan or a.csv,
                                           "max_error_L": report["max_error_L"]})
    m = re.match(r"(.*?)(?:-cal(\d+))?$", proc["curve_version"])
    proc["curve_version"] = f"{m.group(1)}-cal{int(m.group(2) or 0) + 1}"
    proc["curve"] = {"points": pts, "kind": "pchip", "apply_to": proc["curve"].get("apply_to", "positive"),
                     "source": f"calibrated {ts} from {a.scan or a.csv}"}
    json.dump(proc, open(ppath, "w"), indent=2)
    print(f"updated {ppath} -> {proc['curve_version']}")

def cmd_show(a):
    proc, p = load_process(a.process); c = process_curve(proc)
    print(p); print(json.dumps({k: v for k, v in proc.items() if k != "curve"}, indent=2))
    print("curve (positive in -> out):", " ".join(f"{int(x)}>{int(round(c(x / 255) * 255))}" for x in range(0, 256, 32)), "255>" + str(int(round(c(1.0) * 255))))

def main():
    ap = argparse.ArgumentParser(prog="dneg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    m = sp.add_parser("make"); m.add_argument("process"); m.add_argument("image")
    m.add_argument("--kind", default="auto", choices=["auto", "neg-raw", "pos-raw", "pos"])
    m.add_argument("--page", default="letter", choices=list(PAGES)); m.add_argument("--size", help="max image size in inches, e.g. 8x10")
    m.add_argument("--dpi", type=int, default=360); m.add_argument("--out")
    m.add_argument("--channel", default="mean", choices=["mean", "green", "red", "blue"])
    m.add_argument("--no-geometry", action="store_true"); m.add_argument("--no-mirror", action="store_true")
    t = sp.add_parser("target"); t.add_argument("process"); t.add_argument("--page", default="letter"); t.add_argument("--dpi", type=int, default=360); t.add_argument("--out")
    p = sp.add_parser("palette"); p.add_argument("--page", default="letter"); p.add_argument("--dpi", type=int, default=360); p.add_argument("--out")
    c = sp.add_parser("calibrate"); c.add_argument("process"); c.add_argument("scan", nargs="?")
    c.add_argument("--box"); c.add_argument("--csv"); c.add_argument("--dry-run", action="store_true")
    s = sp.add_parser("show"); s.add_argument("process")
    a = ap.parse_args()
    {"make": cmd_make, "target": cmd_target, "palette": cmd_palette, "calibrate": cmd_calibrate, "show": cmd_show}[a.cmd](a)

if __name__ == "__main__":
    main()
