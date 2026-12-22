"""Count rows using a trusted callable without modifying the coordinator."""
import csv
from io import StringIO

from agency import Work, run


def csv_row_count(work: Work) -> str:
    records = csv.DictReader(StringIO(work.inputs["table"]), strict=True)
    return str(sum(1 for _ in records))


def main():
    job = {
        "scenario": "row-count", "slots": 1, "max_steps": 1,
        "inputs": {"table": "product,quantity\nTea,3\nApples,2\n"},
        "guides": {"rows@1": "Count data rows excluding the header."},
        "tasks": [{
            "id": "count", "step": 1, "role": "analyst", "skill": "rows@1",
            "worker": "csv_row_count", "output": "rows", "context": ["table"],
            "depends_on": [],
        }],
    }
    trace = run(job, {"csv_row_count": csv_row_count}, grants={"csv_row_count"})
    if trace["summary"]["status"] != "complete":
        raise RuntimeError("row count failed")
    print(f"Data rows    {trace['outputs']['rows']}")


if __name__ == "__main__":
    main()
