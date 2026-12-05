"""python -m silentshorts.live [--doctor]"""
import argparse
import logging
import sys

from silentshorts.live import watcher


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m silentshorts.live",
                                description="Clip a live stream from the OBS replay buffer.")
    p.add_argument("--doctor", action="store_true",
                   help="print what live mode sees (OBS, mic, replay folder, disk) and exit")
    args = p.parse_args(argv)
    from dotenv import load_dotenv
    load_dotenv()  # same .env as the API: ENABLED_FEATURES, OBS_PASSWORD, ...
    if args.doctor:
        return watcher.doctor()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return watcher.run()


if __name__ == "__main__":
    sys.exit(main())
