"""Capture a reproducible M0 baseline without replacing interim evidence."""

import argparse
import hashlib
from importlib import metadata
import json
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from contracts.evm_client import OPTIMIZER_RUNS, SOLC_VERSION, compile_contract
from experiments.bench_gas import run_scenario
from experiments.run_check import run_interim_check


ROOT = Path(__file__).resolve().parents[1]
SOURCE_SUFFIXES = {".py", ".sol", ".sql", ".md", ".txt"}


def command(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, cwd=ROOT, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=False,
    )


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, help="New directory for this immutable baseline run")
    args = parser.parse_args()
    output_dir = (ROOT / args.output_dir).resolve()
    if not output_dir.is_relative_to(ROOT / "outputs" / "v3_baseline"):
        parser.error("output_dir must be inside outputs/v3_baseline")
    if output_dir.exists():
        parser.error(f"baseline directory already exists: {output_dir}")

    head = command(["git", "rev-parse", "HEAD"])
    status = command(["git", "status", "--porcelain=v1", "-uall"])
    source_files = command(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    for result in (head, status, source_files):
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip())

    paths = sorted({Path(line) for line in source_files.stdout.split("\0") if line})
    paths = [
        p for p in paths
        if p.parts[0] != "outputs" and p.suffix.lower() in SOURCE_SUFFIXES and (ROOT / p).is_file()
    ]
    source_hashes = {p.as_posix(): file_hash(ROOT / p) for p in paths}

    output_dir.mkdir(parents=True)
    with ZipFile(output_dir / "source_snapshot.zip", "w", ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(ROOT / path, arcname=path.as_posix())

    manifest = {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_head": head.stdout.strip(),
        "git_status_before_run": status.stdout.splitlines(),
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "solidity": {"version": SOLC_VERSION, "optimizer_enabled": True,
                     "optimizer_runs": OPTIMIZER_RUNS, "backend": "EthereumTesterProvider/Py-EVM"},
        "source_sha256": source_hashes,
        "historical_output_sha256": {
            path.name: file_hash(path) for path in sorted((ROOT / "outputs").glob("interim_*"))
            if path.is_file()
        } | {"gas_benchmark.json": file_hash(ROOT / "outputs" / "gas_benchmark.json")},
        "commands": [
            f"{sys.executable} -m scripts.freeze_v3_baseline {args.output_dir}",
            f"{sys.executable} scripts/check_environment.py",
            f"{sys.executable} -m pytest -v",
            "experiments.run_check.run_interim_check(db_path=..., output_path=...)",
            "experiments.bench_gas.run_scenario(compiled, batch_size) for 1, 5, 10",
        ],
        "results": {},
    }

    def save_manifest() -> None:
        manifest["output_sha256"] = {
            path.name: file_hash(path) for path in sorted(output_dir.iterdir())
            if path.is_file() and path.name != "manifest.json"
        }
        (output_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    try:
        distributions = sorted(
            {f"{dist.metadata['Name']}=={dist.version}" for dist in metadata.distributions()},
            key=str.casefold,
        )
        (output_dir / "installed_distributions.txt").write_text(
            "\n".join(distributions) + "\n", encoding="utf-8"
        )
        manifest["results"]["installed_distribution_count"] = len(distributions)

        for name, cmd in (
            ("environment_check", [sys.executable, "scripts/check_environment.py"]),
            ("pytest", [sys.executable, "-m", "pytest", "-v"]),
        ):
            result = command(cmd)
            (output_dir / f"{name}.log").write_text(
                "$ " + " ".join(cmd) + "\n" + result.stdout + result.stderr,
                encoding="utf-8",
            )
            manifest["results"][f"{name}_exit_code"] = result.returncode
            if result.returncode:
                raise RuntimeError(f"{name} failed; see {name}.log")

        compiled = compile_contract()
        summary = run_interim_check(
            db_path=output_dir / "interim_ledger.db",
            output_path=output_dir / "interim_summary.json",
            compiled=compiled,
        )
        manifest["results"]["interim_reconciliation_diff"] = summary["reconciliation_diff"]
        (output_dir / "interim_run.log").write_text(
            f"reconciliation_passed={summary['reconciliation_passed']}\n"
            f"reconciliation_diff={summary['reconciliation_diff']}\n"
            f"settled_db={summary['accounting']['settled_db']}\n",
            encoding="utf-8",
        )

        scenarios = [run_scenario(compiled, size) for size in (1, 5, 10)]
        reference_gas = scenarios[0]["total_gas"]
        for scenario in scenarios:
            scenario["gas_per_purchase"] = scenario["total_gas"] / scenario["purchase_count"]
            scenario["change_vs_individual_percent"] = (
                scenario["total_gas"] / reference_gas - 1
            ) * 100
        gas = {
            "solidity_version": SOLC_VERSION,
            "optimizer": {"enabled": True, "runs": OPTIMIZER_RUNS},
            "backend": "EthereumTesterProvider/Py-EVM",
            "method": "Fresh chain per scenario; same ordered purchases; no provider aggregation; settlement gas only.",
            "scenarios": scenarios,
        }
        (output_dir / "gas_benchmark.json").write_text(json.dumps(gas, indent=2), encoding="utf-8")
        (output_dir / "gas_run.log").write_text(
            "\n".join(
                f"N={item['batch_size']} transactions={item['settlement_transactions']} "
                f"total_gas={item['total_gas']} gas_per_purchase={item['gas_per_purchase']:.1f}"
                for item in scenarios
            ) + "\n", encoding="utf-8",
        )
        manifest["results"]["gas_total_by_batch_size"] = {
            str(item["batch_size"]): item["total_gas"] for item in scenarios
        }
        manifest["results"]["completed"] = True
    except Exception as exc:
        manifest["results"]["completed"] = False
        manifest["results"]["error"] = str(exc)
        raise
    finally:
        save_manifest()

    print(f"M0 baseline: {output_dir}")
    print(f"Tests: {manifest['results']['pytest_exit_code']}; reconciliation diff: {summary['reconciliation_diff']}")
    print(f"Gas totals: {manifest['results']['gas_total_by_batch_size']}")


if __name__ == "__main__":
    main()
