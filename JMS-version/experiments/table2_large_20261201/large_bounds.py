"""Global makespan relaxation for the Table 2 hardware, in integer seconds.

Counts and ordered resource capacities alone are used. No observed packing,
port release sequence, resource order, candidate limit or incumbent is fixed.
The signed lower bound holds for schedules with real-valued event times too.
"""

from functools import lru_cache


def ceildiv(total, unit):
    return (total + unit - 1) // unit


def chamber_work(full, chain, limit):
    """Minimum chamber occupation implied by any selected set of products.

    In the time window from its first selected exposure to its last, let a
    chamber use F full, K chain and W cleaning cycles. Distinct full cycles
    carry <=4 selected products. A retained boundary carries at most two
    selected chain products, each of which must attend both adjacent cycles.
    Each uninterrupted chain of K_i cycles has <=K_i-1 retained boundaries.
    H productive cycles fit between cleanings, so at least r=ceil(p/(H-1))
    chain runs are needed for p=ceil(chain/2) selected retained boundaries.
    Hence K>=p+r, W>=ceil((F+K)/H)-1 and at most K-r intercycle boundaries
    retain a pair. These inequalities also hold in the presence of extra
    products whose processing starts before or ends after the chosen window.

    A retained exchange takes >=4 s (one 2 s half-turn plus two 1 s moves).
    A complete exchange takes >=11 s under front-first unloading: first
    unload both pairs with a turn (4 s), then the VTR must complete at least
    one off-chamber pick and two loads, with two inter-location trips (7 s).
    See experiments/scale75_continue_20261120/chamber_bound.py.
    With E=F+K+W-1 boundaries, exchange time >=11*E-7*(K-r).
    """
    if full + chain == 0:
        return 0
    full_cycles = ceildiv(full, 4)
    pairs = ceildiv(chain, 2)
    runs = ceildiv(pairs, limit - 1)
    chain_cycles = pairs + runs
    cleanings = (full_cycles + chain_cycles - 1) // limit
    return 191 * full_cycles + 94 * chain_cycles + 511 * cleanings + 7 * runs - 11


@lru_cache(maxsize=128)
def _bounds(n_full, n_chain, cleaning_threshold):
    # For identical eligible chambers minimize over every possible assignment.
    # The independent wafer split relaxes the requirement of pairing like
    # jobs, port-specific releases, and all inter-chamber robot conflicts.
    work = [
        [chamber_work(f, k, cleaning_threshold) for k in range(n_chain + 1)]
        for f in range(n_full + 1)
    ]
    n = n_full + n_chain
    min_span = [float("inf")] * (n + 1)
    split_witness = [None] * (n + 1)
    for f in range(n_full + 1):
        for k in range(n_chain + 1):
            count = f + k
            for left_f in range(f // 2 + 1):
                for left_k in range(k + 1):
                    span = max(work[left_f][left_k], work[f - left_f][k - left_k])
                    if span < min_span[count]:
                        min_span[count] = span
                        split_witness[count] = (left_f, left_k, f - left_f, k - left_k)

    # The (i+1)-th earliest first productive cycle of a wafer cannot start
    # before its chamber loading ends. Single aligner serial service every
    # 28 s and a pair of 65 s upper-lock slots give these ordered releases
    # (experiments/table3_grid16_20261125/batch_lower.py). Returns need
    # >=40 s from final production end; each lower slot needs >=55 s for
    # reuse. These are order statistics, not an imposed departure ordering.
    ready = []
    for i in range(n):
        earliest = 48 + 28 * (i + 1)
        if i >= 2:
            earliest = max(earliest, ready[i - 2] + 65)
        ready.append(earliest)

    # Drop i earliest first exposures and j latest last exposures. At least
    # N-i-j wafers have all their required cycles within the remaining window.
    # Among the last j+1 unprocessed returns, at least one needs floor(j/2)
    # additional lower-lock slot uses. The two discarded sets may overlap,
    # which can only leave more wafers within the window.
    best = 0
    proof = None
    for i, start in enumerate(ready):
        for j in range(n - i):
            count = n - i - j
            tail = 40 + 55 * (j // 2)
            lower = start + min_span[count] + tail
            if lower > best:
                best = lower
                proof = dict(drop_earliest_starts=i, drop_latest_finishes=j,
                             window_products=count, earliest_start_s=start,
                             minimum_window_span_s=min_span[count], return_tail_s=tail,
                             minimizing_split_full_chain=split_witness[count])
    # Each of the last j+1 products to start needs at least 180 s of exposure
    # before it can return, 4 s more if everything in the instance is chained.
    exposure = 184 if n_full == 0 else 180
    route = max(start + exposure + 40 + 55 * ((n - 1 - i) // 2)
                for i, start in enumerate(ready))
    aligner = 268 + 28 * n
    return dict(lower=max(aligner, route, best), aligner_lower_s=aligner,
                lock_route_lower_s=route, chamber_window_lower_s=best,
                all_products_chamber_span_s=min_span[n], chamber_window_witness=proof)


def bounds(n_full, n_chain, cleaning_threshold=10):
    """Certified global lower bound for two identical eligible chambers.

    Parameters H>=2, full/mix/clean=180/90/500 s, hand/rotation/travel=1/2/2 s,
    the Table 2 dual-source robot/locks and front-first unloading are required.
    The returned nested mapping should be treated as immutable.
    """
    if any(not isinstance(v, int) for v in (n_full, n_chain, cleaning_threshold)):
        raise TypeError("Expected integer product counts and cleaning threshold")
    if min(n_full, n_chain) < 0 or n_full + n_chain == 0 or cleaning_threshold < 2:
        raise ValueError("Expected a positive batch and a cleaning threshold of at least 2")
    return _bounds(n_full, n_chain, cleaning_threshold)
