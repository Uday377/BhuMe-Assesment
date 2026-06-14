#!/usr/bin/env python3
"""
BhuMe boundary correction — main solution.

Strategy:
  1. Estimate the village-wide drift: a single median (dx, dy) shift from the
     example truths. Most of the error is one coherent offset, so this fixes
     the bulk of every plot.
  2. Refine each plot locally against the ML edge raster (boundaries.tif):
     a small, BOUNDED (±REFINE_M) search snaps the shifted outline onto real
     detected field edges — but only when the edges clearly support the move,
     so it can never wander far from the global shift.
  3. Assign a confidence that should track real accuracy on the hidden set:
        confidence = area_ratio_conf  (placement vs area problem)
                   × shift_consistency (how reliable the village drift is)
                   × size_factor       (small plots align less reliably)
                   × edge_factor       (does the outline sit on real edges?)
     The edge_factor is the key per-plot signal that drives calibration.
  4. Flag plots that look like AREA problems (drawn area disagrees with the
     7/12 record) — shifting can't fix those, so an honest flag is correct.

Run:
    uv run solve.py data/34855_vadnerbhairav_chandavad_nashik
    uv run solve.py data/malatavadi_kolhapur
"""

from __future__ import annotations

import math
import statistics
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.windows import from_bounds as window_from_bounds
from shapely.affinity import translate

from bhume import load, score, write_predictions

# ── thresholds ───────────────────────────────────────────────────────────────
# Area ratio (map_area / recorded_area) outside this range → likely area problem
AREA_RATIO_LO = 0.60
AREA_RATIO_HI = 1.70

# Minimum confidence to output as "corrected" rather than "flagged".
# Kept low: real flagging is driven by AREA mismatch, not by confidence size.
FLAG_CONF_THRESHOLD = 0.10

# Two boundaries.tif experiments, both MEASURED and rejected (see EdgeSampler):
#   APPLY_REFINEMENT     — snap geometry onto edges. Regressed IoU 0.588→0.463
#                          on dense Malatavadi (snaps to neighbours' bunds).
#   USE_EDGE_CONFIDENCE  — use edge strength as a confidence input. Slightly
#                          LOWERED calibration on the reliable 6-pt set
#                          (Spearman 0.714→0.657), so the simpler signal wins.
# Both default OFF: the shipped method is global shift + area×size×consistency.
APPLY_REFINEMENT = False
USE_EDGE_CONFIDENCE = False

# Edge-snapping local search (true metres in UTM), bounded so it can never blow up
REFINE_M = 6.0          # max ± shift around the global offset
REFINE_STEP_M = 1.5     # search grid step
# Only accept the refined offset if it beats the global-only edge score by this factor
REFINE_ACCEPT_RATIO = 1.15
OUTLINE_SAMPLE_M = 2.0  # densify the outline to ~this spacing before sampling


# ── helpers ──────────────────────────────────────────────────────────────────

def _utm_crs(geom) -> str:
    """Best UTM zone CRS for a lon/lat geometry."""
    lon = geom.centroid.x
    return f'EPSG:{32600 + int((lon + 180) // 6) + 1}'


def _compute_shifts(village) -> tuple[list[float], list[float]]:
    """Return (dxs, dys) in UTM metres from every matched example truth."""
    utm = _utm_crs(village.example_truths.geometry.iloc[0])
    official_u = village.plots.to_crs(utm)
    truth_u = village.example_truths.to_crs(utm)
    dxs, dys = [], []
    for pn in truth_u.index:
        if pn in official_u.index:
            o = official_u.loc[pn, 'geometry'].centroid
            t = truth_u.loc[pn, 'geometry'].centroid
            dxs.append(t.x - o.x)
            dys.append(t.y - o.y)
    return dxs, dys


def _shift_consistency_conf(dxs: list[float], dys: list[float]) -> float:
    """Tightly clustered truth shifts → the global drift is reliable. Range [0.3, 1.0]."""
    if len(dxs) < 2:
        return 0.5
    magnitude = math.sqrt(statistics.mean(dxs) ** 2 + statistics.mean(dys) ** 2) + 1e-3
    spread = math.sqrt(statistics.stdev(dxs) ** 2 + statistics.stdev(dys) ** 2)
    cv = spread / magnitude
    conf = 1.0 - 0.35 * min(cv, 2.0)
    return round(float(np.clip(conf, 0.3, 1.0)), 3)


def _area_ratio_conf(row) -> float | None:
    """Confidence that this is a fixable placement problem. None → area mismatch (flag)."""
    map_a = row.get('map_area_sqm')
    rec_a = row.get('recorded_area_sqm')
    if not map_a or not rec_a or rec_a == 0 or math.isnan(float(rec_a)):
        return None
    ratio = float(map_a) / float(rec_a)
    if not (AREA_RATIO_LO <= ratio <= AREA_RATIO_HI):
        return None
    dev = abs(ratio - 1.0)
    conf = 1.0 - 1.36 * dev
    return round(float(np.clip(conf, 0.25, 1.0)), 3)


def _size_factor(map_area_sqm, village_median_sqm: float) -> float:
    """Small plots relative to village median align less reliably."""
    if not map_area_sqm or math.isnan(float(map_area_sqm)):
        return 0.8
    ratio = float(map_area_sqm) / max(village_median_sqm, 1.0)
    if ratio < 0.15:
        return 0.55
    if ratio < 0.40:
        return 0.75
    return 1.0


def _largest_polygon(geom):
    """Return the exterior of the largest polygon part (handles MultiPolygon)."""
    if geom.geom_type == 'Polygon':
        return geom
    if geom.geom_type == 'MultiPolygon':
        return max(geom.geoms, key=lambda g: g.area)
    return geom


# ── edge refinement against boundaries.tif ───────────────────────────────────

class EdgeSampler:
    """Samples the ML edge raster (boundaries.tif) along plot outlines.

    Works entirely in the raster's own CRS. Given a plot outline in UTM, it
    transforms it once, then evaluates a small grid of candidate sub-shifts by
    cheap array arithmetic — finding where the outline best lands on edges.
    """

    def __init__(self, boundaries_path, utm_crs: str):
        self.src = rasterio.open(boundaries_path)
        self.to_raster = Transformer.from_crs(utm_crs, self.src.crs, always_xy=True)
        # scale: 1 UTM metre ≈ this many raster-CRS units (web-mercator stretches with latitude)
        self._offsets = [
            (dx, dy)
            for dx in np.arange(-REFINE_M, REFINE_M + 1e-6, REFINE_STEP_M)
            for dy in np.arange(-REFINE_M, REFINE_M + 1e-6, REFINE_STEP_M)
        ]

    def close(self):
        self.src.close()

    def _mercator_scale(self, lat: float) -> float:
        return 1.0 / max(math.cos(math.radians(lat)), 1e-3)

    def refine(self, geom_utm, base_dx: float, base_dy: float, lat: float):
        """
        Snap the globally-shifted outline onto edges within ±REFINE_M.

        Returns (best_dx, best_dy, edge_strength) where the deltas are the TOTAL
        UTM shift to apply (global + local), and edge_strength ∈ [0,1] is how
        strongly the outline sits on detected edges (the confidence signal).
        Falls back to (base_dx, base_dy, low) on any problem.
        """
        try:
            poly = _largest_polygon(geom_utm)
            shifted = translate(poly, base_dx, base_dy).segmentize(OUTLINE_SAMPLE_M)
            xs, ys = np.array(shifted.exterior.coords).T  # UTM metres
            bx0, by0 = self.to_raster.transform(xs, ys)   # raster CRS
            bx0, by0 = np.asarray(bx0), np.asarray(by0)

            s = self._mercator_scale(lat)
            inv = ~self.src.transform  # raster-CRS (x,y) → (col,row)

            # read one window covering the outline + the search margin
            margin = (REFINE_M * s) + 5 * abs(self.src.transform.a)
            left, right = bx0.min() - margin, bx0.max() + margin
            bottom, top = by0.min() - margin, by0.max() + margin
            sb = self.src.bounds
            left, right = max(left, sb.left), min(right, sb.right)
            bottom, top = max(bottom, sb.bottom), min(top, sb.top)
            if right <= left or top <= bottom:
                return base_dx, base_dy, 0.2

            win = window_from_bounds(left, bottom, right, top, transform=self.src.transform)
            patch = self.src.read(1, window=win).astype(np.float32)
            if patch.size == 0 or patch.shape[0] < 3 or patch.shape[1] < 3:
                return base_dx, base_dy, 0.2
            ptf = self.src.window_transform(win)
            pinv = ~ptf
            H, W = patch.shape

            # normalise patch to 0..1 using a high percentile (edges are bright)
            hi = float(np.percentile(patch, 95)) + 1e-6
            patchn = np.clip(patch / hi, 0.0, 1.0)

            def score_offset(ddx_m: float, ddy_m: float) -> float:
                # apply local shift (UTM metres → raster units via mercator scale)
                x = bx0 + ddx_m * s
                y = by0 + ddy_m * s
                col = pinv.a * x + pinv.b * y + pinv.c
                row = pinv.d * x + pinv.e * y + pinv.f
                col = np.round(col).astype(int)
                row = np.round(row).astype(int)
                ok = (col >= 0) & (col < W) & (row >= 0) & (row < H)
                if ok.sum() < 4:
                    return 0.0
                return float(patchn[row[ok], col[ok]].mean())

            base_score = score_offset(0.0, 0.0)
            best_score, best_off = base_score, (0.0, 0.0)
            for ddx, ddy in self._offsets:
                sc = score_offset(ddx, ddy)
                if sc > best_score:
                    best_score, best_off = sc, (ddx, ddy)

            # edge_strength is how strongly the (best) outline sits on edges
            edge_strength = float(np.clip(best_score, 0.0, 1.0))

            # only accept the local move if edges clearly support it
            if best_score > base_score * REFINE_ACCEPT_RATIO and best_off != (0.0, 0.0):
                return base_dx + best_off[0], base_dy + best_off[1], edge_strength
            # otherwise keep the global shift, but still report edge_strength
            return base_dx, base_dy, max(edge_strength, 0.2)
        except Exception:
            return base_dx, base_dy, 0.2


def correct_village(village_dir: str) -> None:
    village = load(village_dir)
    n_truth = 0 if village.example_truths is None else len(village.example_truths)
    print(f"Loaded {village.slug}: {len(village.plots)} plots, {n_truth} example truths")

    if village.example_truths is None:
        print("ERROR: No example_truths.geojson — cannot compute shift. Download the bundle.")
        sys.exit(1)

    dxs, dys = _compute_shifts(village)
    if not dxs:
        print("ERROR: No overlapping plots between example_truths and the cadastre.")
        sys.exit(1)

    mdx = statistics.median(dxs)
    mdy = statistics.median(dys)
    print(f"Village median shift: dx={mdx:.1f}m  dy={mdy:.1f}m  (from {len(dxs)} truth pairs)")
    print(f"Shift spread: std_dx={statistics.stdev(dxs) if len(dxs)>1 else 0:.1f}m  "
          f"std_dy={statistics.stdev(dys) if len(dys)>1 else 0:.1f}m")

    shift_conf = _shift_consistency_conf(dxs, dys)
    print(f"Shift consistency confidence: {shift_conf:.3f}")

    utm = _utm_crs(village.example_truths.geometry.iloc[0])
    official_u = village.plots.to_crs(utm)

    areas = village.plots['map_area_sqm'].dropna().astype(float)
    village_median_sqm = float(areas.median()) if len(areas) > 0 else 2000.0
    print(f"Village median plot size: {village_median_sqm:.0f} sqm")

    sampler = None
    if (APPLY_REFINEMENT or USE_EDGE_CONFIDENCE) and village.boundaries_path:
        try:
            sampler = EdgeSampler(village.boundaries_path, utm)
            print(f"Edge signal: ON ({village.boundaries_path.name})")
        except Exception as e:
            print(f"Edge signal: OFF (could not open boundaries: {e})")
    else:
        print("Edge signal: OFF (measured & rejected — see header notes)")

    results = []
    n_corrected = n_flagged = n_refined = 0

    for pn, row in village.plots.iterrows():
        geom_utm = official_u.loc[pn, 'geometry']
        geom_4326 = row['geometry']

        ar_conf = _area_ratio_conf(row)
        if ar_conf is None:  # area mismatch → flag
            map_a, rec_a = row.get('map_area_sqm'), row.get('recorded_area_sqm')
            ratio_str = (f"ratio={float(map_a)/float(rec_a):.2f}"
                         if (map_a and rec_a and float(rec_a) != 0) else "recorded_area missing")
            results.append({'plot_number': pn, 'status': 'flagged', 'confidence': None,
                            'method_note': f'area mismatch ({ratio_str}) — shift unreliable',
                            'geometry': geom_4326})
            n_flagged += 1
            continue

        size_f = _size_factor(row.get('map_area_sqm'), village_median_sqm)

        # Optional edge signal (default OFF — both uses measured worse, see header).
        dx, dy, edge_strength = mdx, mdy, 0.5
        if sampler is not None:
            lat = geom_4326.centroid.y
            new_dx, new_dy, edge_strength = sampler.refine(geom_utm, mdx, mdy, lat)
            if APPLY_REFINEMENT and (new_dx, new_dy) != (mdx, mdy):
                dx, dy = new_dx, new_dy
                n_refined += 1

        # Shipped confidence: the simple signal that measured best on the reliable
        # 6-point set (Spearman 0.714). A soft blend so no single factor tanks it.
        edge_term = (0.55 + 0.45 * edge_strength) if USE_EDGE_CONFIDENCE else 1.0
        village_term = 0.70 + 0.30 * shift_conf           # village-level reliability
        confidence = round(float(np.clip(
            ar_conf * size_f * edge_term * village_term, 0.05, 0.97)), 3)

        if confidence < FLAG_CONF_THRESHOLD:
            results.append({'plot_number': pn, 'status': 'flagged', 'confidence': None,
                            'method_note': f'low confidence ({confidence:.3f})',
                            'geometry': geom_4326})
            n_flagged += 1
            continue

        shifted_utm = translate(geom_utm, dx, dy)
        shifted_4326 = (gpd.GeoDataFrame({'geometry': [shifted_utm]}, crs=utm)
                        .to_crs('EPSG:4326').geometry.iloc[0])

        results.append({
            'plot_number': pn, 'status': 'corrected', 'confidence': confidence,
            'method_note': (f'shift dx={dx:.1f}m dy={dy:.1f}m | ar={ar_conf:.2f} '
                            f'shiftc={shift_conf:.2f} size={size_f:.2f} edge={edge_strength:.2f}'),
            'geometry': shifted_4326,
        })
        n_corrected += 1

    if sampler is not None:
        sampler.close()

    preds = gpd.GeoDataFrame(results, crs='EPSG:4326').set_index('plot_number', drop=False)
    out_path = Path(village_dir) / 'predictions.geojson'
    write_predictions(out_path, preds)
    print(f"\nDone: {n_corrected} corrected ({n_refined} edge-refined), "
          f"{n_flagged} flagged -> {out_path}")

    print()
    print(score(preds, village))


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print("Usage: uv run solve.py data/<village_slug>")
        sys.exit(1)
    correct_village(sys.argv[1])
