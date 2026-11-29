"""Adapt the matched time-to-target worker to the original four-wafer model."""
import sys
from pathlib import Path
from adapter import (HERE, MATCHED, Original, KEY, configure, physical, read, sha, spec, JMS)

sys.path.insert(0,str(MATCHED))
import controller as matched
import target_methods
from phases import normalize_schedule


class OriginalMonitor(target_methods.Monitor):
    def physical(self,schedule):
        measured=physical(schedule)
        measured["square_penalty"]=measured["residence_range"]**2/2
        return measured

    def registered_initial(self,schedule):
        doc=JMS/self.spec["start_schedule"]
        if schedule!=read(doc):
            return None
        proof=read(Path(self.spec["source_record"]))
        if (sha(doc)!=self.spec["input_sha256"] or proof["schedule_sha256"]!=sha(doc)
                or not proof["replay"]["valid"] or proof["rows"]!=71940):
            raise ValueError("Changed original physical input/certificate")
        self.initial=schedule
        self.initial_certificate=dict(valid=True,checked_original_rows=proof["rows"],
                                      source=self.spec["source_record"],sha256=self.spec["preparation_sha256"])
        return self.initial_certificate


def worker(folder,token):
    configure()
    import native_audit
    native_audit.Integrated=Original
    target_methods.Monitor=OriginalMonitor
    original_run=target_methods.run
    def run(method, schedule, assignment, settings, deadline, progress):
        if assignment is None and not settings.get("resume_record"):
            raw=read(JMS/settings["start_assignment"])
            assignment=raw.get("nonzero",raw.get("values",raw))
        return original_run(method,schedule,assignment,settings,deadline,progress)
    target_methods.run=run
    return matched.worker(folder,token)


if __name__=="__main__":
    raise SystemExit(worker(Path(sys.argv[1]).resolve(),sys.argv[2]))
