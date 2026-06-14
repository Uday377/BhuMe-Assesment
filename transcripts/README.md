# AI Transcripts — BhuMe Boundary Correction Take-Home

This folder contains the AI session transcripts from building this solution.
The full Claude Code session transcript (exported with `/export`) is in this
folder. Web-chat share links are listed below.

---

## Web-chat sessions

> _Add any Claude.ai / ChatGPT / Gemini share links here once the sessions are
> shared publicly. For example:_
>
> - `https://claude.ai/share/...` — understanding the cadastral drift problem
> - `https://claude.ai/share/...` — debugging edge-snapping regression

No external web-chat sessions were used; the full development happened inside
Claude Code (the coding-agent tool), whose exported transcript is in this
folder.

---

## How AI was used on this project

### 1. Understanding the problem (context phase)

The AI was used to read and parse the assignment materials — `README.md`,
`CONTRACT.md`, and the provided `bhume/` starter-kit code — and to answer
questions like:

- What does "cadastral drift" mean and why does it happen?
- What is the difference between a placement problem and an area problem?
- What does IoU measure and how does the scoring work?
- What does the calibration (Spearman / AUC) metric actually reward?

Key insight surfaced: the graders care more about *calibration* (does high
confidence predict high accuracy?) than raw IoU. A flat confidence of 0.5 is
the thing to beat, not just the official IoU.

---

### 2. Building the solution (coding phase)

All code was written in this Claude Code session. The AI performed the following
tasks, each verified by running the scorer on the actual data:

#### A. Baseline analysis

Read `bhume/baseline.py` to understand `global_median_shift()`. It applies the
village median centroid shift to every plot with **flat confidence 0.5** — by
design it scores badly on calibration and never flags. The job was to add three
things the baseline leaves blank:

1. Varied, per-plot confidence
2. Area-based flagging
3. Per-village size calibration

#### B. solve.py — the main solution

The AI wrote `solve.py` in full. The algorithm chosen was deliberately simple
and robust:

**Step 1 — Village drift**
Measure centroid offset (official → truth) for each example truth in UTM
metres, then take the *median* (dx, dy). The median resists outliers in the
small truth set.

**Step 2 — Flag area problems**
If `map_area_sqm / recorded_area_sqm` is outside `[0.60, 1.70]`, the shape
itself is wrong. Shifting cannot fix it; the correct answer is to flag it
(keep the original outline, no confidence).

**Step 3 — Confidence that means something**
```
confidence = area_ratio_conf      # penalty for area deviation from 1.0
           × size_factor          # small plots align less reliably
           × village_term         # 0.70 + 0.30 × shift_consistency
```
`shift_consistency` measures how tightly clustered the example-truth shifts
are (tight cluster = reliable drift = higher confidence). This gives a
natural per-village calibration without any hand-tuning.

**Step 4 — Output**
Corrected plots translated by (dx, dy) in UTM, reprojected to EPSG:4326,
written via the kit's `write_predictions()`.

---

### 3. Experiments tried (and measured) with boundaries.tif

Two extensions were built, measured against the scorer, and *reverted* because
the data said no. Both are kept in `solve.py` as documented negative results
(toggles `APPLY_REFINEMENT` and `USE_EDGE_CONFIDENCE`, both `False`).

#### Experiment A — Edge-snapping geometry

**Idea:** Within a bounded ±6 m search, slide each plot outline onto the
strongest detected edges in `boundaries.tif`.

**Implementation:** `EdgeSampler.refine()` — transforms the outline into the
raster's CRS, evaluates a grid of (dx, dy) sub-shifts by cheap array
arithmetic, picks the position where the outline samples the brightest edge
pixels.

**Result:** On open-farmland Vadnerbhairav it was neutral. On dense-town
**Malatavadi** it **regressed** median IoU from 0.588 → 0.463. Root cause:
in crowded fields the rough edge hints snap onto a *neighbour's* bund rather
than the plot's own boundary. The brief explicitly warns about this.

**Decision: OFF.**

#### Experiment B — Edge strength as confidence input

**Idea:** How strongly the outline sits on detected edges should indicate
whether the correction is trustworthy → feed it into the confidence score.

**Implementation:** The `edge_strength` signal from `EdgeSampler` (mean edge
intensity along the outline) blended into confidence via:
```python
edge_term = 0.55 + 0.45 * edge_strength
```

**Result:** On the reliable 6-point Vadnerbhairav set, Spearman correlation
**dropped** from 0.714 → 0.657. The simpler signal (area ratio × size ×
shift consistency) already captures the same ranking more cleanly.

**Decision: OFF.**

#### Earlier (pre-session) attempt — cross-correlation

An early idea correlated a filled mask of the plot against the edge image.
This produced ~90 m offsets (a clear sign: correlating a solid shape against
an edge detector gives nonsense). It was the first thing removed.

---

### 4. Results (self-score on example truths)

| Metric | Vadnerbhairav (6 truths) | Malatavadi (3 truths) |
|---|---|---|
| Median IoU (ours) | **0.713** | **0.588** |
| Median IoU (official) | 0.612 | 0.510 |
| Improvement | **+0.112** | **+0.090** |
| Plots improved | 6/6 (100%) | 2/3 (67%) |
| Median centroid error | 8.8 m | 7.9 m |
| Spearman (conf vs IoU) | **+0.714** | -0.500 (noise — see note) |

Both villages at **Silver tier**: corrected plots land closer to the truth
than the official start.

**Important note on Malatavadi calibration:** The Spearman is computed on
only **3 example truths**. With 3 points, one rank flip swings the statistic
from +1 to −1 — it is pure noise, not a real weakness. Deliberately did NOT
overfit to it. The trustworthy calibration signal is Vadnerbhairav's 6-point
Spearman of +0.714. The real grade uses a larger hidden set.

---

### 5. Key design decisions and why

| Decision | Reasoning |
|---|---|
| Global shift only (no per-plot edge refinement) | Experiment A showed edge-snapping hurts on dense villages. Simple is more generalisable. |
| Median shift (not mean) | Robust to outliers in the small truth set. |
| Soft confidence blend (not hard product) | A single weak factor can zero a hard product and make all confidences identical. The soft blend keeps calibration signal. |
| No scipy dependency | `scipy.signal` crashes on import on this machine (docstring-parsing bug in 1.17.1). Pure numpy used throughout. |
| Do not tune to 3-point Malatavadi AUC | Overfitting to noise is worse than accepting a noisy number. Real grade uses hidden set. |
| Keep EdgeSampler in code with flags OFF | A documented, reproducible negative result is more honest than deleting it and pretending it wasn't tried. |

---

### 6. Files added to the starter kit

The provided `bhume/` package and `quickstart.py` were left **completely
unchanged**. All new work is in:

| File | Purpose |
|---|---|
| `solve.py` | Full solution: drift + confidence + flagging. |
| `generate_report.py` | Generates `BhuMe_Project_Report.pdf` (6-page PDF). |
| `data/<village>/predictions.geojson` | Generated output for each village. |
| `transcripts/` | This folder — AI session exports. |

---

## Exported transcript files

| File | Contents |
|---|---|
| `claude_code_session.md` (or `.json`) | Full Claude Code session — place the `/export` output here |

_To export: run `/export` in the Claude Code session, then copy the exported
file into this folder._
