"""Update the methods, results and conclusion sentences that refer to the verified Table 3(b)."""
import argparse
import hashlib
from pathlib import Path
from statistics import mean

import publication as pub
import update_table


SETTINGS = {
    'cn': r'''表~\ref{tab:mixed-ablation-cn}（a）和（b）均使用三个配对求解种子。（a）从工期415~s的排程开始，分层准备最多用60~s，准备与工期搜索合计最多用3000~s。第二阶段依次固定结构、开放资源次序和开放全部决策，三个累计截止时间分别为交接后120、330和600~s，总时限为3600~s。各子问题的间隙阈值均为零，节点数与时间停滞限制均关闭。

（b）以每个实例和种子下完整算法实际计入预算的用时作为同组四个对照各自的总时限。B6沿用（c）中完整算法的三次运行，复用满足本次终止规则的对照终点，并按相应种子的原时限补齐其余对照。D6和E6各自以3600~s为完整算法的总时限。五种方法均按1\%工期间隙从第一阶段交接，并在交接排程的固定结构内优化动作时刻及同步选择，直至工艺间隙达到1\%或总时限用尽。第一阶段的下界适用于所有可能改善当前工期的排程，第二阶段的下界仅适用于交接结构。若第一阶段用尽预算，则用截止前保留的可行排程计算两个目标。计入预算的时间包括初解准备、第一阶段的求解时间以及第二阶段的建模和求解时间。

B6从公共排程开始，D6和E6按端口配方构造初解。除移除SPBS的配置外，同一种子的各方法共用同一份分层改进排程并计入相同的准备时间。E6以宽度为4的束搜索构造初解，随后在90~s的准备上限内先优化动作时刻，再分层开放窗口内的搬运次序。表~\ref{tab:mixed-ablation-cn}（b）的E6工期搜索从该准备步骤之后开放所有可能改善工期的离散决策。''',
    'en': r'''Panels (a) and (b) of Table~\ref{tab:mixed-ablation-cn} use three matched solver seeds. In panel (a), each run starts from a 415~s schedule. Hierarchical preparation is limited to 60~s, and preparation and makespan search together are limited to 3000~s. Stage~2 successively fixes the structure, releases resource orders and releases all decisions, with cumulative deadlines of 120, 330 and 600~s after handoff and a total limit of 3600~s. All subproblem gap thresholds are zero, and both stalling limits are disabled.

In panel (b), the full algorithm's actual charged time for each instance and seed sets the total limit for each of the four controls in that group. B6 uses the three full-algorithm runs from panel (c). Control endpoints that met the present stopping rules were retained, and the remaining controls were run with the original limit for their seed. On D6 and E6 the full algorithm has a 3600~s total limit. All five methods switch at a 1\% makespan gap and optimize event times and synchronization choices within the fixed handoff structure until the process gap reaches 1\% or the total budget expires. The first-stage lower bound covers every schedule that could improve the incumbent makespan. The second-stage lower bound applies to the handoff structure. If the first stage exhausts the budget, both objectives are evaluated on the feasible schedule retained before the cutoff. The charged time includes initial preparation, first-stage solving time, and second-stage model construction and search.

B6 starts from a common schedule. Initial schedules for D6 and E6 are constructed from the recipes at each port. For a given seed, all configurations except the no-SPBS control share the same refined schedule and its preparation charge. E6 uses a width-four beam to construct the initial schedule. Within a 90~s preparation limit, it first optimizes event times and then releases service orders within each window in stages. Appendix Table~\ref{tab:e6-windows-cn} documents the window settings of the earlier fixed-budget makespan search. The E6 makespan search in panel (b) covers all discrete decisions that could improve the incumbent after preparation.''',
}
OLD_DIGESTS = {
    'cn': ('f0750442c9c167417fffd37c5fd1832ca49b0ac1da2c4aca38679c2c1c57f4e8', '7200e1e1a3820ff12d58385080b386a68b5d1f9f0222088802f048e1beb1118c'),
    'en': ('d6ce905e4495be465890e058dcf58384a4da7451683d1abbb8ec5b45522fd435', '00b0a887ab44f2b64639bb432904bdd713167bd703fcc4aa3aaf7e399286195f'),
}
OLD_CONCLUSION = {
    'cn': '固定预算下，B6关闭重排后两项目标的均值均降低，D6移除SPBS后两项均值均升高。在E6上，完整算法与HEM的平均工期相同，完整算法的平均工艺目标较低。',
    'en': 'Under the fixed budget, disabling reranking reduced both mean objectives on B6, whereas removing SPBS increased both means on D6. On E6, the full algorithm and HEM had the same mean makespan, and the full algorithm had a lower mean process objective.',
}
METHOD_NOTE = {
    'cn': (r'固定预算消融中E6的局部搜索范围见第~\ref{sec:algorithm-contribution-cn}节',
           r'E6初解的分层准备见第~\ref{sec:algorithm-contribution-cn}节'),
    'en': ('the window-based levels used for instance E6 in the fixed-budget ablation',
           'the window-based refinement used to prepare the initial schedule for E6'),
}


def findings(rows, lang):
    lookup = {(r['case'], r['seed'], r['method']):r for r in rows}
    expected = {(c,s,m) for c in pub.CASES for s in pub.SEEDS for m in pub.METHODS}
    if len(rows) != 45 or set(lookup) != expected:
        raise ValueError('The 36 paired comparisons require 45 distinct validated endpoints')
    wins = ties = losses = tradeoffs = no_worse = all_four = 0
    for case in pub.CASES:
        for seed in pub.SEEDS:
            full = lookup[case, seed, 'full']
            wins_in_group = 0
            for method in pub.METHODS[1:]:
                control = lookup[case,seed,method]
                diff = [full[k]-control[k] for k in ('f_A','f_B')]
                better = min(diff) < -pub.TOL_OBJECTIVE
                worse = max(diff) > pub.TOL_OBJECTIVE
                if better and worse:
                    tradeoffs += 1
                elif better:
                    wins += 1
                elif worse:
                    losses += 1
                else:
                    ties += 1
                if not worse and full['charged_s'] <= control['charged_s'] + pub.TOL_TIME:
                    wins_in_group += 1
            no_worse += wins_in_group
            all_four += wins_in_group == 4
    d6 = {m:tuple(mean(lookup['D6',s,m][k] for s in pub.SEEDS) for k in ('f_A','f_B')) for m in ('full','no_spbs')}
    full_pair = '({:.2f},{:.2f})'.format(*d6['full'])
    raw_pair = '({:.2f},{:.2f})'.format(*d6['no_spbs'])
    if lang == 'cn':
        result = (f'三个实例与三个种子组成九组，每组将完整算法与四个对照分别配对。按两项目标比较，36对中完整算法在{wins}对中至少一项更低且另一项不高于对照，'
                  f'有{ties}对两项均相同，{losses}对由对照取得至少一项更低且另一项不高于完整算法，其余{tradeoffs}对各自在一个目标上较低。'
                  f'D6上完整算法与移除SPBS配置的平均目标对$(f_A,f_B)$分别为${full_pair}$和${raw_pair}$。')
        conclusion = (f'在B6、D6和E6的36次同种子配对比较中，完整算法有{no_worse}次用时、工期和工艺目标均不高于对照。'
                      f'九个实例与种子组合中，有{all_four}组对全部四种对照均满足这一条件。')
    else:
        result = (f'Each of the nine instance--seed combinations pairs the full algorithm with four controls. Across the 36 pairs, the full algorithm attained a lower value for at least one objective and no higher value for the other in {wins} cases. '
                  f'Both objectives tied in {ties} pairs, the control attained a lower value for at least one objective with no increase in the other in {losses}, and the two methods each had one lower objective in {tradeoffs}. '
                  f'On D6 the mean objective pairs $(f_A,f_B)$ were ${full_pair}$ with full RL-DMCT and ${raw_pair}$ without SPBS.')
        conclusion = (f'Across the 36 seed-matched comparisons on B6, D6 and E6, the full algorithm took no longer and attained no higher makespan or process objective than the control in {no_worse} pairs. '
                      f'It met all three criteria against all four controls in {all_four} of the nine instance--seed combinations.')
    return result, conclusion


def once(text, old, new):
    if text.count(old) == 0 and text.count(new) == 1:
        return text
    if text.count(old) != 1 or new in text:
        raise ValueError('The original passage is ambiguous or has been edited')
    return text.replace(old, new, 1)


def paragraph(text, start, end, expected, replacement):
    if text.count(replacement) == 1 and start not in text:
        return text
    if text.count(start) != 1 or text.count(end) != 1 or replacement in text:
        raise ValueError('The original paragraph boundaries are ambiguous or changed')
    a = text.index(start)
    b = text.index(end, a)
    old = text[a:b].rstrip('\n')
    if hashlib.sha256(old.encode()).hexdigest() != expected:
        raise ValueError(f'The original manuscript passage has changed: {start}')
    return text[:a] + replacement + text[a+len(old):]


def section(text, first, last, edit):
    start = r'\label{sec:' + first + '-cn}'
    if text.count(start) != 1 or text.count(last) != 1:
        raise ValueError('Expected manuscript section boundaries have changed')
    a, b = text.index(start), text.index(last, text.index(start))
    return text[:a] + edit(text[a:b]) + text[b:]


def render(text, lang, rows):
    result, conclusion = findings(rows, lang)
    text = section(text, 'pjob-encoding', r'\label{sec:hem-extension-cn}',
                   lambda part: once(part, *METHOD_NOTE[lang]))
    settings_start = r'表~\ref{tab:mixed-ablation-cn}（a）、（b）各配置' if lang == 'cn' else 'Each configuration used three matched solver seeds.'
    settings_end = r'表~\ref{tab:mixed-ablation-cn}（a）给出' if lang == 'cn' else r"Table~\ref{tab:mixed-ablation-cn}(a) reports SCIP's native"
    result_start = '九组同种子比较未显示' if lang == 'cn' else 'Across the nine instance--seed combinations, RL-DMCT showed'
    def experiment(part):
        # The table and panel notes precede these passages and are handled separately.
        part = paragraph(part, settings_start, settings_end, OLD_DIGESTS[lang][0], SETTINGS[lang])
        return paragraph(part, result_start, r'\FloatBarrier', OLD_DIGESTS[lang][1], result)
    text = section(text, 'algorithm-contribution', r'\label{sec:stage2-validation-cn}', experiment)
    return section(text, 'conclusion', '\n\\appendix\n', lambda part: once(part, OLD_CONCLUSION[lang], conclusion))


def update(data, lang, rows):
    text = data.decode('utf-8')
    newline = '\r\n' if '\r\n' in text else '\n'
    if '\r' in text.replace('\r\n','') or (newline == '\r\n' and '\n' in text.replace('\r\n','')):
        raise ValueError('Mixed manuscript line endings')
    return render(text.replace('\r\n','\n'), lang, rows).replace('\n',newline).encode('utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', type=Path, default=pub.PAPER/'results'/pub.HERE.name)
    parser.add_argument('--paper', type=Path, default=pub.PAPER)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    campaign = args.campaign.resolve()
    status, rows = pub.audit(campaign)
    if status['state'] != 'complete' or len(rows) != 45:
        print('Pending: 45 verified endpoints are required before updating manuscript claims.')
        return 2
    if not (campaign/'publication/validation.json').is_file():
        raise ValueError('Run publication.py --publish before updating the manuscript')
    pub.publish(campaign/'publication', rows)
    files = [args.paper.resolve()/name for name in update_table.FILES]
    original = {p:p.read_bytes() for p in files}
    revised = {p:update(original[p],lang,rows) for p,lang in zip(files,('cn','en','en'))}
    body, assembled = (revised[p].decode().replace('\r\n','\n') for p in files[1:])
    if assembled.count(body.strip()) != 1:
        raise ValueError('The two English manuscript sources disagree')
    changes = {p:v for p,v in revised.items() if original[p] != v}
    if args.apply and changes:
        update_table.install(changes, original)
    print(f'{len(changes)} manuscript sources {"updated" if args.apply else "would change"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
