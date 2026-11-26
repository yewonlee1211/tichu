import csv
import random
import statistics
import sys
from pathlib import Path

import pytest
import torch

import eval.arena as arena_module
from tichu_env.cards import create_deck
from tichu_env.env import TichuEnv

from agents.advanced_heuristic import AdvancedHeuristicAgent
from agents.heuristic import HeuristicAgent
from agents.policy_network import TichuPolicyValueNet
from agents.random_agent import RandomAgent

from eval.arena import advanced_heuristic_chooser, heuristic_chooser
from eval.duplicate import (
    DEFAULT_DEAL_FILE,
    decode_card,
    encode_card,
    generate_deal_set,
    play_duplicate_deal,
    read_deal_set,
    run_duplicate_arena,
    write_deal_set,
    write_duplicate_csv,
)


def _random_chooser(seed: int):
    agent = RandomAgent(rng=random.Random(seed))
    return lambda result: agent.choose_action(result.legal_actions)


def _is_full_deck(deck) -> bool:
    return len(deck) == 56 and set(deck) == set(create_deck())


# ---------------------------------------------------------------------------
# deal-set file format
# ---------------------------------------------------------------------------


def test_every_card_survives_an_encode_decode_round_trip():
    for card in create_deck():
        assert decode_card(encode_card(card)) == card


def test_generate_deal_set_is_reproducible_and_every_deal_is_a_full_deck():
    first = generate_deal_set(count=5, seed=3)
    second = generate_deal_set(count=5, seed=3)

    assert first == second
    assert len(first) == 5
    assert all(_is_full_deck(deck) for deck in first)
    assert len(set(first)) == 5


def test_deal_set_file_round_trips_exactly(tmp_path: Path):
    decks = generate_deal_set(count=4, seed=8)
    path = tmp_path / "deals.txt"

    write_deal_set(path, decks, seed=8)

    assert read_deal_set(path) == decks


def test_read_deal_set_rejects_a_line_that_is_not_a_full_deck(tmp_path: Path):
    path = tmp_path / "deals.txt"
    tokens = [encode_card(card) for card in create_deck()]
    path.write_text(" ".join(tokens[:-1]) + "\n", encoding="utf-8")

    with pytest.raises(ValueError):
        read_deal_set(path)


def test_committed_deal_file_holds_5000_full_decks():
    decks = read_deal_set(Path(__file__).resolve().parent.parent / DEFAULT_DEAL_FILE)

    assert len(decks) == 5000
    assert all(_is_full_deck(deck) for deck in decks)
    assert len(set(decks)) == 5000


# ---------------------------------------------------------------------------
# play_duplicate_deal
# ---------------------------------------------------------------------------


def test_team_a_plays_seats_0_and_2_first_then_seats_1_and_3_on_the_same_deck():
    deck = generate_deal_set(count=1, seed=1)[0]
    seats_per_round: list[set[int]] = [set(), set()]
    hands_per_round: list = []
    heuristic_choose = heuristic_chooser(HeuristicAgent())

    def recording_choose(result):
        seats_per_round[len(hands_per_round) - 1].add(result.player)
        return heuristic_choose(result)

    original_reset = TichuEnv.reset

    def recording_reset(self, *args, **kwargs):
        result = original_reset(self, *args, **kwargs)
        hands_per_round.append(result.state.hands)
        return result

    TichuEnv.reset = recording_reset
    try:
        play_duplicate_deal(deck, recording_choose, _random_chooser(2))
    finally:
        TichuEnv.reset = original_reset

    assert seats_per_round == [{0, 2}, {1, 3}]
    assert hands_per_round[0] == hands_per_round[1]


def test_identical_choosers_on_both_sides_score_exactly_zero_on_every_deal():
    choose = advanced_heuristic_chooser(AdvancedHeuristicAgent())

    for deck in generate_deal_set(count=5, seed=4):
        diff_first, diff_swapped = play_duplicate_deal(deck, choose, choose)
        assert diff_first == -diff_swapped


def test_play_duplicate_deal_matches_an_independent_replay_of_both_rounds():
    deck = generate_deal_set(count=1, seed=6)[0]
    heuristic_choose = heuristic_chooser(HeuristicAgent())
    advanced_choose = advanced_heuristic_chooser(AdvancedHeuristicAgent())

    diff_first, diff_swapped = play_duplicate_deal(deck, heuristic_choose, advanced_choose)

    def replay(choosers) -> tuple[int, int]:
        env = TichuEnv()
        result = env.reset(deck=deck)
        while not result.done:
            result = env.step(choosers[result.player](result))
        return result.info["team_scores"]

    first = replay({0: heuristic_choose, 1: advanced_choose, 2: heuristic_choose, 3: advanced_choose})
    swapped = replay({0: advanced_choose, 1: heuristic_choose, 2: advanced_choose, 3: heuristic_choose})
    assert diff_first == first[0] - first[1]
    assert diff_swapped == swapped[1] - swapped[0]


# ---------------------------------------------------------------------------
# run_duplicate_arena
# ---------------------------------------------------------------------------


def test_run_duplicate_arena_reports_the_mean_spread_and_standard_error_of_dup_scores():
    decks = generate_deal_set(count=6, seed=5)

    result = run_duplicate_arena(heuristic_chooser(HeuristicAgent()), _random_chooser(7), decks)

    dups = [deal.dup for deal in result.deals]
    assert [deal.deal_index for deal in result.deals] == list(range(6))
    assert all(deal.dup == (deal.diff_first + deal.diff_swapped) / 2 for deal in result.deals)
    assert result.adp == pytest.approx(statistics.fmean(dups))
    assert result.std_dup == pytest.approx(statistics.stdev(dups))
    assert result.stderr == pytest.approx(statistics.stdev(dups) / 6**0.5)


def test_heuristic_team_has_a_positive_adp_against_a_random_team():
    decks = generate_deal_set(count=20, seed=9)

    result = run_duplicate_arena(heuristic_chooser(HeuristicAgent()), _random_chooser(10), decks)

    assert result.adp > 0


def test_run_duplicate_arena_rejects_an_empty_deal_set():
    with pytest.raises(ValueError):
        run_duplicate_arena(heuristic_chooser(), heuristic_chooser(), [])


def test_write_duplicate_csv_writes_one_row_per_deal(tmp_path: Path):
    result = run_duplicate_arena(heuristic_chooser(), _random_chooser(3), generate_deal_set(count=3, seed=2))
    path = tmp_path / "out" / "dup.csv"

    write_duplicate_csv(path, result)

    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [int(row["deal_index"]) for row in rows] == [0, 1, 2]
    assert [float(row["dup"]) for row in rows] == [deal.dup for deal in result.deals]
    assert set(rows[0]) == {"deal_index", "diff_first", "diff_swapped", "dup"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_duplicate_mode_plays_the_first_n_deals_of_the_deal_file(tmp_path: Path, monkeypatch, capsys):
    checkpoint = tmp_path / "checkpoint_1.pt"
    torch.save(TichuPolicyValueNet().state_dict(), checkpoint)
    deal_file = tmp_path / "deals.txt"
    write_deal_set(deal_file, generate_deal_set(count=3, seed=1), seed=1)
    csv_path = tmp_path / "dup.csv"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "arena.py",
            "--checkpoint", str(checkpoint),
            "--opponent", "advanced_heuristic",
            "--mode", "duplicate",
            "--games", "2",
            "--deal-file", str(deal_file),
            "--csv-out", str(csv_path),
        ],
    )

    arena_module._main()

    output = capsys.readouterr().out
    assert output.startswith("2 deals (4 rounds, duplicate):")
    assert "ADP" in output
    with csv_path.open(encoding="utf-8", newline="") as handle:
        assert len(list(csv.DictReader(handle))) == 2


def test_cli_duplicate_mode_rejects_asking_for_more_deals_than_the_file_holds(tmp_path: Path, monkeypatch):
    checkpoint = tmp_path / "checkpoint_1.pt"
    torch.save(TichuPolicyValueNet().state_dict(), checkpoint)
    deal_file = tmp_path / "deals.txt"
    write_deal_set(deal_file, generate_deal_set(count=2, seed=1), seed=1)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "arena.py",
            "--checkpoint", str(checkpoint),
            "--opponent", "heuristic",
            "--mode", "duplicate",
            "--games", "3",
            "--deal-file", str(deal_file),
        ],
    )

    with pytest.raises(SystemExit):
        arena_module._main()
