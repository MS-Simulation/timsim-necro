# Datasets

This page lists every external dataset this repository's flow, configs and timsim-mcp presets use, and
where each one comes from. Templates and inputs are fetched from their public deposits, so no lab paths
are needed:

```bash
python3 templates/fetch.py --list           # what exists, and from which accession
python3 templates/fetch.py                  # fetch everything into templates/data/ (the configs point there)
python3 templates/fetch.py blank-diapasef-g241217 hela-paper-proteome   # or only what you need
```

You need Python 3.11 or newer; fetch.py uses only the standard library. `templates/manifest.toml` pins
the sha256 of every file, and `fetch.py` refuses anything that doesn't match. Archive members are read with
HTTP range requests: the dia-PASEF blank is about 310 MB taken out of Zenodo's 19.6 GB `blanks.zip`, not the
whole archive.

## Inputs the flow and presets read (fetched by `templates/fetch.py`)

| Accession | Licence | What we take | Used for | Verified |
|---|---|---|---|---|
| [Zenodo 15740932](https://doi.org/10.5281/zenodo.15740932): TimSim real-data blanks, FASTA files, metadata | CC-BY-4.0 | `blanks.zip`: dia-PASEF blank `G241217_011_Slot2-2_1_16312.d` (timsTOF Pro 2, 36 windows; `analysis.tdf` + `analysis.tdf_bin`) | Bruker DIA reference (`bruker_reference`): `flow/configs/job_example.toml`, preset `hela-diapasef-10k-60min` | Both files fetched from Zenodo on 2026-12-01; sha256 identical to the lab copy |
| same | CC-BY-4.0 | `fasta.zip`: `fasta/hela/hela.fasta` (the paper's HeLa, 20,419 proteins); `fasta/hye/all/{HUMAN,YEAST,ECOLI}.fasta` | Proteome and search FASTA (DIA-H01); HYE quant benchmark (`flow/configs/hye.toml`) | Archive md5 matches the record; members identical to the lab copies; `hela.fasta` also re-fetched by range request |
| [PRIDE PXD070049](https://www.ebi.ac.uk/pride/archive/projects/PXD070049): LFQ Benchmark Dataset, Generation Beta ([preprint](https://doi.org/10.64898/2026.01.29.702266)) | CC0 | Orbitrap Astral `LFQ_Astral_DIA_15min_50ng_Condition_A_REP1.raw`; ZenoTOF 7600 Zeno SWATH 60VW 5 min (A REP1 `.wiff`/`.wiff.scan`, A REP6 `.wiff.scan`) and 65VW 15 min (C REP1); ZenoTOF 8600 85VW 30 min nano (B REP2) | Thermo `.raw` and SCIEX `.wiff` acquisition templates (`thermorawfile`, `sciexwiff`, the Thermo/SCIEX renders) | File names in the deposit's SDRF; sizes match PRIDE's listing; sha256 from the lab copies (PRIDE lists no checksums) |

Vendored here because they are small (`templates/vendored/`):
- `design_dia_h01.toml`: the DIA-H01 sample design.
- `v1_charge_table.tsv`: empirical charge-state frequencies, derived from the deposited TimSim v1 run in
  Zenodo 15739188 (CC-BY-4.0).

## Validation and comparison data (referenced by the docs; not fetched)

| Accession | Licence | Used for |
|---|---|---|
| [Zenodo 15739188](https://doi.org/10.5281/zenodo.15739188): TimSim paper, DIA HeLa runs (`TIMSIM-HeLa10K-001/002` and others) | CC-BY-4.0 | v1 baseline for the DIA-H01 re-creation (`pubdata-v2` TARGETS H1–H5); source of the v1 charge table |
| Zenodo [15738458](https://doi.org/10.5281/zenodo.15738458), [15823046](https://doi.org/10.5281/zenodo.15823046), [16962586](https://doi.org/10.5281/zenodo.16962586): TimSim paper (HYE/phospho, DDA-HLA, larger runs and searches) | CC-BY-4.0 | v1 baselines for the other publication datasets |
| [PRIDE PXD070049](https://www.ebi.ac.uk/pride/archive/projects/PXD070049) + Zenodo 17936657 (processed searches) | CC0 | External HYE answer key and LFQ axes (REALISM_MODEL.md §10) |
| [PRIDE PXD029836](https://www.ebi.ac.uk/pride/archive/projects/PXD029836): HeLa dilution series, timsTOF Pro 2 | see PRIDE | Real-vs-simulated comparison and stress tests in the TimSim revision (MCP_PLAN.md and REALISM_PLAN.md section C reference this work) |
| [PRIDE PXD024364](https://www.ebi.ac.uk/pride/archive/projects/PXD024364): Sinitcyn et al., six human cell lines | see PRIDE | Training data of the `pfly_2024_fine_tuned` flyability model (docs/v2-design/TIMSIM_V2_SPEC.md) |
| `theGreatHerrLebert/timstof-dda-pasef-cc0` (Hugging Face) | CC0 | IM/RT peak-width checks (REALISM_MODEL.md §7) |

## Still local-only (to resolve)

- `flow/configs/sciex.toml` and `v1*.toml` drive the **legacy v1** `timsim` CLI. They still name lab paths:
  - a 2021 ZenoTOF K562 Zeno SWATH `.wiff`, whose public source is not yet confirmed;
  - a cleared `SUBMISSION/zenodo` FASTA tree. Its file names match Zenodo 15740932's HYE FASTAs, but the contents were not checked.

  The v2 flow doesn't use these configs. They can be pointed at manifest assets once the `.wiff`'s source is
  settled.
