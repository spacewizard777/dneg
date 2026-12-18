# dneg: repeatable digital negatives for alternative processes

`dneg` turns a photo into a print-ready inkjet negative for **cyanotype, platinum/palladium, kallitype,
salt, VanDyke** and other contact-printing processes. It produces the negative the same way every time,
then closes the loop with a measured calibration: you print a 21-step target, scan the contact print,
and get a new curve. It runs on Linux (and anywhere with Python), with no Photoshop.

- **Fixed pipeline:** source → gray positive (Gray Gamma 2.2) → process curve → invert → ink colour →
  mirror → page with a 21-step wedge and a provenance label.
- **Sources:** JPEG/TIFF/PNG positives, camera raws, or a *camera scan of a film negative*, which is
  rendered as a straight print from density.
- **Calibration loop:** `dneg target` → print, contact-print, scan → `dneg calibrate`. The tool
  measures the patches and reports merged steps and the error, then writes `-cal1`, `-cal2`, …
  curves, keeping the history.
- **TUI** (`dneg-tui`, using [gum](https://github.com/charmbracelet/gum)): guided make, preview,
  film/tray check, print, target, palette and calibrate.
- **Native printing** to the Epson ET-8550 at 720 dpi with No Color Adjustment, via
  [et8550-native](https://github.com/spacewizard777/et8550-native). The 360-ppi page is doubled
  nearest-neighbour, so the ink values are pixel-exact. Film can feed from the rear feed or a cassette.
  With other printers, print the `.neg.tif` with colour management off.

> **Status:** the tool, film printing and the simulated calibration loop work. The shipped process
> profiles are uncalibrated starting points, since every printer, film, chemistry and light combination
> needs its own calibration. That is by design: calibrate before trusting a print.

## Install
```bash
git clone https://github.com/spacewizard777/dneg && cd dneg
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export DNEG_PYTHON="$PWD/.venv/bin/python"
ln -s "$PWD/dneg" "$PWD/dneg-tui" ~/.local/bin/
```
Optional components:
- `dcraw_emu` (from LibRaw), for raw sources.
- ImageMagick 7 (`magick`), for the TUI and printing.
- `gum`, for the TUI.
- et8550-native, for ET-8550 printing; set `ET8550_DIR`.

## Curves (download separately)
The starting profiles point at third-party Photoshop curves that this repo does **not** include. Download
them from their authors and drop the `.acv` files into any of these:
`$DNEG_CURVES`, `~/.config/dneg/curves/`, or `curves/` in this repo.

| Profile | File | Source |
|---|---|---|
| `cyanotype` | `32419cyanotypecurve.acv` | [Bostick & Sullivan: Digital Negatives](https://www.bostick-sullivan.com/digital-negatives/) (Dave Hyams; under "Old Curves" on the LUT page) |
| `ptpd` | `BostickSullivanNa2curveMaxOD-5photoblack3.acv` | same page, Platinum Palladium |

If a curve is missing, `dneg` tells you exactly where to put it. You can also skip third-party curves
entirely: start from a straight curve (`"points": [[0,0],[255,255]]`) and let calibration build yours.
B&S tuned their curves for Epson K3 printers in Advanced B&W mode, so on other printers they are only
starting points.

## Use
```bash
dneg-tui                                          # guided menu
dneg make cyanotype photo.tif --page 8x10        # → out/<stem>/*.neg.tif + previews + provenance JSON
dneg target cyanotype                            # 21-step calibration negative through the current curve
dneg calibrate cyanotype scan.tif [--dry-run]    # scanned contact print of the target → new curve
dneg palette                                     # ink-colour test (which RGB blocks UV best on your film)
dneg-tui print out/<stem>/<file>.neg.tif --source rear   # ET-8550 film print
```

### Calibrating
1. **Fix everything else first:** printer route, media setting, film, ink colour, chemistry, coating,
   light. Then find your *standard printing time*, the shortest exposure that gives maximum density
   through clear film.
2. Print `dneg target`, contact-print it at that time, process it, let it dry fully, and scan it flat:
   sRGB, no auto-levels, straight to within about 1°.
3. Run `dneg calibrate <process> scan.tif`. Repeat until `max_error_L` ≤ ~1, usually in 2–3 rounds.
   - Highlights merge → the negative isn't dense enough: use a stronger UV-blocking ink colour
     (`dneg palette`) or a different media setting.
   - Shadows merge → re-find the standard printing time.
   - Densitometer readings work too: pass `--csv` with 21 L* values.

A new printer, film, media setting, chemistry or light source means a new profile: copy the JSON,
then calibrate it.

## Environment
| Variable | Purpose | Default |
|---|---|---|
| `DNEG_PYTHON` | interpreter for `dneg` | `python3` |
| `DNEG_CURVES` | extra curve directory | — |
| `DNEG_PROCESSES` | process-profile directory | `processes/` |
| `DNEG_NEG_ROOT` | where camera scans of film negatives live (`--kind auto`) | `~/Pictures/negatives` |
| `DNEG_PICTURES` | TUI file-picker start directory | `~/Pictures` |
| `ET8550_DIR`, `ET8550_QUEUE` | et8550-native checkout and CUPS queue | `~/Projects/et8550-native`, `EPSON-ET-8550-escpr2` |

## Tests
```bash
python3 -m unittest discover -s tests -v
```
The closed-loop test makes a target, simulates a contact print and a skewed scan, and calibrates for
three rounds. The error must converge; it currently goes 10.6 → 0.19 → 0.04 L*. No printer, scanner
or third-party curves are needed.

## License
MIT. See [LICENSE](LICENSE). Third-party curves remain their authors' property and are not included.
