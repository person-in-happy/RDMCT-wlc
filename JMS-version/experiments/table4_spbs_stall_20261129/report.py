"""Independently replay the 75 endpoints and publish the new experiment outside the manuscript."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import statistics
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path[:0] = [str(HERE.parent/'table4_comparators_20261127'), str(HERE.parent/'lex_campaign_20261127')]
from native_audit import NativeSession, verify_cell
from campaign_audit import audit_schedule, read
from prepare import prepared_spec, store

CASES = ('n2_h3', 'n4_h3', 'n8_h3', 'n16_h3', 'n16_h10')
NAMES = {'fa_only':'仅优化工期', 'fb_only':'仅优化工艺目标','nsga2':'NSGA-II','lex_scip':'顺序 SCIP','full':'RL-DMCT'}

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def write_csv(path, rows):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8-sig',newline='') as f:
        writer = csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)

def run(out):
    rows, inputs, groups = [], [], []
    clock = time.monotonic()
    for case in CASES:
        session = None
        try:
            for seed in (1,2,3):
                spec = prepared_spec(case,seed,out)
                if session is None:
                    session = NativeSession(spec['config'])
                pair = f'{case}__s{seed}'
                reffile = out/'targets'/(pair+'.json')
                ref = read(reffile)
                start = spec['initial_certificate']['metrics']
                inputs.append(dict(case=case,seed=seed,initial_f_A=start['cmax'],initial_f_B=start['secondary'],
                                   preparation_s=spec['preparation_seconds'],schedule_sha256=spec['input_sha256'],
                                   schedule=spec['start_schedule']))
                for method in NAMES:
                    file = reffile if method == 'full' else out/'cells'/f'{case}__{method}__s{seed}'/'result.json'
                    record = read(file)
                    if record.get('source_sha256',record.get('input_sha256')) != spec['input_sha256']:
                        raise ValueError(f'Input mismatch at {file}')
                    if method == 'full':
                        stop = ' | '.join(f"{s}={v['stop_reason']}" for s,v in record['stage_summary'].items())
                        used, limit = ref['T_R'], ref['T_R']
                    else:
                        stop, used, limit = record['stop'], record['charged_s'], record['limit_s']
                    if abs(limit-ref['T_R'])>1e-5 or not 0 <= used <= limit+.005:
                        raise ValueError(f'Budget mismatch at {file}')
                    path = JMS / (record.get('schedule_path') or record['schedule'])
                    if digest(path) != record['schedule_sha256']:
                        raise ValueError(f'Schedule digest mismatch at {file}')
                    physical = audit_schedule(read(path),case)
                    if max(abs(physical[k]-record[obj]) for k,obj in [('cmax','f_A'),('secondary','f_B')])>2e-4:
                        raise ValueError(f'Different replayed objectives at {file}')
                    native = verify_cell(out,case,method,seed,path,physical,spec=spec,session=session)
                    if not native['valid'] or native['checked_original_rows']<=0:
                        raise ValueError(f'Original-model check failed at {file}')
                    rows.append(dict(case=case,seed=seed,method=method,f_A=physical['cmax'],f_B=physical['secondary'],
                                     charged_s=used,paired_cap_s=limit,common_preparation_s=spec['preparation_seconds'],
                                     initial_f_A=start['cmax'],initial_f_B=start['secondary'],stop=stop,
                                     stage_details=json.dumps(record.get('stage_summary') or record.get('stage_history'),ensure_ascii=False),
                                     original_rows=native['checked_original_rows'],physical_checks=physical['physical_checks'],
                                     input_sha256=spec['input_sha256'],schedule_sha256=record['schedule_sha256'],
                                     endpoint=file.relative_to(out).as_posix(),certificate=native['record']))
                    spent = time.monotonic()-clock
                    store(out/'validation_status.json',dict(verified=len(rows),expected=75,elapsed_s=spent,
                                                           remaining_s=(75-len(rows))*spent/len(rows)))
                    print(f"Original-model checks {len(rows)}/75 | {case}, seed {seed}, {method}",flush=True)
        finally:
            if session:
                session.close()
        for method in NAMES:
            triplet = [q for q in rows if q['case']==case and q['method']==method]
            assert len(triplet)==3
            summary = dict(case=case,method=method,seeds=3)
            for k in ['f_A','f_B','charged_s','paired_cap_s']:
                values = [q[k] for q in triplet]
                summary['mean_'+k] = statistics.mean(values)
                summary['sd_'+k] = statistics.stdev(values)
            groups.append(summary)
    write_csv(out/'by_seed.csv', rows)
    write_csv(out/'summary.csv',groups)
    write_csv(out/'initial_schedules.csv',inputs)
    texts = ['# 表 4　从结构化初解重新求解', '',
             '每格为三个求解种子的平均工期（秒）/ 平均工艺目标（等效秒）。各方法从同种子新生成的同一份结构化排程出发。', '',
             '| 晶圆数 | 清洁阈值 | '+' | '.join(NAMES.values())+' |',
             '| --- | --- | '+' | '.join(['---']*len(NAMES))+' |']
    for case in CASES:
        n,h=case[1:].split('_h')
        texts.append('| '+' | '.join([n,h]+[f"{g['mean_f_A']:.2f} / {g['mean_f_B']:.2f}" for g in groups if g['case']==case])+' |')
    texts += ['', '## 实际计入用时（秒）', '', '| 晶圆数 | 清洁阈值 | '+' | '.join(NAMES.values())+' |',
              '| --- | --- | '+' | '.join(['---']*len(NAMES))+' |']
    for case in CASES:
        n,h=case[1:].split('_h')
        texts.append('| '+' | '.join([n,h]+[f"{g['mean_charged_s']:.2f}" for g in groups if g['case']==case])+' |')
    texts += ['', '基础排程从设备和产品配置构造，再按种子运行 SPBS。每种算法都计入同一份初解的构造用时，独立验解时间另计。对照的总用时上限取本轮同种子 RL-DMCT 的实际用时。工期和工艺目标的相对间隙阈值分别为 0.01% 和 1%。搜索阶段设有 120 秒无改善的停滞条件，分支定界搜索另设 100 个无改善节点。第一阶段停机时交接，第二阶段按该方法的选解规则交付。', '',
              '[逐种子目标、实耗、停机与验解记录](by_seed.csv) · [均值与样本标准差](summary.csv) · [15 份结构化初解](initial_schedules.csv)']
    (out/'实验结果.md').write_text('\n'.join(texts)+'\n',encoding='utf-8')
    store(out/'validation.json',dict(verified=len(rows),expected=75,complete=True,unique_inputs=len(inputs),
        methods=list(NAMES),matched_budgets=True,full_original_model_and_raw_event_checks=True,
        files={p:digest(out/p) for p in ['by_seed.csv','summary.csv','initial_schedules.csv','实验结果.md']}))

if __name__ == '__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,default=JMS/'results'/HERE.name)
    run(p.parse_args().output.resolve())
