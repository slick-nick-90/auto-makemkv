import csv
import json
import os
import sys
import asyncio
from dataclasses import dataclass
from configparser import ConfigParser
from argparse import ArgumentParser
from pathlib import Path
from time import sleep
from contextlib import chdir
from logging import INFO, getLogger, StreamHandler
from tqdm import tqdm

# Third-party MakeMKV ABI bindings
from makemkv import MakeMKV
from mmkv_abi.drive_info.drive_state import DriveState
from mmkv_abi.mmkv import MakeMKV as AsyncMakeMKV
from mmkv_abi.app_string import AppString
import __init__

delims = {
    ".tsv": "\t",
    ".csv": ",",
}

extra_end = [
    "-behindthescenes",
    "-deleted",
    "-featurette",
    "-interview",
    "-scene",
    "-short",
    "-trailer",
    "-other",
]

disc_types = {
    "DVD": 0,
    "BD": 1,
}


def setup_logger(log_level):
    logger = getLogger(__name__)
    logger.setLevel(log_level)
    handler = StreamHandler(sys.stdout)
    handler.setLevel(log_level)
    logger.addHandler(handler)
    return logger


async def wait_for_disc_inserted(makemkv):
    while True:
        drives = [
            v for v in makemkv.drives.values() if v.drive_state is DriveState.Inserted
        ]
        if len(drives) > 0:
            drive = drives[0]
            await makemkv.open_cd_disk(drive.drive_id)
            break
        await makemkv.idle()
        await asyncio.sleep(0.25)


async def wait_for_titles_populated(makemkv):
    while makemkv.titles is None:
        await makemkv.idle()
        await asyncio.sleep(0.25)


@dataclass
class Track_Info:
    title: str
    length: str
    s: int
    idx: int
    defined_idx: bool
    source_file: str  # FIXED: Added field to track unique .m2ts/.mpls files


# Initialize parser arguments safely
parser = ArgumentParser()
for parser_arg in getattr(__init__, "parser_args", []):
    parser.add_argument(*parser_arg["args"], **parser_arg["kwargs"])


def clean_name(name):
    return name.replace("Â", "")


def convert_sec(duration):
    try:
        secs = sum(int(x) * 60**i for i, x in enumerate(reversed(duration.split(":"))))
    except Exception:
        raise Exception(f"Cannot convert '{duration}' to seconds")
    return secs


def parse_makemkv(input_file, disc):
    with open(input_file) as f:
        content = f.read().replace("\n\r", "\n")
    makemkv = AsyncMakeMKV(setup_logger(INFO))
    disc_info = makemkv._parse_makemkv_log(content.split("\n"))
    return disc_info


async def get_disc_info(extras_base, ProgressParser, args):
    makemkv = None
    makemkv_log = extras_base + ".log"
    makemkv_jsn = extras_base + ".json"
    makemkv_ini = extras_base + ".ini"

    if os.path.isfile(makemkv_log) and not args.scan:
        print(f"{makemkv_log} already exists")
        disc_info = parse_makemkv(makemkv_log, args.disc)
        with open(makemkv_jsn, "w") as f:
            json.dump(disc_info, f, indent=2, sort_keys=True)
    elif os.path.isfile(makemkv_jsn):
        with open(makemkv_jsn) as f:
            disc_info = json.load(f)
        if os.path.exists(makemkv_ini):
            config = ConfigParser()
            config.read(makemkv_ini)
            args.minlength = int(config["MAKEMKV"]["minlength"])
            print(f"Overriding param using {makemkv_ini}")
            print(f" minlength = {args.minlength}")
    else:
        makemkv = await init_mmkv(".")
        disc_info = await makemkv.titles.get_json_info()
        with open(makemkv_jsn, "w") as f:
            json.dump(disc_info, f, indent=2, sort_keys=True)

        if args.minlength != 40:
            config = ConfigParser()
            config.add_section("MAKEMKV")
            config.set("MAKEMKV", "minlength", str(args.minlength))
            with open(makemkv_ini, "w") as f:
                config.write(f)

    return disc_info, makemkv


async def init_mmkv(outDir):
    makemkv = AsyncMakeMKV(setup_logger(INFO))
    await makemkv.init()
    await makemkv.set_output_folder(outDir)
    await makemkv.update_avalible_drives()
    print("Waiting for disc...")
    await wait_for_disc_inserted(makemkv)
    print("Waiting for titles...")
    await wait_for_titles_populated(makemkv)
    return makemkv


async def main(argv=sys.argv[1:]):
    args = parser.parse_args(argv)
    delimiter = delims[Path(args.extras).suffix]

    if args.progress_bar:
        from makemkv.progress import ProgressParser
    else:
        ProgressParser = None

    outDir = (
        args.output if args.output else os.path.dirname(os.path.abspath(args.extras))
    )
    if not os.path.exists(outDir):
        os.makedirs(outDir)

    t_infos = []
    extra_warn = []
    length_warn = []

    with open(args.extras) as f:
        c_infos = csv.reader(f, delimiter=delimiter)
        for i in c_infos:
            if not i or i[0] == "title":
                continue

            t_idx = 0
            defined_idx = False
            source_file_target = ""

            # FIXED: Smart column parsing to handle title, duration, and source file mappings
            if len(i) == 3:
                val = i[2].strip().lower()
                if val.endswith(".m2ts") or val.endswith(".mpls"):
                    source_file_target = val
                else:
                    t_idx = int(i[2]) - 1
                    defined_idx = True
            elif len(i) not in [2, 3]:
                raise Exception(f"Missing track info at:\n {i}")

            if args.extra_warn and not any(i[0].endswith(s) for s in extra_end):
                extra_warn.append(i[0])

            tmp = convert_sec(i[1])
            t_infos.append(
                Track_Info(i[0], i[1], tmp, t_idx, defined_idx, source_file_target)
            )

    if extra_warn:
        print("The following tracks are missing Plex extra endings:")
        print("\n".join(extra_warn), "\n")
        print()
        for i in range(10, 0, -1):
            print(f"continuing in {i} seconds")
            sleep(1)

    with chdir(outDir):
        extras_base = os.path.basename(os.path.splitext(args.extras)[0])
        disc_info, makemkv = await get_disc_info(extras_base, ProgressParser, args)

        no_segmap = []
        to_be_ripped = {}

        for t_info in t_infos:
            title = t_info.title.replace(":", "-").replace('"', "").replace("?", "")
            titlePlusExt = title + ".mkv"

            match_track = []
            match_output_file = []
            match_segmap = []

            for d_track, d in enumerate(disc_info.get("titles", [])):
                ds = convert_sec(d["length"])
                mkv_source_file = d.get("source_filename", "").lower().strip()

                # FIXED: Strict double-verification matching logic
                duration_matches = ds == t_info.s
                source_matches = (
                    t_info.source_file == "" or mkv_source_file == t_info.source_file
                )

                if duration_matches and source_matches:
                    match_segmap.append(d.get("source_filename", "Track Match"))
                    match_track.append(d_track)
                    match_output_file.append(d["file_output"])

            if (
                not t_info.defined_idx
                and len(match_track) > 1
                and t_info.source_file == ""
            ):
                print(
                    f"Warning: More than one track has length of {t_info.length} on disk"
                )
                length_warn.append(f" - {title},{t_info.length}")

            if not os.path.exists(titlePlusExt):
                if t_info.idx >= len(match_track):
                    print(f"{title} no track match found.")
                    no_segmap.append(f" - {title},{t_info.length}")
                else:
                    track = match_track[t_info.idx]
                    output_file = match_output_file[t_info.idx]
                    segmap = match_segmap[t_info.idx]

                    opts = {
                        "title": track,
                        "output_dir": ".",
                        "minlength": args.minlength,
                    }
                    to_be_ripped[title] = {
                        "mkv_in": [args.progress_bar, ProgressParser, args.disc, opts],
                        "titlePlusExt": titlePlusExt,
                        "segmap": segmap,
                        "output_file": output_file,
                        "track_index": track,
                    }
            else:
                print(f"Skipping {titlePlusExt}, already exists")

        num_to_be_processed = len(to_be_ripped.keys())
        print(f"{num_to_be_processed} tracks to be processed")

        if num_to_be_processed > 0:
            if not makemkv:
                makemkv = await init_mmkv(".")

            target_tracks = {info["track_index"] for info in to_be_ripped.values()}

            for i, t in enumerate(makemkv.titles):
                await t.set_enabled(i in target_tracks)

            print("\nStarting batch rip processing...")
            await makemkv.save_all_selected_to_mkv()

            # FIXED: Proper tqdm handling to prevent terminal-spamming loops
            with tqdm(total=65536) as pbar:
                last_progress = 0
                while makemkv.job_mode:
                    current_progress = makemkv.total_bar
                    if current_progress < last_progress:
                        pbar.reset()
                        pbar.update(current_progress)
                    else:
                        pbar.update(current_progress - last_progress)
                    last_progress = current_progress

                    if (
                        hasattr(makemkv, "current_info")
                        and len(makemkv.current_info) > 4
                    ):
                        pbar.set_description(makemkv.current_info[4])
                        pbar.set_postfix_str(makemkv.current_info[3])

                    await makemkv.idle()
                    await asyncio.sleep(0.25)

            print("\nRenaming raw files to custom extras filenames...")
            for title, info in to_be_ripped.items():
                raw_output_path = clean_name(info["output_file"])
                target_output_path = info["titlePlusExt"]

                if os.path.exists(raw_output_path):
                    print(f"Renaming: {raw_output_path} -> {target_output_path}")
                    os.rename(raw_output_path, target_output_path)
                else:
                    print(
                        f"Error: Expected file {raw_output_path} not found for renaming."
                    )

        if no_segmap:
            print("\nThe following tracks were not matched (check the lengths):")
            print("\n".join(no_segmap))
        if length_warn:
            print("\nThe following tracks had multiple structural matches:")
            print("\n".join(length_warn))

    # Add this right at the bottom of main() to let the Win32 pipes close gracefully:
    await asyncio.sleep(0.25)


if __name__ == "__main__":
    asyncio.run(main())
