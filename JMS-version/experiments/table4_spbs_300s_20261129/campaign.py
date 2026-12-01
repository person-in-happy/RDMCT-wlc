"""Foreground supervisor for all five methods, with recoverable per-cell workers."""
import argparse
from functools import lru_cache
from datetime import datetime
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / 'results' / HERE.name
BASELINE = JMS / 'results/table4_spbs_stall_20261129'
PATIENCE = 300
sys.path.append(str(HERE.parent / 'table4_equal_start_20261129'))
from worker import read, save, sha
sys.path.append(str(HERE.parent / 'lex_campaign_20261127'))
from runner import controller_lock

CASES = ('n2_h3', 'n16_h3', 'n4_h3', 'n16_h10', 'n8_h3')
METHODS = ('full', 'fa_only', 'fb_only', 'nsga2', 'lex_scip')
GIB = 1024**3
SLOTS = 5

def name(key):
    case, seed, method = key
    return f'{case}__{method}__s{seed}'

def endpoint(out, key):
    case, seed, method = key
    if method == 'full':
        return out / 'targets' / f'{case}__s{seed}.json'
    return out / 'cells' / name(key) / 'result.json'

def cmd(out, key):
    case, seed, method = key
    if method == 'full':
        args = ['full_worker.py', '--case', case, '--seed', str(seed)]
    else:
        args = ['controls.py', case, str(seed), method]
    return [sys.executable, '-B', '-u', '-X', 'utf8', str(HERE / args[0]), *args[1:], '--output', str(out)]

def process_for(state):
    try:
        p = psutil.Process(state['pid'])
        if abs(p.create_time() - state['created']) < .001 and p.is_running():
            return p
    except (KeyError, psutil.NoSuchProcess):
        pass
    return None

def wall(record):
    return float(record.get('T_R', record.get('charged_s', 0)))

def full_elapsed(out, key, fallback):
    case, seed, _ = key
    state = out / 'references' / f'{case}__s{seed}' / case / 'case.json'
    if not state.exists():
        return fallback
    value = read(state)
    attempt = value.get('active')
    return value['elapsed_seconds'] if not attempt else attempt['prior'] + max(0, min(time.time(), attempt['deadline']) - attempt['started'])

@lru_cache(maxsize=75)
def historical(key):
    source = read(endpoint(BASELINE, key))
    prep = source.get('preparation_seconds', source.get('common_preparation_s'))
    if key[2] == 'full':
        a = source['stage_summary']['A']
        net_a = a['elapsed_seconds'] - prep
        if a['stop_reason'] == 'wall_stagnation':
            net_a += PATIENCE - 120
        net_a = min(net_a, source['registered_latest_handoff_seconds'] - prep)
        net_b = wall(source) - a['elapsed_seconds']
        if any(v['stop_reason'] == 'wall_stagnation' for k,v in source['stage_summary'].items() if k!='A'):
            net_b += PATIENCE - 120
        guess = min(net_a + net_b, source['registered_total_budget_seconds'] - prep)
    else:
        stops = sum(v['stop'] == 'no_verified_improvement_120s' for v in source['stage_history'])
        guess = wall(source) - prep + stops * (PATIENCE - 120)
        if source['stop'] == 'paired_wall_limit':
            cap_old = source['limit_s'] - prep
            new_ref = historical((key[0],key[1],'full'))[1]
            guess = max(guess, new_ref*min(1,(wall(source)-prep)/max(1,cap_old)))
    return prep, max(1,guess)

def estimate(keys, done, spent):
    observed = {}
    for key, record in done.items():
        observed.setdefault((key[0], key[2]), []).append(wall(record) - historical(key)[0])
    loads = []
    for key in keys:
        if key in done:
            continue
        case, seed, method = key
        ref = done.get((case, seed, 'full'))
        prep, forecast = historical(key)
        analog = observed.get((case, method))
        if analog:
            forecast = statistics.median(analog)
        if method != 'full' and ref:
            forecast = min(forecast,wall(ref)-prep)
        used = spent.get(key, 0)
        loads.append((case, max(10, forecast - used) if used < forecast else 60.))
    return max(sum(v for _, v in loads)/SLOTS, sum(v for c,v in loads if c.startswith('n16'))/2, max((v for _,v in loads), default=0))

def as_clock(seconds):
    seconds = int(max(0, seconds))
    return f'{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}'

def run(out):
    out.mkdir(exist_ok=True, parents=True)
    keys = [(c, s, m) for m in METHODS for s in (1,2,3) for c in CASES]
    path = out / 'status.json'
    offset = read(path)['elapsed_wall_s'] if path.exists() else 0.
    begin = time.monotonic()
    env = dict(os.environ)
    env.update(dict.fromkeys(('OMP_NUM_THREADS','MKL_NUM_THREADS','OPENBLAS_NUM_THREADS','NUMEXPR_NUM_THREADS','BLIS_NUM_THREADS'), '1'))
    handles, completed = {}, {}
    last_write = -30.
    last_count = None
    with controller_lock(out / 'supervisor.lock') as owner:
        if not owner:
            print('Already running; the existing supervisor owns this campaign.', flush=True)
            return
        protocol = dict(cases=list(CASES), seeds=[1,2,3], methods=list(METHODS),
                        shared_start='fresh three-layout construction plus five seeded SPBS neighborhoods; no archived schedule',
                        relative_gap_A=.0001,relative_gap_B=.01,wall_patience_seconds=PATIENCE,stall_nodes=100,
                        paired_with=BASELINE.name, restart='fresh search from the identical previously certified SPBS inputs',
                        stage_caps='preserve size-specific time limits including 16-wafer 300 s handoff and 600 s total',
                        worker_sha256={f:sha(HERE/f) for f in ('full_worker.py','controls.py','prepare.py')},
                        initialization_charged='identical measured preparation per case and seed',
                        controls_budget='new same-seed RL-DMCT actual active time including preparation',
                        maximum_cpu_cells=SLOTS,maximum_16wafer_cells=2,scip_threads=1,blas_threads=1,
                        manuscript_sha256={f:sha(JMS/f) for f in ('JMS_Review_CN.tex','JMS_Submission_EN.tex')})
        registration=out/'protocol.json'
        if registration.exists():
            existing=read(registration)
            if {k:v for k,v in existing.items() if k!='manuscript_sha256'} != {k:v for k,v in protocol.items() if k!='manuscript_sha256'}:
                raise ValueError('The registered experiment protocol differs from the requested one.')
        else:
            save(registration,protocol)
        while True:
            busy, failed, ready = {}, {}, []
            for key in keys:
                if key in completed:
                    continue
                case, seed, method = key
                source = out / 'inputs' / f'{case}__s{seed}' / 'spec.json'
                where = endpoint(out, key)
                if where.exists():
                    q = read(where)
                    spec = read(source)
                    if q.get('input_sha256', q.get('source_sha256')) != spec['input_sha256']:
                        raise ValueError(f'Different initial schedule at {where}')
                    if q.get('patience_seconds',q.get('patience_s')) != PATIENCE:
                        raise ValueError(f'Different stagnation window at {where}')
                    p = JMS / (q.get('schedule_path') or q['schedule'])
                    if sha(p) != q['schedule_sha256']:
                        raise ValueError(f'Different endpoint schedule at {where}')
                    completed[key] = q
                    continue
                issued = out / 'launches' / name(key) / 'process.json'
                state = read(issued) if issued.exists() else {}
                proc = process_for(state)
                if proc:
                    busy[key] = state
                    continue
                handle = handles.get(key)
                if handle is not None and handle.poll() not in (None,0,130):
                    failed[name(key)] = {'exit':handle.returncode, 'log':str(issued.with_name('console.log'))}
                    continue
                if method != 'full' and (out/'hold_comparators').exists():
                    continue
                if source.exists() and (method == 'full' or (case,seed,'full') in completed) and Path(cmd(out,key)[5]).is_file():
                    ready.append(key)
            free = psutil.virtual_memory().available / GIB
            def priority(k):
                # Start each reference early, including the two large configurations.
                return (k[2] != 'full', k[1], CASES.index(k[0]), METHODS.index(k[2]))
            if not failed:
                for key in sorted(ready, key=priority):
                    if len(busy) >= SLOTS:
                        break
                    big = key[0].startswith('n16')
                    big_busy = sum(k[0].startswith('n16') for k in busy)
                    need = 5.0 if big else 2.0 if key[0].startswith('n8') else .8
                    if (big and big_busy >= 2) or free < need + 3:
                        continue
                    issued = out/'launches'/name(key)/'process.json'
                    issued.parent.mkdir(exist_ok=True,parents=True)
                    with issued.with_name('console.log').open('ab') as log:
                        handle = subprocess.Popen(cmd(out,key),env=env,stdout=log,stderr=log)
                    proc = psutil.Process(handle.pid)
                    state = dict(pid=proc.pid,created=proc.create_time(),issued=time.time(),command=cmd(out,key))
                    save(issued,state)
                    handles[key], busy[key] = handle, state
                    free -= need
            elapsed = offset + time.monotonic() - begin
            prepared = len(list((out/'inputs').glob('*__s*/spec.json')))
            count = (len(completed),len(failed),prepared)
            if count != last_count or time.monotonic() - last_write >= 10:
                spent = {k: max(0, full_elapsed(out,k,historical(k)[0]+time.time()-v['issued'])-historical(k)[0]) if k[2]=='full' else time.time()-v['issued'] for k,v in busy.items()}
                search_eta = estimate(keys,completed,spent)
                audit = read(out/'validation_status.json') if (out/'validation_status.json').is_file() else {}
                audit_eta = audit.get('remaining_s', 300.)
                eta = search_eta + audit_eta
                status = dict(expected=len(keys), completed=len(completed), failed=len(failed), failure_details=failed,
                              inputs_ready=prepared, active={name(k):round(v,1) for k,v in spent.items()},
                              elapsed_wall_s=round(elapsed,1), remaining_s=round(eta,1), estimated_total_s=round(elapsed+eta,1),
                              search_remaining_s=round(search_eta,1), independent_audit_allowance_s=round(audit_eta,1),
                              estimated_finish_local=datetime.fromtimestamp(time.time()+eta).astimezone().isoformat(timespec='minutes'),
                              basis='Same-seed 120 s observations, extended when the time-stall rule fired, minus shared input preparation; original A/total caps retained. Current same-case, same-method observations progressively replace forecasts. Five CPU slots including at most two large cases. Includes estimated final audit.')
                save(path,status)
                print(f"SPBS inputs {prepared}/15 | Table 4 {len(completed)}/75 | failed {len(failed)} | active {len(busy)} | elapsed {as_clock(elapsed)} | ETA {as_clock(eta)} (~{status['estimated_finish_local']}) | total ~{as_clock(elapsed+eta)}", flush=True)
                last_write, last_count = time.monotonic(),count
            if failed:
                raise RuntimeError(f'See failure_details in {path}; resume after fixing the cause.')
            if len(completed) == len(keys):
                break
            time.sleep(1)
        subprocess.run([sys.executable,'-B','-u',str(HERE/'report.py'),'--output',str(out)],env=env,check=True)
        final = read(path)
        elapsed=offset+time.monotonic()-begin
        final.update(validated=75,remaining_s=0,search_remaining_s=0,independent_audit_allowance_s=0,estimated_total_s=round(elapsed,1),
                     elapsed_wall_s=round(elapsed,1),estimated_finish_local=datetime.now().astimezone().isoformat(timespec='seconds'))
        save(path,final)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=OUT)
    run(parser.parse_args().output.resolve())
