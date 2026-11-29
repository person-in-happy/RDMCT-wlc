"""Replay both stop branches on original front-first equipment, cache verified rows."""
from pathlib import Path
from adapter import KEY, ARMS, OUT, read, save, sha, native_certificate, reference, spec


def read_cell(seed,method,output=OUT,ref=None):
    output=Path(output)
    root=output/"cells"/f"{KEY}__{method}__s{seed}"
    result=root/"result.json"
    if not result.is_file():
        return None
    ref=ref or reference(seed,output)
    record=read(result)
    settings=read(root/"spec.json")
    endpoint=(root/record["endpoint"]).resolve()
    if not endpoint.is_relative_to((root/"artifacts").resolve()) or sha(endpoint)!=record["endpoint_sha256"]:
        raise ValueError("Incorrect original ablation endpoint")
    meta=read(endpoint)
    for name,digest in meta["hashes"].items():
        if name not in ("assignment.json.gz","schedule.json.gz") or sha(endpoint.with_name(name))!=digest:
            raise ValueError("Altered original ablation artifact")
    if ((record["case"],record["method"],record["seed"])!=(KEY,method,seed)
            or meta["key"]!=root.name or settings["input_sha256"]!=record["input_sha256"]
            or record["reference"]["endpoint_sha256"]!=ref["endpoint_sha256"]
            or (record["fA_R"],record["T_R"])!=(ref["fA_R"],ref["T_R"])):
        raise ValueError("Mismatched method, input, or full reference")
    cache=output/"verified"/(root.name+".json")
    signature=dict(result=sha(result),endpoint=sha(endpoint),spec=sha(root/"spec.json"),
                   schedule=meta["hashes"]["schedule.json.gz"],auditor=sha(Path(__file__)))
    if cache.is_file():
        prior=read(cache)
        if prior["signature"]!=signature:
            raise ValueError("Changed checked ablation data or auditor")
        return prior["row"]
    doc=read(endpoint.with_name("schedule.json.gz"))
    rows,phys=native_certificate(doc,settings)
    hit=phys["cmax"]<=ref["fA_R"]+1.001e-6
    t=record["hit_time_seconds"]
    limit=ref["T_R"]
    if (hit!=record["target_hit"] or any(abs(phys[k]-record["metrics"][k])>2e-4 for k in ("cmax","secondary"))
            or (hit and (t is None or not 0<=t<=limit or t!=meta["record"]["hit_time_seconds"]
                         or meta["record"]["native_validation"]["checked_original_rows"]<=0))
            or (not hit and (t is not None or record["stop_reason"]!="time_limit" or record["elapsed_seconds"]!=limit))):
        raise ValueError("Stop event, contemporaneous certificate or physical metrics disagree")
    row=dict(case=KEY,seed=seed,method=method,fA_R=ref["fA_R"],fB_R=ref["f_B"],T_R=limit,
             target_hit=hit,hit_time_seconds=t,censor_at_seconds=None if hit else limit,
             elapsed_seconds=record["elapsed_seconds"],evaluation_seconds=record["evaluation_seconds"],
             actual_elapsed_seconds=record["actual_elapsed_seconds"],stop_reason=record["stop_reason"],
             natural_exhausted_search_seconds=record.get("natural_exhausted_search_seconds"),
             f_A=phys["cmax"],f_B=phys["secondary"],physical_checks=phys["physical_checks"],
             native_rows=rows["checked_original_rows"],native_record=cache.relative_to(output).as_posix(),
             reference_endpoint_sha256=ref["endpoint_sha256"],endpoint_sha256=sha(endpoint),
             endpoint=str(endpoint),schedule_path=str(endpoint.with_name("schedule.json.gz")),
             schedule_sha256=meta["hashes"]["schedule.json.gz"],input_sha256=settings["input_sha256"])
    save(cache,dict(signature=signature,native_validation=rows,row=row))
    return row
