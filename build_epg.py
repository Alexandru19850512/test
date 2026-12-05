"""Download XMLTV donor sources, auto-map channels from channels.csv, and build epg.xml.gz."""

import argparse
import csv
import gzip
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

DEFAULT_SOURCES = {
    "EPGX": os.environ.get("EPGX_URL") or "https://epgx.net/epg.xml.gz",
    "EPGPW_RU": "https://epg.pw/xmltv/epg_RU.xml.gz",
    "EPGPW_US": "https://epg.pw/xmltv/epg_US.xml.gz",
    "UA1": "https://epgshare01.online/epgshare01/epg_ripper_UA1.xml.gz",
    "RO1": "https://epgshare01.online/epgshare01/epg_ripper_RO1.xml.gz",
    "UK1": "https://epgshare01.online/epgshare01/epg_ripper_UK1.xml.gz",
}

NOISE_TOKENS = re.compile(
    r"\b(hd|fhd|uhd|4k|sd|orig|original|tv|тв|канал|vip|plus|\+0|\+2|\+4|\+7)\b",
    re.IGNORECASE,
)
NON_ALNUM = re.compile(r"[^\w]+", re.UNICODE)
XMLTV_TIME_RE = re.compile(r"^(\d{14})(?:\s*([+-]\d{2})(\d{2}))?$")


def parse_xmltv_utc(time_str: str) -> datetime | None:
    """Parse an XMLTV timestamp into a timezone-aware UTC datetime."""
    match = XMLTV_TIME_RE.match(time_str.strip())
    if not match:
        return None
    dt = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
    if match.group(2) and match.group(3):
        sign = -1 if match.group(2).startswith("-") else 1
        hours = abs(int(match.group(2)))
        mins = int(match.group(3))
        tz = timezone(sign * timedelta(hours=hours, minutes=mins))
    else:
        tz = timezone.utc
    return dt.replace(tzinfo=tz).astimezone(timezone.utc)


def normalize_name(name: str) -> str:
    """Normalize a channel name for fuzzy matching."""
    cleaned = NOISE_TOKENS.sub(" ", name.lower())
    cleaned = NON_ALNUM.sub("", cleaned)
    return cleaned


def download_source(
    name: str, url: str, cache_dir: Path, refresh: bool
) -> Path | None:
    """Download a .xml.gz source into cache_dir unless already cached."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{name}.xml.gz"
    if target.exists() and not refresh and target.stat().st_size > 0:
        print(f"[cache] {name}: {target.name} ({target.stat().st_size // 1024} KB)")
        return target

    print(f"[download] {name}: downloading...")
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (compatible; EpgBuilder/1.0)"}
    )
    tmp_path = target.with_suffix(".gz.tmp")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, tmp_path.open("wb") as out:
            while chunk := resp.read(65536):
                out.write(chunk)
        os.replace(tmp_path, target)
        print(f"[ok] {name}: {target.stat().st_size // 1024} KB")
        return target
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        print(f"[skip] {name}: failed ({exc})")
        return None


def index_donor_channels(
    gz_path: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return (exact_id_to_id, normalized_name_to_id) from a donor XMLTV file."""
    id_map: dict[str, str] = {}
    name_map: dict[str, str] = {}

    try:
        with gzip.open(gz_path, "rb") as f:
            for _, elem in ET.iterparse(f, events=("end",)):
                if elem.tag == "channel":
                    cid = (elem.attrib.get("id") or "").strip()
                    if cid:
                        id_map.setdefault(cid.lower(), cid)
                        norm_id = normalize_name(cid.split(".", 1)[0])
                        if norm_id:
                            name_map.setdefault(norm_id, cid)
                        for dn in elem.findall("display-name"):
                            if dn.text:
                                norm_dn = normalize_name(dn.text)
                                if norm_dn:
                                    name_map.setdefault(norm_dn, cid)
                    elem.clear()
                elif elem.tag == "programme":
                    # Channels always precede programmes in XMLTV; stop early once programmes start.
                    elem.clear()
                    break
    except (OSError, ET.ParseError) as exc:
        print(f"[warn] Error indexing {gz_path.name}: {exc}")

    return id_map, name_map


def shift_xmltv_time(time_str: str, shift_hours: float) -> str:
    """Shift an XMLTV timestamp by shift_hours."""
    if not shift_hours or not time_str:
        return time_str
    match = re.match(r"^(\d{14})(\s*[+-]\d{4})?$", time_str.strip())
    if not match:
        return time_str
    dt = datetime.strptime(match.group(1), "%Y%m%d%H%M%S") + timedelta(
        hours=shift_hours
    )
    tz = match.group(2) or ""
    return f"{dt.strftime('%Y%m%d%H%M%S')}{tz}"


def load_archived_programmes(
    existing_gz: Path,
    active_channels: set[str],
    cutoff_utc: datetime,
) -> dict[str, list[tuple[datetime, str]]]:
    """Load programmes from an existing epg.xml.gz that are newer than cutoff_utc."""
    archived: dict[str, list[tuple[datetime, str]]] = {}
    if not existing_gz.exists():
        return archived

    print(f"[archive] Loading past programmes from {existing_gz.name} (since {cutoff_utc:%Y-%m-%d %H:%M UTC})...")
    kept = 0
    try:
        with gzip.open(existing_gz, "rb") as f:
            for _, elem in ET.iterparse(f, events=("end",)):
                if elem.tag == "programme":
                    cid = (elem.attrib.get("channel") or "").strip()
                    if cid in active_channels:
                        start_dt = parse_xmltv_utc(elem.attrib.get("start", ""))
                        if start_dt and start_dt >= cutoff_utc:
                            archived.setdefault(cid, []).append(
                                (start_dt, ET.tostring(elem, encoding="unicode"))
                            )
                            kept += 1
                    elem.clear()
                elif elem.tag == "channel":
                    elem.clear()
    except (OSError, ET.ParseError) as exc:
        print(f"[warn] Could not read existing archive {existing_gz.name}: {exc}")
        return {}

    print(f"[archive] Loaded {kept} archived programmes")
    return archived


def auto_map_channels(
    rows: list[dict[str, str]],
    donor_indexes: dict[str, tuple[dict[str, str], dict[str, str]]],
) -> int:
    """Fill empty donor_source/donor_id in rows using donor_indexes."""
    matched_now = 0
    for row in rows:
        if row.get("donor_source") and row.get("donor_id"):
            continue

        tvg_id = row.get("tvg_id", "").strip().lower()
        norm_ch = normalize_name(row.get("channel_name", ""))
        norm_tvg = normalize_name(row.get("tvg_name", ""))

        for src_name, (id_map, name_map) in donor_indexes.items():
            donor_id = None
            if tvg_id and tvg_id in id_map:
                donor_id = id_map[tvg_id]
            elif norm_ch and norm_ch in name_map:
                donor_id = name_map[norm_ch]
            elif norm_tvg and norm_tvg in name_map:
                donor_id = name_map[norm_tvg]

            if donor_id:
                row["donor_source"] = src_name
                row["donor_id"] = donor_id
                matched_now += 1
                break

    return matched_now


def build_epg_xml(
    rows: list[dict[str, str]],
    source_files: dict[str, Path],
    output_gz: Path,
    keep_past_days: int = 3,
) -> tuple[int, int]:
    """Stream matching programmes from donor files, merge with archive, and write output_gz."""
    # Map (donor_source, donor_id) -> list of (target_tvg_id, shift_hours, channel_name, tvg_logo)
    by_source: dict[str, dict[str, list[tuple[str, float, str, str]]]] = {}
    channel_order: list[tuple[str, str, str]] = []
    seen_channels: set[str] = set()

    for row in rows:
        src = row.get("donor_source", "").strip()
        did = row.get("donor_id", "").strip()
        tid = row.get("tvg_id", "").strip() or row.get("channel_name", "").strip()
        if not src or not did or not tid or src not in source_files:
            continue
        try:
            shift = float(row.get("shift_hours") or 0)
        except ValueError:
            shift = 0.0
        ch_name = row.get("channel_name", "").strip()
        logo = row.get("tvg_logo", "").strip()
        by_source.setdefault(src, {}).setdefault(did, []).append(
            (tid, shift, ch_name, logo)
        )
        if tid not in seen_channels:
            seen_channels.add(tid)
            channel_order.append((tid, ch_name, logo))

    cutoff_utc = datetime.now(timezone.utc) - timedelta(days=keep_past_days)
    archived = (
        load_archived_programmes(output_gz, seen_channels, cutoff_utc)
        if keep_past_days > 0
        else {}
    )
    fresh: dict[str, list[tuple[datetime, str]]] = {}

    for src_name, did_map in by_source.items():
        gz_path = source_files[src_name]
        print(f"[build] Extracting programmes from {src_name} ({len(did_map)} donor channels)...")
        try:
            with gzip.open(gz_path, "rb") as f:
                for _, elem in ET.iterparse(f, events=("end",)):
                    if elem.tag == "programme":
                        did = (elem.attrib.get("channel") or "").strip()
                        targets = did_map.get(did)
                        if targets:
                            start_raw = elem.attrib.get("start", "")
                            stop_raw = elem.attrib.get("stop", "")
                            for tid, shift, _, _ in targets:
                                elem.attrib["channel"] = tid
                                shifted_start = (
                                    shift_xmltv_time(start_raw, shift) if shift else start_raw
                                )
                                elem.attrib["start"] = shifted_start
                                if stop_raw and shift:
                                    elem.attrib["stop"] = shift_xmltv_time(stop_raw, shift)
                                start_dt = parse_xmltv_utc(shifted_start)
                                if start_dt and (keep_past_days <= 0 or start_dt >= cutoff_utc):
                                    fresh.setdefault(tid, []).append(
                                        (start_dt, ET.tostring(elem, encoding="unicode"))
                                    )
                        elem.clear()
                    elif elem.tag == "channel":
                        elem.clear()
        except (OSError, ET.ParseError) as exc:
            print(f"[warn] Error reading {gz_path.name}: {exc}")

    output_gz.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_gz.with_suffix(".gz.tmp")
    programme_count = 0

    with gzip.open(tmp_out, "wt", encoding="utf-8") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write('<tv generator-info-name="epg_tools">\n')

        for tid, ch_name, logo in channel_order:
            out.write(f'  <channel id="{escape(tid)}">\n')
            if ch_name:
                out.write(f"    <display-name>{escape(ch_name)}</display-name>\n")
            if logo:
                out.write(f'    <icon src="{escape(logo)}" />\n')
            out.write("  </channel>\n")

        for tid, _, _ in channel_order:
            fresh_items = fresh.get(tid, [])
            arch_items = archived.get(tid, [])
            if fresh_items and arch_items:
                earliest_fresh = min(dt for dt, _ in fresh_items)
                merged = [item for item in arch_items if item[0] < earliest_fresh] + fresh_items
            else:
                merged = fresh_items or arch_items
            merged.sort(key=lambda item: item[0])
            for _, xml_str in merged:
                out.write("  " + xml_str + "\n")
                programme_count += 1

        out.write("</tv>\n")

    os.replace(tmp_out, output_gz)
    return len(channel_order), programme_count


def main() -> None:
    tools_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Build epg.xml.gz from channels.csv.")
    parser.add_argument(
        "-c", "--csv", type=Path, default=tools_dir / "channels.csv", help="Input channels.csv"
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=tools_dir / "epg.xml.gz", help="Output .xml.gz"
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Force re-download of cached donor files"
    )
    parser.add_argument(
        "--remap", action="store_true", help="Clear existing auto-mapping and re-match all channels"
    )
    parser.add_argument(
        "--keep-past-days",
        type=int,
        default=3,
        help="Days of past programmes to preserve from existing output (default: 3, 0 to disable)",
    )
    args = parser.parse_args()

    with args.csv.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    if args.remap:
        for r in rows:
            r["donor_source"] = ""
            r["donor_id"] = ""

    cache_dir = tools_dir / "cache"
    source_files: dict[str, Path] = {}
    donor_indexes: dict[str, tuple[dict[str, str], dict[str, str]]] = {}

    for name, url in DEFAULT_SOURCES.items():
        path = download_source(name, url, cache_dir, args.refresh)
        if path:
            source_files[name] = path
            donor_indexes[name] = index_donor_channels(path)

    newly_mapped = auto_map_channels(rows, donor_indexes)
    total_mapped = sum(1 for r in rows if r.get("donor_source") and r.get("donor_id"))

    with args.csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(
        f"[map] Newly mapped: {newly_mapped} | Total mapped: {total_mapped}/{len(rows)} channels"
    )

    ch_count, prog_count = build_epg_xml(
        rows, source_files, args.output, keep_past_days=args.keep_past_days
    )
    size_kb = args.output.stat().st_size // 1024
    print(
        f"[done] Built {args.output} ({size_kb} KB): {ch_count} channels, {prog_count} programmes"
    )


if __name__ == "__main__":
    main()
