"""Run the three cut-selector arms on B3 with the same worker as B6."""
from pathlib import Path

import campaign
from b3_inputs import OUTPUT, read


def main():
    base = OUTPUT.resolve()
    for seed in (1, 2, 3):
        if not read(base / "inputs" / f"s{seed}" / "prepared" / "verified.json")["original_rows"]:
            raise ValueError(f"No verified common start for B3 seed {seed}")
    campaign.CASES = ("B3",)
    campaign.ARMS = ("full", "hem", "scip")
    campaign.PEAK_GIB = {"B3": 1.35}
    campaign.SLOTS = 3
    campaign.RESERVE_GIB = 3.5
    campaign.enable(base, campaign.CASES)
    try:
        with campaign.locked(base / "controller.lock"):
            campaign.supervise(base)
    except BlockingIOError:
        print("B3 has an active controller. Status:", base / "status.json")


if __name__ == "__main__":
    main()
