"""A stand-in for the `necroflow` CLI with the two subcommands the server uses.

`outputs --json` reports, for each job TOML (label = file stem), its `.requests` at
results/<label>/<request>. `run` creates them. FAKE_NF_MODE picks the behaviour:
  ok       write every output and exit 0
  fail     exit 3 without outputs
  missing  exit 0 but skip the `truth` output (an integrity failure)
  sleep    start a grandchild `sleep`, wait for FAKE_NF_SLEEP seconds, then behave like ok
  refuse   `outputs` fails like the flow's job contract refusing a config
"""
import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path


def parse(argv):
    sub, rest = argv[0], argv[1:]
    opts, files = {}, []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("--nodes-dir", "--results-dir"):
            opts[a] = rest[i + 1]
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            files.append(rest[i])
            i += 1
    return sub, opts, files


def requested(files, results):
    jobs = []
    for f in files:
        doc = tomllib.loads(Path(f).read_text())
        label = Path(f).stem
        reqs = []
        for r in doc[".requests"]:
            rel = f"{r}/data.d" if r == "raw" else f"{r}/{r}.parquet"
            reqs.append({"label": r, "result_path": str(Path(results) / label / rel), "relative_path": rel,
                         "node_key": f"x/{r}", "rule": r, "node_path": "", "node_relative_path": ""})
        jobs.append({"label": label, "requested": reqs, "config": {k: v for k, v in doc.items()
                                                                     if not k.startswith(".")}})
    return jobs


def main():
    mode = os.environ.get("FAKE_NF_MODE", "ok")
    sub, opts, files = parse(sys.argv[1:])
    results = opts.get("--results-dir", "results")
    if sub == "outputs":
        if mode == "refuse":
            print("error: unknown config key(s) ['bogus']", file=sys.stderr)
            return 1
        jobs = requested(files, results)
        log = os.environ.get("FAKE_NF_CALLS")
        if log:
            with open(log, "a") as f:
                f.write(json.dumps({"sub": sub, "configs": [j["config"] for j in jobs]}) + "\n")
        print(json.dumps({"jobs": [{"label": j["label"], "requested": j["requested"]} for j in jobs]}))
        return 0
    if sub == "run":
        print("running", flush=True)
        Path("necroflow_env.json").write_text(json.dumps({"PYTHONPATH": os.environ.get("PYTHONPATH")}))
        if mode == "fail":
            return 3
        if mode == "sleep":
            gc = subprocess.Popen(["sleep", "300"])
            Path("grandchild.pid").write_text(str(gc.pid))
            time.sleep(float(os.environ.get("FAKE_NF_SLEEP", "300")))
            gc.kill()
        for j in requested(files, results):
            for r in j["requested"]:
                if mode == "missing" and r["label"] == "truth":
                    continue
                p = Path(r["result_path"])
                if r["label"] == "raw":
                    p.mkdir(parents=True, exist_ok=True)
                    (p / "analysis.tdf").write_bytes(b"tdf")
                    (p / "analysis.tdf_bin").write_bytes(b"bin" * 10)
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"truth")
        print("done", flush=True)
        return 0
    print(f"fake necroflow: unsupported subcommand {sub}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
