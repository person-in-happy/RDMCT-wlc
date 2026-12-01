"""Run one Table 4 RL-DMCT reference from the seed's newly generated SPBS schedule."""
import argparse
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sys
from unittest.mock import patch

from prepare import CASES, JMS, OUTPUT, prepared_spec, store

HERE = Path(__file__).resolve().parent
LEGACY = HERE.parent / 'table4_warm16_20261128'
sys.path.insert(0, str(LEGACY))
import warm_reference as ref
from reference_driver import file_retries

GAP_A = .0001
GAP_B = .01
STALL_NODES = 100
PATIENCE = 120.


def specification(case, seed, output):
    spec = prepared_spec(case, seed, output)
    return dict(spec, seed=seed, training_seed=1, memory_mib=10000,
                gap_A=GAP_A, gap_B=GAP_B, stall_nodes=STALL_NODES,
                patience_seconds=PATIENCE, spbs_seconds=0.,
                supervisor_sha256=ref.sha(LEGACY / 'warm_reference.py'),
                prepare_program_sha256=ref.sha(HERE / 'prepare.py'))


def has_gap(upper, lower, tolerance, solver):
    if lower > upper + solver.EPS:
        raise ValueError('A registered lower bound exceeds the validated physical objective')
    gap = solver.relative_gap(upper, min(upper, lower))
    return gap is not None and gap <= tolerance * (1. + 1.e-12)


def worker(folder, token):
    import solver
    base_record = solver.Archive.record
    base_optimize = solver._optimize

    def record(archive, reason):
        row = base_record(archive, reason)
        tol = GAP_A if archive.stage == 'A' else GAP_B
        total_gap = has_gap(row['upper'], row['global_lower'], tol, solver)
        return dict(row, target_gap=tol, gap_met=has_gap(row['upper'], row['lower'], tol, solver),
                    global_gap_met=total_gap, stall_nodes=STALL_NODES, patience_seconds=PATIENCE,
                    spbs_completed=True)

    def optimize(x, observer, deadline):
        stage = observer.archive.stage
        x.model.setLongintParam('limits/stallnodes', STALL_NODES)
        x.model.setRealParam('limits/gap', GAP_A if stage == 'A' else GAP_B)
        return base_optimize(x, observer, deadline)

    def solve_stage(stage, schedule, assignment, spec, deadline, checkpoint):
        # The shared five-level refinement has already run and its full time is in the ledger.
        # Keep the compact/fixed, order-open and full domains of the Table 4 search.
        archive = solver.Archive(stage, schedule, assignment, spec, checkpoint)
        initial = archive.record('checking')
        if initial['global_gap_met']:
            return archive.publish('global_bound_met' if initial['certified_global'] else 'global_gap_met')
        archive.publish('validated_input')
        if solver._remaining(deadline):
            try:
                solver._native(archive, deadline)
            except MemoryError:
                archive.status = 'memlimit'
            except ValueError as exc:
                if 'Cannot lift the starting events' not in str(exc) or solver._remaining(deadline) > .1:
                    raise
                archive.status = 'timelimit_during_lift'
        end = archive.record('checking')
        if end['certified_global']:
            reason = 'global_bound_met'
        elif end['global_gap_met']:
            reason = 'global_gap_met'
        else:
            reason = 'timelimit' if archive.status == 'not_started' else archive.status
        return archive.publish(reason)

    with patch.object(solver.Archive, 'record', record), patch.object(solver, '_optimize', optimize), \
            patch.object(solver, 'solve_stage', solve_stage):
        return ref.runner.worker(folder, token)


def finish_global_gap(folder, case):
    """A local B1/B2 gap opens the next domain; a global gap completes the second stage."""
    if case['state'] == 'queued' and case['stage'] in ('B2', 'B3'):
        previous = 'B1' if case['stage'] == 'B2' else 'B2'
        if case['stages'][previous]['stop_reason'] == 'global_gap_met':
            case.update(state='completed')
            ref.save(folder/'case.json', case)


@contextmanager
def settings(case, seed, output):
    latest, total = (300., 600.) if case.startswith('n16') else ref.runner.BUDGETS[case]
    initialize_old = ref.initialize
    settle_old = ref.settle
    write_witness_old = ref.runner.write_witness

    def write_witness(folder, stage, record, schedule, assignment):
        # The common input has a separate certificate. Its saved initialization receipt
        # also tells the reused launcher never to spend another 60 s on SPBS.
        if record.get('stop_reason') == 'certified_warm_start':
            record = dict(record, target_gap=GAP_A, spbs_completed=True, patience_seconds=PATIENCE)
        return write_witness_old(folder, stage, record, schedule, assignment)

    def initialize(root, case_key, seed_key, location):
        c = initialize_old(root, case_key, seed_key, location)
        folder = root / case_key
        if c['n'] != int(case_key.split('_')[0][1:]):
            c['n'] = int(case_key.split('_')[0][1:])
            ref.save(folder/'case.json', c)
        finish_global_gap(folder, c)
        return c

    def settle(folder, c, reason, end):
        settle_old(folder, c, reason, end)
        finish_global_gap(folder, c)

    with ExitStack() as stack:
        stack.enter_context(patch.multiple(ref, KEYS=CASES, A_CAP=latest, TOTAL_CAP=total,
                            NODES=STALL_NODES, PATIENCE=PATIENCE, specification=specification,
                            initialize=initialize, settle=settle, __file__=str(Path(__file__).resolve())))
        stack.enter_context(patch.object(ref.runner, 'write_witness', write_witness))
        stack.enter_context(file_retries(ref, ref.runner))
        yield


def run(case, seed, output):
    with settings(case, seed, output):
        status = ref.run(case, seed, output)
        if status:
            return status
        result = ref.read_reference(case, seed, output)
        if result is None:  # An existing controller owns this reference.
            return 0
        spec = prepared_spec(case, seed, output)
        result.update(protocol='fresh_seeded_spbs_then_progressive_lex',
                      gap_A=GAP_A, gap_B=GAP_B, stall_nodes=STALL_NODES, patience_seconds=PATIENCE,
                      preparation_seconds=spec['preparation_seconds'],
                      start_schedule=spec['start_schedule'], initial_certificate=spec['initial_certificate'],
                      schedule=result['schedule_path'])
        store(output/'targets'/f'{case}__s{seed}.json', result)
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=CASES)
    parser.add_argument('--seed', type=int, choices=(1, 2, 3))
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--worker', nargs=2, metavar=('FOLDER', 'TOKEN'))
    args = parser.parse_args()
    if args.worker:
        folder, token = args.worker
        with file_retries(ref, ref.runner):
            sys.exit(worker(Path(folder), token))
    if args.case is None or args.seed is None:
        parser.error('--case and --seed are required')
    sys.exit(run(args.case, args.seed, args.output.resolve()))
