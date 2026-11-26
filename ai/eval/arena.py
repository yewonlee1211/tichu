from __future__ import annotations

import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import torch

from tichu_env.combinations import Combo
from tichu_env.env import StepResult, TichuEnv
from tichu_env.match import MatchEnv, MatchStart
from tichu_env.state import DEFAULT_TARGET_SCORE

from agents.advanced_heuristic import AdvancedHeuristicAgent
from agents.heuristic import HeuristicAgent
from agents.policy_network import TichuPolicyValueNet

SeatChooser = Callable[[StepResult], "Combo | None"]

DEFAULT_CHECKPOINT_DIR = Path("checkpoints")
_ELO_CLIP_EPS = 1e-3


@dataclass(frozen=True)
class ArenaResult:
    games: int
    team_a_wins: int
    team_b_wins: int
    draws: int
    team_a_win_rate: float
    team_a_elo_diff: float


def load_checkpoint(path: Path, **network_kwargs) -> TichuPolicyValueNet:
    """Loads a `train.py`-produced `checkpoint_*.pt` into a fresh, eval-mode network.
    `network_kwargs` must match the architecture the checkpoint was saved with
    (hidden_dim/embedding_dim) if it differs from the defaults."""
    network = TichuPolicyValueNet(**network_kwargs)
    network.load_state_dict(torch.load(path, weights_only=True))
    network.eval()
    return network


def policy_chooser(network: TichuPolicyValueNet, *, deterministic: bool = True) -> SeatChooser:
    """Builds a seat-chooser from a policy network. Arena play defaults to the
    network's best move (argmax over candidate logits) rather than sampling --
    evaluation measures the policy's actual strength, not the exploration
    behaviour self-play needs during training. Pass `deterministic=False` to
    sample instead, e.g. to see the same checkpoint's variance across games."""

    def choose(result: StepResult) -> Combo | None:
        combos = [combo for combo, _ in result.legal_actions]
        action_vectors = torch.as_tensor(
            np.stack([vec for _, vec in result.legal_actions]), dtype=torch.float32
        )
        obs = torch.as_tensor(result.observation, dtype=torch.float32)
        with torch.no_grad():
            output = network(obs, action_vectors)
        if deterministic:
            index = int(torch.argmax(output.action_logits).item())
        else:
            probs = torch.softmax(output.action_logits, dim=-1).tolist()
            index = random.choices(range(len(combos)), weights=probs, k=1)[0]
        return combos[index]

    return choose


def heuristic_chooser(agent: HeuristicAgent | None = None) -> SeatChooser:
    agent = agent if agent is not None else HeuristicAgent()
    return lambda result: agent.choose_action(result.legal_actions)


def advanced_heuristic_chooser(agent: AdvancedHeuristicAgent | None = None) -> SeatChooser:
    agent = agent if agent is not None else AdvancedHeuristicAgent()
    return lambda result: agent.choose_action(result.state, result.legal_actions)


def play_arena_round(env: TichuEnv, seat_choosers: dict[int, SeatChooser]) -> tuple[int, int]:
    """Plays one round to completion, letting each seat's chooser pick every
    one of its turns, and returns that round's (team0_delta, team1_delta)."""
    result = env.reset()
    while not result.done:
        combo = seat_choosers[result.player](result)
        result = env.step(combo)
    return result.info["team_scores"]


def run_arena(
    team_a_chooser: SeatChooser,
    team_b_chooser: SeatChooser,
    games: int,
    rng: random.Random | None = None,
) -> ArenaResult:
    """Plays `games` rounds with `team_a_chooser` at seats 0 and 2 (team 0) and
    `team_b_chooser` at seats 1 and 3 (team 1). Reports team A's win rate and an
    Elo rating gap estimated from that win rate via the standard performance-rating
    formula (assuming both sides started at equal rating). The exact target win
    rate/Elo threshold is intentionally left open per the plan -- this is meant to
    let you observe an improvement *trend* across checkpoints, not pass/fail a
    fixed bar."""
    rng = rng if rng is not None else random.Random()
    env = TichuEnv(rng=rng)
    seat_choosers = {0: team_a_chooser, 1: team_b_chooser, 2: team_a_chooser, 3: team_b_chooser}

    team_a_wins = 0
    team_b_wins = 0
    draws = 0
    for _ in range(games):
        team0_delta, team1_delta = play_arena_round(env, seat_choosers)
        if team0_delta > team1_delta:
            team_a_wins += 1
        elif team0_delta < team1_delta:
            team_b_wins += 1
        else:
            draws += 1

    win_rate = team_a_wins / games
    score = (team_a_wins + 0.5 * draws) / games
    elo_diff = _elo_diff_from_win_rate(score)

    return ArenaResult(
        games=games,
        team_a_wins=team_a_wins,
        team_b_wins=team_b_wins,
        draws=draws,
        team_a_win_rate=win_rate,
        team_a_elo_diff=elo_diff,
    )


@dataclass(frozen=True)
class MatchOutcome:
    team_scores: tuple[int, int]
    winner: int
    rounds: int


@dataclass(frozen=True)
class MatchArenaResult:
    matches: int
    team_a_wins: int
    team_b_wins: int
    team_a_win_rate: float
    team_a_elo_diff: float
    mean_rounds: float


def play_arena_match(env: MatchEnv, seat_choosers: dict[int, SeatChooser], target_score: int) -> MatchOutcome:
    """Plays one whole match from (0, 0) to `target_score` (see
    `tichu_env.match.MatchEnv`, including its tie rule), letting each seat's
    chooser pick every one of its turns."""
    result = env.reset(MatchStart(target_score=target_score, team_scores=(0, 0)))
    rounds = 0
    while not result.done:
        result = env.step(seat_choosers[result.player](result))
        rounds += "round_scores" in result.info
    return MatchOutcome(team_scores=env.team_scores, winner=result.info["winner"], rounds=rounds)


def run_match_arena(
    team_a_chooser: SeatChooser,
    team_b_chooser: SeatChooser,
    matches: int,
    target_score: int = DEFAULT_TARGET_SCORE,
    rng: random.Random | None = None,
) -> MatchArenaResult:
    """Match-level counterpart to `run_arena`: plays `matches` whole matches
    (team A at seats 0/2, team B at 1/3) and reports team A's match win rate,
    the Elo gap implied by it, and the mean match length in rounds. Matches
    never end drawn (the tie rule plays extra rounds), so there is no draw
    count."""
    if matches <= 0:
        raise ValueError("matches must be positive")
    env = MatchEnv(rng=rng if rng is not None else random.Random())
    seat_choosers = {0: team_a_chooser, 1: team_b_chooser, 2: team_a_chooser, 3: team_b_chooser}

    outcomes = [play_arena_match(env, seat_choosers, target_score) for _ in range(matches)]
    team_a_wins = sum(1 for outcome in outcomes if outcome.winner == 0)
    win_rate = team_a_wins / matches
    return MatchArenaResult(
        matches=matches,
        team_a_wins=team_a_wins,
        team_b_wins=matches - team_a_wins,
        team_a_win_rate=win_rate,
        team_a_elo_diff=_elo_diff_from_win_rate(win_rate),
        mean_rounds=sum(outcome.rounds for outcome in outcomes) / matches,
    )


def _elo_diff_from_win_rate(score: float) -> float:
    """Standard performance-rating estimate of the Elo gap implied by a score
    (wins + 0.5*draws, over N games), clipped away from the 0/1 boundary so a
    small smoke-test sample size never divides by zero or returns +/-inf."""
    clipped = min(max(score, _ELO_CLIP_EPS), 1 - _ELO_CLIP_EPS)
    return -400.0 * math.log10(1.0 / clipped - 1.0)


def _resolve_checkpoint(spec: str, checkpoint_dir: Path) -> Path:
    if spec != "latest":
        return Path(spec)
    candidates = sorted(checkpoint_dir.glob("checkpoint_*.pt"), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise FileNotFoundError(f"no checkpoint_*.pt files found in {checkpoint_dir}")
    return candidates[-1]


def _resolve_opponent_chooser(
    opponent_spec: str, checkpoint_dir: Path, *, deterministic: bool, **network_kwargs
) -> SeatChooser:
    """Resolves the CLI's `--opponent` spec into a `SeatChooser`: `"heuristic"` for
    `HeuristicAgent`, `"advanced_heuristic"` for `AdvancedHeuristicAgent`, or a
    checkpoint path (or `"latest"`) for another trained policy."""
    if opponent_spec == "heuristic":
        return heuristic_chooser()
    if opponent_spec == "advanced_heuristic":
        return advanced_heuristic_chooser()
    opponent_path = _resolve_checkpoint(opponent_spec, checkpoint_dir)
    return policy_chooser(load_checkpoint(opponent_path, **network_kwargs), deterministic=deterministic)


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Evaluate a Tichu policy checkpoint against a heuristic baseline or another checkpoint."
    )
    parser.add_argument("--checkpoint", required=True, help="Checkpoint path, or 'latest' for the newest in --checkpoint-dir.")
    parser.add_argument(
        "--opponent", default="heuristic", help="'heuristic', 'advanced_heuristic', a checkpoint path, or 'latest'."
    )
    parser.add_argument("--checkpoint-dir", type=Path, default=DEFAULT_CHECKPOINT_DIR)
    parser.add_argument(
        "--games",
        type=int,
        default=100,
        help="Number of rounds (--mode round), whole matches (--mode match), or deals (--mode duplicate).",
    )
    parser.add_argument(
        "--mode",
        choices=("round", "match", "duplicate"),
        default="round",
        help=(
            "'round': per-round win rate; 'match': whole matches to --target-score, match win rate; "
            "'duplicate': the first --games deals of --deal-file, each played from both seat pairs, ADP."
        ),
    )
    parser.add_argument("--target-score", type=int, default=DEFAULT_TARGET_SCORE, help="Match target (--mode match).")
    parser.add_argument("--deal-file", type=Path, default=None, help="Deal set (--mode duplicate); default deals/duplicate_v1.txt.")
    parser.add_argument("--csv-out", type=Path, default=None, help="Per-deal results CSV (--mode duplicate).")
    parser.add_argument("--stochastic", action="store_true", help="Sample actions instead of playing the argmax move.")
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()

    checkpoint_path = _resolve_checkpoint(args.checkpoint, args.checkpoint_dir)
    team_a_chooser = policy_chooser(load_checkpoint(checkpoint_path), deterministic=not args.stochastic)

    team_b_chooser = _resolve_opponent_chooser(
        args.opponent, args.checkpoint_dir, deterministic=not args.stochastic
    )

    if args.mode == "duplicate":
        from eval.duplicate import DEFAULT_DEAL_FILE, read_deal_set, run_duplicate_arena, write_duplicate_csv

        decks = read_deal_set(args.deal_file if args.deal_file is not None else DEFAULT_DEAL_FILE)
        if not 0 < args.games <= len(decks):
            parser.error(f"--games must be between 1 and the deal file's {len(decks)} deals")
        dup_result = run_duplicate_arena(team_a_chooser, team_b_chooser, decks[: args.games])
        if args.csv_out is not None:
            write_duplicate_csv(args.csv_out, dup_result)
        print(
            f"{args.games} deals ({2 * args.games} rounds, duplicate): A ADP {dup_result.adp:+.2f} "
            f"(std(dup) {dup_result.std_dup:.2f}, stderr {dup_result.stderr:.2f})"
        )
        return

    rng = random.Random(args.seed) if args.seed is not None else None
    if args.mode == "match":
        match_result = run_match_arena(
            team_a_chooser, team_b_chooser, matches=args.games, target_score=args.target_score, rng=rng
        )
        print(
            f"{match_result.matches} matches (target {args.target_score}): A won {match_result.team_a_wins}, "
            f"B won {match_result.team_b_wins} (A match win rate {match_result.team_a_win_rate:.1%}, "
            f"Elo diff {match_result.team_a_elo_diff:+.1f}, mean {match_result.mean_rounds:.1f} rounds/match)"
        )
        return

    result = run_arena(team_a_chooser, team_b_chooser, games=args.games, rng=rng)

    print(
        f"{result.games} games: A won {result.team_a_wins}, B won {result.team_b_wins}, draws {result.draws} "
        f"(A win rate {result.team_a_win_rate:.1%}, Elo diff {result.team_a_elo_diff:+.1f})"
    )


if __name__ == "__main__":
    _main()
