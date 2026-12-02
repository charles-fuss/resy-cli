import asyncio
import os, random
from datetime import date, datetime, timedelta, time as dtime
import time as _time
from typing import Optional
from pydantic import BaseModel, ConfigDict
import collections 
import argparse
import sys
import subprocess

class ResConfig(BaseModel):
    # frozen=True makes instances hashable so they can live in a set
    model_config = ConfigDict(frozen=True)
    name: str
    date: date
    venue: str
    dry_run: bool = False
    # local time reservations drop; main() waits until then before firing (None = fire now)
    release: Optional[dtime] = None


DIR = r"C:\Users\charl\Documents\resy-cli"
CMD = r'.\main.exe book --partySize=2 --reservationDate={date} --reservationTimes={time} --venueId={id}'
ALL_DINNER_TIMES = [
    "19:00:00", "19:30:00",
    "20:00:00", "20:30:00",
    "21:00:00", # 7 - 9
]
# Rate-limit budget (from 11/29-11/30 logs): Resy 429s after ~20-40 /4/find
# requests in a burst, and the window appears to reset on the minute.
# Pace launches instead of bursting: 1 process per `interval` seconds,
# at most `threads` in flight. 3 commands x 5 rounds (-p) = 15 attempts
# ~= 7.5s of coverage from release; job is killed on the first booking.
CONCURRENCY = {
    "threads": 3,
    "commands": 3,
    "interval": 0.5,  # seconds between process launches (Linux launcher enforces)
    "jitter_ms": (10, 100),  # extra random delay per launch, on top of interval
}


# use https://www.reservationfinder.io/alerts/new-york/tatiana for specific times
ALL_VENUES = {
    ResConfig(name="Monkey Bar", date=date.today() + timedelta(days=20), venue="60058", release=dtime(9, 0)),  # 9AM
    ResConfig(name="Debug", date=date.today() + timedelta(days=20), venue="73085", dry_run=True), # https://resy.com/cities/ossining-ny/venues/the-tasty-table?date=2026-12-19&seats=2
    ResConfig(name="Torrisi", date=date.today() + timedelta(days=30), venue="64593", release=dtime(10, 0)),  # 10AM
    ResConfig(name="Corner Store", date=date.today() + timedelta(days=14), venue="64593", release=dtime(10, 0)),  # 10AM
    ResConfig(name="Tatiana", date=date.today() + timedelta(days=27), venue="65452", release=dtime(12, 0)),  # noon
    ResConfig(name='Vesta', date=date.today(), venue='29101') # test config
}
RANDOM_TIMES = True

def preflight():
    # Bring up Mullvad VPN before anything talks to Resy (no-op if already connected)
    vpn = subprocess.run(
        ['mullvad', 'connect', '--wait'],
        capture_output=True,
        text=True,
    )
    if vpn.returncode != 0:
        print(f"Failed to connect Mullvad:\nstdout:{vpn.stdout}\nstderr:{vpn.stderr}\nExiting", file=sys.stderr)
        sys.exit(1)
    status = subprocess.run(['mullvad', 'status'], capture_output=True, text=True)
    print(f"Mullvad: {status.stdout.strip()}")
    for step in ('setup', 'ping'):
        sp = subprocess.run(
            [os.path.join(DIR, 'main.exe'), step],
            cwd=DIR,
            capture_output=True,
            text=True,
        )
        if sp.returncode != 0:
            print(f"Failed at '{step}':\nstdout:{sp.stdout}\nstderr:{sp.stderr}\nExiting", file=sys.stderr)
            return 1
    print("Successfully authenticated")
    return 0

async def run_one( sem: asyncio.Semaphore, cmd:str):
    async with sem:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=DIR,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        return proc.returncode, out.decode(errors="ignore")

def generate_cmds(limit, cfgs):
    all_cmds = []
    for cfg in cfgs:
        if cfg not in [x.name for x in ALL_VENUES]:
            print(f"Named arg {cfg} not found in all venues. Exiting", file=sys.stderr)
            exit(1)
    # prepare all commands
    for _ in range(limit):
        for cfg in [x for x in ALL_VENUES if x.name in cfgs]:
            new_cmd = CMD
            rndm = random.choice(ALL_DINNER_TIMES)
            if cfg.dry_run:
                new_cmd+= ' --dryRun'
            # keep the venue config + time alongside the command so results can be reported
            all_cmds.append((cfg, rndm, new_cmd.format(date=cfg.date, id=cfg.venue, time=rndm)))
    return all_cmds


async def fire(args):
    print(f"Targeting venues {args.venues}")
    sem = asyncio.Semaphore(CONCURRENCY['threads'])
    cfgs = args.venues
    all_cmds = generate_cmds(limit=CONCURRENCY["commands"], cfgs=cfgs)
    tasks = [asyncio.create_task(run_one(sem, cmd)) for _, _, cmd in all_cmds]
    results = await asyncio.gather(*tasks)
    failures = 0
    for i, ((cfg, time, _), (rc, out)) in enumerate(zip(all_cmds, results), start=1):
        desc = f"{cfg.name} (venue {cfg.venue}) on {cfg.date:%a %b %d, %Y} at {time[:5]} for 2"
        if cfg.dry_run:
            desc += " [DRY RUN]"
        if rc != 0:
            failures += 1
            print(f"({i}/{len(results)}) failed, code {rc}: {desc}")
        else:
            print(f"SUCCESSFULLY BOOKED: {desc}\n{out.strip()}")
    print(f'recorded {failures}/{len(results)} failures')


def wait_for_release(venue_names):
    """Sleep until the earliest release time among the targeted venues (no-op if none/past)."""
    releases = [v.release for v in ALL_VENUES if v.name in venue_names and v.release]
    if not releases:
        return
    target = datetime.combine(date.today(), min(releases))
    wait = (target - datetime.now()).total_seconds()
    if wait > 0:
        print(f"Waiting {wait:.1f}s for release at {target:%H:%M:%S}", flush=True)
        _time.sleep(wait)
    print(f"[{datetime.now():%H:%M:%S.%f}] release time reached, firing", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(  
        '-v', '--venues', nargs = '+', required=True, type=str,  
        help='comma delimited list of restaurants to target')  
    parser.add_argument(  
        '-p', '--prod', action="store_true", 
        help='boolean, whether to loop repeatedly')  
    args = parser.parse_args()
    if len(args.venues) == 0:
        print("give a venue using -v")
        sys.exit(1)
    wait_for_release(args.venues)
    if args.prod:
        for _ in range(5):
            asyncio.run(fire(args))
    else:
        asyncio.run(fire(args))

if __name__ == "__main__":
    # Remember to recompile with go once token is refreshed
    if preflight() != 0:
        sys.exit(1)
    main()

