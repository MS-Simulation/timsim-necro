# P0 realism track — noise + spike-into-real

The gate to believable numbers. Our measured FDPs are clean (0.17–1.4%) for **two** reasons that must be
disentangled: (1) the render is **noiseless** — no chemical background to seed false matches; and (2) we
search with **DiaNN 2.5**, which is genuinely better-calibrated than the tools v1 caught. v1's FDR-inflation
headline was **tool-specific**, not universal: **Spectronaut** inflated true FDR on *modified* peptidoforms,
and **DiaNN 1.8** showed the large discrepancies — *neither has been tested here*. So a clean DiaNN-2.5 FDP
is not automatically wrong; it may be a real "modern tool is well-calibrated" result.

That means reproducing v1's finding needs **both** pieces, and they map onto the golden gate's two axes:
- **noise** (this track) → a realistic background, so an FDR claim is stress-tested rather than trivial;
- the **tool axis** (already built) → run DiaNN **1.8**/1.9/2.0/2.5 + **Spectronaut** on the *same* noised
  data and show *which* inflate. (Neither DiaNN 1.8 nor Spectronaut is installed — a dependency to add.)

Noise is still P0 regardless: even a well-calibrated engine can't be fairly stress-tested on a clean
background, and every sample-type benchmark below needs it.

**v1's two noise axes (don't conflate them).** v1 distinguishes noise on the *simulated signal* from noise
that is *background* (peaks tied to no real ion). The real v1 DIA recipe (`IT-DIA-HYE-B.toml`) turns on one
of each — signal-m/z **and** real-data-background — together:

| v1 config | axis | our track | v1 DIA default |
|---|---|---|---|
| `mz_noise_precursor/fragment` + `_ppm`, `mz_noise_uniform` | **signal** — m/z position scatter | **A1** ✅ | ON: Gaussian, 6.5 ppm |
| `detection_noise` (isotopes.py `add_detection_noise`) | **signal** — intensity shot noise | — (skip) | OFF (isotope-gen only) |
| `add_real_data_noise` (+ `reference_noise_intensity_max`, `num_*_noise_frames`) | **background** — real peaks from the ref `.d` | **A2** ✅ | ON |
| `baseline_shot_noise` (noise.py) | **background** — synthetic baseline | **A3** | unwired / legacy |
| `noise_frame/scan_abundance` | abundance | dropped | OFF |

So true v1 parity is **A1 + A2 on at once**; the intensity/abundance layers are v1-default-OFF (which is why
the plan skips them). This track has two capabilities, from "model the background" to "use a real one":

- **A. Noise** — synthesise a realistic background onto a fully-synthetic render (everything stays ground
  truth; noise just makes FDP/scoring real).
- **B. Spike-into-real** (`superimpose_on_reference` in v1) — overlay synthetic ground-truth precursors
  onto a **real experimental `.d`/`.raw`**. The real run is the background (real chemical noise, real
  interference, real dynamic range); **only the spikes are labeled**. The strongest realism there is.

Both are **opt-in and seeded** (deterministic per seed, not byte-identical to the noiseless baseline — the
byte-test stays the reproducibility gate for `--noise off`).

---

## A. Noise model

Three layers, in value/effort order. v1's machinery: `jobs/add_noise_from_real_data.py`, `noise.py`,
m/z-noise in `jobs/assemble_frames.py`.

**A1. m/z-ppm scatter (easy, all instruments). ✅ DONE — checked against v1 (`timsim-cli` 7105d73).**
Per-peak m/z jitter before m/z→tof, so a search engine sees a realistic non-degenerate mass-error
distribution to calibrate against. Matched to v1's `mscore::add_mz_noise_normal/_uniform`:
- Render flags: `--noise-mz-ppm <ppm>` (precursor) + `--noise-frag-ppm <ppm>` (fragment); `0` = off.
  `--noise-mz-uniform` selects v1's uniform mode; default is Gaussian (v1 default). `--noise-seed`.
- **v1 scale match:** the ppm value is a **3σ envelope** (v1 convention): Gaussian sd = `mz·ppm/1e6/3`;
  uniform = `mz ± mz·ppm/1e6`. So `--noise-mz-ppm 6.5` reproduces the real v1 DIA config. (v1's asymmetric
  `right_drag` tailing variant not ported.)
- Seed per `(precursor_id, is_frag, peak_index)` via successive splitmix64 avalanches (identity-keyed, like
  `survival`) so adding an ion doesn't reshuffle others — reproducible + stable under `--limit`.
  **Deliberate divergence:** v1 redraws m/z noise *per scan*; we draw once per (precursor, peak) — same
  marginal distribution, coherent across the elution (v2 projects each spectrum to tof once, then deposits).
- Applied in the projection closure; the noiseless path (`--noise-mz-ppm 0`) stays byte-identical (verified:
  hash unchanged vs the frozen baseline). Unit tests pin N(0,1)/U(−1,1) shape + MS1/MS2 key independence.

**A2. Real-data-noise injection (Bruker). ✅ DONE — checked against v1 (`timsim-cli` 4b0aaf4).** Sample
**actual background peaks from the reference `.d`** and add them per frame — window-group-aware for MS2.
The realistic chemical/electronic background; the piece that (with A1) reproduces v1's real DIA recipe.
- Flags: `--noise-real-data` + `--noise-{precursor,fragment}-frames` (v1 5), `--noise-intensity-max` (v1
  cap 150000, absolute counts), `--noise-{precursor,fragment}-fraction` (v1 0.2); reuse `--noise-seed`.
- **v1 match** (`add_real_data_noise_to_frames` DIA branch + mscore `filter_ranged`/`generate_random_sample`,
  reused verbatim): per output frame sample N reference frames of the matching type (MS1, or MS2 of the same
  DIA window group — classified via the schedule, pools from reference metadata), keep peaks with intensity
  in `[1, cap]`, downsample by the fraction, add **real detector counts** on top of the scaled synthetic
  signal (== v1's `frame + noise`; injected post-scale in `dedup_and_quantise`).
- **Deliberate divergence:** seeded (v1 is `thread_rng`) on `(output_frame, sample_slot, peak)` so it's
  reproducible for the gate — distributional/logic parity, not byte parity, with v1. Grid-safe; each unique
  reference frame decoded+filtered once (cached). Off ⇒ byte-identical to the noiseless baseline (verified).
- Bruker-only (needs the reference's real data); Thermo/SCIEX get A1 (ppm) only. Known cost: the cache is
  memory-heavy on dense references (~3GB in test) — streaming per-chunk is a future optimization.

**A3. Synthetic chemical/baseline (optional).** Poisson-count baseline peaks, uniform m/z, exponential
intensities (`noise.py`). Only if A1+A2 leave the background too clean, or for no-reference renders.

**Eval — background subtraction is REQUIRED for A2 FDP (not optional).** A2's background comes from a real
reference; even a "blank" carries real low-level peptides, and the search engine legitimately identifies
some. Those IDs are **real, not false positives** against our synthetic answer key — counting them inflates
measured FDP and would make noise look like it breaks FDR when it doesn't. So FDP under A2 must **subtract
background IDs**:
1. Render a **noise-only control**: `timsim-render --dia --noise-real-data --noise-only --noise-seed S`
   (same seed as the real run) — deposits only the A2 background, no synthetic signal.
2. Search both the real run and the control with the same engine.
3. Score with `--background-report <control_report>`: the scorer removes the control's IDs
   (`background − ground_truth`, so a real synthetic hit that also shows up isn't dropped) and reports the
   subtracted count. `fdp = false_after_subtraction / kept`.
Implemented in `timsim_eval` (`score_thermo_dia` — the flow's Bruker/Thermo/SCIEX scorer — and
`v2_eval.score`). This is the same "only labeled signal counts" principle as spike-into-real (mode B).
Recall is unaffected (background IDs are never in the truth). Everything is still ground truth; noise +
subtraction just make the measured FDP believable (toward v1's 3–5%).

---

## B. Spike-into-real-experiment

Render synthetic precursors **additively onto a real `.d`/`.raw`**, not a blank template. Output = the real
run's peaks **plus** the synthetic spikes on the same grid.

**Design (the new machinery vs. the current from-scratch render):**
- The current DIA render *writes a fresh `.d`* with only synthetic peaks. Spike mode instead **copies the
  real `.d`'s frames** and **adds** synthetic deposits per frame (matched to the real `.d`'s schedule +
  calibration, which we already read). Bruker: add onto real frames; Thermo: merge onto the `.raw`
  template's real peaks at `--spike-merge-ppm` (v1's `superimpose_merge_ppm`).
- Flag: `--spike-into <real.d>` (implies the reference geometry comes from that same real run).

**Truth + eval (the key difference):** only the **synthetic spikes** are labeled. The answer key lists the
spikes; the real-background IDs are **unlabeled** — they must NOT count as false positives. So `timsim_eval`
needs a **spike-recovery mode**: recall over the injected spikes, and background IDs excluded from FDP (or
reported separately as "background/ambient"). This is the PlasmaBENCH PYE pattern (spike human/yeast/E.coli
into real plasma, recover the known log2 ratios).

**Why it's the strongest mode:** the background is *real* — real co-elution, real noise, real dynamic
range — so a tool's spike recovery + quant accuracy is measured in a genuine matrix, with perfect ground
truth for the spikes. It's the most honest benchmark we can produce, and it needs no noise *model* (the
real run IS the noise).

---

## C. Claim-dependent validity: what each property needs, and for which claim

A and B add realism. This section says **how much realism a given result needs**. It is adapted from a
claim-dependent validity matrix written during the TimSim revision, inspired by the 2026 ELIXIR evaluation
framework for synthetic biological data. The original is
[`docs/TimSim_validity_matrix.pdf`](docs/TimSim_validity_matrix.pdf); the tables below add the v2 knobs.

**Key idea.** TimSim does not need one global realism score. The unit of judgement is *simulated property ×
downstream claim*. For each property, ask three questions:

- What does the processing software implicitly assume about it?
- Which claims depend on it?
- What happens to those claims if TimSim gets it wrong?

**Operational "close enough":** for a given claim, the downstream conclusion stays stable across the
empirically plausible range of mismatch between simulated and real data.

### C.1 Property matrix, mapped onto v2's knobs

"Knobs" are the `timsim_flow.py` flags (or render flags) that control the property today. Those knobs are
what a perturbation sweep (C.2 B) varies. "—" means v2 has no knob yet, so that property cannot be swept.

| Simulated property | Real data / what software expects | What TimSim does | v2 knobs | Claims that depend on it | If TimSim is wrong | Best next validation |
|---|---|---|---|---|---|---|
| Abundance / ionisation | Large dynamic range; signal tracks abundance imperfectly | Explicit abundance model plus peptide-specific response | `--flyability{,-median,-sigma}`, `--intensity-scale`, `--template-ms1-median`, `--run-intensity-cv`, `--instrument-cv`, `--ion-count-noise` (see REALISM_MODEL.md §4–6) | Quantification; low-abundance IDs | Too simple → sensitivity and quant look optimistic | Compare conditional intensity/abundance distributions; sweep dynamic range and peptide-response variance |
| RT / peak shape | Structured RT with run-specific error, variable widths and tailing; feature finders expect coherent chromatographic peaks | Predicted RT plus an explicit peak-shape model | `--peak-shape`, `--legacy-rt-*`, `--run-rt-sd`, `--target-p`, `--gradient-s` (REALISM_MODEL.md §7) | Feature finding; MBR; quantification | Over-regular peaks make matching and integration too easy | Match RT residuals and width/tailing distributions; perturb across measured ranges |
| Ion mobility / CCS | Sequence- and charge-dependent CCS with experimental spread; coherent IM features | Predicted CCS distributions transformed to mobility | `--run-im-sd` (CCS predictor via timsim-predict) | Feature detection; matching; co-isolation | Too narrow or too accurate → separation too easy | Compare conditional CCS residuals and IM widths, real vs sim |
| Charge state | Depends on sequence and chemistry; search spaces favour common charges | Mechanistic or learned charge-state model | `--charge-model`, `--charge-table`, `--min-charge-contrib` | Identification; acquisition scheduling | Wrong charge mix changes search space and acquisition difficulty | Compare charge distributions conditional on m/z, length, sequence and abundance |
| Isotope envelope | Chemistry-driven envelope plus missing or noisy peaks and detector effects | Composition-derived isotope pattern | — (only `--ion-count-noise` roughens near the floor) | Precursor detection; deisotoping | Too perfect → precursor inference too easy | Add and fit observation noise and missing-peak processes around the physical envelope |
| Isolation / co-fragmentation | Smooth quadrupole transmission; neighbouring precursors interfere | Explicit smooth isolation-window transmission | — (follows the acquisition scheme) | DIA interference; chimericity; deconvolution | Too little interference makes DIA easier; wrong edges bias co-isolation | Compare local co-isolation/interference distributions and edge behaviour |
| Fragmentation | Backbone ions plus missing ions, neutral losses, residual precursor, interference, stochasticity | Predicted backbone intensities with explicit omissions | `--frag-model`, `--collision-energy`, `--ms2-gain` | Identification; FDR; localisation | **High risk of optimistic bias:** spectra sit closer to what algorithms expect than real spectra do | Measure real-vs-sim prediction residuals; sweep missingness, extra ions, interference, intensity noise |
| Mass accuracy / calibration | Narrow but non-ideal error distribution, with drift and outliers | Explicit mass-error model | `--noise-mz-ppm`, `--noise-frag-ppm`, `--noise-mz-uniform`, `--noise-mz-draw`, `--noise-seed` (A1) | Identification; FDR | Too accurate makes matching easier and leaves fewer accidental candidates | Fit conditional error/drift distributions; run calibration-robustness sweeps |
| Background / contaminants | Complex chemical/electronic background plus unrelated peptide-like signal | Recorded blank background; contaminants handled in truth accounting | `--noise-real-data` + `--noise-*` (A2), `--spike-into` (B), `--min-peak-intensity{,-ms2}` | ID/FDR; quantification | Too little or mismatched interference makes false discovery too easy | Compare local background density and interference around target features |
| Acquisition logic | Scheduling depends on imperfect online signals and instrument constraints | Explicit PASEF acquisition; DDA uses perfectly known precursor features | `--bruker-dda`, `--dda-precursors-every`, `--dda-max-precursors`, `--dda-exclusion-width`; `--sciex-*` | DDA vs DIA method comparison | Perfect precursor knowledge favours recovery and hides acquisition failure modes | Inject feature-detection uncertainty and acquisition errors; compare selected-precursor statistics |
| Overall raw-data structure | Coupled RT–m/z–IM structure that every tool depends on | Native vendor-compatible output with full experiment geometry | (writers: Bruker `.d`, Thermo `.raw`, SCIEX mzML) | Global usability; interoperability | A gross mismatch invalidates every downstream conclusion | Quantitative multivariate real-vs-sim comparisons, not only bird's-eye plots |

**Gaps this exposes for the v2 roadmap.**

- Isotope envelope, isolation/co-fragmentation and fragmentation missingness have no perturbation knob yet,
  so no claim that depends on them can be stress-tested. Fragmentation is the highest-risk row.
- DDA precursor selection is idealised: no feature-detection uncertainty is modelled.

### C.2 Four layers of validity

| Layer | Question | What TimSim already provides | What still needs strengthening |
|---|---|---|---|
| Structural fidelity | Does the generated experiment have the structure of real LC-IMS-MS data? | Native vendor formats, LC-IMS-MS geometry, acquisition-aware simulation, qualitative raw-space agreement | Quantitative, conditional real-vs-sim comparisons |
| Algorithm-facing fidelity | Does it reproduce the properties downstream software actually relies on? | Largely implicit: the simulator is built around the features processing algorithms use | Make software assumptions explicit; compare how strongly real and simulated data satisfy them |
| Behavioural utility | Do independent real tools behave meaningfully on the simulated data? | Multiple search tools process the data and show recognisable performance and failure patterns | Compare those behaviours directly with matched real-data benchmarks |
| Claim validity | Is the simulation adequate for *this* scientific conclusion? | Known ground truth allows exact evaluation inside the generative model | Test whether the conclusion survives plausible departures from the simulator's assumptions |

### C.3 Mapping the validity envelope (the protocol)

- **A. Measure the discrepancy.** For each important property X, compare the conditional distributions
  P_real(X | Z) and P_sim(X | Z). Focus on algorithm-relevant residuals, not only global similarity. The
  yardstick is the spread between real replicates.
- **B. Perturb plausible mismatches.** Expose missingness, interference, RT noise, IM width, mass error,
  fragmentation error and so on as controllable parameters (the knobs in C.1). Sweep them through
  empirically plausible ranges.
- **C. Track claim stability.** Evaluate the metric M(λ) (identification error, FDR, localisation error,
  quantification error) across the sweep. If the conclusion is stable across the plausible region, that is
  the operational "close enough".

**Fix acceptance thresholds before opening the data**, as in the golden gate and REALISM_MODEL.md §11. Report
a stress test as a sensitivity check, not as validation: a small shift in an endpoint that already misses
its ceiling shows limited local sensitivity, not validity.

### C.4 Complementary evidence

| Evidence source | Strength | Weakness | What it tells us |
|---|---|---|---|
| Synthetic ground truth (TimSim) | Truth fully observable and controllable | External validity limited by the generative model | What happens when truth is known exactly; persistent errors form an empirical error floor (a failure even in the favourable case) |
| Real-data entrapment | Full experimental realism | Truth only partly constructed or observable; sensitivity depends on the entrapment design | Whether comparable calibration failures appear in genuine experimental complexity |
| Perturbation robustness (C.3) | Directly tests dependence on simulator assumptions | Requires defining empirically plausible perturbation ranges | Whether the claim survives realistic departures between simulation and reality |

Spike-into-real (B) sits between the first two: the background is real and only the spikes are labelled.

---

## Sequencing + validation

1. **A1 (m/z-ppm) ✅ DONE + v1-matched.** Validated: `--noise-mz-ppm 0` byte-identical to the frozen
   baseline; nonzero shifts the mass-error distribution DiaNN calibrates against (Gaussian sd `mz·ppm/3e6`,
   reproducing v1). A1 alone won't reproduce v1's headline — that needs **A2 (below)** for the real
   background **and** the **tool axis** (Spectronaut + DiaNN 1.8 on the noised data; DiaNN 2.5 alone may
   stay clean, itself a finding). **Wired through the flow** (`--noise-mz-ppm/-frag-ppm/-mz-uniform/-seed`
   on the pipeline CLI → `render_noise_flags(cfg)` → the Bruker DIA `render` node; off ⇒ byte-identical
   command ⇒ caches unaffected). Bruker DIA only for now — Thermo/SCIEX/DDA render bins need the same noise
   closure to gain it.
2. **A2 (real-data noise) ✅ DONE + v1-matched + flow-wired.** Reuses v1's own mscore primitives
   (`filter_ranged`/`generate_random_sample`); off ⇒ byte-identical, on ⇒ deterministic. A1 + A2 together
   now reproduce v1's real DIA recipe. **FDP background-subtraction is implemented** (scorer
   `--background-report` + `--noise-only` control render — see "Eval" above). **Remaining:** (a) wire the
   noise-only control render + its search + `--background-report` into the necroflow DAG so the searched
   FDP validation runs end-to-end; (b) then confirm measured FDP moves toward v1's 3–5% on the golden
   gate's real fixture (needs DiaNN). Optional: memory-stream the A2 cache for full-scale runs.
3. **B (spike-into-real) ✅ DONE + flow-wired.** `timsim-render --spike-into <real.d>` copies every real
   frame + adds synthetic on top (v1 `superimpose_reference_frames`); reuses A2's deposit path. Control =
   `--spike-into X --noise-only` (re-encoded copy of X), searched, IDs subtracted via `--background-report`
   (spike-recovery == the A2 subtraction). Validated: control reproduces X EXACTLY (per-frame + total
   70,876,746==70,876,746); spike-full = real+synthetic; off byte-identical. A critical emit_all fix (every
   frame visited when background present) also corrected A2 under-depositing background only near signal.
   REMAINING (empirical): recover a known spike at a believable FDP in the real matrix (needs DiaNN).

Each lands behind the golden gate; seed makes every noise/spike render reproducible.

## Scope discipline (what we're NOT doing)

- No `abundance noise` (`noise_frame/scan_abundance`) as a separate stochastic layer — A1+A2 cover the
  realism a search engine cares about.
- No provenance/preview-video coupling.
- Spike mode reuses the existing render + a copy-real-frames path; it is NOT a second renderer.
