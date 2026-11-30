"""Compare single-round duplicate results (`arena --mode duplicate --csv-out`)
across training settings, and size the next comparison.

Each *group* is one training setting (hyperparameters); its *models* are
independent training runs of that setting (different seeds), all evaluated on
the same fixed deal set. From the per-deal `dup` columns this reports:

- each model's ADP, and the pooled per-deal spread `std(dup)`;
- `sd_diff`: spread of the per-deal difference between two models' dup scores
  (smaller than `std(dup)` because both models played the same deals);
- `s_run`: run-to-run spread of ADP within a setting, pooled over groups and
  corrected for measurement noise. Because all models share the deals, the
  noise in a model's deviation from its group mean is `sd_diff^2 / (2N)`; the
  `std(dup)^2 / N` (independent-deal) correction is shown alongside;
- the deal count needed for (a) ADP precision `e <= s_run / 3` and
  (b) detecting a difference `delta` (`N = (2.8 * sd_diff / delta)^2`, i.e. a
  5% two-sided test with 80% power), and the seeds per setting needed to
  detect `delta` between two settings' mean ADP.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import math
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

# z_{0.975} + z_{0.80}: 5% two-sided test with 80% power.
Z_TEST_PLUS_POWER = 2.8
# ADP measurement error should be at most this fraction of the run-to-run spread.
RUN_SPREAD_TO_PRECISION = 3
DEFAULT_DELTA = 5.0
# Size of the committed deal set (deals/duplicate_v1.txt).
DEFAULT_MAX_DEALS = 5000

Groups = Mapping[str, Sequence[str]]


@dataclass(frozen=True)
class GroupComparison:
    group_a: str
    group_b: str
    diff: float  # mean ADP of group_b minus group_a
    se_deals: float  # deal noise only (paired over shared deals)
    se_runs: float | None  # across runs; None if a group has a single run


@dataclass(frozen=True)
class DuplicateComparison:
    deal_count: int
    adp: Mapping[str, float]
    std_dup: float
    sd_diff_all: float
    sd_diff_within: float
    s_run_observed: float
    s_run_shared: float
    s_run_independent: float
    group_comparisons: tuple[GroupComparison, ...]

    def deals_for_delta(self, delta: float) -> float:
        return (Z_TEST_PLUS_POWER * self.sd_diff_all / delta) ** 2

    def detectable_delta(self, deal_count: int) -> float:
        return Z_TEST_PLUS_POWER * self.sd_diff_all / math.sqrt(deal_count)

    def deals_for_precision(self) -> float | None:
        """Deals for `e <= s_run / 3` with shared-deal noise; None if s_run is 0."""
        if self.s_run_shared <= 0:
            return None
        target_error = self.s_run_shared / RUN_SPREAD_TO_PRECISION
        return (self.sd_diff_within / math.sqrt(2) / target_error) ** 2

    def recommended_deals(self, delta: float, max_deals: int) -> int:
        """Stricter of the precision and delta rules (delta only if s_run is 0), capped."""
        needed = self.deals_for_delta(delta)
        precision = self.deals_for_precision()
        if precision is not None:
            needed = max(needed, precision)
        return min(math.ceil(round(needed, 6)), max_deals)

    def seeds_per_setting(self, delta: float, deal_count: int) -> int:
        """Runs per setting to detect `delta` between two settings' mean ADP,
        each run evaluated on `deal_count` shared deals."""
        run_variance = self.s_run_shared**2 + self.sd_diff_within**2 / (2 * deal_count)
        return math.ceil(round(2 * Z_TEST_PLUS_POWER**2 * run_variance / delta**2, 6))


def load_dup_scores(path: Path) -> list[float]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [float(row["dup"]) for row in csv.DictReader(handle)]


def parse_group(raw: str) -> tuple[str, tuple[str, ...]]:
    """`name=model1,model2,...` -> (name, models)."""
    name, sep, models_part = raw.partition("=")
    models = tuple(model.strip() for model in models_part.split(","))
    if not sep or not name.strip() or not all(models):
        raise ValueError(f"expected NAME=model1,model2,... but got {raw!r}")
    return name.strip(), models


def _validate(scores: Mapping[str, Sequence[float]], groups: Groups) -> int:
    listed = [model for models in groups.values() for model in models]
    if len(listed) != len(set(listed)):
        raise ValueError("a model is listed in more than one group")
    missing = set(listed) - set(scores)
    if missing:
        raise ValueError(f"no scores for models: {sorted(missing)}")
    lengths = {len(scores[model]) for model in listed}
    if len(lengths) != 1:
        raise ValueError(f"models were evaluated on different deal counts: {sorted(lengths)}")
    deal_count = lengths.pop()
    if deal_count < 2:
        raise ValueError("need at least 2 deals per model")
    if not any(len(models) >= 2 for models in groups.values()):
        raise ValueError("need at least one group with 2+ runs to estimate run-to-run spread")
    return deal_count


def _sd_diff(a: Sequence[float], b: Sequence[float]) -> float:
    return statistics.stdev([x - y for x, y in zip(a, b)])


def _pooled_sd_diff(scores: Mapping[str, Sequence[float]], pairs: Sequence[tuple[str, str]]) -> float:
    return math.sqrt(statistics.fmean([_sd_diff(scores[a], scores[b]) ** 2 for a, b in pairs]))


def _observed_run_variance(adp: Mapping[str, float], groups: Groups) -> float:
    squares, df = 0.0, 0
    for models in groups.values():
        group_mean = statistics.fmean(adp[model] for model in models)
        squares += sum((adp[model] - group_mean) ** 2 for model in models)
        df += len(models) - 1
    return squares / df


def _corrected_sd(observed_variance: float, noise_variance: float) -> float:
    corrected = observed_variance - noise_variance
    return math.sqrt(corrected) if corrected > 0 else 0.0


def _compare_groups(
    scores: Mapping[str, Sequence[float]], adp: Mapping[str, float], a: str, b: str, groups: Groups
) -> GroupComparison:
    deal_count = len(scores[groups[a][0]])
    per_deal = [
        statistics.fmean(scores[m][i] for m in groups[b]) - statistics.fmean(scores[m][i] for m in groups[a])
        for i in range(deal_count)
    ]
    se_runs = None
    if len(groups[a]) >= 2 and len(groups[b]) >= 2:
        se_runs = math.sqrt(
            sum(statistics.variance([adp[m] for m in groups[g]]) / len(groups[g]) for g in (a, b))
        )
    return GroupComparison(
        group_a=a,
        group_b=b,
        diff=statistics.fmean(per_deal),
        se_deals=statistics.stdev(per_deal) / math.sqrt(deal_count),
        se_runs=se_runs,
    )


def compare_duplicate_results(scores: Mapping[str, Sequence[float]], groups: Groups) -> DuplicateComparison:
    deal_count = _validate(scores, groups)
    models = [model for group in groups.values() for model in group]
    adp = {model: statistics.fmean(scores[model]) for model in models}
    std_dup = math.sqrt(statistics.fmean(statistics.variance(scores[model]) for model in models))
    within_pairs = [pair for group in groups.values() for pair in itertools.combinations(group, 2)]
    sd_diff_within = _pooled_sd_diff(scores, within_pairs)
    observed = _observed_run_variance(adp, groups)
    return DuplicateComparison(
        deal_count=deal_count,
        adp=adp,
        std_dup=std_dup,
        sd_diff_all=_pooled_sd_diff(scores, list(itertools.combinations(models, 2))),
        sd_diff_within=sd_diff_within,
        s_run_observed=math.sqrt(observed),
        s_run_shared=_corrected_sd(observed, sd_diff_within**2 / (2 * deal_count)),
        s_run_independent=_corrected_sd(observed, std_dup**2 / deal_count),
        group_comparisons=tuple(
            _compare_groups(scores, adp, a, b, groups) for a, b in itertools.combinations(groups, 2)
        ),
    )


def format_report(result: DuplicateComparison, groups: Groups, delta: float, max_deals: int) -> str:
    n = result.deal_count
    lines = [f"deals per model: {n}", ""]
    for name, models in groups.items():
        lines.append(f"[{name}]")
        lines += [f"  {model:32s} ADP {result.adp[model]:+8.2f}" for model in models]
    lines += [
        "",
        f"pooled std(dup): {result.std_dup:.2f}",
        f"pooled sd_diff: all pairs {result.sd_diff_all:.2f}, within-group pairs {result.sd_diff_within:.2f}",
        f"s_run: observed {result.s_run_observed:.2f}, corrected (shared deals) {result.s_run_shared:.2f}, "
        f"corrected (independent deals) {result.s_run_independent:.2f}",
    ]
    precision = result.deals_for_precision()
    precision_text = f"{precision:.0f}" if precision is not None else "n/a (s_run below measurement noise)"
    lines += [
        "",
        f"delta = {delta:g}:",
        f"  deals for e <= s_run/3: {precision_text}",
        f"  deals for delta:        {result.deals_for_delta(delta):.0f}",
        f"  recommended deals (cap {max_deals}): {result.recommended_deals(delta, max_deals)}",
        f"  detectable delta at {n} deals: {result.detectable_delta(n):.2f}",
        f"  seeds per setting at {n} deals: {result.seeds_per_setting(delta, n)}",
        "",
    ]
    for pair in result.group_comparisons:
        se_runs = f"{pair.se_runs:.2f}" if pair.se_runs is not None else "n/a"
        lines.append(
            f"{pair.group_b} - {pair.group_a}: {pair.diff:+.2f} "
            f"(SE deal noise only {pair.se_deals:.2f}, SE across runs {se_runs})"
        )
    return "\n".join(lines)


def _main() -> None:
    parser = argparse.ArgumentParser(description="Compare duplicate-evaluation results across training settings.")
    parser.add_argument("--results", type=Path, required=True, help="folder holding <model>.csv files")
    parser.add_argument("--group", action="append", required=True, help="NAME=model1,model2,... (repeatable)")
    parser.add_argument("--delta", type=float, default=DEFAULT_DELTA)
    parser.add_argument("--max-deals", type=int, default=DEFAULT_MAX_DEALS)
    args = parser.parse_args()
    try:
        groups = dict(parse_group(raw) for raw in args.group)
        models = [model for group in groups.values() for model in group]
        missing = [model for model in models if not (args.results / f"{model}.csv").exists()]
        if missing:
            raise ValueError(f"missing result files in {args.results}: {missing}")
        scores = {model: load_dup_scores(args.results / f"{model}.csv") for model in models}
        result = compare_duplicate_results(scores, groups)
    except ValueError as error:
        parser.error(str(error))
    print(format_report(result, groups, args.delta, args.max_deals))


if __name__ == "__main__":
    _main()
