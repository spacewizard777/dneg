"""Closed-loop test: target -> simulated contact print + scan -> calibrate, 3 rounds; error must converge.
Needs no printer, no scanner and no third-party curves. Run: python3 -m unittest discover -s tests -v"""
import json, os, shutil, subprocess, sys, tempfile, unittest
import numpy as np, cv2, tifffile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import dneg  # noqa: E402

LINEAR = {"name": "simcyan", "label": "Simulated cyanotype (test)", "curve_version": "lin-v0",
          "curve": {"points": [[0, 0], [255, 255]], "kind": "spline", "apply_to": "positive"},
          "ink_rgb": [0, 0, 0], "proof": {"dark": [18, 42, 92], "paper": [244, 241, 233]}, "printer": {}}


def simulate(target_tif, out_png, seed=0):
    """Toy cyanotype: film density from ink, long-toe paper response, scanner noise, 0.7 deg skew."""
    rgb = tifffile.imread(target_tif).astype(np.float32) / 65535
    rgb = rgb[:, ::-1]                                   # flipped onto the paper (contact)
    n = 1 - rgb.mean(-1)                                 # ink amount (black ink)
    T = 10 ** (-2.2 * n)                                 # film: dense ink ~ D 2.2
    Dp = 1.5 * (1 - np.exp(-3.5 * T))                    # paper: long toe, shoulder at clear film
    Y = 0.82 * 10 ** (-Dp)
    Y = Y * (1 + 0.01 * np.random.default_rng(seed).standard_normal(Y.shape))
    Y = cv2.copyMakeBorder(Y, 150, 150, 150, 150, cv2.BORDER_CONSTANT, value=0.80)
    M = cv2.getRotationMatrix2D((Y.shape[1] / 2, Y.shape[0] / 2), 0.7, 1.0)
    Y = cv2.warpAffine(Y, M, (Y.shape[1], Y.shape[0]), borderValue=0.80)
    s = dneg.lin_to_srgb(Y)
    cv2.imwrite(out_png, (np.repeat(s[..., None], 3, -1) * 65535).astype(np.uint16))


class ClosedLoop(unittest.TestCase):
    def test_calibration_converges(self):
        tmp = tempfile.mkdtemp()
        try:
            procs = os.path.join(tmp, "processes"); os.makedirs(procs)
            json.dump(LINEAR, open(os.path.join(procs, "simcyan.json"), "w"))
            env = dict(os.environ, DNEG_PROCESSES=procs)
            dn = [sys.executable, os.path.join(ROOT, "dneg.py")]
            errs = []
            for rnd in range(3):
                subprocess.run(dn + ["target", "simcyan", "--out", tmp], env=env, check=True, capture_output=True)
                tif = max((os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("target-simcyan")),
                          key=os.path.getmtime)
                scan = os.path.join(tmp, f"scan{rnd}.png"); simulate(tif, scan, seed=rnd)
                r = subprocess.run(dn + ["calibrate", "simcyan", scan], env=env, check=True,
                                   capture_output=True, text=True)
                rep = json.JSONDecoder().raw_decode(r.stdout[r.stdout.index("{"):])[0]
                errs.append(rep["max_error_L"])
            print("max_error_L per round:", errs)
            self.assertLess(errs[-1], 2.0)
            self.assertLess(errs[-1], errs[0])
        finally:
            shutil.rmtree(tmp)


class AcvLookup(unittest.TestCase):
    def test_missing_acv_explains_where_to_put_it(self):
        proc = {"curve": {"acv": "does-not-exist.acv"}}
        with self.assertRaises(SystemExit) as cm:
            dneg.process_curve(proc)
        self.assertIn("DNEG_CURVES", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
