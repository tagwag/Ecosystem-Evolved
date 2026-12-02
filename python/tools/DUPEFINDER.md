# Dupefinder: finding and moving duplicate files (guide for anyone picking this up)

Program: `python/tools/dupefinder.py` (standard Python 3.12 only; installs nothing). Owner's request, 2026-12-01.

## What it does, in three steps
1. **scan** (report only, moves nothing): lists every file, finds files with identical contents, decides which copy
   stays, and writes the plan to `C:\Users\Tag\dupefinder\plan.csv` (open it in Excel) and `plan.json`.
2. **move** (only after a person has looked at the plan): each extra copy is renamed into
   `<same drive>:\duplicates\<its original folder path>`, e.g. `D:\Photos\a.jpg` -> `D:\duplicates\Photos\a.jpg`.
   Nothing is deleted. Every move is written to `C:\Users\Tag\dupefinder\moves_<date>.csv`.
3. **undo**: moves everything in the latest `moves_*.csv` back. Emptying the duplicates folders is left to the owner.

Run through the watcher (jobs `dupes_scan`, `dupes_move`, `dupes_undo`) or by hand from the `python` folder:
`python tools\dupefinder.py scan`.

## What is searched
`C:\Users\Tag` (your user folder), and the whole of D:, E:, G:, H:, I:. Not the rest of C: (Windows and programs),
not F: (System Reserved).

## Safety rules (why it cannot break the computer)
- **Never entered:** Windows, Program Files, ProgramData, AppData, Recycle Bin, System Volume Information, recovery
  and update folders, game libraries (Steam, Epic, Xbox, ...), driver folders, Python/Node environments, git folders,
  Lightroom preview folders (`*.lrdata`), and anything whose name starts with `$`.
- **Folders left whole:** any folder containing an installed program (a `.dll`, `.sys`, `.jar`, game `.pak`, ...)
  or a code project (`.git`, `package.json`, `pyproject.toml`, `.sln`, ...). Programs and code expect their files in
  place, and duplicates inside them are usually on purpose.
- **Files never moved:** programs and scripts (`.exe .dll .bat .ps1 ...`), shortcuts, settings (`.ini`), databases
  and logs, Lightroom catalogs, partial downloads, virtual disks, Outlook data files; hidden or system files; links
  and junctions; OneDrive "online-only" files (reading them would download them); files under 4 KB.
- **Lightroom:** photos that a Lightroom catalog points to are never moved (Lightroom finds photos by folder path;
  moving one would show it as "missing"). They can be the copy that stays.
- **App-managed libraries:** copies inside `Lightroom CC`, `Lightroom`, `*.lrlibrary` and Photos-library folders are never
  moved (the apps manage those folders themselves); they are counted separately for the Lightroom clean-up.
- **At move time** each file is checked again: if it changed since the scan, is in use, or the copy that stays is
  gone or different, it is left alone.
- Moves stay on the same drive (a rename): instant, no copying, no extra space, no half-written files.
- Runs at below-normal CPU priority so the PC stays responsive.

## Which copy stays
In order: a copy Lightroom uses; a copy NOT in Downloads/Desktop/temp folders or with "copy", "(1)", "(2)" in its
path; the oldest; the shortest path. All other identical copies are extras.

## Why it is fast
Disk reading is the limit, so it reads as little as possible: sizes come free with folder listings; only same-size
files are opened; of those, only the first and last 64 KB are compared; only files that still match are read in
full. Each drive gets its own workers (8 for SSD/NVMe, 1 for spinning disks, which slow down when made to jump
between files) and all drives work at once. Results are cached (`hashcache.sqlite`), so later scans only read new or
changed files. The server does not help: it would have to read these disks over the 1 Gb network (~115 MB/s), which
is slower than the disks themselves, and hashing is not the bottleneck on a 20-thread CPU.

## Privacy
Plans, move records and the cache live in `C:\Users\Tag\dupefinder`, outside the git repo, so file names never go to
GitHub. The watcher log (python/remote/logs, git-ignored) holds only counts and top-level folder names.
