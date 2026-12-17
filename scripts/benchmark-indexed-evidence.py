"""Run with Python 3.13. Synthetic local SQLite data only, no controller or network.

Run the same script in each checkout. Timings exclude setup and one warmup.
The historical view predates the final receipt, as when an in-flight calculation
finishes after the next checkpoint. The efficiency calculation uses current data.
"""
from contextlib import closing
from dataclasses import astuple
import json
import sqlite3
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

ROOT = Path(__file__).resolve().parents[1]
sys.path.extend([str(ROOT / "app"), str(ROOT / "custom_components" / "shs_energy")])

from shs_app.indexed_evidence import AccountEvidence, EvidenceDatabase, IndexedMeters
from shs_app.indexed_storage import SCHEMA as INDEXES, index_meter
from shs_core import plan_execution as execution
from shs_core.execution_storage import SCHEMA

MINUTE = 60_000
MINUTES = 30 * 24 * 60


def populate(db):
    for statement in (*SCHEMA, *INDEXES):
        db.execute(statement)
    count = 0
    for minute in range(MINUTES + 1):
        t = minute * MINUTE
        # Alternate 15 minutes charging with 15 minutes discharging.
        cycles, offset = divmod(minute, 30)
        charged = cycles * 15 + min(offset, 15)
        discharged = minute - charged
        for stream, total in (("charge", charged), ("discharge", discharged)):
            row = execution.MeterReceipt(str(count), stream, stream, "battery_dc",
                                         "synthetic", t, total * 10_000, count + 1)
            db.execute("INSERT INTO meters VALUES (?,?,?,?,?,?,?,?,?,?)", (count, *astuple(row)))
            index_meter(db, count, row)
            count += 1
        if minute % 15 == 0:
            db.execute("INSERT INTO observations VALUES (?,?,?,'synthetic',1)",
                       (minute // 15, t, 5_000_000 + (charged - discharged) * 10_000))
    counts = dict(meters=count, observations=MINUTES // 15 + 1)
    db.execute("INSERT INTO head VALUES (1,1,'{}','{}',0,?)", (json.dumps(counts),))
    db.commit()
    return counts


def benchmark(label, operation, repeats):
    expected = operation()
    wall, cpu = [], []
    for _ in range(repeats):
        start, used = perf_counter(), process_time()
        result = operation()
        cpu.append((process_time() - used) * 1000)
        wall.append((perf_counter() - start) * 1000)
        assert result == expected
    print(f"{label}: median {median(wall):.3f} ms elapsed, {median(cpu):.3f} ms CPU")
    return expected


def main(directory):
    path = Path(directory) / "synthetic.sqlite"
    with closing(sqlite3.connect(path)) as db:
        counts = populate(db)
    evidence = EvidenceDatabase(path)
    old = IndexedMeters(evidence.rows("meters", counts["meters"] - 1))
    end = MINUTES * MINUTE
    measured = benchmark("Historical quarter", lambda: old.measure("charge", end - 30*MINUTE,
                                                                    end - 15*MINUTE), 7)
    assert measured == execution.Bounds(150_000, 150_000)
    rows = {name: evidence.rows(name, size) for name, size in counts.items()}
    account = AccountEvidence(evidence, rows).build(execution.Account())
    ratios = benchmark("30-day efficiency", lambda: execution.storage_ratios(account, 0, end), 3)
    for direction in ("charge", "discharge"):
        assert ratios[direction]["spans"] == MINUTES // 30
        assert ratios[direction]["ratio"] == 1


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        main(directory)
