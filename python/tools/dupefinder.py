"""DUPEFINDER - find duplicate files on this Windows PC and move the extra copies into a 'duplicates' folder.
Owner's request 2026-12-01: sort through all files, move duplicates to a folder titled 'duplicates', never interfere
with how the computer runs, never move anything that would crash, harm or change how it runs; as fast as possible.

READ DOCS FIRST: tools/DUPEFINDER.md (plain-language guide, safety rules, how to undo).

COMMANDS (run from the python/ folder; the watcher has jobs for each)
  python tools/dupefinder.py scan    REPORT ONLY. Finds duplicates, moves nothing. Writes the plan to
                                     C:\\Users\\Tag\\dupefinder\\plan.json + plan.csv (outside the git repo, so your file
                                     names never go to GitHub).
  python tools/dupefinder.py move    Carries out the latest plan: each extra copy is RENAMED into
                                     <same drive>:\\duplicates\\<its original folder path>. Nothing is ever deleted.
                                     Every move is recorded in C:\\Users\\Tag\\dupefinder\\moves_<time>.csv.
  python tools/dupefinder.py undo    Moves everything from the latest moves_<time>.csv back where it came from.

HOW IT IS FAST (disk reading is the bottleneck, so the program avoids reading)
  1. Walk folders with os.scandir (Windows gives size + date with the folder listing, no extra disk access).
  2. Only files whose SIZE matches another file can be duplicates; everything else is never opened.
  3. Same-size files: read only the first and last 64 KB and compare those ("partial hash").
  4. Only files still matching are read in full and hashed (BLAKE2b; blake3 if installed).
  5. Each drive gets its own worker threads (8 for SSD/NVMe, 1 for spinning disks, which slow down when made to
     seek between files), and all drives work at the same time.
  6. Hashes are cached (C:\\Users\\Tag\\dupefinder\\hashcache.sqlite, keyed by path + size + modified time), so a second
     scan only reads new or changed files.
  7. Moves are renames on the same drive: instant, no copying, no extra disk space.
  The process runs at below-normal CPU priority so the PC stays responsive.
"""
import csv
import ctypes
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

HOME = os.path.expanduser('~')
WORK = os.path.join(HOME, 'dupefinder')
ROOTS = [HOME, 'D:\\', 'E:\\', 'G:\\', 'H:\\', 'I:\\']        # C: only the user folder; F: is "System Reserved"
MIN_SIZE = 4096                     # smaller files (configs, tiny notes) are often meant to be copies; not worth it
PART = 64 * 1024

# ---- SAFETY: folders never entered (lower case names, any depth) -------------------------------------------------
SKIP_DIRS = {
    '$recycle.bin', 'system volume information', 'recovery', '$windows.~bt', '$windows.~ws', '$sysreset', 'config.msi',
    'msocache', 'windows', 'windows.old', 'program files', 'program files (x86)', 'programdata', 'appdata',
    'windowsapps', 'perflogs', 'boot', 'efi', 'intel', 'amd', 'nvidia', 'drivers',
    'steamapps', 'steamlibrary', 'steam', 'epic games', 'origin games', 'ea games', 'xboxgames', 'gog games',
    'battle.net', 'riot games', 'ubisoft', 'rockstar games',
    '.git', '.svn', '.hg', '.venv', 'venv', 'env', 'node_modules', '__pycache__', 'site-packages', '.idea', '.vscode',
    '.gradle', '.m2', '.cache', '.conda', 'anaconda3', 'miniconda3', '.nuget', '.cargo', '.rustup',
    'onedrivetemp', 'duplicates', 'dupefinder', 'pycharmprojects', 'source', 'repos',
}
SKIP_DIR_SUFFIXES = ('.lrdata', '.photoslibrary', '.app', '.bundle', '.framework')
# A folder holding any of these is an installed PROGRAM or a CODE PROJECT: the whole folder (and below) is left alone.
# (.exe alone is NOT a marker, or every Downloads folder with an installer in it would be skipped; .exe files
# themselves are never moved, see SKIP_EXT.)
PROGRAM_MARKERS = ('.dll', '.sys', '.jar', '.so', '.pyd', '.pak', '.uasset', '.vpk')
PROJECT_MARKERS = {'.git', 'pyproject.toml', 'setup.py', 'package.json', 'cmakelists.txt', 'makefile', 'cargo.toml',
                   'pom.xml', 'build.gradle', '.idea', '.vscode'}
PROJECT_SUFFIXES = ('.sln', '.csproj', '.vcxproj', '.uproject', '.unity')
# Files never moved (programs, shortcuts, settings, app databases, partial downloads)
SKIP_EXT = {'.exe', '.dll', '.sys', '.msi', '.msp', '.bat', '.cmd', '.ps1', '.vbs', '.lnk', '.url', '.ini', '.inf',
            '.lrcat', '.lrcat-wal', '.lrcat-shm', '.lrcat-journal', '.lrprev', '.lock', '.tmp', '.part',
            '.crdownload', '.partial', '.pst', '.ost', '.vhd', '.vhdx', '.vmdk', '.db', '.sqlite', '.ldb', '.log'}
# Windows attributes: hidden, system, reparse point (links), offline, cloud placeholders (OneDrive: reading them
# would download them)
BAD_ATTR = 0x2 | 0x4 | 0x400 | 0x1000 | 0x40000 | 0x400000


def low_priority():
    try:
        k = ctypes.windll.kernel32
        k.SetPriorityClass(k.GetCurrentProcess(), 0x4000)          # BELOW_NORMAL_PRIORITY_CLASS
    except Exception:
        pass


def drive_media():
    """{'C': 'SSD', 'H': 'HDD', ...} from Windows; unknown drives count as HDD (the careful choice)."""
    ps = ("Get-Partition | Where-Object DriveLetter | ForEach-Object { $d = Get-PhysicalDisk | Where-Object "
          "DeviceId -eq $_.DiskNumber; '{0},{1}' -f $_.DriveLetter, $d.MediaType }")
    out = {}
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True, text=True, timeout=60)
        for line in r.stdout.split():
            if ',' in line:
                l, m = line.split(',', 1); out[l.upper()] = 'HDD' if m.strip() == 'HDD' else 'SSD'
    except Exception:
        pass
    return out


def lightroom_protected(catalogs):
    """Photos that a Lightroom catalog points to are NEVER moved (Lightroom finds photos by path; moving one breaks
    the catalog). They can still be the copy that is kept. Returns (set of normalized paths, warnings)."""
    keep, warn = set(), []
    for cat in catalogs:
        try:
            con = sqlite3.connect(f'file:{cat}?mode=ro', uri=True, timeout=5)
            q = ('SELECT r.absolutePath, f.pathFromRoot, fi.baseName, fi.extension FROM AgLibraryFile fi '
                 'JOIN AgLibraryFolder f ON fi.folder = f.id_local JOIN AgLibraryRootFolder r ON f.rootFolder = r.id_local')
            for root, sub, base, ext in con.execute(q):
                keep.add(os.path.normcase(os.path.normpath(f'{root}{sub}{base}.{ext}')))
            con.close()
        except Exception as e:
            warn.append(f'could not read Lightroom catalog {cat}: {e!r}')
    return keep, warn


def walk(root, out, lrcats, skipped):
    """Collect (path, size, mtime, dev, ino) of candidate files under root, obeying every safety rule."""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        names = {e.name.lower() for e in entries}
        if d != root and (names & PROJECT_MARKERS or any(n.endswith(PROJECT_SUFFIXES) for n in names)):
            skipped['code project'] += 1; continue
        if d != root and any(n.endswith(PROGRAM_MARKERS) for n in names):
            skipped['program folder'] += 1; continue
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if getattr(st, 'st_file_attributes', 0) & BAD_ATTR:
                continue
            n = e.name.lower()
            if e.is_dir(follow_symlinks=False):
                if n in SKIP_DIRS or n.endswith(SKIP_DIR_SUFFIXES) or n.startswith('$'):
                    continue
                stack.append(e.path)
            elif e.is_file(follow_symlinks=False):
                if n.endswith('.lrcat'):
                    lrcats.append(e.path)
                if st.st_size < MIN_SIZE or os.path.splitext(n)[1] in SKIP_EXT:
                    continue
                out.append((e.path, st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino))


class Cache:
    def __init__(self):
        os.makedirs(WORK, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(WORK, 'hashcache.sqlite'), check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS h (path TEXT, size INT, mtime INT, kind TEXT, digest TEXT, '
                        'PRIMARY KEY (path, kind))')
        self.lock = threading.Lock()

    def get(self, p, s, m, kind):
        with self.lock:
            r = self.db.execute('SELECT digest FROM h WHERE path=? AND kind=? AND size=? AND mtime=?', (p, kind, s, m)).fetchone()
        return r[0] if r else None

    def put(self, rows):
        with self.lock:
            self.db.executemany('INSERT OR REPLACE INTO h VALUES (?,?,?,?,?)', rows); self.db.commit()


try:
    import blake3 as _b3
    def _hasher(): return _b3.blake3()
except ImportError:
    def _hasher(): return hashlib.blake2b(digest_size=20)


def digest(path, size, kind):
    h = _hasher()
    with open(path, 'rb', buffering=0) as f:
        if kind == 'part':
            h.update(f.read(PART))
            if size > 2 * PART:
                f.seek(-PART, 2); h.update(f.read(PART))
        else:
            buf = bytearray(1 << 20); mv = memoryview(buf)
            while True:
                n = f.readinto(buf)
                if not n:
                    break
                h.update(mv[:n])
    return h.hexdigest()


def hash_round(files, kind, cache, media, stats):
    """files: list of (path, size, mtime, ...). Hash them with per-drive thread pools, all drives at once."""
    by_drive = defaultdict(list)
    for f in files:
        by_drive[os.path.splitdrive(f[0])[0][:1].upper()].append(f)
    res, new = {}, []
    lock = threading.Lock()

    def one(f):
        p, s, m = f[0], f[1], f[2]
        d = cache.get(p, s, m, kind)
        if d is None:
            try:
                d = digest(p, s, kind)
            except OSError:
                return
            with lock:
                new.append((p, s, m, kind, d)); stats[f'{kind} bytes read'] += (min(s, 2 * PART) if kind == 'part' else s)
        with lock:
            res[p] = d

    def drive_job(letter, items):
        workers = 1 if media.get(letter, 'HDD') == 'HDD' else 8
        items.sort(key=lambda x: x[0])                  # folder order = fewer seeks on spinning disks
        with ThreadPoolExecutor(workers) as ex:
            list(ex.map(one, items))

    ts = [threading.Thread(target=drive_job, args=(l, it)) for l, it in by_drive.items()]
    for t in ts: t.start()
    for t in ts: t.join()
    cache.put(new)
    return res


APP_MANAGED = ('\\lightroom cc\\', '.lrlibrary\\', '\\lightroom\\', '\\photos library')


def app_managed(path):
    """Folders an app manages itself (Lightroom CC / Lightroom Classic libraries, Photos libraries): copies there are
    never moved by this tool (moving them can break or confuse the app); they are left for the Lightroom clean-up."""
    p = path.lower()
    return any(x in p for x in APP_MANAGED)


def keeper_rank(path, size_mtime, protected):
    """Which copy to KEEP: protected (Lightroom) first; then not in Downloads/Desktop/temp folders; then the oldest;
    then the shortest path. Everything else in the group is an extra copy."""
    p = path.lower()
    casual = any(x in p for x in ('\\downloads\\', '\\desktop\\', '\\temp\\', '\\tmp\\', 'copy', '(1)', '(2)'))
    prot = os.path.normcase(path) in protected or app_managed(path)
    return (0 if prot else 1, 1 if casual else 0, size_mtime, len(path))


def scan():
    low_priority(); t0 = time.time()
    os.makedirs(WORK, exist_ok=True)
    media = drive_media()
    print('drives:', media or '(type unknown: treated as spinning disks)', flush=True)
    files, lrcats = [], []
    skipped = defaultdict(int)
    parts = defaultdict(list)
    roots = [r for r in ROOTS if os.path.exists(r)]

    def w(r):
        walk(r, parts[r], lrcats, skipped)
    ts = [threading.Thread(target=w, args=(r,)) for r in roots]
    for t in ts: t.start()
    for t in ts: t.join()
    seen = set()
    for r in roots:
        for f in parts[r]:
            if (f[3], f[4]) in seen and f[4]:           # the same file reached twice (hard link): count once
                continue
            seen.add((f[3], f[4])); files.append(f)
    print(f'walk: {len(files):,} candidate files ({sum(f[1] for f in files) / 2**30:,.1f} GB) in {time.time() - t0:.0f} s; '
          f'skipped folders: {dict(skipped)}', flush=True)
    protected, warn = lightroom_protected(lrcats)
    for x in warn: print('WARNING', x, flush=True)
    print(f'Lightroom catalogs: {len(lrcats)}, photos protected: {len(protected):,}', flush=True)

    stats = defaultdict(int); cache = Cache()
    by_size = defaultdict(list)
    for f in files:
        by_size[f[1]].append(f)
    cand = [f for g in by_size.values() if len(g) > 1 for f in g]
    print(f'same-size candidates: {len(cand):,} ({sum(f[1] for f in cand) / 2**30:,.1f} GB)', flush=True)
    ph = hash_round(cand, 'part', cache, media, stats)
    groups = defaultdict(list)
    for f in cand:
        if f[0] in ph:
            groups[(f[1], ph[f[0]])].append(f)
    cand2 = [f for g in groups.values() if len(g) > 1 for f in g]
    print(f'after partial hash: {len(cand2):,} files ({sum(f[1] for f in cand2) / 2**30:,.1f} GB) need a full read; '
          f'{time.time() - t0:.0f} s so far', flush=True)
    fh = hash_round(cand2, 'full', cache, media, stats)
    full = defaultdict(list)
    for f in cand2:
        if f[0] in fh:
            full[(f[1], fh[f[0]])].append(f)
    plan, saved, left_app, left_app_b = [], 0, 0, 0
    for (size, dg), g in full.items():
        if len(g) < 2:
            continue
        g.sort(key=lambda f: keeper_rank(f[0], f[2], protected))
        keep = g[0]
        for f in g[1:]:
            if os.path.normcase(f[0]) in protected or app_managed(f[0]):
                left_app += 1; left_app_b += size
                continue                                 # Lightroom/app uses it: leave it where it is
            plan.append(dict(move=f[0], keep=keep[0], size=size, mtime_ns=f[2], digest=dg)); saved += size
    json.dump(dict(made=time.strftime('%Y-%m-%d %H:%M:%S'), plan=plan), open(os.path.join(WORK, 'plan.json'), 'w'))
    with open(os.path.join(WORK, 'plan.csv'), 'w', newline='', encoding='utf-8') as fh_:
        wr = csv.writer(fh_); wr.writerow(['extra copy (would move)', 'copy that stays', 'size MB'])
        for p in plan:
            wr.writerow([p['move'], p['keep'], round(p['size'] / 2**20, 2)])
    by_top = defaultdict(lambda: [0, 0])
    for p in plan:
        parts_ = p['move'].split(os.sep); top = os.sep.join(parts_[:3]) if len(parts_) > 3 else p['move']
        by_top[top][0] += 1; by_top[top][1] += p['size']
    print(f'\nRESULT: {len(full)} duplicate groups checked; {len(plan):,} extra copies, {saved / 2**30:,.2f} GB would be '
          f'moved to <drive>:\\duplicates. Nothing moved (scan = report only).', flush=True)
    print(f'left alone because Lightroom/an app manages them: {left_app:,} extra copies, {left_app_b / 2**30:,.2f} GB '
          f'(for the Lightroom clean-up)')
    print('bytes read: partial {:.2f} GB, full {:.2f} GB; total time {:.0f} s'.format(
        stats['part bytes read'] / 2**30, stats['full bytes read'] / 2**30, time.time() - t0))
    print('biggest places with extra copies (files, GB):')
    for top, (n, b) in sorted(by_top.items(), key=lambda x: -x[1][1])[:20]:
        print(f'  {n:7,d}  {b / 2**30:8.2f}  {top}')
    print(f'plan: {os.path.join(WORK, "plan.csv")}\nDUPES_SCAN_DONE', flush=True)


def move():
    low_priority()
    plan = json.load(open(os.path.join(WORK, 'plan.json')))
    log = os.path.join(WORK, time.strftime('moves_%Y%m%d_%H%M%S.csv'))
    moved = skipped = 0
    with open(log, 'w', newline='', encoding='utf-8') as fh_:
        wr = csv.writer(fh_); wr.writerow(['from', 'to', 'size'])
        for p in plan['plan']:
            src = p['move']
            try:
                st = os.stat(src)
                if st.st_size != p['size'] or st.st_mtime_ns != p['mtime_ns'] or not os.path.exists(p['keep']):
                    skipped += 1; continue               # changed since the scan, or the kept copy is gone: leave it
                if digest(p['keep'], p['size'], 'part') != digest(src, p['size'], 'part'):
                    skipped += 1; continue
                drive, rest = os.path.splitdrive(src)
                dst = os.path.join(drive + os.sep, 'duplicates', rest.lstrip('\\/'))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                base, ext = os.path.splitext(dst); k = 1
                while os.path.exists(dst):
                    dst = f'{base} ({k}){ext}'; k += 1
                os.rename(src, dst)                        # same drive: a rename, instant, nothing copied or deleted
                wr.writerow([src, dst, p['size']]); moved += 1
            except OSError:
                skipped += 1                               # in use or locked: leave it
    print(f'moved {moved:,} extra copies, left {skipped:,} alone (changed, in use, or kept copy missing). '
          f'Record: {log}\nDUPES_MOVE_DONE', flush=True)


def undo():
    logs = sorted(f for f in os.listdir(WORK) if f.startswith('moves_') and f.endswith('.csv'))
    if not logs:
        print('nothing to undo'); return
    log = os.path.join(WORK, logs[-1]); back = fail = 0
    for row in list(csv.DictReader(open(log, encoding='utf-8'))):
        try:
            if os.path.exists(row['from']):
                fail += 1; continue                       # something new is there now: do not overwrite it
            os.makedirs(os.path.dirname(row['from']), exist_ok=True)
            os.rename(row['to'], row['from']); back += 1
        except OSError:
            fail += 1
    os.rename(log, log + '.undone')
    print(f'undo {logs[-1]}: {back:,} files moved back, {fail:,} could not be (left in duplicates)\nDUPES_UNDO_DONE')


if __name__ == '__main__':
    {'scan': scan, 'move': move, 'undo': undo}.get(sys.argv[1] if len(sys.argv) > 1 else '', lambda: print(__doc__))()
