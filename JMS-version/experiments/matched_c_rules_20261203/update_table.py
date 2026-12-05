"""Apply the independently verified 45-cell publication to panel (b) in all three sources."""
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import tempfile

import publication


FILES = ("JMS_Review_CN.tex", "submission/manuscript_body_en.tex", "JMS_Submission_EN.tex")
LABEL = r"\label{tab:mixed-ablation-cn}"
TITLE = {
    "cn": ("（b）B6、D6和E6在3600~s预算下的消融结果", "（b）B6、D6和E6在配对时限下的消融结果"),
    "en": ("(b) Ablation on B6, D6 and E6 with a 3600~s budget",
           "(b) Ablation on B6, D6 and E6 under seed-matched time limits"),
}
SHARED = {
    "cn": "（a）、（b）在B6上共用相应方法的运行记录。",
    "en": " Panels (a) and (b) use the same B6 runs for the corresponding methods.",
}
NOTE = {
    "cn": (r"\par （b）B6沿用（c）的三次完整算法运行。D6和E6的完整算法限时3600~s。每个对照限时为同例同种子完整算法的实际计费用时。"
           r"工期达到1\%全域间隙后，在交接结构内按1\%工艺间隙搜索。报告首次达标终点，超时则取截止前保留的可行排程。"
           r"两项目标为三个种子的均值$\pm$样本标准差，用时、工期阶段选割调用次数和参照间隙为均值。选割轮数列的短横线表示B6历史记录不足以核实实际调用次数。"
           r"末列统计完整算法的计费用时、工期和工艺目标均不高于该行对照的配对种子数。时间容差为0.01~s，两项目标的绝对容差各为$10^{-4}$。"),
    "en": (r"\par (b) B6 uses the three full-method runs from (c). Full RL-DMCT had a 3600~s limit on D6 and E6. Each control received the full method's "
           r"actual charged time for that instance and seed. A 1\% global makespan gap triggered process optimization within the handoff structure at a 1\% gap. "
           r"Results use the first qualifying endpoint or the feasible schedule retained at timeout. Objectives are means $\pm$ sample standard deviations over three seeds. "
           r"Time, makespan-stage cut-selector calls and reference gaps are means. A dash in the calls column indicates incomplete historical B6 dispatch records. "
           r"The last column counts seeds for which the full method's "
           r"charged time, makespan and process objective were all no greater than the control's, with tolerances of 0.01~s for time and $10^{-4}$ for each objective."),
}
# Digests of the original published data block and two note lines (LF).
OLD = {
    "cn": ("27026f6096cdd780134762294eafcea168d28a89c58d64de29de9aa977ad44e5",
           "609a5790c8989ca8d562e9a8678b55ce38412bb32692f9a57fd7d550a4825c17",
           "3ee0aa4d46495837a8d032fecd73c15baf0986e51147a8b782346b6e43279dc9"),
    "en": ("ca6640aa0df671f8f00b303c496e621c45e72307572832c9bbdec5632bd552d7",
           "62e532043950c3e9c7bfac45e6d6889e601fa8435c54431d9b7e36f437a98ca6",
           "d301b1705f2cf2d4469f5f420451f5ec10ffb0373f775afb8dfc6bb9e37cf18d"),
}


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def updated(raw, lang, rows):
    crlf = raw.count(b"\r\n")
    if crlf and crlf != raw.count(b"\n"):
        raise ValueError("Mixed line endings require review")
    newline = "\r\n" if crlf else "\n"
    lines = raw.decode("utf-8").split(newline)

    def unique(indices, what):
        hits = list(indices)
        if len(hits) != 1:
            raise ValueError(f"Expected exactly one {what}, found {len(hits)}")
        return hits[0]

    label = unique((i for i, s in enumerate(lines) if s == LABEL), "target table")
    end = lines.index(r"\end{table*}", label)
    old_title, new_title = (r"\textbf{" + t + r"}\par\smallskip" for t in TITLE[lang])
    b = unique((i for i in range(label, end) if lines[i] in (old_title, new_title)), "panel (b) title")
    start = unique((i for i in range(b, end) if lines[i].startswith(r"\multicolumn{7}{c}{B6}")), "B6 group")
    bottom = next(i for i in range(start, end) if lines[i].rstrip() == r"\bottomrule\end{tabular}}")
    notes = unique((i for i in range(bottom, end) if lines[i].startswith(r"\begin{minipage}")), "notes")
    old_rows = "\n".join(lines[start:bottom]) + "\n"
    if old_rows != rows and sha(old_rows) != OLD[lang][0]:
        raise ValueError(f"Panel (b) {lang} rows were edited independently")
    a_line, b_line = lines[notes + 1:notes + 3]
    a_new = a_line.removesuffix(SHARED[lang])
    if sha(a_new + SHARED[lang]) != OLD[lang][1] or (b_line != NOTE[lang] and sha(b_line) != OLD[lang][2]):
        raise ValueError(f"Conflicting {lang} table notes")
    lines[notes+1:notes+3] = [a_new, NOTE[lang]]
    lines[b] = new_title
    lines[start:bottom] = rows.splitlines()
    return newline.join(lines).encode("utf-8")


def verified_fragments(campaign):
    status, rows = publication.audit(campaign)
    if status["state"] != "complete" or len(rows) != 45:
        return None
    folder = campaign / "publication"
    # Recompute the complete publication, including the 45 endpoint fingerprints,
    # against the raw runs. A stale or hand-edited fragment fails verification.
    if not (folder / "validation.json").is_file():
        raise ValueError("Generate the complete audited publication with publication.py --publish")
    publication.publish(folder, rows)
    receipt = json.loads((folder / "validation.json").read_bytes())
    if (receipt["state"], receipt["expected"], receipt["validated"], receipt["physical_replays"]) != ("complete", 45, 45, 45):
        raise ValueError("Incomplete publication receipt")
    stats = publication.summary(rows)
    result = {}
    for lang in TITLE:
        name = f"table3b_{lang}.tex"
        data = (folder / name).read_bytes()
        expected = publication.panel(stats, lang == "cn")
        if data != expected.encode("utf-8") or sha(expected) != receipt["artifacts_sha256"][name]:
            raise ValueError(f"Published rows differ from the audited panel: {name}")
        result[lang] = expected
    return result


def replace_with_backup(path, staged, backup):
    """Atomically capture the file actually replaced, including a concurrent editor save."""
    api = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    api.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                    wintypes.LPVOID, wintypes.LPVOID]
    api.restype = wintypes.BOOL
    if not api(str(path), str(staged), str(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def install(changes, original):
    """Use atomic Windows replacements and keep concurrent edits recoverable on failure."""
    if os.name != "nt":
        raise OSError("The atomic source installer requires Windows ReplaceFileW")
    replaced = {}
    try:
        for path, data in changes.items():
            if path.read_bytes() != original[path]:
                raise ValueError(f"Source changed after validation: {path}")
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".table3b_", delete=False) as staged:
                staged.write(data)
                staged.flush()
                os.fsync(staged.fileno())
            source = Path(staged.name)
            backup = source.with_suffix(".saved")
            try:
                replace_with_backup(path, source, backup)
                replaced[path] = backup
                if backup.read_bytes() != original[path]:
                    raise ValueError(f"Concurrent edit detected in {path}")
            finally:
                source.unlink(missing_ok=True)
        for path in original:
            if path.read_bytes() != changes.get(path, original[path]):
                raise ValueError(f"Concurrent edit detected in {path}")
    except BaseException:
        for path, backup in reversed(replaced.items()):
            if path.read_bytes() == changes[path]:
                displaced = backup.with_suffix(".displaced")
                replace_with_backup(path, backup, displaced)
                if displaced.read_bytes() == changes[path]:
                    displaced.unlink()
                else:
                    print(f"Concurrent revision preserved in {displaced}")
            else:
                print(f"Concurrent revision at {path}; pre-replacement source preserved in {backup}")
        raise
    for backup in replaced.values():
        backup.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, default=publication.PAPER / "results" / publication.HERE.name)
    parser.add_argument("--paper", type=Path, default=publication.PAPER)
    parser.add_argument("--apply", action="store_true", help="Write verified changes. Default checks only.")
    args = parser.parse_args()
    fragments = verified_fragments(args.campaign.resolve())
    if fragments is None:
        print("Pending: the campaign requires 45 independently verified endpoints.")
        return 2
    files = [args.paper.resolve() / name for name in FILES]
    original = {path: path.read_bytes() for path in files}
    results = {path: updated(original[path], lg, fragments[lg]) for path, lg in zip(files, ("cn", "en", "en"))}
    body, submission = (results[path].decode("utf8").replace("\r\n", "\n") for path in files[1:])
    if submission.count(body.strip()) != 1:
        raise ValueError("English source and assembled manuscript differ outside panel (b)")
    changes = {p: data for p, data in results.items() if data != original[p]}
    if args.apply and changes:
        install(changes, original)
    print(f"{'Updated' if args.apply else 'Would update'} {len(changes)} source files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
