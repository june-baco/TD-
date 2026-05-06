#!/usr/bin/env python3
"""
Assign SDR leads to call based on a provided lead list.

Inputs
------
1) leads CSV (required)
   Recommended columns:
   - lead_id or id
   - first_name / last_name or name
   - company
   - phone
   - email
   - priority        Optional: hot, high, medium, low or 1-5
   - status          Optional: new, open, called, do_not_call, etc.
   - assigned_sdr    Optional: existing owner; skipped unless --reassign is used
   - territory       Optional: used if SDRs also have territory

2) SDRs CSV (optional)
   Recommended columns:
   - sdr_name or name
   - email
   - active          Optional: true/false, yes/no, 1/0
   - max_new_leads   Optional: cap for this run
   - weight          Optional: higher weight receives more leads
   - territory       Optional: comma-separated territories this SDR can handle

If no SDRs CSV is provided, pass names with --sdr "Jane" --sdr "Mike".

Examples
--------
python assign_sdr_leads.py --leads leads.csv --sdrs sdrs.csv --output assigned_leads.csv
python assign_sdr_leads.py --leads leads.csv --sdr "Alex" --sdr "Sam" --output assigned.csv
python assign_sdr_leads.py --leads leads.csv --sdrs sdrs.csv --reassign --dry-run
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple


SKIP_STATUSES = {"called", "do_not_call", "dnc", "bad_number", "closed", "converted", "unqualified"}
TRUTHY = {"1", "true", "t", "yes", "y", "active"}
FALSY = {"0", "false", "f", "no", "n", "inactive"}


@dataclass
class SDR:
    name: str
    email: str = ""
    active: bool = True
    max_new_leads: int = 0  # 0 means unlimited
    weight: int = 1
    territories: set[str] = field(default_factory=set)
    assigned_count: int = 0

    @property
    def capacity_remaining(self) -> bool:
        return self.max_new_leads <= 0 or self.assigned_count < self.max_new_leads


def normalize_key(value: str) -> str:
    return value.strip().lower().replace(" ", "_")


def normalize_row(row: Dict[str, str]) -> Dict[str, str]:
    return {normalize_key(k): (v or "").strip() for k, v in row.items()}


def parse_bool(value: str, default: bool = True) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in TRUTHY:
        return True
    if normalized in FALSY:
        return False
    return default


def parse_int(value: str, default: int) -> int:
    try:
        if value is None or str(value).strip() == "":
            return default
        return int(float(str(value).strip()))
    except ValueError:
        return default


def parse_territories(value: str) -> set[str]:
    if not value:
        return set()
    return {part.strip().lower() for part in value.split(",") if part.strip()}


def read_csv(path: Path) -> Tuple[List[Dict[str, str]], List[str]]:
    if not path.exists():
        raise FileNotFoundError(f"Could not find CSV: {path}")
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"CSV has no header row: {path}")
        rows = [normalize_row(row) for row in reader]
        fields = [normalize_key(name) for name in reader.fieldnames]
    return rows, fields


def load_sdrs(sdrs_path: Optional[Path], inline_sdrs: Sequence[str]) -> List[SDR]:
    sdrs: List[SDR] = []

    if sdrs_path:
        rows, _ = read_csv(sdrs_path)
        for row in rows:
            name = row.get("sdr_name") or row.get("name") or row.get("rep") or row.get("owner")
            if not name:
                continue
            sdr = SDR(
                name=name,
                email=row.get("email", ""),
                active=parse_bool(row.get("active", ""), default=True),
                max_new_leads=max(0, parse_int(row.get("max_new_leads", ""), default=0)),
                weight=max(1, parse_int(row.get("weight", ""), default=1)),
                territories=parse_territories(row.get("territory", "") or row.get("territories", "")),
            )
            if sdr.active:
                sdrs.append(sdr)

    for name in inline_sdrs:
        cleaned = name.strip()
        if cleaned:
            sdrs.append(SDR(name=cleaned))

    unique: Dict[str, SDR] = {}
    for sdr in sdrs:
        unique[sdr.name.lower()] = sdr
    return list(unique.values())


def priority_rank(value: str) -> int:
    """Lower number is called first."""
    normalized = (value or "").strip().lower()
    mapping = {
        "hot": 0,
        "urgent": 0,
        "high": 1,
        "medium": 2,
        "med": 2,
        "low": 3,
    }
    if normalized in mapping:
        return mapping[normalized]
    numeric = parse_int(normalized, default=999)
    if numeric != 999:
        return max(0, 10 - numeric)  # priority 5 before priority 1
    return 4


def lead_sort_key(row: Dict[str, str]) -> Tuple[int, str, str]:
    created = row.get("created_at") or row.get("date_added") or row.get("lead_date") or ""
    return (priority_rank(row.get("priority", "")), created, row.get("lead_id") or row.get("id") or "")


def is_assignable(row: Dict[str, str], reassign: bool) -> Tuple[bool, str]:
    status = (row.get("status") or row.get("lead_status") or "").strip().lower()
    if status in SKIP_STATUSES:
        return False, f"skipped_status:{status}"
    if not reassign and (row.get("assigned_sdr") or row.get("owner") or row.get("sdr")):
        return False, "already_assigned"
    phone = row.get("phone") or row.get("phone_number") or row.get("mobile")
    if not phone:
        return False, "missing_phone"
    return True, "assignable"


def build_weighted_queue(sdrs: Iterable[SDR]) -> Deque[SDR]:
    queue: Deque[SDR] = deque()
    for sdr in sdrs:
        for _ in range(max(1, sdr.weight)):
            queue.append(sdr)
    return queue


def territories_match(sdr: SDR, lead: Dict[str, str]) -> bool:
    if not sdr.territories:
        return True
    lead_territory = (lead.get("territory") or lead.get("state") or lead.get("region") or "").strip().lower()
    return bool(lead_territory and lead_territory in sdr.territories)


def choose_sdr(lead: Dict[str, str], sdrs: List[SDR], queue: Deque[SDR]) -> Optional[SDR]:
    if not sdrs:
        return None

    attempts = len(queue)
    for _ in range(attempts):
        sdr = queue.popleft()
        queue.append(sdr)
        if sdr.capacity_remaining and territories_match(sdr, lead):
            return sdr

    # If territory constraints block everyone, fallback to any SDR with capacity.
    for sdr in sdrs:
        if sdr.capacity_remaining:
            return sdr
    return None


def assign_leads(leads: List[Dict[str, str]], sdrs: List[SDR], reassign: bool) -> Tuple[List[Dict[str, str]], Dict[str, int]]:
    queue = build_weighted_queue(sdrs)
    output: List[Dict[str, str]] = []
    stats: Dict[str, int] = defaultdict(int)

    indexed_leads = list(enumerate(leads))
    indexed_leads.sort(key=lambda item: lead_sort_key(item[1]))

    assignments_by_original_index: Dict[int, Dict[str, str]] = {}

    for original_index, lead in indexed_leads:
        updated = dict(lead)
        can_assign, reason = is_assignable(updated, reassign=reassign)
        if not can_assign:
            updated["assignment_status"] = "skipped"
            updated["assignment_reason"] = reason
            assignments_by_original_index[original_index] = updated
            stats[reason] += 1
            continue

        sdr = choose_sdr(updated, sdrs, queue)
        if not sdr:
            updated["assignment_status"] = "unassigned"
            updated["assignment_reason"] = "no_sdr_capacity"
            assignments_by_original_index[original_index] = updated
            stats["no_sdr_capacity"] += 1
            continue

        sdr.assigned_count += 1
        updated["assigned_sdr"] = sdr.name
        updated["assigned_sdr_email"] = sdr.email
        updated["assignment_status"] = "assigned"
        updated["assignment_reason"] = "round_robin_weighted"
        updated["assigned_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        assignments_by_original_index[original_index] = updated
        stats[f"assigned:{sdr.name}"] += 1
        stats["assigned_total"] += 1

    for original_index in range(len(leads)):
        output.append(assignments_by_original_index[original_index])
    return output, dict(stats)


def write_csv(path: Path, rows: List[Dict[str, str]], original_fields: Sequence[str]) -> None:
    extra_fields = [
        "assigned_sdr",
        "assigned_sdr_email",
        "assignment_status",
        "assignment_reason",
        "assigned_at",
    ]
    fieldnames = list(dict.fromkeys(list(original_fields) + extra_fields + [k for row in rows for k in row.keys()]))
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def print_summary(stats: Dict[str, int]) -> None:
    print("Assignment summary")
    print("------------------")
    for key in sorted(stats):
        print(f"{key}: {stats[key]}")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Assign SDR leads to call from a CSV lead list.")
    parser.add_argument("--leads", required=True, type=Path, help="Path to input leads CSV")
    parser.add_argument("--sdrs", type=Path, help="Path to SDR roster CSV")
    parser.add_argument("--sdr", action="append", default=[], help="Inline SDR name. Can be passed multiple times.")
    parser.add_argument("--output", type=Path, default=Path("assigned_leads.csv"), help="Path to output CSV")
    parser.add_argument("--reassign", action="store_true", help="Reassign leads even if assigned_sdr/owner/sdr already exists")
    parser.add_argument("--dry-run", action="store_true", help="Print summary without writing output file")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)

    try:
        leads, lead_fields = read_csv(args.leads)
        sdrs = load_sdrs(args.sdrs, args.sdr)
        if not sdrs:
            raise ValueError("No active SDRs found. Provide --sdrs or at least one --sdr name.")

        assigned_rows, stats = assign_leads(leads, sdrs, reassign=args.reassign)
        print_summary(stats)

        if args.dry_run:
            print("Dry run only: no file written.")
            return 0

        write_csv(args.output, assigned_rows, lead_fields)
        print(f"\nWrote assigned leads to: {args.output}")
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI should show a clean error
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
