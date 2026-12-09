"""Check selected thesis results against the archived CSVs using Python 3."""

import csv
from math import isclose
from pathlib import Path
from statistics import mean


ROOT = Path(__file__).resolve().parent


def read_csv(relative_path):
    with (ROOT / relative_path).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def check(label, actual, expected, tolerance):
    if not isclose(actual, expected, rel_tol=0, abs_tol=tolerance):
        raise ValueError(f"{label}: obtained {actual}, expected {expected}")
    print(f"OK  {label}: {actual:.6f}")


def main():
    figures = read_csv("hera/figure-data/plotted_statistics.csv")
    for figure, expected, count in (
        ("fig_5_1", (14.24, 26.77), 8),
        ("fig_5_2", (8.79, 20.12), 1),
        ("fig_public_trace", (7.19, 16.56), 1),
    ):
        for metric, target in zip(("sla_pct", "p99_ms"), expected):
            averages = {}
            for method in ("HERA", "FCFS"):
                values = [float(r["mean"]) for r in figures
                          if (r["figure"], r["method"], r["metric"]) == (figure, method, metric)]
                if len(values) != count:
                    raise ValueError(f"{figure}/{method}/{metric}: {len(values)} rows")
                averages[method] = mean(values)
            reduction = 100 * (1 - averages["HERA"] / averages["FCFS"])
            check(f"HERA vs FCFS {figure}/{metric} (%)", reduction, target, 0.005)

    methods = read_csv("tcop/formal_main_results.csv")
    tcop = next(r for r in methods if r["internal_label"] == "lean_our")
    check("TCOP mean application time (s)", float(tcop["mean_completion_time_s"]), 0.2668, 0.00005)
    check("TCOP mean scenario P95 (s)", float(tcop["p95_completion_time_s"]), 0.4336, 0.00005)
    seeds = [r for r in read_csv("tcop/critical_path_seed_summary.csv") if r["method_key"] == "lean_our"]
    if {int(r["seed"]) for r in seeds} != set(range(51, 61)) or len(seeds) != 10:
        raise ValueError("TCOP expected one row for each seed 51 through 60")
    components = ("user_input_transfer_s", "dependency_transfer_s", "service_loading_s",
                  "waiting_s", "computation_s")
    for row in seeds:
        total = sum(float(row[key]) for key in components)
        if not isclose(total, float(row["completion_time_s"]), rel_tol=0, abs_tol=1e-8):
            raise ValueError(f"critical path total for seed {row['seed']}")
    check("TCOP critical-path service loading (s)",
          mean(float(r["service_loading_s"]) for r in seeds), 0.2014, 0.00005)


if __name__ == "__main__":
    main()
