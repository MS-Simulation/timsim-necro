# timsim-necro — set up the lean simulator. Everything is ingested from published/git sources; no rustims.
PREFIX ?= $(HOME)/.local

.PHONY: predict-deps rust-bins setup
predict-deps:   ## the lean prediction + orchestration stack (necroflow + timsim-predict -> pepdl -> mscorepy)
	pip install -r requirements.txt

rust-bins:      ## the timsim-cli protocol/render binaries — installed from git; crates.io deps plus the MS-Simulation mzdata fork (mzML writer fixes, until upstream releases them)
	cargo install --git https://github.com/MS-Simulation/timsim-cli --rev 6eb658c3bb8710b7ae10bd9caeb9718ab6fab412 --locked --features tdf,thermo,sciex --root $(PREFIX)

setup: predict-deps rust-bins   ## everything the simulator needs — no rustims, no imspy
