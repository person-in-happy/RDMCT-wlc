"""Cross-check both completed batches against their frozen reference rows; write the comparison tables."""
import csv
import gzip
import hashlib
import json
from pathlib import Path
from statistics import mean, stdev
import sys
import re

HERE=Path(__file__).resolve().parent
JMS=HERE.parents[1]
R=JMS/"results"
T4=R/"table4_equal_start_20261129"
T5=R/"table5_equal_time_20261129"
R4=R/"table4_archive_ref_20261128b"
R5=R/"square_residence_20261125/table5/table5_seeds.csv"
OUT=R/"table4_table5_equal_time_20261129"
CASES=("n2_h3","n4_h3","n8_h3","n16_h3","n16_h10")
ARMS=("fa_only","fb_only","nsga2","lex_scip")
VAR=("no_rerank","no_spbs","hem")
LABEL={"fa_only":"仅优化工期","fb_only":"仅优化工艺目标","nsga2":"NSGA-II","lex_scip":"顺序 SCIP",
       "full":"RL-DMCT","hem":"HEM","no_spbs":"移除分层","no_rerank":"关闭重排"}
def read(p):
    if p.suffix==".gz":
        with gzip.open(p,"rt",encoding="utf8") as f:return json.load(f)
    return json.loads(p.read_text("utf-8-sig"))
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def csvread(p):
    with p.open(encoding="utf-8-sig",newline="") as stream:return list(csv.DictReader(stream))
def write(p,data):
    with p.open("w",encoding="utf-8-sig",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=data[0]);writer.writeheader();writer.writerows(data)
def approx(a,b,tol=2e-4):assert abs(float(a)-float(b))<=tol,(a,b)
def mk(t):return f"{t:.2f}"
def short(t):return f"{t:.2f}".rstrip("0").rstrip(".")
def row(fields):return "| "+" | ".join(str(v) for v in fields)+" |"
def average(rows,key):return mean(float(r[key]) for r in rows)

def report():
    OUT.mkdir(exist_ok=True,parents=True)
    from importlib.util import spec_from_file_location,module_from_spec
    spec=spec_from_file_location("archived_square",JMS/"experiments/square_residence_20261125/score.py")
    scoring=module_from_spec(spec);spec.loader.exec_module(scoring)
    rows4=csvread(T4/"by_seed.csv")
    assert len(rows4)==60 and {(q["case"],q["method"],int(q["seed"])) for q in rows4}=={(c,m,s) for c in CASES for m in ARMS for s in (1,2,3)}
    starts={}
    for c in CASES:
        p=R4/"inputs"/c
        original=read(p/"schedule.json")
        cert=read(p/"certificate.json")
        starts[c]=(digest(p/"schedule.json"),scoring.metrics(original))
        assert starts[c][0]==cert["input_sha256"]
        for seed in (1,2,3):
            ref=read(R4/"targets"/f"{c}__s{seed}.json")
            assert digest(Path(ref["endpoint"]))==ref["endpoint_sha256"]
            point=scoring.metrics(read(Path(ref["schedule_path"])))
            approx(point["cmax"],ref["f_A"]);approx(point["secondary"],ref["f_B"])
            for q in [q for q in rows4 if q["case"]==c and int(q["seed"])==seed]:
                approx(q["limit_s"],ref["T_R"],1e-8)
                assert q["source_sha256"]==starts[c][0] and q["reference_sha256"]==ref["endpoint_sha256"]
                assert float(q["charged_s"])<=ref["T_R"]+1e-8 and int(q["native_rows"])>0
                assert digest(JMS/q["schedule"])==q["schedule_sha256"]
                f=scoring.metrics(read(JMS/q["schedule"]))
                approx(f["cmax"],q["f_A"]);approx(f["secondary"],q["f_B"])
            rows4.append(dict(case=c,method="full",seed=seed,f_A=ref["f_A"],f_B=ref["f_B"],limit_s=ref["T_R"],
                              charged_s=ref["T_R"],start_f_A=starts[c][1]["cmax"],start_f_B=starts[c][1]["secondary"],stop="archived_reference"))
    combined=[]
    tab4=[row(["批次","仅优化工期","仅优化工艺目标","NSGA-II","顺序 SCIP","RL-DMCT","配对预算均值（s）"]),
          row(["---"]*7)]
    for c in CASES:
        line=[]
        for m in (*ARMS,"full"):
            a=[q for q in rows4 if q["method"]==m and q["case"]==c]
            assert len(a)==3
            summary=dict(case=c,method=m,mean_f_A=average(a,"f_A"),mean_f_B=average(a,"f_B"),
                         mean_budget_s=average(a,"limit_s"),mean_charged_s=average(a,"charged_s"),
                         mean_start_f_A=average(a,"start_f_A"),mean_start_f_B=average(a,"start_f_B"))
            combined.append(summary)
            line.append(short(summary["mean_f_A"])+" / "+short(summary["mean_f_B"]))
        n,h=c[1:].split("_h")
        tab4.append(row([f"{n} 片，H={h}",*line,f"{summary['mean_budget_s']:.3f}"]))
    write(OUT/"table4_summary.csv",combined)
    old={(int(q["seed"]),q["arm"]):q for q in csvread(R5)}
    data=csvread(T5/"by_seed.csv")
    assert len(data)==12 and {(int(q["seed"]),q["method"]) for q in data}=={(s,m) for s in (1,2,3) for m in (*VAR,"full")}
    audited=[]
    solver_checks=[]
    for q in data:
        s,m=int(q["seed"]),q["method"]
        base=old[s,m]
        approx(q["budget_s"],old[s,"full"]["used_s"],1e-9)
        src=JMS/q["source"]
        if src.is_file():
            assert s==3 and m in VAR
            result=read(src);p=src.parent/"endpoint"
            approx(result["old_s"],base["used_s"])
            assert result["key"]["prior_schedule"]==base["schedule_sha256"]
            assert digest(p/"schedule.json")==result["schedule_sha256"] and digest(p/"assignment.json.gz")==result["assignment_sha256"]
            attempts=[]
            for log in sorted(src.parent.glob("A_attempt*/solver.log"),key=lambda path:int(path.parent.name.split("attempt")[-1])):
                text=log.read_text(encoding="utf8",errors="replace")
                native=re.findall(r"(?m)^Dual Bound\s*:\s*([+\-0-9.eE]+)",text)
                statuses=re.findall(r"(?m)^SCIP Status\s*:\s*(.*)$",text)
                if native and statuses:
                    attempts.append(dict(attempt=log.parent.name,dual=float(native[-1]),status=statuses[-1]))
            assert attempts
            verified_upper=min(float(old[i,"full"]["f_A"]) for i in (1,2,3))
            if any(t["dual"]>verified_upper+2e-4 for t in attempts):
                raise ValueError(f"Native primary bound exceeds an archived feasible makespan: {m}")
            solver_checks.append(dict(method=m,seed=s,primary_logs=attempts,feasible_upper_same_instance=verified_upper,
                                      raw_event_handler_lower=result.get("lower"),physical_endpoint_proof="original 71940 rows and event replay"))
        else:
            p=src
            assert digest(p/"schedule.json")==base["schedule_sha256"] and digest(p/"assignment.json.gz")==base["assignment_sha256"]
        cert=read(p/("result.json" if m=="full" else "primary.json"))
        assert cert["replay"]["valid"] and (cert.get("rows") or cert['replayed_rows'])==71940
        points=scoring.metrics(read(p/"schedule.json"))
        approx(points["cmax"],q["f_A"]);approx(points["secondary"],q["f_B"])
        if q["mode"]=="paired_budget":approx(q["used_s"],q["budget_s"],1e-5)
        assert float(q["used_s"])<=float(q["budget_s"])+1e-5
        audited.append(dict(q,rows=71940,physical_checks=cert["replay"]["checks"],schedule_sha256=digest(p/"schedule.json")))
    write(OUT/"table5_by_seed.csv",audited)
    (OUT/"table5_search_checks.json").write_text(json.dumps(solver_checks,indent=2)+"\n","utf8")
    summary5=[];tab5=[row(["配置","原平均工期 → 本次（s）","原平均工艺目标 → 本次（等效秒）","原平均计入用时 → 本次（s）"]),row(["---"]*4)]
    for m in ("full",*VAR):
        group=[q for q in data if q["method"]==m];b=[old[s,m] for s in (1,2,3)]
        g=dict(method=m,old_mean_f_A=average(b,"f_A"),mean_f_A=average(group,"f_A"),sd_f_A=stdev(float(q["f_A"]) for q in group),
              old_mean_f_B=average(b,"f_B"),mean_f_B=average(group,"f_B"),sd_f_B=stdev(float(q["f_B"]) for q in group),
              old_mean_used_s=average(b,"used_s"),mean_used_s=average(group,"used_s"))
        summary5.append(g)
        tab5.append(row([LABEL[m],*(mk(g["old_mean_"+k])+" → "+mk(g["mean_"+k]) for k in ["f_A","f_B","used_s"])]))
    write(OUT/"table5_summary.csv",summary5)
    note=["# 表 4 与表 5 配对复算","",
          "## 表 4　采用相同历史初解和同种子实际时限","",
          "表内每格为三个求解种子的平均工期（秒）与平均工艺目标（等效秒），两项均以较小为优。每个实例在四种对照方法及 RL-DMCT 中使用相同设备配置、初解和种子。每个对照的时间上限取对应 RL-DMCT 的实耗，归档参考组沿用原始观测。","",*tab4,"",
          "2、4、8 片的共同初解已达到工期和工艺目标的下界。三个基于求解器的对照核验下界后可停机。NSGA-II 将同一份完整排程纳入初始种群，其他个体沿用原编码和解码器，最终按最短工期、同工期最低工艺目标选取。仅优化单项目标的方法沿用原先的同分处理规则。工期相差约百万分之一秒时，保留的解可有不同工艺目标。","",
          "[逐种子结果与停机原因](../table4_equal_start_20261129/by_seed.csv) · [均值及实际用时](table4_summary.csv)","",
          "## 表 5　补足各组件对照的预算","",
          "种子 1、2、3 的 RL-DMCT 实耗分别为 1343.435、2097.866、2835.087 秒。前两个种子的六个对照复用已耗满预算的核验端点。种子 3 从各自已核验的排程启动新的 SCIP 搜索树，将工期相对间隙设为零，每次取得更短工期后在新交接结构内优化工艺目标。沿用原表的计时范围和 CPU 选割权重。","",*tab5,"",
          "[三个种子的端点、用时及物理核验](table5_by_seed.csv) · [组件均值和样本标准差](table5_summary.csv)","",
          "HEM 种子 3 的终止日志给出的工期下界约为 397 秒，交付排程的工期为 400 秒。该次运行的事件回调在退出时曾记录 400 秒作为下界。核验采用 SCIP 的终止日志，并另外核对了同一实例的可行排程。[终止状态与工期下界复核](table5_search_checks.json)","",
          "两组实验均单独保存。计算用时和工期分别表示算法运行时间和该排程的末片回片时间。各解使用原设备模型及原始晶圆事件复核。"]
    (OUT/"实验结果.md").write_text("\n".join(note)+"\n","utf8")

if __name__=="__main__":report()
