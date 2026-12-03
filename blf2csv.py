r"""
-------------------------------------------------------------------------------
Name:        BLF to CSV converter
Description: Convert Vector BLF logs (CANoe recordings) to CSV, optionally
             decoding the payload with one or more DBC databases.

             Runs on the DUST python:
                 E:\Automation\DUST\scripting\39\python.exe

             NOTE: this docstring is a raw string, so Windows paths can be
             pasted in verbatim - a plain one would read \Utility as a
             broken \U escape and the module would not import.

Examples:

    # same signals, columns only where something changed -> <log>_transition.csv
    python.exe blf2csv.py log.blf --dbc db1.dbc --dbc db2.dbc --format transition

    & "E:\Automation\DUST\scripting\39\python.exe" "E:\Automation\WorkSpace\GEE_XXXX_26_FLC_SWL\Utility\WaveformViewer\blf2csv.py" "E:\Log_2026-08-17_15-00-48_T155__Welcome_Pattern1.blf" --dbc "D:\01_Simulation_TOZCU\HCM3_Simulation_v5_25R3_IMU\Databases\SDB2243601_FX11_A2_ZCUInternalCAN_v2.dbc@1" --dbc "D:\01_Simulation_TOZCU\HCM3_Simulation_v5_25R3_IMU\Databases\EEA35_SDB325300_E281_ASDM4_BodyExposedCAN_251215.dbc@2" --format transition

             csv2wave.py 就在同一个目录，页面里选 BLF 时由它调本脚本解码。

-------------------------------------------------------------------------------
"""

import argparse
import csv
import datetime
import glob

import os
import re
import sys
import time

import can

try:
    import cantools
except ImportError:
    cantools = None


def epoch_convention():
    """Which clock python-can's BLF reader anchors msg.timestamp to.

    Vector writes the measurement start as a SYSTEMTIME in *local* time.
    python-can < 4.6 converted it as local time, >= 4.6 converts it as UTC
    (see can/io/blf.py, systemtime_to_timestamp). So to get the wall clock
    that CANoe recorded, 4.6+ timestamps must be formatted in UTC.
    """
    try:
        major, minor = (int(p) for p in can.__version__.split(".")[:2])
    except ValueError:
        return "utc"
    return "utc" if (major, minor) >= (4, 6) else "local"


RAW_HEADER = ["timestamp", "time_rel", "channel", "can_id", "extended",
              "direction", "frame_type", "dlc", "length", "data",
              "message_name", "signals"]

SIGNAL_HEADER = ["timestamp", "time_rel", "channel", "can_id",
                 "message_name", "signal", "value", "unit"]

# Leading columns of the matrix / transition tables, before the time columns.
# Rows are still ordered by message (see by_message), the message and channel
# are just not spelled out - the signal name identifies the row on its own.
TABLE_HEADER = ["signal"]

# Written in front of every signal name in the matrix / transition tables.
SIGNAL_PREFIX = "s_"

# Value of the t = 0 baseline column the tables open with, between the signal
# name and the first real time column. Written as-is, independently of --fill,
# so the tables always start from a known all-zero state.
BASELINE_VALUE = "0"

# Time column headers of the matrix / transition tables are milliseconds since
# the first frame of the log, to three decimals - the microsecond resolution
# python-can reports, without the leading "0.00" every column used to carry.
MS = 1000.0
TIME_FORMAT = "{:.3f}"


def flag(text):
    """'1'/'0' style boolean command line value."""
    value = str(text).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise argparse.ArgumentTypeError("expected 0 or 1, got {!r}".format(text))


def parse_ids(text):
    """'0x1A0,0x2c4,416' -> {416, 708}"""
    if not text:
        return None
    return {int(t.strip(), 0) for t in text.split(",") if t.strip()}


def parse_channels(text):
    """CANoe channel numbers, 1-based (as shown in the Trace window)."""
    if not text:
        return None
    return {int(t.strip()) for t in text.split(",") if t.strip()}


def load_databases(dbc_specs, strict=False):
    """Return {(channel|None, frame_id): cantools message}.

    A spec may be "file.dbc" or "file.dbc@2" to bind that database to one
    CANoe channel. Binding matters: this bus reuses frame IDs across networks
    (0x110 is ZCUDBodyExpoFr79 on the internal CAN and ZCUDBodyExpoFr03 on the
    body-exposed CAN), so an unbound second database is silently shadowed.
    """
    if not dbc_specs:
        return {}
    if cantools is None:
        sys.exit('cantools is not installed. Run:\n'
                 '    "E:\\Automation\\DUST\\scripting\\39\\python.exe" -m pip install cantools')
    lookup = {}
    clashes = []
    for spec in dbc_specs:
        path, sep, chan = spec.rpartition("@")
        if not sep:
            path, channel = spec, None
        else:
            try:
                channel = int(chan)
            except ValueError:
                sys.exit("--dbc {}: expected a channel number after '@'".format(spec))
        db = cantools.database.load_file(path, strict=strict)
        for msg in db.messages:
            key = (channel, msg.frame_id)
            if key in lookup:
                clashes.append((channel, msg.frame_id, lookup[key].name, msg.name))
                continue
            lookup[key] = msg
        print("  DBC loaded: {} ({} messages{})".format(
            os.path.basename(path), len(db.messages),
            "" if channel is None else ", channel {}".format(channel)))

    if clashes:
        print("  !! {} frame IDs are defined by more than one database and the "
              "later one is ignored:".format(len(clashes)))
        for channel, fid, kept, dropped in clashes[:6]:
            print("       0x{:X}: using {}, ignoring {}".format(fid, kept, dropped))
        print("       bind each database to its channel with --dbc file.dbc@N")
    return lookup


def db_get(db_lookup, channel, frame_id):
    """Message for this frame, preferring the database bound to its channel."""
    return (db_lookup.get((channel, frame_id))
            or db_lookup.get((None, frame_id)))


def frame_type(msg):
    if msg.is_error_frame:
        return "ErrorFrame"
    if msg.is_remote_frame:
        return "RemoteFrame"
    return "CANFD" if msg.is_fd else "CAN"


# AUTOSAR end-to-end protection fields: the rolling counter, its checksum, and
# the missing-communication counter. All three tick on every frame by design.
E2E_SUFFIXES = ("Cntr", "Chks", "CntrForMissCom")

# LED channel PWM duty cycles, spread over ZCUDBodyExpoFr03..57 (0x110-0x14B).
PWM_MARKER = "FrntIntHCM"

# Update bits: signal-valid flags that shadow a real signal, not duty cycles.
UB_SUFFIX = "_UB"

# Substrings excluded under --pwm_only. Matched anywhere in the name, so this
# also catches the E2E fields. Note "Cntr" additionally hits FrntIntHCMLiCntr*
# (Light Center), which are real channels - drop this entry to keep them.
# FrntIntHCMChInten* (per-channel intensity, ZCUDBodyExpoFr53) used to be
# listed here; it is kept now because the brightness ramp is part of the
# animation being reviewed, not noise.
PWM_EXCLUDE = ("Cntr", "Chks")

# Appended to the output name when -o does not spell out a file.
FORMAT_SUFFIX = {"matrix": "_matrix", "transition": "_transition"}


def make_signal_filter(args):
    """Predicate deciding which decoded signals reach the CSV.

    --pwm_only (on by default) keeps only the FrntIntHCM* LED channel duty
    cycles: no *_UB update bits (validity flags, not duty cycles) and nothing
    matching PWM_EXCLUDE, which covers the E2E fields too.
    --skip-e2e alone drops the AUTOSAR E2E counters and checksums; they change
    on every single frame by design, so 33 of them once accounted for ~96% of
    all the cells written while carrying no functional state.
    """
    pattern = re.compile(args.exclude_signals) if args.exclude_signals else None

    def keep(name):
        if args.pwm_only and (PWM_MARKER not in name
                              or name.endswith(UB_SUFFIX)
                              or any(m in name for m in PWM_EXCLUDE)):
            return False
        if args.skip_e2e and name.endswith(E2E_SUFFIXES):
            return False
        if pattern is not None and pattern.search(name):
            return False
        return True

    return keep


def decode(db_lookup, msg, channel, decode_choices, keep=None):
    """-> (message_name, {signal: value}) ; ('', {}) when not decodable."""
    dbmsg = db_get(db_lookup, channel, msg.arbitration_id)
    if dbmsg is None:
        return "", {}
    try:
        values = dbmsg.decode(bytes(msg.data),
                              decode_choices=decode_choices,
                              allow_truncated=True)
    except Exception:
        return dbmsg.name, {}
    if keep is not None:
        values = {k: v for k, v in values.items() if keep(k)}
    return dbmsg.name, values


def fmt_value(v):
    """Compact CSV rendering of a decoded signal value."""
    if v is None:
        return ""
    if isinstance(v, float):
        if v != v:                      # NaN -> never sampled yet
            return ""
        if v.is_integer():
            return str(int(v))
        return repr(round(v, 6))
    return str(v)


def iter_signals(reader, args, db_lookup, tz):
    """Common front end: yields (rel_seconds, channel, can_id, msg_name, values).

    Applies the --ids / --channels / --start / --end filters and only yields
    frames that a DBC could decode.
    """
    id_filter = parse_ids(args.ids)
    ch_filter = parse_channels(args.channels)
    first_ts = None
    read = 0

    for msg in reader:
        read += 1
        if first_ts is None:
            first_ts = msg.timestamp
            yield ("__start__", first_ts, tz, None, None)

        rel = msg.timestamp - first_ts
        if args.start is not None and rel < args.start:
            continue
        if args.end is not None and rel > args.end:
            break

        channel = (msg.channel or 0) + 1
        if ch_filter and channel not in ch_filter:
            continue
        if id_filter and msg.arbitration_id not in id_filter:
            continue

        name, values = decode(db_lookup, msg, channel, args.choices, args.keep_signal)
        if not values:
            continue
        yield (rel, channel, msg.arbitration_id, name, values)

        if args.progress and read % args.progress == 0:
            print("  {:>12,} frames read".format(read))


def by_message(order, db_lookup):
    """Rows sorted by message name ascending.

    Stable, so inside one message the signals keep the order the DBC lists
    them in - sorting those by name would interleave LED1, LED10, LED11, LED2.
    """
    def key(item):
        dbmsg = db_get(db_lookup, item[0], item[1])
        return (dbmsg.name if dbmsg else "", item[0])

    return sorted(order, key=key)


def convert_matrix(blf_path, csv_path, args, db_lookup):
    """One row per signal, one column per --tick (default 20 ms).

    Zero-order hold: each cell is the last value received at or before that
    tick. Cells before a signal's first frame stay empty.
    """
    from array import array

    t0 = time.time()
    tick = args.tick
    tz = datetime.timezone.utc if args.tz == "utc" else None

    series = {}        # key -> array('d') of one value per tick
    current = {}       # key -> latest value seen
    order = []         # keys, in first-seen order
    n_ticks = 0
    next_edge = None
    start_ts = None
    nan = float("nan")

    with can.BLFReader(blf_path) as reader:
        for rel, channel, can_id, name, values in iter_signals(reader, args, db_lookup, tz):
            if rel == "__start__":
                start_ts = channel
                continue
            if next_edge is None:
                next_edge = tick

            while rel >= next_edge:                     # close off elapsed ticks
                for key in order:
                    series[key].append(current[key])
                n_ticks += 1
                next_edge += tick

            for sig, val in values.items():
                key = (channel, can_id, sig)
                if key not in series:
                    series[key] = array("d", [nan] * n_ticks)   # back-fill the gap
                    order.append(key)
                try:
                    current[key] = float(val)
                except (TypeError, ValueError):
                    current[key] = nan

        for key in order:                                # flush the final tick
            series[key].append(current[key])
        n_ticks += 1

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=args.delimiter)
        header = list(TABLE_HEADER) + [TIME_FORMAT.format(0)]
        header += [TIME_FORMAT.format(i * tick * MS) for i in range(1, n_ticks + 1)]
        writer.writerow(header)
        for key in by_message(order, db_lookup):
            sig = key[2]
            writer.writerow(
                [SIGNAL_PREFIX + sig, BASELINE_VALUE]
                + [fmt_value(v) or args.fill for v in series[key]])

    stamp = ""
    if start_ts and start_ts > 1e9:
        stamp = datetime.datetime.fromtimestamp(start_ts, tz).strftime("%Y-%m-%d %H:%M:%S.%f")
    print("  {} -> {}".format(os.path.basename(blf_path), csv_path))
    print("  {} signals x {:,} ticks of {:g} ms, t0 = {} ({:.1f} s)".format(
        len(order), n_ticks, tick * 1000, stamp, time.time() - t0))
    if len(header) > 16384:
        print("  !! {:,} columns exceeds the Excel limit of 16,384 - use pandas, "
              "or a coarser --tick / a shorter --end".format(len(header)))


def convert_transition(blf_path, csv_path, args, db_lookup):
    """One row per signal, one column per transition instant.

    The time axis is event driven: a column exists for every moment at which
    *any* signal changed value. A cell holds only the value - a signal that
    did not change at that instant repeats its previous one (zero-order hold).
    Cells before a signal's first frame get --fill.
    """
    t0 = time.time()
    tz = datetime.timezone.utc if args.tz == "utc" else None

    changes = {}       # key -> [(t, value_str), ...] at its own transitions
    current = {}       # key -> latest value seen
    order = []
    instants = set()   # union of all transition times
    start_ts = None
    samples = 0

    with can.BLFReader(blf_path) as reader:
        for rel, channel, can_id, name, values in iter_signals(reader, args, db_lookup, tz):
            if rel == "__start__":
                start_ts = channel
                continue
            rel = round(rel, 6)
            for sig, val in values.items():
                key = (channel, can_id, sig)
                samples += 1
                first = key not in changes
                if first:
                    changes[key] = []
                    order.append(key)
                if first or current[key] != val:
                    current[key] = val
                    # A first frame that already reads --fill is not a
                    # transition; recording it would add a column per message
                    # start, all of them zero.
                    if not first or fmt_value(val) != args.fill:
                        changes[key].append((rel, fmt_value(val)))
                        instants.add(rel)

    instants = sorted(instants)

    table = []
    for key in by_message(order, db_lookup):
        events = changes[key]
        row, idx, value = [], 0, args.fill
        for t in instants:
            while idx < len(events) and events[idx][0] <= t:
                value = events[idx][1]
                idx += 1
            row.append(value)
        table.append((key, row))

    # Safety net: a column that repeats the one before it carries no
    # information, e.g. when two formatted values collapse (0.0 vs 0).
    keep, previous = [], None
    for i in range(len(instants)):
        column = tuple(row[i] for _, row in table)
        if column != previous:
            keep.append(i)
            previous = column
    dropped = len(instants) - len(keep)

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=args.delimiter)
        # Skip the baseline when a transition already sits exactly on t = 0,
        # which would otherwise give the table two 0.000000 columns.
        baseline = [TIME_FORMAT.format(0)] if not keep or instants[keep[0]] > 0 else []
        header = list(TABLE_HEADER) + baseline
        header += [TIME_FORMAT.format(instants[i] * MS) for i in keep]
        writer.writerow(header)
        for (_, _, sig), row in table:
            writer.writerow([SIGNAL_PREFIX + sig]
                            + [BASELINE_VALUE] * len(baseline)
                            + [row[i] for i in keep])

    stamp = ""
    if start_ts and start_ts > 1e9:
        stamp = datetime.datetime.fromtimestamp(start_ts, tz).strftime("%Y-%m-%d %H:%M:%S.%f")
    print("  {} -> {}".format(os.path.basename(blf_path), csv_path))
    print("  {} signals x {:,} transition instants ({:,} redundant column(s) "
          "dropped), {:,} samples -> {:,} changes, t0 = {} ({:.1f} s)".format(
              len(order), len(keep), dropped, samples,
              sum(len(c) for c in changes.values()), stamp, time.time() - t0))
    if len(header) > 16384:
        print("  !! {:,} columns exceeds the Excel limit of 16,384 - use pandas, "
              "or narrow the signal set".format(len(header)))


def convert(blf_path, csv_path, args, db_lookup):
    t0 = time.time()
    id_filter = parse_ids(args.ids)
    ch_filter = parse_channels(args.channels)
    long_format = args.format == "signals"
    units = {}
    tz = datetime.timezone.utc if args.tz == "utc" else None

    written = 0
    read = 0
    first_ts = None

    with can.BLFReader(blf_path) as reader, \
            open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=args.delimiter)
        writer.writerow(SIGNAL_HEADER if long_format else RAW_HEADER)

        for msg in reader:
            read += 1
            if first_ts is None:
                first_ts = msg.timestamp

            rel = msg.timestamp - first_ts
            if args.start is not None and rel < args.start:
                continue
            if args.end is not None and rel > args.end:
                break

            channel = (msg.channel or 0) + 1  # python-can stores CANoe channel - 1
            if ch_filter and channel not in ch_filter:
                continue
            if id_filter and msg.arbitration_id not in id_filter:
                continue

            if msg.timestamp > 1e9:  # BLF keeps absolute epoch time
                stamp = datetime.datetime.fromtimestamp(msg.timestamp, tz).strftime(
                    "%Y-%m-%d %H:%M:%S.%f")
            else:
                stamp = "{:.6f}".format(msg.timestamp)
            rel_s = "{:.6f}".format(rel)
            can_id = "0x{:X}".format(msg.arbitration_id)

            name, values = ("", {})
            if db_lookup:
                name, values = decode(db_lookup, msg, channel, args.choices,
                                      args.keep_signal)

            if long_format:
                if not values:
                    continue
                dbmsg = db_get(db_lookup, channel, msg.arbitration_id)
                if dbmsg is not None and dbmsg.name not in units:
                    units[dbmsg.name] = {s.name: (s.unit or "") for s in dbmsg.signals}
                unit_map = units.get(name, {})
                for sig, val in values.items():
                    writer.writerow([stamp, rel_s, channel, can_id, name,
                                     sig, val, unit_map.get(sig, "")])
                    written += 1
            else:
                sig_text = ";".join("{}={}".format(k, v) for k, v in values.items())
                writer.writerow([
                    stamp, rel_s, channel, can_id,
                    int(msg.is_extended_id), "Rx" if msg.is_rx else "Tx",
                    frame_type(msg), msg.dlc, len(msg.data),
                    msg.data.hex(" ").upper(), name, sig_text,
                ])
                written += 1

            if args.limit and written >= args.limit:
                print("  -- row limit {} reached, stopping".format(args.limit))
                break
            if args.progress and read % args.progress == 0:
                print("  {:>12,} frames read / {:>12,} rows written".format(read, written))

    print("  {} -> {}".format(os.path.basename(blf_path), csv_path))
    print("  {:,} frames read, {:,} rows written in {:.1f} s".format(
        read, written, time.time() - t0))


def main():
    ap = argparse.ArgumentParser(
        description="Convert Vector BLF logs to CSV (optionally DBC-decoded).")
    ap.add_argument("input", nargs="+",
                    help="BLF file(s), a folder, or a glob such as Log\\*T06*.blf")
    ap.add_argument("-o", "--output",
                    help="output CSV file (single input) or output folder. "
                         "Default: next to each BLF file.")
    ap.add_argument("--dbc", action="append", default=[], metavar="FILE[@CH]",
                    help="DBC used to decode the payload (repeatable). Append "
                         "@N to bind it to CANoe channel N - required when two "
                         "databases define the same frame IDs, e.g. "
                         "--dbc internal.dbc@1 --dbc exposed.dbc@2")
    ap.add_argument("--format", choices=["raw", "signals", "matrix", "transition"],
                    default="raw",
                    help="raw       = one row per frame (default)\n"
                         "signals   = one row per decoded sample (long format)\n"
                         "matrix    = one row per signal, one column per --tick "
                         "(needs --dbc)\n"
                         "transition= one row per signal, one column per instant at "
                         "which any signal changed (needs --dbc)")
    ap.add_argument("--tick", type=float, default=0.02,
                    help="matrix sampling period in seconds (default 0.02 = 20 ms)")
    ap.add_argument("--fill", default="0",
                    help="cell value before a signal's first frame "
                         "(default 0; pass '' to leave those cells blank)")
    ap.add_argument("--pwm_only", "--pwm-only", dest="pwm_only", metavar="0|1",
                    type=flag, nargs="?", const=True, default=True,
                    help="1 = keep only the {}* LED channel signals, without the "
                         "*{} update bits or anything containing {} (default). "
                         "0 = export every decoded signal".format(
                             PWM_MARKER, UB_SUFFIX, " / ".join(PWM_EXCLUDE)))
    ap.add_argument("--skip-e2e", action="store_true",
                    help="drop the AUTOSAR E2E signals (names ending in Cntr / Chks). "
                         "They change every frame by design and dominate the output.")
    ap.add_argument("--exclude-signals", metavar="REGEX",
                    help="drop signals whose name matches this regex")
    ap.add_argument("--ids", help="keep only these CAN IDs, e.g. 0x1A0,0x2C4")
    ap.add_argument("--channels", help="keep only these CANoe channels, e.g. 1,3")
    ap.add_argument("--start", type=float, help="skip the first N seconds of the log")
    ap.add_argument("--end", type=float, help="stop after N seconds of the log")
    ap.add_argument("--limit", type=int, help="stop after N rows")
    ap.add_argument("--choices", action="store_true",
                    help="write value-table names instead of numbers")
    ap.add_argument("--strict", action="store_true",
                    help="strict DBC parsing (default: tolerant, overlapping signals ok)")
    ap.add_argument("--delimiter", default=",",
                    help='CSV delimiter, use ";" for a German/Chinese Excel locale')
    ap.add_argument("--progress", type=int, default=1000000,
                    help="print progress every N frames (0 = off)")
    ap.add_argument("--tz", choices=["auto", "utc", "local"], default="auto",
                    help="how to render the absolute timestamp. 'auto' picks the "
                         "convention of the installed python-can (see epoch_convention). "
                         "Use this if the printed time is shifted by your UTC offset.")
    args = ap.parse_args()
    args.keep_signal = make_signal_filter(args)
    print("--pwm_only {} -> {}".format(
        int(args.pwm_only),
        "only {}* signals, no *{} / *{}*".format(
            PWM_MARKER, UB_SUFFIX, "*, *".join(PWM_EXCLUDE))
        if args.pwm_only else "all signals"))
    if args.skip_e2e:
        print("dropping E2E signals (*{})".format(", *".join(E2E_SUFFIXES)))
    if args.tz == "auto":
        args.tz = epoch_convention()
        print("python-can {} -> rendering timestamps as {}".format(can.__version__, args.tz))

    files = []
    for item in args.input:
        if os.path.isdir(item):
            files.extend(sorted(glob.glob(os.path.join(item, "*.blf"))))
        elif any(c in item for c in "*?["):
            files.extend(sorted(glob.glob(item)))
        else:
            files.append(item)
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        sys.exit("No BLF file found for: {}".format(" ".join(args.input)))

    if args.format in ("matrix", "transition") and not args.dbc:
        sys.exit("--format {} needs at least one --dbc to decode signals".format(args.format))

    db_lookup = load_databases(args.dbc, args.strict)

    out_dir = None
    out_file = None
    if args.output:
        if len(files) > 1 or os.path.isdir(args.output) or not args.output.lower().endswith(".csv"):
            out_dir = args.output
            os.makedirs(out_dir, exist_ok=True)
        else:
            out_file = args.output

    print("{} file(s) to convert\n".format(len(files)))
    for path in files:
        if out_file:
            target = out_file
        else:
            base = (os.path.splitext(os.path.basename(path))[0]
                    + FORMAT_SUFFIX.get(args.format, "") + ".csv")
            target = os.path.join(out_dir or os.path.dirname(path), base)
        {"matrix": convert_matrix,
         "transition": convert_transition}.get(args.format, convert)(
            path, target, args, db_lookup)
        print("")


if __name__ == "__main__":
    main()
