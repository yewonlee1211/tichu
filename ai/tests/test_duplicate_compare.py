import math
import sys
from pathlib import Path

import pytest

import eval.duplicate_compare as compare_module
from eval.duplicate_compare import (
    DuplicateComparison,
    compare_duplicate_results,
    load_dup_scores,
    parse_group,
)

BASE = [10.0, -30.0, 50.0, -10.0]


def _write_csv(path: Path, dups: list[float]) -> None:
    lines = ["deal_index,diff_first,diff_swapped,dup"]
    lines += [f"{i},0,0,{dup}" for i, dup in enumerate(dups)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _shifted(offset: float) -> list[float]:
    return [b + offset for b in BASE]


def _comparison(**overrides) -> DuplicateComparison:
    fields = dict(
        deal_count=5000,
        adp={},
        std_dup=100.0,
        sd_diff_all=100.0,
        sd_diff_within=100.0,
        s_run_observed=3.0,
        s_run_shared=3.0,
        s_run_independent=3.0,
        group_comparisons=(),
    )
    fields.update(overrides)
    return DuplicateComparison(**fields)


# ---------------------------------------------------------------------------
# loading and parsing
# ---------------------------------------------------------------------------


def test_load_dup_scores_reads_the_dup_column(tmp_path: Path):
    path = tmp_path / "m.csv"
    _write_csv(path, [1.5, -2.0, 3.0])

    assert load_dup_scores(path) == [1.5, -2.0, 3.0]


def test_parse_group_splits_name_and_comma_separated_models():
    assert parse_group("coef0=a,b,c") == ("coef0", ("a", "b", "c"))


@pytest.mark.parametrize("raw", ["coef0", "=a,b", "coef0=", "coef0=a,,b"])
def test_parse_group_rejects_malformed_specs(raw: str):
    with pytest.raises(ValueError):
        parse_group(raw)


# ---------------------------------------------------------------------------
# compare_duplicate_results
# ---------------------------------------------------------------------------


def test_constant_offsets_give_exact_adp_s_run_and_group_difference():
    scores = {"m1": _shifted(0), "m2": _shifted(2), "m3": _shifted(10), "m4": _shifted(14)}
    groups = {"g1": ("m1", "m2"), "g2": ("m3", "m4")}

    result = compare_duplicate_results(scores, groups)

    base_mean = sum(BASE) / len(BASE)
    assert result.deal_count == 4
    assert result.adp == pytest.approx({"m1": base_mean, "m2": base_mean + 2, "m3": base_mean + 10, "m4": base_mean + 14})
    # every model has the same per-deal spread, and paired differences are constant
    assert result.sd_diff_all == pytest.approx(0)
    # deviations from group means: g1 -> +-1, g2 -> +-2; ss = 10, df = 2
    assert result.s_run_observed == pytest.approx(math.sqrt(5))
    assert result.s_run_shared == pytest.approx(math.sqrt(5))
    (pair,) = result.group_comparisons
    assert (pair.group_a, pair.group_b) == ("g1", "g2")
    assert pair.diff == pytest.approx(11)
    assert pair.se_deals == pytest.approx(0)
    assert pair.se_runs == pytest.approx(math.sqrt(5))


def test_s_run_is_reported_as_zero_when_run_spread_is_below_measurement_noise():
    scores = {"m1": BASE, "m2": [b + d for b, d in zip(BASE, [5, -5, 5, -5])]}

    result = compare_duplicate_results(scores, {"g": ("m1", "m2")})

    assert result.s_run_observed == pytest.approx(0)
    assert result.s_run_shared == 0.0
    assert result.s_run_independent == 0.0
    assert result.deals_for_precision() is None


def test_group_with_a_single_model_has_no_run_based_standard_error():
    scores = {"m1": _shifted(0), "m2": _shifted(2), "m3": _shifted(5)}

    result = compare_duplicate_results(scores, {"g1": ("m1", "m2"), "g2": ("m3",)})

    (pair,) = result.group_comparisons
    assert pair.diff == pytest.approx(4)
    assert pair.se_runs is None


def test_rejects_models_with_different_deal_counts():
    with pytest.raises(ValueError):
        compare_duplicate_results({"m1": BASE, "m2": BASE[:3]}, {"g": ("m1", "m2")})


def test_rejects_groups_without_any_repeated_setting():
    with pytest.raises(ValueError):
        compare_duplicate_results({"m1": BASE, "m2": BASE}, {"g1": ("m1",), "g2": ("m2",)})


def test_rejects_a_model_listed_in_two_groups():
    with pytest.raises(ValueError):
        compare_duplicate_results({"m1": BASE, "m2": BASE}, {"g1": ("m1", "m2"), "g2": ("m2",)})


# ---------------------------------------------------------------------------
# sample-size estimates
# ---------------------------------------------------------------------------


def test_deals_for_delta_and_detectable_delta_are_inverse_of_each_other():
    comparison = _comparison(sd_diff_all=100.0)

    assert comparison.deals_for_delta(5) == pytest.approx((2.8 * 100 / 5) ** 2)
    assert comparison.detectable_delta(3136) == pytest.approx(5)


def test_deals_for_precision_uses_shared_deal_noise_with_e_at_one_third_of_s_run():
    comparison = _comparison(sd_diff_within=90.0, s_run_shared=3.0)

    assert comparison.deals_for_precision() == pytest.approx((90 / math.sqrt(2) / 1.0) ** 2)


def test_recommended_deals_takes_the_stricter_rule_and_respects_the_cap():
    comparison = _comparison(sd_diff_all=100.0, sd_diff_within=90.0, s_run_shared=3.0)

    # N_delta(5) = 3136, N_e = 4050 -> stricter is N_e
    assert comparison.recommended_deals(delta=5, max_deals=5000) == 4050
    assert comparison.recommended_deals(delta=5, max_deals=4000) == 4000
    # without a usable s_run only the delta rule applies
    assert _comparison(sd_diff_all=100.0, s_run_shared=0.0).recommended_deals(delta=5, max_deals=5000) == 3136


def test_seeds_per_setting_counts_run_spread_plus_measurement_noise():
    comparison = _comparison(sd_diff_within=100.0, s_run_shared=3.0)

    # per-run variance at N=5000: 9 + 100^2 / (2 * 5000) = 10 -> 2 * 2.8^2 * 10 / 5^2 = 6.27
    assert comparison.seeds_per_setting(delta=5, deal_count=5000) == 7


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_prints_a_report_for_the_given_groups(tmp_path: Path, monkeypatch, capsys):
    for name, offset in {"a0": 0, "a1": 2, "b0": 10, "b1": 14}.items():
        _write_csv(tmp_path / f"{name}.csv", _shifted(offset))
    monkeypatch.setattr(
        sys,
        "argv",
        ["duplicate_compare.py", "--results", str(tmp_path), "--group", "A=a0,a1", "--group", "B=b0,b1"],
    )

    compare_module._main()

    output = capsys.readouterr().out
    assert "deals per model: 4" in output
    assert "delta = 5" in output
    assert "B - A" in output


def test_cli_rejects_a_missing_result_file(tmp_path: Path, monkeypatch):
    _write_csv(tmp_path / "a0.csv", BASE)
    monkeypatch.setattr(
        sys,
        "argv",
        ["duplicate_compare.py", "--results", str(tmp_path), "--group", "A=a0,missing"],
    )

    with pytest.raises(SystemExit):
        compare_module._main()
