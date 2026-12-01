"""
c1 (front subcam) visual review tool  -  stdlib only, no installs.

  python c1_review.py [DATA_ROOT] [--main MAIN_DIR] [--out OUT_DIR] [--window 5] [--port 8765]

DATA_ROOT  e.g. E:\\raw-data\\20261114  (contains subcam/ georeference/ [maincam/])
MAIN_DIR   default E:\\ADS\\main\\2026_11_14 (derived from DATA_ROOT name);
           ADS layout  HHMM00\\HHMMSS.mmm_*.jpg (+ HHMM00\\sensor\\HHMMSS.mmm.dat)
           RADS layout DATA_ROOT\\maincam\\HHMMSS_mmm.jpg  - both are read and merged by time,
           so a day shot partly with ADS and partly with RADS works. MAIN_DIR is optional
           when DATA_ROOT\\maincam exists.
OUT_DIR    default DATA_ROOT\\GT_main_c1  ->  one folder per marked c1 frame,
           holding the nearest main frame +/- WINDOW frames (+ their sensor .dat)
LABELS     OUT\\labels\\labels_<labeler>.json  - class boxes drawn on Main (road surface
           defects) and sub (same road defect classes); one file per labeler so several people can share
           the same output folder. [라벨 내보내기] writes YOLO datasets to OUT\\labels_export.
           Classes are edited in classes.json next to this script.

Source folders (subcam, georeference, maincam, MAIN_DIR) are ONLY read. Every write/delete
goes through _safe(), which refuses any path outside the output folders.
"""
import argparse, base64, bisect, csv, hashlib, hmac, json, math, os, queue, re, secrets, shutil, sys, threading, time, unicodedata, webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

NAME_RE = re.compile(r'^(\d{2})(\d{2})(\d{2})[_.](\d{3})')
MAX_MATCH_MS = 200  # main-cam frame farther than this from the c1 frame -> no match
DEFAULT_OUT_BASE = r'F:\인도네시아 데이터'
DAY = 86_400_000
READ_THREADS = 16      # parallel small-file reads (USB disk)
GPS_STEP_MS = 900      # read ~1 gps sample per second, interpolate the rest
GPS_MAX_GAP_MS = 5000  # no position if gps samples are farther apart than this
OFFSET_EVERY = 500     # sample the system->GNSS clock offset every N c1 frames
PICK_SEARCH_MS = 15000 # look at most this far (time) for the next spaced main frame
SUB_BEFORE = 1         # sub (c1) frames also saved before / after the reviewed one,
SUB_AFTER = 1          # spaced like the main frames (STEP_M metres)
MAIN_EXT = ('.jpg', '.jpeg', '.png')  # Main camera image types
DEFAULT_KEY = '123'   # used only when there is no password file (below) and no --key
KEY_FILE = Path.home() / '.c1_review' / 'password.txt'   # password for other PCs - kept out of the tool folder


def default_key():
    """Password for browsers on other PCs: C1_REVIEW_KEY env, else ~/.c1_review/password.txt, else DEFAULT_KEY."""
    if os.environ.get('C1_REVIEW_KEY') is not None:
        return os.environ['C1_REVIEW_KEY']
    try:
        k = KEY_FILE.read_text(encoding='utf-8').strip()
        if k:
            return k
    except OSError:
        pass
    return DEFAULT_KEY

# Label classes. Edit classes.json (created next to this script on first run) to change them.
# 'id' is what is stored in the label files - keep it once labeling has started; names/colours may change.
_ROAD = [  # road surface defects (1차 라벨링 10 classes, FHWA LTPP)
    {'id': 'pothole', 'ko': '포트홀', 'en': 'Pothole', 'color': '#ff4081'},
    {'id': 'longitudinal_crack', 'ko': '종방향 균열', 'en': 'Longitudinal crack', 'color': '#ff5252'},
    {'id': 'transverse_crack', 'ko': '횡방향 균열', 'en': 'Transverse crack', 'color': '#ffab40'},
    {'id': 'block_crack', 'ko': '블록 균열', 'en': 'Block crack', 'color': '#b2ff59'},
    {'id': 'alligator_crack', 'ko': '거북등 균열', 'en': 'Alligator crack', 'color': '#ffd740'},
    {'id': 'joint_crack', 'ko': '이음부 균열', 'en': 'Joint crack', 'color': '#40c4ff'},
    {'id': 'other_crack', 'ko': '기타 균열', 'en': 'Other crack', 'color': '#b388ff'},
    {'id': 'water_ponding', 'ko': '물고임', 'en': 'Water ponding', 'color': '#18ffff'},
    {'id': 'rutting', 'ko': '러팅', 'en': 'Rutting', 'color': '#e040fb'},
    {'id': 'patching', 'ko': '패칭', 'en': 'Patching', 'color': '#ffffff'},
]
DEFAULT_CLASSES = {'main': _ROAD, 'sub': _ROAD}


def stamp_ms(name):
    m = NAME_RE.match(name)
    if not m:
        return None
    h, mi, s, ms = map(int, m.groups())
    return ((h * 60 + mi) * 60 + s) * 1000 + ms


_MAIN_PATS = [
    # 20261122_091623_123 / 20261122-091623.123 / 20261122091623123 (date + time + ms)
    re.compile(r'(?<!\d)20\d{6}[_\-T ]?(\d{2})(\d{2})(\d{2})[_.\-]?(\d{3})(?!\d)'),
    # ... 091623_123 / 091623.123 / 091623-123 anywhere in the name
    re.compile(r'(?<!\d)(\d{2})(\d{2})(\d{2})[_.\-](\d{3})(?!\d)'),
    # 09-16-23.123 / 09_16_23_123
    re.compile(r'(?<!\d)(\d{2})[\-_:](\d{2})[\-_:](\d{2})[_.\-](\d{3})(?!\d)'),
    # 20261122_091623 (no ms)
    re.compile(r'(?<!\d)20\d{6}[_\-T ]?(\d{2})(\d{2})(\d{2})(?!\d)()'),
    # 091623 (no ms)
    re.compile(r'(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)()'),
]


def main_stamp_ms(name):
    """Time of day (ms) from a Main camera file name. Accepts the ADS / RADS forms
    (HHMMSS.mmm_*.jpg, HHMMSS_mmm.jpg) and common variants with a date prefix or without ms."""
    t = stamp_ms(name)
    if t is not None:
        return t
    stem = name.rsplit('.', 1)[0] if name.lower().endswith(MAIN_EXT) else name
    for rx in _MAIN_PATS:
        for m in rx.finditer(stem):
            h, mi, se = int(m.group(1)), int(m.group(2)), int(m.group(3))
            ms = int(m.group(4) or 0)
            if h < 24 and mi < 60 and se < 60:
                return ((h * 60 + mi) * 60 + se) * 1000 + ms
    # 13-digit epoch milliseconds (local time)
    m = re.search(r'(?<!\d)(1\d{12})(?!\d)', stem)
    if m:
        v = int(m.group(1))
        lt = time.localtime(v / 1000)
        return ((lt.tm_hour * 60 + lt.tm_min) * 60 + lt.tm_sec) * 1000 + v % 1000
    return None


def _first_images(path, n=5):
    """First n image names directly in path (stops early - fast even on folders with 20k files)."""
    out = []
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.name.lower().endswith(MAIN_EXT) and e.is_file():
                    out.append(e.name)
                    if len(out) >= n:
                        break
    except OSError:
        pass
    return out


def _subdirs(path):
    try:
        with os.scandir(path) as it:
            return sorted((e for e in it if e.is_dir()), key=lambda e: e.name)
    except OSError:
        return []


def scan_main_source(path, depth=0):
    """Work out what kind of Main folder this is.
    Returns {'kind': 'ADS'|'RADS'|None, 'dirs': [image folder paths], 'example': file name,
             'bad_example': file name whose time could not be read, 'msg': short description}.
    ADS  : folder with HHMM00 minute folders (E:\\ADS\\main\\2026_11_15)
    RADS : folder with the images directly (E:\\20261122\\maincam), or a date folder that has maincam\\
    other: any folder whose sub folders (up to 2 levels) hold time-stamped images"""
    P = Path(path) if path else None
    res = {'kind': None, 'dirs': [], 'example': '', 'bad_example': '', 'msg': ''}
    if not P or not P.is_dir():
        res['msg'] = '폴더를 찾을 수 없습니다'
        return res
    subs = _subdirs(P)
    mins = [e for e in subs if re.fullmatch(r'\d{6}', e.name)]
    for e in mins[:20]:
        imgs = _first_images(e.path)
        if imgs:
            ok = [n for n in imgs if main_stamp_ms(n) is not None]
            if ok:
                res.update(kind='ADS', dirs=[m.path for m in mins], example=ok[0],
                           msg=f'ADS 분 단위 폴더 {len(mins)}개 (예: {e.name}\\{ok[0]})')
                return res
            res['bad_example'] = imgs[0]
    imgs = _first_images(P)
    if imgs:
        ok = [n for n in imgs if main_stamp_ms(n) is not None]
        if ok:
            res.update(kind='RADS', dirs=[str(P)], example=ok[0], msg=f'이미지 폴더 (예: {ok[0]})')
            return res
        res['bad_example'] = res['bad_example'] or imgs[0]
    for name in ('maincam', 'MainCam', 'main', 'Main'):
        q = P / name
        if q.is_dir() and depth < 3:
            r = scan_main_source(q, depth + 1)
            if r['kind']:
                r['msg'] = f'{name} 폴더 안의 ' + r['msg']
                return r
            res['bad_example'] = res['bad_example'] or r['bad_example']
    if depth < 2:  # look one / two levels down for folders holding time-stamped images
        found = []
        for e in subs[:200]:
            if e.name.lower() in ('subcam', 'stereo', 'gps', 'georeference', 'sensor'):
                continue
            r = scan_main_source(e.path, depth + 1)
            if r['kind']:
                found.append(r)
            elif r['bad_example']:
                res['bad_example'] = res['bad_example'] or r['bad_example']
        if found:
            dirs = [d for r in found for d in r['dirs']]
            kind = 'ADS' if all(r['kind'] == 'ADS' for r in found) else 'RADS'
            res.update(kind=kind, dirs=dirs, example=found[0]['example'],
                       msg=f'하위 이미지 폴더 {len(dirs)}개 (예: {found[0]["example"]})')
            return res
    if res['bad_example']:
        res['msg'] = f'사진은 있지만 파일 이름에서 시간을 읽지 못했습니다 (예: {res["bad_example"]}) - 이 파일명을 담당자에게 알려주세요'
    else:
        res['msg'] = 'Main 사진(jpg/png)을 찾지 못했습니다'
    return res


def collect_main_sources(data, mains):
    """All usable Main image folders from the ② fields + ①\\maincam, de-duplicated.
    Returns (dirs [(dir path, kind)], per-field scan results)."""
    scans, dirs, seen = [], [], set()
    cands = [m for m in mains] + [str(Path(data) / 'maincam') if data else '']
    for i, m in enumerate(cands):
        m = (m or '').strip()
        if not m:
            scans.append(None)
            continue
        if i == len(cands) - 1 and not Path(m).is_dir():
            scans.append(None)
            continue
        r = scan_main_source(m)
        scans.append(r)
        for d in r['dirs']:
            try:
                key = str(Path(d).resolve())
            except OSError:
                key = str(Path(d))
            if key.lower() not in seen:
                seen.add(key.lower())
                dirs.append((key, r['kind']))
    return dirs, scans


class JsonSource:
    """A folder of small json files (georeference/, gps/) that may also come packed as one
    uncompressed zip next to it (georeference.zip, gps.zip - much faster to copy to a USB disk).
    The zip is preferred when present (it is only renamed into place once complete)."""

    def __init__(self, root: Path, name: str):
        import zipfile
        self.dir = root / name
        self.zip_path = root / (name + '.zip')
        self.zf, self.members = None, None
        if self.zip_path.is_file():
            try:
                self.zf = zipfile.ZipFile(self.zip_path)
                self.members = {}
                for zi in self.zf.infolist():
                    if not zi.is_dir():
                        self.members[zi.filename.replace('\\', '/').rsplit('/', 1)[-1]] = zi
            except Exception as e:
                log(f'{name}.zip 을 읽지 못했습니다 ({e}) - 폴더를 사용합니다')
                self.zf, self.members = None, None
        self.ok = self.zf is not None or self.dir.is_dir()
        self.kind = 'zip' if self.zf is not None else ('folder' if self.dir.is_dir() else None)

    def names(self):
        if self.zf is not None:
            return list(self.members)
        try:
            return [e.name for e in os.scandir(self.dir)]
        except OSError:
            return []

    def read_json(self, name):
        if self.zf is not None:
            zi = self.members.get(name)
            if zi is None:
                raise FileNotFoundError(name)
            with self.zf.open(zi) as fh:  # ZipFile serialises reads internally - thread safe
                return json.loads(fh.read().decode('utf-8'))
        with open(self.dir / name, encoding='utf-8') as fh:
            return json.load(fh)


def has_json_source(root, name):
    return (Path(root) / name).is_dir() or (Path(root) / (name + '.zip')).is_file()


LOG = []  # progress lines, shown on the setup screen while a dataset loads


_TL = threading.local()  # .log = list of the date folder being loaded in this thread (library mode)


def log(*a):
    msg = ' '.join(str(x) for x in a)
    tag = getattr(_TL, 'tag', '')
    print(f'[{tag}] {msg}' if tag else msg, flush=True)
    lst = getattr(_TL, 'log', None)
    lst = LOG if lst is None else lst
    lst.append(msg)
    del lst[:-200]


SETTINGS = Path.home() / '.c1_review' / 'settings.json'


def load_settings():
    try:
        with open(SETTINGS, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_settings(d):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    with open(SETTINGS, 'w', encoding='utf-8') as fh:
        json.dump(d, fh, ensure_ascii=False, indent=1)


def haversine(a, b):
    r = 6371000.0
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def safe_name(s):
    """Labeler name -> file-name-safe text (Korean letters are kept). Always NFC: macOS lists Korean
    file names decomposed (NFD), which would otherwise look like a different person."""
    s = unicodedata.normalize('NFC', s or '')
    return re.sub(r'[^\w.-]+', '_', s.strip()).strip('._')[:40]


def load_classes():
    """classes.json next to this script (written with the defaults the first time)."""
    p = TOOL_DIR / 'classes.json'
    try:
        with open(p, encoding='utf-8') as fh:
            d = json.load(fh)
        out = {}
        for cam in ('main', 'sub'):
            lst = [c for c in d.get(cam) or [] if isinstance(c, dict) and c.get('id')]
            for c in lst:
                c.setdefault('ko', c['id'])
                c.setdefault('en', c['id'])
                c.setdefault('color', '#ffeb3b')
            out[cam] = lst[:10] or DEFAULT_CLASSES[cam]  # number keys 1-9, then '1','0' typed quickly = 10
        return out
    except FileNotFoundError:
        try:
            with open(p, 'w', encoding='utf-8') as fh:
                json.dump(DEFAULT_CLASSES, fh, ensure_ascii=False, indent=1)
        except OSError:
            pass
    except Exception as e:
        log(f'classes.json 을 읽지 못해 기본 클래스를 씁니다: {e}')
    return DEFAULT_CLASSES


class Store:
    def __init__(self, root: Path, main, out: Path, special: Path, before: int = 0, after: int = 9,
                 step_m: float = 2.0, step_ms: int = 200, labels: Path = None, export: Path = None,
                 labeler: str = ''):
        self.step_m, self.step_ms = step_m, step_ms
        self.before, self.after = before, after
        window = max(before, after)
        self.root = root.resolve()
        self.sub = self.root / 'subcam'
        self.geo = self.root / 'georeference'
        self.geo_src = JsonSource(self.root, 'georeference')
        self.gps_src = JsonSource(self.root, 'gps')
        for nm, src in (('georeference', self.geo_src), ('gps', self.gps_src)):
            if src.kind == 'zip':
                log(f'{nm}: {nm}.zip 사용 ({len(src.members)}개 파일)')
        # main: list of (image folder, 'ADS'|'RADS') from collect_main_sources (or a single folder path)
        if isinstance(main, (str, Path)) or main is None:
            main, _ = collect_main_sources(str(self.root), [str(main) if main else ''])
        self.main_dirs = [(str(Path(d)), k) for d, k in main]
        self.main_kind = {d: k for d, k in self.main_dirs}
        self.main = None   # kept for old code paths
        self.out = out.resolve()
        # crack GT (Space) and unusual defects (Q) are collected in separate folders, one set per sub camera:
        # c1 -> GT_main_c1 / special_defects (original names, kept), c2 -> GT_main_c2 / special_defects_c2
        special = special.resolve()
        self.roots = {'crack': self.out, 'special': special,
                      'crack_c2': self.out.parent / 'GT_main_c2', 'special_c2': special.parent / (special.name + '_c2')}
        self.labels_dir = (labels or self.out.parent / 'labels').resolve()
        self.export_dir = (export or self.out.parent / 'labels_export').resolve()
        self.window = window
        for o in list(self.roots.values()) + [self.labels_dir, self.export_dir]:
            for d in [self.sub, self.geo] + [Path(x) for x, _ in self.main_dirs]:
                if d is None:
                    continue
                d = d.resolve()
                if o == d or d in o.parents or o in d.parents:
                    raise ValueError(f'output folder {o} must not overlap a source folder: {d}')
        if not self.sub.is_dir():
            raise ValueError(f'subcam/ not found under {self.root}')
        if not self.main_dirs:
            raise ValueError('Main 사진 폴더를 찾지 못했습니다 (② 폴더 또는 ①\\maincam)')
        self.out.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.frames = self._build_index()
        self._match_main()
        self._match_stereo()
        self.by_name = {f['n']: f for f in self.frames}
        self.idx_by_name = {f['n']: i for i, f in enumerate(self.frames)}
        self._sub_td = None
        self.marks = {}
        for cat, r in self.roots.items():
            try:
                with open(r / 'marks.json', encoding='utf-8') as fh:
                    self.marks[cat] = json.load(fh)
            except Exception:
                self.marks[cat] = {}
        self.state = self._load_json('review_state.json', {})
        self.labeler = safe_name(labeler) or 'unknown'
        self._load_labels()
        # auto GT save: drawing a box saves the frame like Space (one worker, so copies never run twice at once)
        self._gt_q = queue.Queue()
        threading.Thread(target=self._gt_worker, daemon=True).start()
        todo = set()
        for imgs in self.all_labels.values():
            for k, v in imgs.items():
                if v.get('boxes') and v.get('c1') in self.by_name:
                    todo.add((v['c1'], 'crack_c2' if k.startswith('sub/') and k.endswith('_c2.jpg') else 'crack'))
        for t in sorted(todo):
            if t[0] not in self.marks[t[1]]:
                self._gt_q.put(t)

    def _main_dir(self, key):
        return Path(key)

    def sub_c1_name(self, name):
        """c1 frame name for a sub image name: the c1 name itself, or the c1 twin of a c2 image
        (HHMMSS_mmm_c2.jpg -> HHMMSS_mmm_c1.jpg). None when it is not a frame of this dataset."""
        if not isinstance(name, str):
            return None
        if name in self.by_name:
            return name
        if name.endswith('_c2.jpg'):
            c1 = name[:-len('_c2.jpg')] + '_c1.jpg'
            if c1 in self.by_name:
                return c1
        return None

    def is_rads(self, key):
        return self.main_kind.get(key) != 'ADS'

    def _match_main(self):
        # Main images from ADS (MAIN_DIR\HHMM00\*.jpg) and RADS (DATA_ROOT\maincam\*.jpg), merged by time.
        # Listings are cached per folder, keyed by the folder's modification time
        # (changes whenever files are added/removed in it)
        t0 = time.time()
        croot = 'v2|' + '|'.join(d for d, _ in self.main_dirs)
        cache = self._load_json('_main_cache.json', {})
        if cache.get('root') != croot:
            cache = {'root': croot, 'dirs': {}}
        dirs, new_dirs, rescanned = cache['dirs'], {}, 0
        folders = [(d, d) for d, _ in self.main_dirs]
        items, seen_names = [], set()
        for key, fpath in folders:
            mtime = os.stat(fpath).st_mtime_ns
            ent = dirs.get(key)
            if ent and ent[0] == mtime:
                names = ent[1]
            else:
                if rescanned == 0:
                    log('main: listing Main camera folders (first run only)...')
                names = [e.name for e in os.scandir(fpath) if e.name.lower().endswith(MAIN_EXT)]
                rescanned += 1
            new_dirs[key] = [mtime, names]
            for nm in names:
                t = main_stamp_ms(nm)
                if t is not None and nm not in seen_names:  # same file in two folders -> once
                    seen_names.add(nm)
                    items.append((t, key, nm))
        if rescanned or len(new_dirs) != len(dirs):
            self._write_json('_main_cache.json', {'root': croot, 'dirs': new_dirs})
        n_rads = sum(1 for x in items if self.is_rads(x[1]))
        log(f'main: {len(new_dirs)} folders ({rescanned} listed, rest cached) {time.time()-t0:.1f}s'
            f' - ADS {len(items) - n_rads}, RADS {n_rads} images')
        items.sort()
        self.main_items = items  # (t_ms, folder key = image folder path, filename)
        self.main_k_by_name = {x[2]: k for k, x in enumerate(items)}
        mt = [x[0] for x in items]
        for f in self.frames:
            f['m'], f['dt'] = None, None
            f.pop('s', None)
            if not mt or f['t'] is None:
                continue
            j = bisect.bisect_left(mt, f['t'])
            k = min((k for k in (j - 1, j) if 0 <= k < len(mt)), key=lambda k: abs(mt[k] - f['t']))
            if abs(mt[k] - f['t']) <= MAX_MATCH_MS:
                f['m'], f['dt'] = k, mt[k] - f['t']
        # cumulative distance at each main frame, interpolated from c1 frames with GPS
        pts = [(f['t'], f['d']) for f in self.frames if f['lat'] is not None and f['t'] is not None]
        ct = [p[0] for p in pts]
        self.main_d = []
        for t in mt:
            j = bisect.bisect_left(ct, t)
            if j == 0 or j >= len(ct) or ct[j] - ct[j - 1] > 2000:
                self.main_d.append(None)
                continue
            (ta, da), (tb, db) = pts[j - 1], pts[j]
            self.main_d.append(da + (db - da) * ((t - ta) / (tb - ta) if tb != ta else 0))
        n_ok = sum(1 for f in self.frames if f['m'] is not None)
        log(f'main: {len(items)} images, {n_ok}/{len(self.frames)} c1 frames matched (<= {MAX_MATCH_MS} ms)')

    def _match_stereo(self):
        """Nearest stereo front-left image (stereo/HHMMSS_mmm_c1_l.jpg) for each c1 frame - preview only."""
        self.stereo = self.root / 'stereo'
        self.stereo_names = []
        for f in self.frames:
            f['st'] = None
        if not self.stereo.is_dir():
            log('stereo: no stereo/ folder - stereo preview off')
            return
        mtime = self.stereo.stat().st_mtime_ns
        cache = self._load_json('_stereo_cache.json', {})
        if cache.get('root') == str(self.stereo) and cache.get('mtime') == mtime:
            names = cache['names']
        else:
            log('stereo: listing stereo folder (first run only)...')
            names = sorted(e.name for e in os.scandir(self.stereo) if e.name.endswith('_c1_l.jpg'))
            self._write_json('_stereo_cache.json', {'root': str(self.stereo), 'mtime': mtime, 'names': names})
        st = [(stamp_ms(n), n) for n in names if stamp_ms(n) is not None]
        stt = [x[0] for x in st]
        self.stereo_names = [x[1] for x in st]
        n_ok = 0
        for f in self.frames:
            if not stt or f['t'] is None:
                continue
            j = bisect.bisect_left(stt, f['t'])
            k = min((k for k in (j - 1, j) if 0 <= k < len(stt)), key=lambda k: abs(stt[k] - f['t']))
            if abs(stt[k] - f['t']) <= MAX_MATCH_MS:
                f['st'] = k
                n_ok += 1
        log(f'stereo: {len(st)} images, {n_ok}/{len(self.frames)} c1 frames matched')

    def stereo_depth(self, n):
        """Stereo distance candidates for the stereo frame matched to c1 frame n, read (read-only) from
        georeference/HHMMSS_mmm_stereo_c1.json: [{x,y,w,h (0..1 of image), m (metres)}], nearest first.
        None when there is no matched stereo frame or no readable json."""
        f = self.by_name.get(n)
        if not f or f.get('st') is None:
            return None
        stem = self.stereo_names[f['st']][:10]  # HHMMSS_mmm
        try:
            d = self.geo_src.read_json(f'{stem}_stereo_c1.json')
        except Exception:
            return None
        out = []
        for ob in d.get('observations') or []:
            for c in ob.get('depthCandidates') or []:
                b, dp = c.get('box') or {}, c.get('depth') or {}
                m = dp.get('depthM')
                if dp.get('state', 'VALID') != 'VALID' or not isinstance(m, (int, float)) or m <= 0:
                    continue
                try:
                    out.append({'x': float(b['x']), 'y': float(b['y']), 'w': float(b['w']), 'h': float(b['h']),
                                'm': round(m, 2)})
                except (KeyError, TypeError, ValueError):
                    continue
        out.sort(key=lambda c: c['m'])
        return out

    # ---------- safety ----------
    def _safe(self, p: Path) -> Path:
        rp = p.resolve()
        if not any(r in rp.parents for r in list(self.roots.values()) + [self.labels_dir, self.export_dir]):
            raise PermissionError(f'refusing to write outside the output folders: {rp}')
        return rp

    def _load_json(self, name, default):
        p = self.out / name
        try:
            with open(p, encoding='utf-8') as fh:
                return json.load(fh)
        except Exception:
            return default

    def _write_json(self, name, obj):
        dst = self._safe(self.out / name)
        tmp = self._safe(self.out / (name + '.tmp'))
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, dst)

    # ---------- index ----------
    def _build_index(self):
        subs = sorted(e.name for e in os.scandir(self.sub) if e.is_file() and e.name.endswith('_c1.jpg'))
        key = ['v3', len(subs), subs[0] if subs else '', subs[-1] if subs else '']
        cache = self._load_json('_index_cache.json', None)
        if cache and cache.get('key') == key:
            log(f'index: cached ({len(cache["frames"])} c1 frames)')
            return cache['frames']

        t0 = time.time()
        times = [stamp_ms(n) for n in subs]
        pos = self._positions_from_gps(subs, times)
        if pos is None:
            pos = self._positions_from_georef(subs)
        frames, cum, prev = [], 0.0, None
        for n, t, (lat, lon, spd) in zip(subs, times, pos):
            if lat is not None and lon is not None:
                if prev is not None:
                    d = haversine(prev, (lat, lon))
                    if d < 200:  # ignore GPS jumps
                        cum += d
                prev = (lat, lon)
            frames.append({'n': n, 't': t, 'd': round(cum, 2),
                           'lat': lat, 'lon': lon,
                           'v': None if spd is None else round(spd, 1)})
        self._write_json('_index_cache.json', {'key': key, 'frames': frames})
        log(f'index: {len(frames)} c1 frames, {cum/1000:.2f} km  ({time.time()-t0:.0f}s)')
        return frames

    @staticmethod
    def _read_many(paths, parse, label, reader=None):
        """Read many small json files in parallel (USB disks are seek-bound).
        reader(item) -> parsed json; default: item is a file path."""
        out = [None] * len(paths)

        def _rd(p):
            with open(p, encoding='utf-8') as fh:
                return json.load(fh)
        reader = reader or _rd

        def job(i):
            try:
                out[i] = parse(reader(paths[i]))
            except Exception:
                pass
        step = max(1, len(paths) // 10)
        with ThreadPoolExecutor(READ_THREADS) as ex:
            for k, _ in enumerate(ex.map(job, range(len(paths)))):
                if k and k % step == 0:
                    log(f'  {label}: {k}/{len(paths)}')
        return out

    def _positions_from_gps(self, subs, times):
        """Interpolate c1 positions from ~1 Hz of the gps/ samples.
        gps file names are in GNSS time; c1 names in system time. The offset
        between them is measured from a sparse sample of georeference files."""
        gsrc = self.gps_src
        if not gsrc.ok:
            return None
        names = sorted(n for n in gsrc.names() if n.endswith('.json'))
        g = [(stamp_ms(n), n) for n in names if stamp_ms(n) is not None]
        keep, last = [], -10**9
        for t, n in g:
            if t - last >= GPS_STEP_MS:
                keep.append((t, n))
                last = t
        if len(keep) < 2:
            return None

        # system -> GNSS clock offset, sampled every OFFSET_EVERY c1 frames
        idx = sorted(set(list(range(0, len(subs), OFFSET_EVERY)) + [len(subs) - 1]))
        tz = None
        for t, n in g[:20]:  # gps name (local GNSS time) vs its UTC epoch -> timezone
            try:
                u = gsrc.read_json(n)['measurementUtcMs']
                tz = (t - u % DAY) % DAY
                break
            except Exception:
                continue
        if tz is None:
            return None

        def p_off(j):
            o = j['observations'][0]
            return (o['image']['captureUtcMs'] + tz) % DAY

        log(f'index: clock offset from {len(idx)} georeference samples...')
        caps = self._read_many([f'{subs[i][:-len("_c1.jpg")]}_subcam_c1.json' for i in idx],
                               p_off, 'offset', self.geo_src.read_json)
        offs = [(i, ((c - times[i] + DAY // 2) % DAY) - DAY // 2) for i, c in zip(idx, caps) if c is not None]
        if not offs:
            log('index: no clock offset found; assuming 0 ms')
            offs = [(0, 0)]
        log(f'index: offset ms median {sorted(o for _, o in offs)[len(offs)//2]}')

        def p_gps(j):
            p = j['position']
            return (p['latitudeDeg'], p['longitudeDeg'], j.get('speedKmh'))
        log(f'index: reading {len(keep)} of {len(g)} gps files (first run only)...')
        vals = self._read_many([n for _, n in keep], p_gps, 'gps', gsrc.read_json)
        pts = [(t, v) for (t, _), v in zip(keep, vals) if v and v[0] is not None]
        pt = [t for t, _ in pts]

        out, oi = [], 0
        for i, t in enumerate(times):
            while oi + 1 < len(offs) and abs(offs[oi + 1][0] - i) <= abs(offs[oi][0] - i):
                oi += 1
            if t is None:
                out.append((None, None, None))
                continue
            tg = t + offs[oi][1]
            j = bisect.bisect_left(pt, tg)
            if j == 0 or j >= len(pt) or pt[j] - pt[j - 1] > GPS_MAX_GAP_MS:
                out.append((None, None, None))
                continue
            (ta, a), (tb, b) = pts[j - 1], pts[j]
            r = (tg - ta) / (tb - ta) if tb != ta else 0
            spd = None if a[2] is None or b[2] is None else a[2] + (b[2] - a[2]) * r
            out.append((a[0] + (b[0] - a[0]) * r, a[1] + (b[1] - a[1]) * r, spd))
        return out

    def _positions_from_georef(self, subs):
        def p(j):
            v = j['observations'][0]['vehicleEstimate']
            spd = ((v.get('heading') or {}).get('motion') or {}).get('speedKmh')
            return (v.get('latitudeDeg'), v.get('longitudeDeg'), spd)
        log(f'index: no gps/ folder, reading {len(subs)} georeference files (first run only)...')
        vals = self._read_many([f'{n[:-len("_c1.jpg")]}_subcam_c1.json' for n in subs], p, 'georef',
                               self.geo_src.read_json)
        return [v or (None, None, None) for v in vals]

    # ---------- marks ----------
    def main_path(self, k):
        _, key, fname = self.main_items[k]
        return self._main_dir(key) / fname

    @staticmethod
    def cat_cam(cat):
        """Sub camera a save category belongs to: 'crack'/'special' -> c1, 'crack_c2'/'special_c2' -> c2."""
        return 'c2' if cat.endswith('_c2') else 'c1'

    def mark(self, name, cat='crack'):
        """name = c1 frame name (frames are always c1). Categories ending in _c2 copy the c2 sub images."""
        if cat not in self.roots:
            return {'ok': False, 'err': 'unknown category'}
        R, M = self.roots[cat], self.marks[cat]
        f = self.by_name.get(name)
        if not f:
            return {'ok': False, 'err': 'unknown frame'}
        if f['m'] is None:
            return {'ok': False, 'err': f'no main frame within {MAX_MATCH_MS} ms'}
        cam = self.cat_cam(cat)
        sub_name = (lambda n: n[:-len('_c1.jpg')] + '_c2.jpg') if cam == 'c2' else (lambda n: n)
        if not (self.sub / sub_name(name)).is_file():
            return {'ok': False, 'err': f'{cam} 사진이 없습니다: {sub_name(name)}'}
        c = f['m']
        picks, mode = self._pick_main(c)
        folder = sub_name(name)[:-len('.jpg')]
        tc, dc = self.main_items[c][0], self.main_d[c]
        with self.lock:
            copied, rows = [], []
            for k in picks:
                tk, minute, fname = self.main_items[k]
                dk = self.main_d[k]
                rows.append(['main', fname, k - c, tk - tc,
                             None if dk is None or dc is None else round(dk - dc, 2)])
                srcs = [(self._main_dir(minute) / fname, fname)]
                dat = self._main_dir(minute) / 'sensor' / (fname.split('_')[0] + '.dat')
                if not self.is_rads(minute) and dat.is_file():  # ADS only
                    srcs.append((dat, 'sensor/' + dat.name))
                for src, rel in srcs:
                    dst = self._safe(R / folder / rel)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.exists():
                        shutil.copy2(src, dst)  # reads src, writes only dst
                    copied.append(f'{folder}/{rel}')
            # the reviewed sub frame itself (c1 or c2 by category), plus SUB_BEFORE/SUB_AFTER neighbours
            ci = self.idx_by_name[name]
            sub_picks, _ = self._pick_sub(ci)
            sdc = f['d'] if f['lat'] is not None else None
            for k in sub_picks:
                g = self.frames[k]
                sname = sub_name(g['n'])
                src = self.sub / sname
                if not src.is_file():
                    continue  # neighbour without a c2 image
                rel = 'subcam/' + sname
                dst = self._safe(R / folder / rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    shutil.copy2(src, dst)  # reads src, writes only dst
                copied.append(f'{folder}/{rel}')
                rows.append([f'sub_{cam}', rel, k - ci, g['t'] - f['t'],
                             None if sdc is None or g['lat'] is None else round(g['d'] - sdc, 2)])
            lst = self._safe(R / folder / 'frames.csv')
            with open(lst, 'w', newline='', encoding='utf-8-sig') as fh:
                w = csv.writer(fh)
                w.writerow(['camera', 'file', 'frame_offset', 'time_offset_ms', 'dist_offset_m'])
                w.writerows(rows)
            copied.append(f'{folder}/frames.csv')
            center = self.main_items[c][2]
            span = [r[4] for r in rows if r[0] == 'main' and r[4] is not None]
            M[name] = {'c1': name, 'camera': cam, 'sub': sub_name(name), 'category': cat, 'main_center': center, 'dt_ms': f['dt'],
                                'n_main': len(picks), 'spacing': mode,
                                'span_m': f'{min(span):+.1f}..{max(span):+.1f}' if span else '',
                                'main_first': self.main_items[picks[0]][2],
                                'main_last': self.main_items[picks[-1]][2],
                                'lat': f['lat'], 'lon': f['lon'], 'speed_kmh': f['v'],
                                'dist_m': f['d'], 'folder': folder, 'files': copied}
            self._save_marks(cat)
            try:
                self.sync_gt_labels({('sub/' if '/subcam/' in r else 'main/') + r.rsplit('/', 1)[-1]
                                     for r in copied})
            except Exception as e:
                log(f'labels: 저장 폴더 라벨 반영 실패 ({e})')
        return {'ok': True, 'main': center, 'n': len(picks), 'mode': mode,
                'span': M[name]['span_m']}

    def _pick_main(self, c):
        return self._pick([x[0] for x in self.main_items], self.main_d, c, self.before, self.after)

    def _pick_sub(self, c):
        if self._sub_td is None:
            self._sub_td = ([f['t'] for f in self.frames],
                            [f['d'] if f['lat'] is not None else None for f in self.frames])
        return self._pick(*self._sub_td, c, SUB_BEFORE, SUB_AFTER)

    def _pick(self, mt, md, c, before, after):
        """Center frame + before/after frames, spaced STEP_M metres apart
        (by GPS distance). Without GPS: spaced STEP_MS apart in time."""
        n = len(mt)
        tc, dc = mt[c], md[c]

        def walk(direction, count):
            out, j = [], c
            for i in range(1, count + 1):
                found = None
                while True:
                    nj = j + direction
                    if not (0 <= nj < n) or abs(mt[nj] - mt[j]) > 1000 or abs(mt[nj] - tc) > PICK_SEARCH_MS:
                        break  # end of data / main recording gap / searched far enough
                    j = nj
                    if dc is not None:
                        if md[j] is None:
                            break
                        if (md[j] - dc) * direction >= i * self.step_m - 0.05:
                            found = j
                            break
                    elif (mt[j] - tc) * direction >= i * self.step_ms:
                        found = j
                        break
                if found is None:
                    break
                out.append(found)
            return out
        back, fwd = walk(-1, before), walk(1, after)
        mode = f'{self.step_m:g}m' if dc is not None else f'{self.step_ms}ms(no GPS)'
        return back[::-1] + [c] + fwd, mode

    def unmark(self, name, cat='crack'):
        if cat not in self.roots:
            return {'ok': False, 'err': 'unknown category'}
        R = self.roots[cat]
        with self.lock:
            m = self.marks[cat].pop(name, None)
            if not m:
                return {'ok': True}
            for rel in m['files']:
                p = self._safe(R / rel)
                extra = [p.with_suffix('.txt')] if rel.lower().endswith(MAIN_EXT) else []
                for q in [p] + extra:
                    q = self._safe(q)
                    if q.is_file():
                        q.unlink()  # only our own copy inside the output folder
            for q in (R / m['folder'] / 'classes.txt', R / m['folder'] / 'subcam' / 'classes.txt'):
                q = self._safe(q)
                if q.is_file():
                    q.unlink()
            for d in (R / m['folder'] / 'sensor', R / m['folder'] / 'subcam',
                      R / m['folder'] / 'annot', R / m['folder'], R / '_ppt'):
                try:
                    self._safe(d / 'x').parent.rmdir()  # only if empty
                except OSError:
                    pass
            self._save_marks(cat)
        return {'ok': True}

    @staticmethod
    def _jpeg(data_url):
        pre = 'data:image/jpeg;base64,'
        if not isinstance(data_url, str) or not data_url.startswith(pre) or len(data_url) > 40_000_000:
            raise ValueError('bad image data')
        return base64.b64decode(data_url[len(pre):])

    def annotate(self, name, boxes, memo, image, crops):
        """Defect regions drawn on the reviewed sub image.
        Writes  <folder>/annot/annotated.jpg, crop_NN.jpg  and  _ppt/<folder>.jpg
        (one image per GT, ready to drop into slides). Box coords are original-image pixels."""
        clean = []
        for b in (boxes if isinstance(boxes, list) else [])[:500]:
            x, y, w, h = (int(round(float(b[k]))) for k in ('x', 'y', 'w', 'h'))
            if w > 0 and h > 0:
                clean.append({'x': x, 'y': y, 'w': w, 'h': h})
        img = self._jpeg(image) if clean else None
        crop_data = [self._jpeg(c) for c in (crops or [])] if clean else []
        done = []
        with self.lock:
            for cat, R in self.roots.items():   # same boxes go to every category this frame is in
                if self.cat_cam(cat) != 'c1':
                    continue  # these PPT boxes are drawn on the c1 image only
                m = self.marks[cat].get(name)
                if not m:
                    continue
                folder = m['folder']
                old = [r for r in m['files'] if r.startswith(f'{folder}/annot/') or r.startswith('_ppt/')]
                for rel in old:
                    p = self._safe(R / rel)
                    if p.is_file():
                        p.unlink()
                files = [r for r in m['files'] if r not in old]
                if clean:
                    outs = [(f'{folder}/annot/annotated.jpg', img), (f'_ppt/{folder}.jpg', img)]
                    outs += [(f'{folder}/annot/crop_{i:02d}.jpg', c) for i, c in enumerate(crop_data, 1)]
                    for rel, data in outs:
                        p = self._safe(R / rel)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        with open(p, 'wb') as fh:
                            fh.write(data)
                        files.append(rel)
                m['files'] = files
                m['boxes'] = clean
                m['n_boxes'] = len(clean)
                m['memo'] = (memo or '').strip()
                self._save_marks(cat)
                done.append(cat)
        if not done:
            return {'ok': False, 'err': 'not marked'}
        return {'ok': True, 'n_boxes': len(clean), 'cats': done}

    def _save_marks(self, cat):
        R, M = self.roots[cat], self.marks[cat]
        R.mkdir(parents=True, exist_ok=True)
        tmpj = self._safe(R / 'marks.json.tmp')
        with open(tmpj, 'w', encoding='utf-8') as fh:
            json.dump(M, fh, ensure_ascii=False, indent=1)
        os.replace(tmpj, self._safe(R / 'marks.json'))
        dst = self._safe(R / 'marks.csv')
        tmp = self._safe(R / 'marks.csv.tmp')
        cols = ['c1', 'camera', 'sub', 'category', 'folder', 'memo', 'n_boxes', 'boxes_xywh_px',
                'main_center', 'dt_ms', 'n_main', 'spacing', 'span_m', 'main_first', 'main_last',
                'lat', 'lon', 'speed_kmh', 'dist_m']
        with open(tmp, 'w', newline='', encoding='utf-8-sig') as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for k in sorted(M):
                m = M[k]
                row = dict(m, category=cat, camera=m.get('camera') or self.cat_cam(cat),
                           sub=m.get('sub') or m.get('c1'), boxes_xywh_px=' '.join(f"{b['x']},{b['y']},{b['w']},{b['h']}" for b in m.get('boxes') or []))
                w.writerow([row.get(c) for c in cols])
        os.replace(tmp, dst)

    def init_payload(self, who=None):
        """Column-packed frame list, built once (107k frames -> a few MB instead of ~17 MB).
        who = labeler of this browser: their boxes are editable ('labels'), everyone else's are 'others'."""
        who = safe_name(who) or self.labeler
        if getattr(self, '_init_static', None) is None:
            fr = self.frames
            self._init_static = {
                'n': [f['n'] for f in fr], 't': [f['t'] for f in fr], 'd': [f['d'] for f in fr],
                'hp': [1 if f['lat'] is not None else 0 for f in fr], 'v': [f['v'] for f in fr],
                'm': [f['m'] for f in fr], 'dt': [f['dt'] for f in fr],
                'st': [1 if f.get('st') is not None else 0 for f in fr],
                'ds': format(abs(hash(str(self.root))) % 10**8, 'd'),
                'mainNames': [x[2] for x in self.main_items],
                'mainRads': [1 if self.is_rads(x[1]) else 0 for x in self.main_items],
                'mainT': [x[0] for x in self.main_items],
                'before': self.before, 'after': self.after, 'stepMain': self.step_m,
                'previewNth': getattr(self, 'preview_nth', 4),
                'hasC2': bool(fr) and (self.sub / (fr[0]['n'][:-len('_c1.jpg')] + '_c2.jpg')).is_file(),
                'out': str(self.out), 'root': str(self.root)}
        ann = {}
        for M in self.marks.values():
            for k, v in M.items():
                if v.get('boxes') or v.get('memo'):
                    ann[k] = {'boxes': v.get('boxes') or [], 'memo': v.get('memo') or ''}
        self.refresh_labels()
        with self.lock:
            mine = self.all_labels.get(who, {})
            labels = {k: {'boxes': v['boxes'], 'c1': v.get('c1')} for k, v in mine.items() if v.get('boxes')}
            others = {}
            for k in {k for imgs in self.all_labels.values() for k in imgs}:
                ents = self._entries(k, exclude=who)
                if ents:
                    others[k] = ents
            ver = self.label_ver
        return dict(self._init_static,
                    marks={cat: list(M) for cat, M in self.marks.items()},
                    ann=ann, special=str(self.roots['special']), state=self.state_of(who),
                    classes=load_classes(), labeler=who, labels=labels, others=others, ver=ver)

    def init_payload_ds(self):
        return format(abs(hash(str(self.root))) % 10**8, 'd')

    def state_of(self, who):
        """Last position / view settings of one labeler (review_state_<who>.json).
        The host falls back to the old shared review_state.json."""
        st = self._load_json(f'review_state_{who}.json', None)
        if st is None and who == self.labeler:
            st = self.state
        return st or {}

    def save_state(self, st, who=None):
        who = safe_name(who) or self.labeler
        with self.lock:
            if who == self.labeler:
                self.state = st
            self._write_json(f'review_state_{who}.json', st)

    # ---------- class labels (Main: road surface defects, sub: facilities) ----------
    def _labels_file(self, who):
        return self.labels_dir / f'labels_{who}.json'

    def _read_all_labels(self):
        """{labeler: images dict} from every labels_*.json in the labels folder (other people's too)."""
        res = {}
        if not self.labels_dir.is_dir():
            return res
        for p in sorted(self.labels_dir.glob('labels_*.json')):
            try:
                with open(p, encoding='utf-8') as fh:
                    d = json.load(fh)
            except Exception as e:
                log(f'labels: {p.name} 을 읽지 못했습니다 ({e})')
                continue
            who = safe_name(p.stem[len('labels_'):])
            res[who] = d.get('images') or {}
        return res

    def _label_mtimes(self):
        res = {}
        if self.labels_dir.is_dir():
            for p in self.labels_dir.glob('labels_*.json'):
                try:
                    res[safe_name(p.stem[len('labels_'):])] = p.stat().st_mtime_ns
                except OSError:
                    pass
        return res

    def _load_labels(self):
        # all_labels = {labeler: {'main/<file>' | 'sub/<file>': entry}}. Several people can label at the same
        # time through this one server (each browser sends its name); each person's boxes go to their own
        # labels_<name>.json. Files written by another copy of the tool (another PC, same shared folder)
        # are picked up by refresh_labels().
        self.all_labels = self._read_all_labels()
        self.all_labels.setdefault(self.labeler, {})
        self.label_ver = int(time.time() * 1000)  # grows across restarts, so old browsers never miss changes
        self.key_ver = {}                         # key -> label_ver of its last change
        self._mtimes = self._label_mtimes()
        self._scan_t = time.time()
        n_img = len({k for imgs in self.all_labels.values() for k, v in imgs.items() if v.get('boxes')})
        log(f'labels: 작업자 {len(self.all_labels)}명, 라벨 있는 사진 {n_img}장')
        try:
            n = self.sync_gt_labels()
            if n:
                log(f'labels: 저장 폴더(GT/특이 불량)에 라벨 txt {n}개 반영')
        except Exception as e:
            log(f'labels: 저장 폴더 라벨 반영 실패 ({e})')

    def _entries(self, key, exclude=None):
        """[{who, boxes, width, height}] of everyone who has boxes on one image (except `exclude`)."""
        res = []
        for who in sorted(self.all_labels):
            if who == exclude:
                continue
            v = self.all_labels[who].get(key)
            if v and v.get('boxes'):
                res.append({'who': who, 'boxes': v['boxes'], 'width': v.get('width'), 'height': v.get('height'),
                            'c1': v.get('c1')})
        return res

    def _bump(self, keys):
        for k in keys:
            self.label_ver += 1
            self.key_ver[k] = self.label_ver

    def refresh_labels(self, every=5.0):
        """Re-read labels_*.json files changed on disk by someone else (another PC). At most every `every` s."""
        now = time.time()
        if now - self._scan_t < every:
            return
        self._scan_t = now
        cur = self._label_mtimes()
        changed = [w for w, m in cur.items() if self._mtimes.get(w) != m]
        if not changed:
            return
        with self.lock:
            keys = set()
            for who in changed:
                try:
                    with open(self._labels_file(who), encoding='utf-8') as fh:
                        new = json.load(fh).get('images') or {}
                except Exception:
                    continue  # half-written - try again next time
                old = self.all_labels.get(who, {})
                keys |= {k for k in set(old) | set(new)
                         if (old.get(k) or {}).get('boxes') != (new.get(k) or {}).get('boxes')}
                self.all_labels[who] = new
                self._mtimes[who] = cur[who]
            if keys:
                self._bump(keys)
                log(f'labels: 다른 PC 에서 바뀐 라벨 {len(keys)}장 반영 ({", ".join(changed)})')
                try:
                    self.sync_gt_labels(keys)
                except Exception as e:
                    log(f'labels: 저장 폴더 라벨 반영 실패 ({e})')

    def labels_since(self, since, who):
        """Boxes changed after version `since`, as seen by `who`: {ver, ch: {key: [other people's entries]},
        mine: {key: {boxes, c1}}} - 'mine' only lists keys this person changed in another browser/tab."""
        who = safe_name(who) or self.labeler
        self.refresh_labels()
        with self.lock:
            try:
                since = int(since)
            except (TypeError, ValueError):
                since = 0
            keys = [k for k, v in self.key_ver.items() if v > since]
            ch, mine = {}, {}
            for k in keys:
                ch[k] = self._entries(k, exclude=who)
                v = self.all_labels.get(who, {}).get(k)
                mine[k] = {'boxes': (v or {}).get('boxes') or [], 'c1': (v or {}).get('c1')}
            return {'ok': True, 'ver': self.label_ver, 'ch': ch, 'mine': mine,
                    'marks': {cat: list(M) for cat, M in self.marks.items()},
                    'who': sorted(w for w, imgs in self.all_labels.items() if any(x.get('boxes') for x in imgs.values()))}

    def _yolo_lines(self, cam, fname):
        """YOLO lines for one image: my boxes + other labelers' boxes (same as the export)."""
        ids = [c['id'] for c in load_classes().get(cam, [])]
        key = f'{cam}/{fname}'
        ents = [(o.get('width'), o.get('height'), o['boxes']) for o in self._entries(key)]
        lines = []
        for W, H, boxes in ents:
            if not W or not H:
                continue
            for b in boxes:
                if b.get('cls') not in ids:
                    continue
                lines.append(f"{ids.index(b['cls'])} {(b['x'] + b['w'] / 2) / W:.6f} {(b['y'] + b['h'] / 2) / H:.6f}"
                             f" {b['w'] / W:.6f} {b['h'] / H:.6f}")
        return lines

    def sync_gt_labels(self, only=None):
        """Write YOLO label txt files next to the images copied by Space (GT_main_c1) / Q (special_defects):
        <folder>\\<main>.jpg -> <main>.txt (+ classes.txt),  <folder>\\subcam\\<c1>.jpg -> <c1>.txt (+ subcam\\classes.txt).
        only: set of 'main/<file>' / 'sub/<file>' keys to update (None = all). Returns number of txt files written."""
        classes = load_classes()
        n = 0
        for cat, R in self.roots.items():
            for m in list(self.marks.get(cat, {}).values()):
                for rel in m.get('files') or []:
                    if not rel.lower().endswith(MAIN_EXT):
                        continue
                    parts = rel.split('/')
                    cam = 'sub' if len(parts) >= 3 and parts[-2] == 'subcam' else 'main'
                    fname = parts[-1]
                    if only is not None and f'{cam}/{fname}' not in only:
                        continue
                    img = R / rel
                    txt = self._safe(img.with_suffix('.txt'))
                    lines = self._yolo_lines(cam, fname)
                    if lines:
                        if not txt.parent.is_dir():
                            continue  # image folder was removed
                        new = '\n'.join(lines) + '\n'
                        try:
                            old = txt.read_text(encoding='utf-8')
                        except OSError:
                            old = None
                        if old != new:
                            txt.write_text(new, encoding='utf-8')
                            n += 1
                        ct = self._safe(txt.parent / 'classes.txt')
                        want = '\n'.join(c['id'] for c in classes[cam]) + '\n'
                        try:
                            if ct.read_text(encoding='utf-8') != want:
                                ct.write_text(want, encoding='utf-8')
                        except OSError:
                            ct.write_text(want, encoding='utf-8')
                    elif txt.is_file():
                        txt.unlink()  # boxes removed -> remove our label file
        return n

    def _save_labels(self, who):
        self.labels_dir.mkdir(parents=True, exist_ok=True)
        dst = self._safe(self._labels_file(who))
        tmp = self._safe(dst.with_name(dst.name + '.tmp'))
        doc = {'labeler': who, 'tool': 'c1_review', 'format': 'boxes in original-image pixels (x, y, w, h)',
               'data_root': str(self.root), 'main_root': ' | '.join(sorted({str(Path(d).parent) if k == 'ADS' else d for d, k in self.main_dirs})),
               'classes': load_classes(), 'images': self.all_labels.get(who, {})}
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, dst)
        try:
            self._mtimes[who] = dst.stat().st_mtime_ns  # our own write - not a change from another PC
        except OSError:
            pass

    def _frame_has_boxes(self, c1n, cat):
        """Does anyone have class boxes that belong to this c1 frame and GT category?
        crack = Main images + sub c1 images, crack_c2 = sub c2 images."""
        for imgs in self.all_labels.values():
            for k, v in imgs.items():
                if v.get('c1') != c1n or not v.get('boxes'):
                    continue
                is_c2 = k.startswith('sub/') and k.endswith('_c2.jpg')
                if (cat == 'crack_c2') == is_c2:
                    return True
        return False

    def _gt_worker(self):
        """Box drawn -> save the frame to GT_main_c1 / GT_main_c2 (same as Space).
        All boxes of the frame removed -> undo that automatic save (a Space save made by hand is kept)."""
        while True:
            c1n, cat = self._gt_q.get()
            try:
                with self.lock:
                    has = self._frame_has_boxes(c1n, cat)
                    m = self.marks[cat].get(c1n)
                if has and not m:
                    r = self.mark(c1n, cat)
                    if r.get('ok'):
                        with self.lock:
                            if c1n in self.marks[cat]:
                                self.marks[cat][c1n]['auto'] = True
                                self._save_marks(cat)
                            self.marks_ver = getattr(self, 'marks_ver', 0) + 1
                        log(f'GT 자동 저장: {c1n} ({cat})')
                    else:
                        log(f'GT 자동 저장 안 됨: {c1n} - {r.get("err")}')
                elif not has and m and m.get('auto'):
                    self.unmark(c1n, cat)
                    with self.lock:
                        self.marks_ver = getattr(self, 'marks_ver', 0) + 1
                    log(f'GT 자동 저장 취소 (박스 모두 지움): {c1n} ({cat})')
            except Exception as e:
                log(f'GT 자동 저장 실패: {c1n} ({e})')

    def set_label(self, cam, ref, w, h, boxes, n=None, who=None):
        """Replace all of one labeler's boxes on one image. cam 'main' -> ref = main index, 'sub' -> c1 file name.
        who = labeler name sent by the browser (default: the name given on the setup screen)."""
        who = safe_name(who) or self.labeler
        ids = {c['id'] for c in load_classes().get(cam, [])}
        if cam == 'main':
            try:
                k = int(ref)
                t, key, fname = self.main_items[k]
            except (ValueError, TypeError, IndexError):
                return {'ok': False, 'err': 'unknown main frame'}
            path = self.main_path(k)
            src = 'RADS' if self.is_rads(key) else 'ADS'
            rel = f'{Path(key).name}/{fname}'
            dist = self.main_d[k]
        elif cam == 'sub':  # ref = c1 or c2 image name; both belong to the c1 frame of the same time
            c1n = self.sub_c1_name(ref)
            f = self.by_name.get(c1n)
            if not f:
                return {'ok': False, 'err': 'unknown sub frame'}
            fname, t, path, src, rel = ref, f['t'], self.sub / ref, 'RADS', f'subcam/{ref}'
            dist = f['d'] if f['lat'] is not None else None
            n = n or c1n
        else:
            return {'ok': False, 'err': 'unknown camera'}
        try:
            W, H = int(w), int(h)
        except (ValueError, TypeError):
            return {'ok': False, 'err': 'image size unknown'}
        clean = []
        if not isinstance(boxes, list) or len(boxes) > 500:
            return {'ok': False, 'err': 'too many boxes'}
        for b in boxes or []:
            try:
                x, y, bw, bh = (float(b[q]) for q in ('x', 'y', 'w', 'h'))
            except (KeyError, TypeError, ValueError):
                continue
            x0, y0 = max(0.0, min(W, x)), max(0.0, min(H, y))
            x1, y1 = max(0.0, min(W, x + bw)), max(0.0, min(H, y + bh))
            if b.get('cls') in ids and x1 - x0 >= 2 and y1 - y0 >= 2:
                clean.append({'cls': b['cls'], 'x': round(x0), 'y': round(y0),
                              'w': round(x1 - x0), 'h': round(y1 - y0), 'by': who})
        c1 = self.by_name.get(n) if n else None
        key = f'{cam}/{fname}'
        with self.lock:
            mine = self.all_labels.setdefault(who, {})
            if clean:
                mine[key] = {
                    'camera': cam, 'source': src, 'file': fname, 'rel': rel, 'path': str(path),
                    'width': W, 'height': H, 'time': t, 'c1': n if c1 else None,
                    'lat': c1['lat'] if c1 else None, 'lon': c1['lon'] if c1 else None,
                    'dist_m': None if dist is None else round(dist, 2),
                    'boxes': clean, 'labeler': who, 'updated': time.strftime('%Y-%m-%d %H:%M:%S')}
            else:
                mine.pop(key, None)
            self._save_labels(who)
            self._bump([key])
        if c1:
            self._gt_q.put((n, 'crack_c2' if cam == 'sub' and fname.endswith('_c2.jpg') else 'crack'))
        with self.lock:
            try:
                self.sync_gt_labels({key})
            except Exception as e:
                log(f'labels: 저장 폴더 라벨 반영 실패 ({e})')
        return {'ok': True, 'n': len(clean)}

    def _resolve_label_path(self, v):
        """Original image of a label entry - looked up in this dataset first (labels made on another PC
        may carry a different drive letter), else the stored path."""
        if v.get('camera') == 'main':
            k = self.main_k_by_name.get(v.get('file'))
            if k is not None:
                return self.main_path(k)
        elif v.get('camera') == 'sub' and self.sub_c1_name(v.get('file')):
            return self.sub / v['file']
        return Path(v.get('path') or '')

    def export_yolo(self):
        """All labelers' boxes merged -> OUT\\labels_export\\<time>\\{main,sub}\\images|labels + classes.txt + data.yaml.
        Only labeled images are copied (originals are only read)."""
        classes = load_classes()
        self.refresh_labels(every=0)
        with self.lock:
            allv = {w: dict(imgs) for w, imgs in self.all_labels.items()}
        merged = {}
        for who, imgs in allv.items():
            for k, v in imgs.items():
                if not v.get('boxes'):
                    continue
                m = merged.setdefault(k, dict(v, boxes=[], labelers=[]))
                m['boxes'] += [dict(b, by=who) for b in v['boxes']]
                m['labelers'].append(who)
        if not merged:
            return {'ok': False, 'err': '내보낼 라벨이 없습니다 (Main 또는 서브 사진에 클래스 박스를 먼저 그려주세요)'}
        E = self.export_dir / time.strftime('%Y%m%d_%H%M%S')
        counts, missing = {}, []
        for cam in ('main', 'sub'):
            ids = [c['id'] for c in classes[cam]]
            entries = sorted((k, v) for k, v in merged.items() if v.get('camera') == cam)
            if not entries:
                continue
            C = E / cam
            n_img = n_box = 0
            for k, v in entries:
                src = self._resolve_label_path(v)
                if not src.is_file():
                    missing.append(str(src))
                    continue
                W, H = v.get('width') or 0, v.get('height') or 0
                lines = []
                for b in v['boxes']:
                    if b.get('cls') not in ids or not W or not H:
                        continue
                    lines.append(f"{ids.index(b['cls'])} {(b['x'] + b['w'] / 2) / W:.6f} {(b['y'] + b['h'] / 2) / H:.6f}"
                                 f" {b['w'] / W:.6f} {b['h'] / H:.6f}")
                if not lines:
                    continue
                stem = f'{self.root.name}_{Path(v["file"]).stem}'
                dimg = self._safe(C / 'images' / f'{stem}.jpg')
                dimg.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dimg)  # reads src, writes only the export copy
                dlab = self._safe(C / 'labels' / f'{stem}.txt')
                dlab.parent.mkdir(parents=True, exist_ok=True)
                dlab.write_text('\n'.join(lines) + '\n', encoding='utf-8')
                n_img += 1
                n_box += len(lines)
            if n_img:
                self._safe(C / 'classes.txt').write_text('\n'.join(ids) + '\n', encoding='utf-8')
                names = '\n'.join(f'  {i}: {c}' for i, c in enumerate(ids))
                self._safe(C / 'data.yaml').write_text(
                    f'# {cam} camera - {self.root.name}\npath: .\ntrain: images\nval: images\nnames:\n{names}\n',
                    encoding='utf-8')
                counts[cam] = {'images': n_img, 'boxes': n_box}
        if not counts:
            return {'ok': False, 'err': '원본 사진을 찾지 못해 내보내지 못했습니다:\n' + '\n'.join(missing[:5])}
        mj = self._safe(E / 'labels_merged.json')
        with open(mj, 'w', encoding='utf-8') as fh:
            json.dump({'classes': classes, 'labelers': sorted(allv), 'images': merged}, fh, ensure_ascii=False, indent=1)
        return {'ok': True, 'path': str(E), 'counts': counts, 'missing': len(missing)}


STORE: Store = None
APP = {'loading': False, 'error': None, 'paths': None, 'key': ''}  # key: access key for remote browsers (--key)
HOST_ONLY = {'/api/browse', '/api/suggest', '/api/check', '/api/open', '/api/openfolder'}  # setup / host PC actions
BROWSE_LOCK = threading.Lock()
TOOL_DIR = Path(__file__).resolve().parent
OPTION_DEFAULTS = {'before': 0, 'after': 9, 'step_m': 2.0, 'step_ms': 200, 'preview_nth': 4}


def suggest(data):
    """Guess the Main folder and the save folder from a data folder like ...\\20261115."""
    s, d = load_settings(), Path(data)
    n, main, out = d.name, '', ''
    if re.fullmatch(r'\d{8}', n):
        dated = f'{n[:4]}_{n[4:6]}_{n[6:]}'
        for r in (s.get('main_root'), r'E:\ADS\main'):
            if r and (Path(r) / dated).is_dir():
                main = str(Path(r) / dated)
                break
    base = s.get('out_base') or DEFAULT_OUT_BASE
    if base and n:
        out = str(Path(base) / n)
    main2 = str(d / 'maincam') if (d / 'maincam').is_dir() else ''
    return {'main': main, 'main1': main, 'main2': main2, 'out': out}


SOURCE_DIRS = {'subcam', 'stereo', 'maincam', 'gps', 'georeference', 'sensor'}


def check_paths(data, mains, out):
    """Quick sanity checks for the setup screen. level: ok / warn / err.
    mains: list of Main folders (② 1, ② 2). Any one that works is enough; ①\\maincam is always added."""
    if isinstance(mains, str):
        mains = [mains]
    mains = list(mains or []) + [''] * (2 - len(mains or []))
    res = {'data': [], 'main': [], 'main1': [], 'main2': [], 'out': [], 'ok': True}

    def add(k, level, msg):
        res[k].append({'level': level, 'msg': msg})
        if level == 'err':
            res['ok'] = False

    def first(path, pred):
        try:
            for e in os.scandir(path):
                if pred(e):
                    return e
        except OSError:
            pass
        return None

    D = Path(data) if data else None
    if not D or not D.is_dir():
        add('data', 'err', '폴더를 찾을 수 없습니다')
    else:
        if (D / 'subcam').is_dir() and first(D / 'subcam', lambda e: e.name.endswith('_c1.jpg')):
            add('data', 'ok', 'subcam 전방(c1) 이미지 있음')
        else:
            add('data', 'err', 'subcam 폴더에 *_c1.jpg 이미지가 없습니다 (날짜 폴더를 골라주세요)')
        if has_json_source(D, 'gps') or has_json_source(D, 'georeference'):
            z = [n + '.zip' for n in ('gps', 'georeference') if (D / (n + '.zip')).is_file()]
            add('data', 'ok', 'GPS 정보 있음 (거리 간격 검토 가능)' + (f' - {", ".join(z)} 사용' if z else ''))
            if not has_json_source(D, 'georeference'):
                add('data', 'warn', 'georeference 없음 - 시계 보정·스테레오 거리 없이 진행')
        else:
            add('data', 'warn', 'gps / georeference 폴더 없음 - 시간 간격으로만 검토')
        if (D / 'stereo').is_dir():
            add('data', 'ok', 'stereo 폴더 있음 (스테레오 미리보기)')
        else:
            add('data', 'warn', 'stereo 폴더 없음 - 스테레오 미리보기 없이 진행')
    dirs, scans = collect_main_sources(str(D) if D and D.is_dir() else '', mains[:2])
    for i, k in enumerate(('main1', 'main2')):
        r = scans[i]
        if r is None:
            continue
        if r['kind']:
            add(k, 'ok', r['msg'])
        else:
            add(k, 'warn', r['msg'] + (' - 다른 폴더로 진행합니다' if dirs else ''))
    rc = scans[2] if len(scans) > 2 else None
    if rc is not None:
        if rc['kind']:
            add('data', 'ok', 'maincam 폴더 있음 (RADS Main) - 자동으로 함께 읽습니다')
        else:
            add('data', 'warn', 'maincam: ' + rc['msg'])
    if dirs:
        n_ads = sum(1 for _, kd in dirs if kd == 'ADS')
        n_r = len(dirs) - n_ads
        parts = ([f'ADS 분 폴더 {n_ads}개'] if n_ads else []) + ([f'RADS 폴더 {n_r}개'] if n_r else [])
        add('main', 'ok', 'Main 사용: ' + ' + '.join(parts) + ' (시간순으로 합쳐서 봅니다)')
    else:
        add('main', 'err', 'Main 사진 폴더가 없습니다 - ② 칸 중 하나에 ADS 날짜 폴더나 maincam 폴더를 넣어주세요')
    O = Path(out) if out else None
    if not O:
        add('out', 'err', '저장할 폴더를 지정하세요')
    elif not Path(O.anchor).exists():
        add('out', 'err', f'{O.anchor} 드라이브가 없습니다')
    else:
        bad = False
        for src in [D] + [Path(d) for d, _ in dirs]:
            if src and src.is_dir():
                a, b = O.resolve(), src.resolve()
                if (src == D and a.parent == b and a.name.lower() not in SOURCE_DIRS):
                    continue  # <data>/<date>_불량 : the tool never reads other sub folders of the data folder
                if a == b or b in a.parents or a in b.parents:
                    add('out', 'err', '원본 폴더와 겹칩니다 - 다른 곳을 고르세요 (원본 보호)')
                    bad = True
                    break
        if not bad:
            try:
                n = len(json.load(open(O / 'GT_main_c1' / 'marks.json', encoding='utf-8')))
                add('out', 'ok', f'기존 저장 {n}개를 이어서 작업합니다')
            except Exception:
                add('out', 'ok', '여기에 GT_main_c1 / special_defects 폴더가 만들어집니다'
                    if O.is_dir() else '새 폴더로 만들어집니다')
    return res


def make_store(p):
    """Build a Store from setup values p. Returns (store, mains, opt); raises ValueError on bad paths."""
    data, out = Path(p['data']), Path(p['out'])
    mains = [(p.get('main1') if p.get('main1') is not None else p.get('main') or '').strip(),
             (p.get('main2') or '').strip()]
    who = safe_name(p.get('who'))
    if not who:
        raise ValueError('작업자 이름을 입력하세요 (라벨 파일 이름으로 쓰입니다)')
    opt = {k: type(v)(p.get(k, v) if p.get(k) not in (None, '') else v) for k, v in OPTION_DEFAULTS.items()}
    chk = check_paths(str(data), mains, str(out))
    if not chk['ok']:
        raise ValueError(' / '.join(i['msg'] for k in ('data', 'main', 'out') for i in chk[k] if i['level'] == 'err'))
    main, _ = collect_main_sources(str(data), mains)
    for d, kd in main:
        if kd == 'RADS':
            log(f'Main 폴더 (RADS): {d}')
    n_ads = sum(1 for _, kd in main if kd == 'ADS')
    if n_ads:
        log(f'Main ADS 분 폴더 {n_ads}개')
    log(f'불러오는 중: {data}  (작업자: {who})')
    st = Store(data, main, out / 'GT_main_c1', out / 'special_defects',
               opt['before'], opt['after'], opt['step_m'], opt['step_ms'],
               labels=out / 'labels', export=out / 'labels_export', labeler=who)
    st.preview_nth = max(1, opt['preview_nth'])
    st.result_dir = out.resolve()
    return st, mains, opt


def open_dataset(p):
    """Load a dataset in the background (first time can take a few minutes on USB disks)."""
    global STORE
    APP.update(loading=True, error=None)
    LOG.clear()
    try:
        data, out = Path(p['data']), Path(p['out'])
        st, mains, opt = make_store(p)
        STORE = st
        APP['paths'] = {'data': str(data), 'main': mains[0], 'main1': mains[0], 'main2': mains[1],
                        'out': str(out), 'who': p.get('who', '').strip(), **opt}
        s = load_settings()
        s.update(last=APP['paths'], out_base=str(out.parent), options=opt)
        for m in mains:
            if m and scan_main_source(m)['kind'] == 'ADS':
                s['main_root'] = str(Path(m).parent)
                break
        save_settings(s)
        log('준비 완료')
    except Exception as e:
        APP['error'] = str(e)
        log(f'오류: {e}')
    finally:
        APP['loading'] = False


# Library mode (server): started with a parent folder that holds date folders (each with subcam/ ...).
# After logging in, each person picks a date folder; it is loaded the first time anyone picks it and then
# stays open, so several people can work on different dates at the same time.
LIB = {'root': None, 'out_base': None, 'opts': {}, 'sets': {}}
_LIB_LOCK = threading.Lock()
_LIB_LOADS = threading.Semaphore(2)   # at most 2 date folders load at the same time
ACTIVE = {}                           # date folder -> {labeler: last request time}


def is_dataset(p):
    return (Path(p) / 'subcam').is_dir()


def is_library(p):
    P = Path(p)
    return P.is_dir() and not is_dataset(P) and any(is_dataset(e.path) for e in _subdirs(P))


def lib_names():
    return [e.name for e in _subdirs(LIB['root']) if not e.name.startswith(('.', '_')) and is_dataset(e.path)]


def lib_out(name):
    return Path(LIB['out_base']) / name if LIB['out_base'] else LIB['root'] / name / f'{name}_불량'


def lib_list():
    now, res = time.time(), []
    for name in lib_names():
        d = LIB['sets'].get(name) or {}
        state = 'ready' if d.get('store') else 'loading' if d.get('loading') else 'error' if d.get('error') else 'idle'
        who = sorted(w for w, t in (ACTIVE.get(name) or {}).items() if now - t < 30)
        res.append({'name': name, 'state': state, 'err': d.get('error') or '', 'who': who,
                    'log': (d.get('log') or [''])[-1]})
    return res


def lib_open(name):
    with _LIB_LOCK:
        if name not in lib_names():
            return {'ok': False, 'err': '그런 폴더가 없습니다'}
        d = LIB['sets'].setdefault(name, {})
        if d.get('store') or d.get('loading'):
            return {'ok': True}
        d.update(loading=True, error=None, log=[])
    threading.Thread(target=_lib_load, args=(name,), daemon=True).start()
    return {'ok': True}


def _lib_load(name):
    d = LIB['sets'][name]
    _TL.log, _TL.tag = d['log'], name
    try:
        log('불러오기 순서를 기다리는 중...')
        with _LIB_LOADS:
            p = {'data': str(LIB['root'] / name), 'main1': '', 'main2': '', 'out': str(lib_out(name)),
                 'who': 'host', **LIB['opts']}
            d['store'] = make_store(p)[0]
        log('준비 완료')
    except Exception as e:
        d['error'] = str(e)
        log(f'오류: {e}')
    finally:
        d['loading'] = False
        _TL.log, _TL.tag = None, ''


def browse(title, initial):
    """Native Windows folder picker (runs on this PC - the tool is local)."""
    import tkinter as tk
    from tkinter import filedialog
    with BROWSE_LOCK:
        r = tk.Tk()
        r.withdraw()
        r.attributes('-topmost', True)
        r.update()
        init = initial if initial and Path(initial).is_dir() else (
            str(Path(initial).parent) if initial and Path(initial).parent.is_dir() else None)
        p = filedialog.askdirectory(parent=r, title=title, initialdir=init, mustexist=False)
        r.destroy()
    return str(Path(p)) if p else ''


def build_ppt(st, cat):
    sys.path.insert(0, str(TOOL_DIR))
    try:
        import make_ppt
    except ImportError:
        return {'ok': False, 'err': 'PPT 기능에 필요한 프로그램이 아직 없습니다. 도구 폴더의 "PPT기능_설치.bat"을 한 번 실행한 뒤 다시 눌러주세요.'}
    try:
        out = make_ppt.build(st.result_dir, cat, st.root.name)
    except ValueError as e:
        return {'ok': False, 'err': str(e)}
    return {'ok': True, 'path': str(out)}


# ---------------- protection for a server reachable from other PCs ----------------
SESSION_DAYS = 30
SESSIONS_FILE = Path.home() / '.c1_review' / 'sessions.json'   # login tokens (not the password)
LOGIN_FAIL_MAX, LOGIN_FAIL_LOCK = 5, 15 * 60      # 5 wrong passwords from one person -> 15 min lock
LOGIN_FAIL_GLOBAL = 30                             # 30 wrong passwords from anyone in 15 min -> logins closed 15 min
MAX_BODY = {'/api/annotate': 30 << 20}             # bytes; everything else 1 MB
MAX_BODY_DEFAULT = 1 << 20
RATE = {'get': (80, 400), 'post': (20, 80), 'heavy': (1 / 20, 2)}  # (per second, burst) per person
MAX_CONN = 96                                      # simultaneous connections
HEAVY = {'/api/export', '/api/ppt'}                # copy many files - at most one at a time, rarely
_SEC = threading.Lock()
_sessions = {}            # token -> {'name', 'exp'}
_fails = {}               # client -> [times]
_buckets = {}             # (client, kind) -> [tokens, last]
_heavy = threading.Lock()


def _key_tag():
    return hashlib.sha256(('c1review|' + (APP.get('key') or '')).encode()).hexdigest()[:16]


def _load_sessions():
    try:
        with open(SESSIONS_FILE, encoding='utf-8') as fh:
            d = json.load(fh)
        if d.get('_k') != _key_tag():   # password changed (or old file format) -> everyone logs in again
            return
        now = time.time()
        _sessions.update({t: v for t, v in (d.get('s') or {}).items() if isinstance(v, dict) and v.get('exp', 0) > now})
    except Exception:
        pass


def _save_sessions():
    try:
        SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SESSIONS_FILE.with_suffix('.tmp')
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump({'_k': _key_tag(), 's': _sessions}, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, SESSIONS_FILE)
    except OSError:
        pass


def _rate_ok(client, kind):
    """Token bucket per person and request kind."""
    rate, burst = RATE[kind]
    now = time.time()
    with _SEC:
        b = _buckets.get((client, kind))
        if b is None:
            b = _buckets[(client, kind)] = [burst, now]
        b[0] = min(burst, b[0] + (now - b[1]) * rate)
        b[1] = now
        if b[0] < 1:
            return False
        b[0] -= 1
        if len(_buckets) > 5000:  # forget idle clients
            for k in [k for k, v in _buckets.items() if now - v[1] > 600]:
                _buckets.pop(k, None)
        return True


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on simultaneous connections (extra ones are closed at once)."""
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *a, **k):
        self._slots = threading.BoundedSemaphore(MAX_CONN)
        super().__init__(*a, **k)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class H(BaseHTTPRequestHandler):
    timeout = 20                 # drop connections that stall (slow / half-open clients)
    server_version = 'c1review'
    sys_version = ''

    def log_message(self, *a):
        pass

    def _client(self):
        """Who is calling, for rate limits and lockouts: the tailnet login, else the address."""
        h = self.headers
        if self.client_address[0] in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            ts = h.get('Tailscale-User-Login')
            if ts:
                return 'ts:' + ts
            xff = (h.get('X-Forwarded-For') or '').split(',')[-1].strip()
            if xff:
                return 'ip:' + xff
            return 'local'
        return 'ip:' + self.client_address[0]

    def _host_ok(self):
        """Refuse foreign Host names (DNS rebinding: a web page pointing its own domain at this PC)."""
        host = (self.headers.get('Host') or '').strip().lower()
        name = host.rsplit(':', 1)[0].strip('[]') if host.count(':') <= 1 or host.startswith('[') else host
        if not name:
            return False
        if name in ('localhost', '127.0.0.1', '::1') or name.endswith('.ts.net') or '.' not in name:
            return True
        if re.fullmatch(r'[\d.]+', name) or ':' in name:   # IP literal (direct LAN access with --host)
            return True
        return name in APP.get('allow_hosts', ())

    def _session(self):
        ck = self.headers.get('Cookie') or ''
        tok = next((c.split('=', 1)[1].strip() for c in ck.split(';') if c.strip().startswith('c1s=')), '')
        if not tok:
            return None
        with _SEC:
            v = _sessions.get(tok)
            if v and v.get('exp', 0) > time.time():
                return v
        return None

    def _remote(self):
        """True for browsers on other PCs: a non-local address, or anything that came through a proxy /
        tunnel (tailscale serve / funnel, cloudflared ... add X-Forwarded-* or Tailscale-* headers)."""
        h = self.headers
        if LIB['root'] is not None:  # server with date folders: everyone logs in, also on this PC
            return True
        return (self.client_address[0] not in ('127.0.0.1', '::1', '::ffff:127.0.0.1')
                or any(h.get(x) for x in ('X-Forwarded-For', 'X-Forwarded-Host', 'Forwarded',
                                          'Tailscale-User-Login', 'Tailscale-Funnel-Request')))

    def _store(self):
        """Dataset of this request: the global one, or (library mode) the date folder the page sent in
        X-Dataset / ?ds=. None = not open or still loading."""
        if LIB['root'] is None:
            return None if APP['loading'] else STORE
        name = unquote(self.headers.get('X-Dataset') or '') or (parse_qs(urlparse(self.path).query).get('ds') or [''])[0]
        d = LIB['sets'].get(name)
        st = d.get('store') if d else None
        if st is not None:
            who = self._who()
            if who:
                ACTIVE.setdefault(name, {})[who] = time.time()
        return st

    def _who(self):
        """Labeler name: for browsers on other PCs the name they logged in with (they cannot write as
        someone else); on the host PC the X-Labeler header ('' = the name on the setup screen)."""
        if self._remote():
            ses = self._session()
            return safe_name(ses['name']) if ses else ''
        return safe_name(unquote(self.headers.get('X-Labeler') or ''))

    def _allowed(self):
        """Host PC: always. Other PCs: a valid login session (or no password configured)."""
        if not self._remote():
            return True
        if not APP['key']:
            return True
        return self._session() is not None

    def _login(self, body):
        client = self._client()
        now = time.time()
        with _SEC:
            mine = [t for t in _fails.get(client, []) if now - t < LOGIN_FAIL_LOCK]
            _fails[client] = mine
            allf = sum(1 for v in _fails.values() for t in v if now - t < LOGIN_FAIL_LOCK)
        if len(mine) >= LOGIN_FAIL_MAX:
            left = int(LOGIN_FAIL_LOCK - (now - mine[-LOGIN_FAIL_MAX])) // 60 + 1
            return {'ok': False, 'err': f'비밀번호를 여러 번 틀렸습니다. {left}분 뒤에 다시 하세요'}
        if allf >= LOGIN_FAIL_GLOBAL:
            return {'ok': False, 'err': '잘못된 접속 시도가 많아 잠시 로그인을 막았습니다. 15분 뒤에 다시 하세요'}
        name, pw = safe_name(body.get('name')), str(body.get('pw') or '')[:200]
        if not name:
            return {'ok': False, 'err': '이름을 입력하세요'}
        if APP['key'] and not hmac.compare_digest(pw.encode(), APP['key'].encode()):
            with _SEC:
                _fails.setdefault(client, []).append(now)
            log(f'로그인 실패: {client} (이름 {name})')
            time.sleep(1.0)  # slows guessing down further
            return {'ok': False, 'err': '비밀번호가 틀렸습니다'}
        tok = secrets.token_urlsafe(32)
        with _SEC:
            _fails.pop(client, None)
            _sessions[tok] = {'name': name, 'exp': now + SESSION_DAYS * 86400, 'by': client}
            for t in [t for t, v in _sessions.items() if v.get('exp', 0) <= now]:
                _sessions.pop(t, None)
            _save_sessions()
        log(f'로그인: {name} ({client})')
        secure = '; Secure' if (self.headers.get('X-Forwarded-Proto') or '').lower() == 'https' else ''
        return {'ok': True, 'name': name, '_cookie': f'c1s={tok}; Path=/; Max-Age={SESSION_DAYS * 86400}; '
                                                    f'HttpOnly; SameSite=Strict{secure}'}

    def _guard(self, kind):
        """Common checks for every request. Returns True when the request was answered (refused)."""
        if self.headers.get('Tailscale-Funnel-Request') and not APP.get('allow_funnel'):
            self._send(403, {'err': 'public (funnel) access is turned off'})
            return True
        if not self._host_ok():
            self._send(421, {'err': 'unknown host'})
            return True
        if self._remote() and not _rate_ok(self._client(), kind):
            self._send(429, {'ok': False, 'err': '요청이 너무 많습니다. 잠시 뒤에 다시 하세요'}, headers={'Retry-After': '5'})
            return True
        return False

    def _send(self, code, body, ctype='application/json; charset=utf-8', cache=False, headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', ('private, max-age=86400' if cache else 'no-store'))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # browser cancelled the request (moved to the next image) - harmless

    def _file(self, p: Path):
        try:
            with open(p, 'rb') as fh:  # read-only
                data = fh.read()
        except OSError:
            return self._send(404, {'err': 'not found'})
        self._send(200, data, 'image/jpeg', cache=True)  # page adds ?d=<dataset> so datasets never mix

    def do_GET(self):
        u = urlparse(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        if self._guard('get'):
            return
        if path == '/':  # the page itself holds no data; remote browsers log in on it
            return self._send(200, PAGE, 'text/html; charset=utf-8')
        if path == '/api/status':
            remote, authed = self._remote(), self._allowed()
            s = {} if remote else load_settings()
            return self._send(200, {'ready': STORE is not None and not APP['loading'], 'loading': APP['loading'],
                                    'error': APP['error'] if authed else None, 'log': LOG[-60:] if authed else [],
                                    'authed': authed,
                                    'paths': None if remote else APP['paths'], 'last': s.get('last'),
                                    'defaults': OPTION_DEFAULTS, 'remote': remote,
                                    'host_who': (APP['paths'] or {}).get('who', '') if not remote else '',
                                    'ts_name': unquote(self.headers.get('Tailscale-User-Name') or ''),
                                    'me': self._who() if remote else '', 'lib': LIB['root'] is not None})
        if not self._allowed():
            return self._send(401, {'err': 'login required'})
        if path == '/api/datasets' and LIB['root'] is not None:
            return self._send(200, {'ok': True, 'sets': lib_list()})
        st = self._store()
        if st is None:
            return self._send(409, {'err': 'no dataset open'})
        if path == '/api/init':
            return self._send(200, st.init_payload(self._who()))
        if path == '/api/labels':  # live sync: boxes other people changed since version ?since=
            r = st.labels_since((q.get('since') or ['0'])[0], self._who())
            r['ds'] = st.init_payload_ds()
            return self._send(200, r)
        if path.startswith('/img/sub/'):
            n = path[len('/img/sub/'):]
            if st.sub_c1_name(n):  # c1 frame, or its c2 twin
                return self._file(st.sub / n)
        if path.startswith('/img/mainpv/'):
            # preview = the Nth main frame that Space would save (same spacing logic)
            f = st.by_name.get(path[len('/img/mainpv/'):])
            if f and f['m'] is not None:
                picks, _ = st._pick_main(f['m'])
                i = min(len(picks) - 1, picks.index(f['m']) + st.preview_nth - 1)
                return self._file(st.main_path(picks[i]))
        if path.startswith('/img/main/'):  # full-resolution Main image by index (labeling panel)
            try:
                k = int(path[len('/img/main/'):])
            except ValueError:
                k = -1
            if 0 <= k < len(st.main_items):
                return self._file(st.main_path(k))
        if path.startswith('/img/stereo/'):
            f = st.by_name.get(path[len('/img/stereo/'):])
            if f and f.get('st') is not None:
                return self._file(st.stereo / st.stereo_names[f['st']])
        if path.startswith('/api/stereo_depth/'):
            c = st.stereo_depth(path[len('/api/stereo_depth/'):])
            return self._send(200, {'ok': c is not None, 'c': c or []})
        self._send(404, {'err': 'not found'})

    def do_POST(self):
        path = urlparse(self.path).path
        self.close_connection = True
        if self._guard('heavy' if path in HEAVY else 'post'):
            return
        # only this page can post: browsers never send a custom header cross-site without asking first (CSRF)
        if self.headers.get('X-Requested-With') != 'c1':
            return self._send(403, {'ok': False, 'err': 'bad request origin'})
        try:
            ln = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            ln = -1
        if ln < 0 or ln > MAX_BODY.get(path, MAX_BODY_DEFAULT):
            return self._send(413, {'ok': False, 'err': '요청이 너무 큽니다'})
        try:
            body = json.loads(self.rfile.read(ln) or b'{}')
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return self._send(400, {'err': 'bad json'})
        if path == '/api/login':  # name + password -> random session token in a cookie (30 days)
            r = self._login(body)
            ck = r.pop('_cookie', None)
            return self._send(200, r, headers={'Set-Cookie': ck} if ck else None)
        if path == '/api/logout':
            ck = self.headers.get('Cookie') or ''
            tok = next((c.split('=', 1)[1].strip() for c in ck.split(';') if c.strip().startswith('c1s=')), '')
            with _SEC:
                if _sessions.pop(tok, None):
                    _save_sessions()
            return self._send(200, {'ok': True}, headers={'Set-Cookie': 'c1s=; Path=/; Max-Age=0'})
        if not self._allowed():
            return self._send(401, {'ok': False, 'err': 'login required'})
        if self._remote() and not self._who():
            return self._send(401, {'ok': False, 'err': 'login required'})
        if path in HOST_ONLY and self._remote():
            return self._send(200, {'ok': False, 'err': '이 작업은 도구를 실행한 PC(호스트)에서만 할 수 있습니다'})
        try:
            # ---- setup screen ----
            if path == '/api/browse':
                return self._send(200, {'path': browse(body.get('title', '폴더 선택'), body.get('initial', ''))})
            if path == '/api/suggest':
                return self._send(200, suggest(body.get('data', '')))
            if path == '/api/check':
                return self._send(200, check_paths(body.get('data', ''),
                                                   [body.get('main1', body.get('main', '')), body.get('main2', '')],
                                                   body.get('out', '')))
            if path == '/api/open':
                if APP['loading']:
                    return self._send(200, {'ok': False, 'err': '이미 불러오는 중입니다'})
                APP['loading'] = True
                threading.Thread(target=open_dataset, args=(body,), daemon=True).start()
                return self._send(200, {'ok': True})
            if path == '/api/dsopen' and LIB['root'] is not None:
                return self._send(200, lib_open(str(body.get('name') or '')))
            # ---- review screen ----
            st = self._store()
            if st is None:
                return self._send(409, {'ok': False, 'err': 'no dataset open'})
            if path == '/api/mark':
                return self._send(200, st.mark(body.get('n', ''), body.get('cat', 'crack')))
            if path == '/api/unmark':
                return self._send(200, st.unmark(body.get('n', ''), body.get('cat', 'crack')))
            if path == '/api/annotate':
                return self._send(200, st.annotate(body.get('n', ''), body.get('boxes'), body.get('memo'),
                                                   body.get('image'), body.get('crops')))
            if path == '/api/state':
                st.save_state(body, self._who())
                return self._send(200, {'ok': True})
            if path == '/api/label':
                return self._send(200, st.set_label(body.get('cam'), body.get('ref'), body.get('w'), body.get('h'),
                                                    body.get('boxes'), body.get('n'), self._who()))
            if path in HEAVY:
                if not _heavy.acquire(blocking=False):
                    return self._send(200, {'ok': False, 'err': '다른 사람이 내보내기/PPT 를 만드는 중입니다. 끝나면 다시 하세요'})
                try:
                    if path == '/api/export':
                        return self._send(200, st.export_yolo())
                    return self._send(200, build_ppt(st, body.get('cat', 'crack')))
                finally:
                    _heavy.release()
            if path == '/api/openfolder':
                target = Path(body['path']) if body.get('path') else st.result_dir
                target = target.resolve()
                if target != st.result_dir and st.result_dir not in target.parents:
                    return self._send(200, {'ok': False, 'err': 'not an output folder'})
                target.mkdir(parents=True, exist_ok=True)
                if hasattr(os, 'startfile'):
                    os.startfile(str(target))
                else:
                    import subprocess
                    subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(target)])
                return self._send(200, {'ok': True})
        except Exception as e:
            log(f'오류 ({path}): {e}')
            return self._send(500, {'ok': False, 'err': '처리 중 오류가 났습니다' if self._remote() else str(e)})
        self._send(404, {'err': 'not found'})


PAGE = r'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>서브카메라 이미지 확인</title>
<style>
*{box-sizing:border-box}html,body{margin:0;height:100%;background:#111;color:#ddd;font:13px/1.4 system-ui,"Malgun Gothic",sans-serif;overflow:hidden}
button{font:inherit;cursor:pointer}
/* ---------- setup screen ---------- */
#setup{position:absolute;inset:0;overflow:auto;background:#15191b;display:none;z-index:20}
#setup .card{max-width:860px;margin:40px auto;padding:28px 32px;background:#1e2428;border-radius:12px;box-shadow:0 8px 30px #0006}
#setup h1{margin:0 0 4px;font-size:26px;color:#fff}#setup .sub{color:#90a4ae;margin-bottom:22px;font-size:14px}
.field{margin-bottom:20px}.field label{display:block;font-size:15px;font-weight:700;color:#eceff1;margin-bottom:2px}
.field .hint{font-size:12px;color:#90a4ae;margin-bottom:6px}
.row{display:flex;gap:8px}.row input{flex:1;padding:9px 10px;border-radius:6px;border:1px solid #455a64;background:#11161a;color:#fff;font-size:14px}
.row input:focus{outline:2px solid #42a5f5;border-color:transparent}
.btn{padding:8px 16px;border-radius:6px;border:1px solid #546e7a;background:#263238;color:#eceff1;white-space:nowrap}
.btn:hover{background:#37474f}.btn.primary{background:#1e88e5;border-color:#1e88e5;color:#fff;font-weight:700;font-size:16px;padding:11px 26px}
.btn.primary:disabled{background:#455a64;border-color:#455a64;color:#90a4ae;cursor:default}
.chk{margin-top:6px;font-size:13px}.chk div{margin:1px 0}.ok{color:#81c784}.warn{color:#ffb74d}.err{color:#ef5350}
details{margin:6px 0 20px;color:#b0bec5}summary{cursor:pointer;font-size:14px}
.opts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 20px;margin-top:10px}
.opts label{font-size:13px;color:#cfd8dc}.opts input{width:90px;padding:6px;border-radius:5px;border:1px solid #455a64;background:#11161a;color:#fff;margin-left:6px}
#plog{margin-top:16px;background:#0d1113;border-radius:8px;padding:10px 12px;font:12px/1.5 Consolas,monospace;color:#b0bec5;max-height:220px;overflow:auto;display:none;white-space:pre-wrap}
#serr{color:#ef5350;margin-top:10px;font-size:14px;white-space:pre-wrap}
/* ---------- review screen ---------- */
#wrap{position:absolute;inset:0 0 92px 0;display:flex;align-items:center;justify-content:center}
body.split #wrap{right:50%}
/* Main labeling panel (right half, M) */
#mp{position:absolute;left:50%;right:0;top:0;bottom:92px;display:none;flex-direction:column;border-left:2px solid #4caf50;background:#000;z-index:4}
body.split #mp{display:flex}
#mhead{padding:3px 8px;background:#1b2a1b;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:none}
#mhead b{color:#fff}#mhead .src{background:#4caf50;color:#000;font-weight:700;padding:0 5px;border-radius:3px}#mhead .src.r{background:#ffb74d}
#mview{flex:1;position:relative;overflow:hidden;cursor:crosshair;min-height:0}
#mcv{position:absolute;left:0;top:0}
#mmsg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#90a4ae;font-size:15px;pointer-events:none;text-align:center}
#pals{display:flex;gap:14px;margin-top:4px;overflow-x:auto;overflow-y:hidden;scrollbar-width:thin}
.pal{display:flex;flex-wrap:nowrap;gap:3px;align-items:center;font-size:12px;padding:1px 4px;border-radius:4px;flex:none}
.pal b{color:#fff;margin-right:2px;white-space:nowrap}
.pal span{padding:0 6px;border-radius:3px;border:1px solid #555;cursor:pointer;color:#ccc;white-space:nowrap}
.pal span.on{color:#000;font-weight:700}
.pal.act{outline:2px solid #ffffff90;background:#ffffff14}
#img{max-width:100%;max-height:100%;object-fit:contain;border:6px solid transparent;user-select:none;-webkit-user-drag:none}
#ov{position:fixed;cursor:crosshair;z-index:2}
#badge{position:absolute;top:14px;left:14px;z-index:3;display:flex;gap:6px}
#badge span{color:#fff;font-weight:700;font-size:20px;padding:4px 12px;border-radius:4px}
#memo{position:absolute;left:14px;top:56px;max-width:60%;background:#000c;color:#ffeb3b;font-size:16px;padding:4px 10px;border-radius:4px;display:none;z-index:3}
.pvbox{position:relative;background:#000;border:2px solid #4caf50}
.pvbox img{display:block}
.pvbox div{position:absolute;left:0;top:0;background:#4caf50dd;color:#000;padding:1px 6px;font-size:11px}
#sbox{border-color:#29b6f6;border-width:2px 0 0 0;height:30%;flex:none;display:none;justify-content:center;align-items:center}
#mp.stereo #sbox{display:flex}
#sbox img{height:100%;width:auto;max-width:100%;object-fit:contain}
#sbox div{background:#29b6f6dd}
.pvbox .none{position:static;background:none;color:#90a4ae;padding:14px;font-size:12px;display:none}
#scv{position:absolute;left:0;top:0;pointer-events:none}
.pvbox #sdist{top:auto;bottom:0;background:#000c;color:#fff;font-size:12px}
#bar{position:absolute;left:0;right:0;bottom:0;height:92px;background:#1b1b1b;border-top:1px solid #333;padding:6px 12px}
#top{display:flex;align-items:center;gap:8px}
#info{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}#info b{color:#fff}
.tb{padding:2px 9px;border-radius:4px;border:1px solid #455a64;background:#263238;color:#cfd8dc;font-size:12px;white-space:nowrap}
.tb:hover{background:#37474f}
#tl{width:100%;height:22px;margin-top:6px;cursor:pointer;display:block}
#toast{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);background:#000c;color:#fff;font-size:28px;padding:14px 26px;border-radius:8px;display:none;pointer-events:none;z-index:30;max-width:80%;text-align:center}
#help{position:absolute;inset:0;background:#000e;display:none;align-items:center;justify-content:center;z-index:25}
#help table{font-size:15px;border-collapse:collapse}#help td{padding:4px 14px}#help td:first-child{color:#fff;font-weight:700;text-align:right;white-space:nowrap}
#load{position:absolute;inset:0;display:none;align-items:center;justify-content:center;font-size:18px;z-index:10;background:#111}
</style></head><body>

<!-- ======================= setup screen ======================= -->
<div id="setup"><div class="card">
  <h1>서브카메라 이미지 확인 — 폴더 설정</h1>
  <div class="sub">검토할 날짜의 폴더를 고르고 <b>검토 시작</b>을 누르세요. 원본 사진은 읽기만 하고 절대 수정하지 않습니다.</div>

  <div class="field"><label>① 촬영 데이터 폴더</label>
    <div class="hint">subcam · gps · stereo 폴더가 들어있는 날짜 폴더 (예: E:\raw-data\20261115)</div>
    <div class="row"><input id="p_data" spellcheck="false" autocomplete="off"><button class="btn" data-browse="p_data" data-title="촬영 데이터 폴더 선택 (subcam이 들어있는 날짜 폴더)">찾아보기…</button></div>
    <div class="chk" id="c_data"></div></div>

  <div class="field"><label>② Main 카메라 폴더 (2개까지, 하나만 맞아도 됩니다)</label>
    <div class="hint">ADS 날짜 폴더(예: E:\ADS\main\2026_11_15) 또는 RADS maincam 폴더(예: E:\20261122\maincam) 아무거나 넣으세요. 종류는 자동으로 알아냅니다.<br>
      두 칸 모두 읽을 수 있으면 시간순으로 합쳐서 보여주고, 하나가 안 되면 되는 쪽만 씁니다. ①\maincam 은 비워둬도 자동으로 함께 읽습니다.</div>
    <div class="row"><input id="p_main1" spellcheck="false" autocomplete="off" placeholder="Main 폴더 1 (예: E:\ADS\main\2026_11_22)"><button class="btn" data-browse="p_main1" data-title="Main 폴더 1 선택 (ADS 날짜 폴더 또는 maincam 폴더)">찾아보기…</button></div>
    <div class="chk" id="c_main1"></div>
    <div class="row" style="margin-top:6px"><input id="p_main2" spellcheck="false" autocomplete="off" placeholder="Main 폴더 2 (예: E:\20261122\maincam)"><button class="btn" data-browse="p_main2" data-title="Main 폴더 2 선택 (ADS 날짜 폴더 또는 maincam 폴더)">찾아보기…</button></div>
    <div class="chk" id="c_main2"></div>
    <div class="chk" id="c_main"></div></div>

  <div class="field"><label>③ 결과 저장 폴더</label>
    <div class="hint">여기에 GT_main_c1 / GT_main_c2 (크랙, Space)와 special_defects / special_defects_c2 (특이 불량, Q)가 서브 카메라별로 만들어집니다 (예: F:\인도네시아 데이터\20261115)</div>
    <div class="row"><input id="p_out" spellcheck="false" autocomplete="off"><button class="btn" data-browse="p_out" data-title="결과를 저장할 폴더 선택">찾아보기…</button></div>
    <div class="chk" id="c_out"></div></div>

  <div class="field"><label>④ 작업자 이름</label>
    <div class="hint">라벨은 결과 폴더\labels\labels_<b>이름</b>.json 에 작업자별로 따로 저장됩니다 (여러 명이 같은 폴더를 써도 서로 덮어쓰지 않음)</div>
    <div class="row"><input id="p_who" spellcheck="false" autocomplete="off" placeholder="예: 안재현" style="max-width:280px"></div>
    <div class="chk" id="c_who"></div></div>

  <details><summary>고급 설정 (보통은 그대로 두세요)</summary>
    <div class="opts">
      <label>Space 저장 시 Main 장 수<input id="o_count" type="number" min="1" max="50"></label>
      <label>Main 저장 간격 (m)<input id="o_step_m" type="number" step="0.5" min="0.5" max="20"></label>
      <label>저장 시점 이전 Main 장 수<input id="o_before" type="number" min="0" max="20"></label>
      <label>Main 미리보기 순번 (몇 번째 장)<input id="o_nth" type="number" min="1" max="50"></label>
    </div>
  </details>

  <button class="btn primary" id="start">검토 시작</button>
  <button class="btn" id="back" style="display:none;margin-left:8px">← 지금 검토로 돌아가기</button>
  <div id="serr"></div>
  <div id="plog"></div>
</div></div>

<!-- ======================= review screen ======================= -->
<div id="load">불러오는 중...</div>
<div id="wrap"><img id="img" alt="" draggable="false"></div>
<canvas id="ov"></canvas>
<div id="badge"></div>
<div id="memo"></div>
<div id="mp">
  <div id="mhead"><b>Main</b></div>
  <div id="mview"><canvas id="mcv"></canvas><div id="mmsg"></div></div>
  <div class="pvbox" id="sbox"><img id="simg" alt=""><canvas id="scv"></canvas><div>Stereo 전방(왼쪽) · 같은 시점 (V: 숨기기)</div><div id="sdist"></div><span class="none" id="snone">스테레오 이미지 없음</span></div>
</div>
<div id="bar"><div id="top"><div id="info"></div>
  <button class="tb" id="b_cam" title="서브 사진을 c1 / c2 로 바꿉니다 - 같은 시점 (단축키 C)">📷 서브 C1</button>
  <button class="tb" id="b_export" title="모든 작업자의 클래스 박스를 YOLO 학습용 폴더로 내보냅니다 (라벨 있는 사진만 복사)">⬇ 라벨 내보내기</button>
  <button class="tb" id="b_folder" title="결과 저장 폴더를 탐색기로 엽니다">📁 저장 폴더</button>
  <button class="tb" id="b_ppt" title="박스를 그린 크랙 GT만 PPT로 만듭니다">PPT: 크랙</button>
  <button class="tb" id="b_ppt2" title="박스를 그린 특이 불량만 PPT로 만듭니다">PPT: 특이</button>
  <button class="tb" id="b_setup" title="다른 날짜/폴더로 바꾸기">⚙ 폴더 설정</button>
  <button class="tb" id="b_people" title="라벨을 그린 작업자">👥</button>
  <button class="tb" id="b_ds" title="작업할 날짜 폴더 바꾸기" style="display:none">📅 날짜</button>
  <button class="tb" id="b_help">? 도움말</button></div>
  <div id="pals"><div class="pal" id="spal"></div><div class="pal" id="mpal"></div></div>
  <canvas id="tl"></canvas></div>
<div id="toast"></div>
<div id="help"><table>
<tr><td>Space</td><td><b style="color:#ef5350">크랙 GT</b> 저장 / 해제 (Main·서브 이미지 자동 복사) — 보고 있는 카메라대로 GT_main_c1 / GT_main_c2</td></tr>
<tr><td>Q</td><td><b style="color:#ce93d8">특이 불량</b> 저장 / 해제 (별도 폴더에 모음) — special_defects (c1) / special_defects_c2</td></tr>
<tr><td>마우스 드래그</td><td>불량 영역 박스 그리기 (여러 개 가능, 저장 전/후 모두 가능)</td></tr>
<tr><td>우클릭</td><td>그 박스 지우기 &nbsp;&nbsp;·&nbsp;&nbsp; Ctrl+Z / Backspace: 방금 그린 박스 지우기 (Main·서브 모두)</td></tr>
<tr><td>T</td><td>메모 입력 (예: 가로 균열, 포트홀) — PPT 설명용</td></tr>
<tr><td>→ / D</td><td>다음 &nbsp;&nbsp; (Shift: 10장)</td></tr>
<tr><td>← / A</td><td>이전 &nbsp;&nbsp; (Shift: 10장)</td></tr>
<tr><td>P</td><td>자동재생 시작/정지 &nbsp;&nbsp; + / −: 속도</td></tr>
<tr><td>[ / ]</td><td>검토 간격(m) 줄이기/늘리기 &nbsp;&nbsp; Tab: 전체 프레임 보기</td></tr>
<tr><td colspan="2" style="color:#81c784;text-align:left;padding-top:10px">── 라벨링 ──</td></tr>
<tr><td>C</td><td>서브 사진 <b>c1 ⇄ c2</b> 바꾸기 (같은 시점) — 클래스 박스·Space·Q 저장 모두 보고 있는 카메라 기준, c2 에는 0번(PPT 표시) 박스 없음</td></tr>
<tr><td>M</td><td>오른쪽 <b>Main 패널</b> 켜기/끄기 (서브는 왼쪽에 그대로)</td></tr>
<tr><td>Main 패널</td><td>드래그: 박스 · 휠: 확대/축소 · 우클릭 드래그: 이동 · 우클릭: 박스 지우기 · 더블클릭 또는 F: 화면 맞춤</td></tr>
<tr><td>, / .</td><td>Main 앞 / 뒤 장 (불량이 가장 가까운 장에 안 보일 때)</td></tr>
<tr><td>1 ~ 9, 10</td><td>클래스 선택 (10번은 <b>1 → 0 을 빠르게</b>) — 마우스가 있는 쪽(Main / 서브)에 적용, 아래 막대를 눌러도 됩니다</td></tr>
<tr><td>서브 0</td><td>예전 방식 불량 표시(PPT용, 클래스 없음) &nbsp;·&nbsp; 서브 1~10: 도로 불량 클래스 박스</td></tr>
<tr><td>V</td><td>Main 패널 아래 Stereo 보기 켜기/끄기 &nbsp;<b style="color:#ff1744">~5m</b> <b style="color:#ff9100">~10m</b> <b style="color:#ffea00">~15m</b> <b style="color:#00e5ff">15m~</b></td></tr>
<tr><td>⬇ 라벨 내보내기</td><td>모든 작업자의 라벨을 합쳐 YOLO 폴더로 (결과 폴더\labels_export)</td></tr>
<tr><td>N / B</td><td>다음 / 이전 저장한 사진으로 이동</td></tr>
<tr><td>Home / End</td><td>처음 / 끝</td></tr>
<tr><td>H / Esc</td><td>도움말 닫기</td></tr>
</table></div>
<script>
const $=id=>document.getElementById(id);
// multi-user: REMOTE = browser on another PC (through tailscale serve etc.). ME = its labeler name ('' on the host
// PC = the name typed on the setup screen). Sent with every request so each person's boxes go to labels_<ME>.json
let REMOTE=false,ME='',LIBM=false,DSN='';  // LIBM: server with date folders, DSN: the date folder this tab works on
const DQ=()=>DSN?'&ds='+encodeURIComponent(DSN):'';
const _fetch=window.fetch.bind(window);
let reloginOpen=false;
window.fetch=async(u,o={})=>{o.headers=Object.assign({'X-Requested-With':'c1'},o.headers||{},ME?{'X-Labeler':encodeURIComponent(ME)}:{},DSN?{'X-Dataset':encodeURIComponent(DSN)}:{});
  const r=await _fetch(u,o);
  if(r.status===401&&REMOTE&&!reloginOpen){reloginOpen=true;  // session ended -> log in again, then reload
    toast('다시 로그인해 주세요','#ff8f00e0',3000);await askName(ME,true);location.reload()}
  if(r.status===429)toast('요청이 너무 많습니다. 잠시 기다려 주세요','#ff8f00e0',2000);
  return r};
const cleanName=v=>(v||'').trim().replace(/[^\w.\-가-힣]+/g,'_').replace(/^[._]+|[._]+$/g,'').slice(0,40);
function askName(def,needPw){return new Promise(res=>{  // in-page login box: name (+ password)
  let el=$('nameBox');
  if(!el){el=document.createElement('div');el.id='nameBox';
    el.style.cssText='position:fixed;inset:0;background:#000c;display:flex;align-items:center;justify-content:center;z-index:9999';
    el.innerHTML='<div style="background:#263238;padding:22px 26px;border-radius:8px;color:#fff;font:15px sans-serif;width:380px">'+
      '<div style="margin-bottom:10px"><b>라벨링 접속</b><br><small style="color:#90a4ae">라벨이 labels_이름.json 으로 저장되고, 박스에 이름이 표시됩니다. 다른 사람과 겹치지 않게 적어주세요.</small></div>'+
      '<input id="nb_in" autocomplete="username" spellcheck="false" placeholder="이름 (예: 안재현)" style="width:100%;box-sizing:border-box;padding:8px;font-size:15px">'+
      '<input id="nb_pw" type="password" autocomplete="current-password" placeholder="비밀번호" style="width:100%;box-sizing:border-box;padding:8px;font-size:15px;margin-top:8px">'+
      '<div id="nb_err" style="color:#ff8a80;margin-top:6px;min-height:1em"></div>'+
      '<div style="text-align:right;margin-top:6px"><button id="nb_cancel" style="margin-right:8px">취소</button><button id="nb_ok">접속</button></div></div>';
    document.body.appendChild(el)}
  const inp=$('nb_in'),pw=$('nb_pw');inp.value=def||'';pw.value='';pw.style.display=needPw?'':'none';
  $('nb_err').textContent='';$('nb_cancel').style.display=ME&&!reloginOpen?'':'none';
  el.style.display='flex';setTimeout(()=>(def&&needPw?pw:inp).focus(),0);
  const done=v=>{el.style.display='none';res(v)};
  $('nb_ok').onclick=async()=>{const n=cleanName(inp.value);if(!n){$('nb_err').textContent='이름을 입력하세요';return}
    if(needPw){const r=await post('/api/login',{name:n,pw:pw.value});if(!r.ok){$('nb_err').textContent=r.err;pw.select();return}}
    localStorage.setItem('c1_who',n);done(n)};
  $('nb_cancel').onclick=()=>done(ME);
  const key=e=>{e.stopPropagation();if(e.key==='Enter')$('nb_ok').onclick();else if(e.key==='Escape'&&ME&&!reloginOpen)done(ME)};
  inp.onkeydown=key;pw.onkeydown=key})}
function pickDataset(){return new Promise(res=>{  // library mode: list of date folders -> the one to work on
  let el=$('dsBox');
  if(!el){el=document.createElement('div');el.id='dsBox';
    el.style.cssText='position:fixed;inset:0;background:#111;display:flex;align-items:center;justify-content:center;z-index:9998';
    el.innerHTML='<div style="background:#263238;padding:22px 26px;border-radius:8px;color:#fff;font:15px sans-serif;width:440px;max-height:80vh;display:flex;flex-direction:column">'+
      '<div style="margin-bottom:10px"><b>작업할 날짜 폴더</b> <small id="ds_me" style="color:#90a4ae"></small></div>'+
      '<div id="ds_list" style="overflow:auto;flex:1"></div><div id="ds_msg" style="color:#90a4ae;margin-top:8px;min-height:1.2em;font-size:13px"></div></div>';
    document.body.appendChild(el)}
  el.style.display='flex';$('ds_me').textContent='('+ME+')';
  let want=null,t=null;
  const lab={ready:'열려 있음',loading:'불러오는 중',error:'오류',idle:''};
  const draw=async()=>{
    let r;try{r=await (await fetch('/api/datasets')).json()}catch(e){return}
    if(!r.ok)return;
    const L=$('ds_list');L.textContent='';
    if(!r.sets.length)L.textContent='날짜 폴더가 없습니다 (subcam 이 있는 폴더)';
    for(const d of r.sets){const b=document.createElement('button');
      b.style.cssText='display:block;width:100%;text-align:left;padding:9px 12px;margin:4px 0;font-size:15px;cursor:pointer;border-radius:5px;border:1px solid #455a64;background:'+(d.name===want?'#0277bd':'#37474f')+';color:#fff';
      const st=lab[d.state]||'',who=d.who.length?' · 작업 중: '+d.who.join(', '):'';
      b.textContent=d.name;const sm=document.createElement('small');sm.style.color='#b0bec5';sm.textContent=(st?'  '+st:'')+who;b.appendChild(sm);
      b.onclick=async()=>{want=d.name;const o=await post('/api/dsopen',{name:d.name});if(!o.ok){$('ds_msg').textContent=o.err;want=null}draw()};
      L.appendChild(b);
      if(d.name===want){
        if(d.state==='ready'){clearInterval(t);el.style.display='none';sessionStorage.setItem('c1_ds',d.name);res(d.name);return}
        if(d.state==='idle')post('/api/dsopen',{name:d.name});  // remembered folder, server restarted since
        $('ds_msg').textContent=d.state==='error'?'오류: '+d.err:'불러오는 중... '+(d.log||'')+'  (처음 여는 폴더는 몇 분 걸릴 수 있습니다)'}}
    if(want&&!r.sets.some(d=>d.name===want)){want=null;sessionStorage.removeItem('c1_ds')}};
  const saved=sessionStorage.getItem('c1_ds');if(saved)want=saved;  // same tab reloaded: go straight back
  draw();t=setInterval(draw,2000)})}
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
function toast(t,c,ms){const el=$('toast');el.textContent=t;el.style.background=c||'#000c';el.style.display='block';clearTimeout(el._t);el._t=setTimeout(()=>el.style.display='none',ms||700)}
let mode_='setup';

// =================== setup screen ===================
let defaults={};
function showSetup(canGoBack){mode_='setup';$('setup').style.display='block';$('back').style.display=canGoBack?'inline-block':'none';if(playing)setPlay(false)}
function setOpts(o){o=o||{};const d=defaults;
  $('o_count').value=(o.after??d.after)+1;$('o_step_m').value=o.step_m??d.step_m;$('o_before').value=o.before??d.before;$('o_nth').value=o.preview_nth??d.preview_nth}
function renderChk(id,items){$(id).innerHTML=(items||[]).map(i=>`<div class="${i.level}">${i.level==='ok'?'✓':i.level==='warn'?'!':'✗'} ${i.msg}</div>`).join('')}
let chkT=null,chkSeq=0,chkKey='';
const curPaths=()=>({data:$('p_data').value.trim(),main1:$('p_main1').value.trim(),main2:$('p_main2').value.trim(),out:$('p_out').value.trim()});
function check(){clearTimeout(chkT);chkT=setTimeout(async()=>{
  const q=curPaths(),my=++chkSeq;chkKey=JSON.stringify(q);
  const r=await post('/api/check',q);
  if(my!==chkSeq)return;  // a newer check was sent meanwhile - ignore this stale answer
  renderChk('c_data',r.data);renderChk('c_main1',r.main1);renderChk('c_main2',r.main2);renderChk('c_main',r.main);renderChk('c_out',r.out);
  const who=$('p_who').value.trim();renderChk('c_who',[who?{level:'ok',msg:'labels_'+who.replace(/[^\w.\-가-힣]+/g,'_')+'.json'}:{level:'err',msg:'이름을 입력하세요'}]);
  $('start').disabled=!r.ok||!who},250)}
$('p_who').addEventListener('input',()=>check());
// safety net: if a field changed without an input event (browser autofill/restore), re-check
setInterval(()=>{if(mode_==='setup'&&$('setup').style.display!=='none'&&JSON.stringify(curPaths())!==chkKey)check()},1000);
async function dataChanged(){const d=$('p_data').value.trim();if(!d)return check();
  const s=await post('/api/suggest',{data:d});
  if(!$('p_main1').dataset.touched)$('p_main1').value=s.main1||'';
  if(!$('p_main2').dataset.touched)$('p_main2').value=s.main2||'';
  if(s.out&&!$('p_out').dataset.touched)$('p_out').value=s.out;check()}
$('p_data').addEventListener('input',()=>{dataChanged()});$('p_data').addEventListener('change',()=>{dataChanged()});
for(const id of ['p_main1','p_main2','p_out'])for(const ev of ['input','change'])$(id).addEventListener(ev,()=>{$(id).dataset.touched=1;check()});
document.querySelectorAll('[data-browse]').forEach(b=>b.onclick=async()=>{
  const id=b.dataset.browse;b.disabled=true;b.textContent='창 확인…';
  try{const r=await post('/api/browse',{title:b.dataset.title,initial:$(id).value.trim()});
    if(r.path){$(id).value=r.path;if(id==='p_data'){delete $('p_main1').dataset.touched;delete $('p_main2').dataset.touched;delete $('p_out').dataset.touched;await dataChanged()}else{$(id).dataset.touched=1;check()}}}
  finally{b.disabled=false;b.textContent='찾아보기…'}});
$('back').onclick=()=>{$('setup').style.display='none';mode_='review';show()};
$('start').onclick=async()=>{
  $('serr').textContent='';
  const body={data:$('p_data').value.trim(),main1:$('p_main1').value.trim(),main2:$('p_main2').value.trim(),out:$('p_out').value.trim(),who:$('p_who').value.trim(),
    after:Math.max(1,+$('o_count').value||10)-1,step_m:+$('o_step_m').value||2,before:Math.max(0,+$('o_before').value||0),preview_nth:Math.max(1,+$('o_nth').value||4)};
  const r=await post('/api/open',body);if(!r.ok){$('serr').textContent=r.err;return}
  $('start').disabled=true;$('start').textContent='불러오는 중…';$('plog').style.display='block';poll()};
async function poll(){
  const s=await (await fetch('/api/status')).json();
  $('plog').textContent=s.log.join('\n');$('plog').scrollTop=1e9;
  if(s.loading){setTimeout(poll,700);return}
  $('start').disabled=false;$('start').textContent='검토 시작';
  if(s.error){$('serr').textContent='시작하지 못했습니다:\n'+s.error;return}
  if(s.ready){$('setup').style.display='none';startReview()}}

// =================== review screen ===================
let DS='',F=[],MN=[],BEF=0,AFT=9,SM=2,boxes={},memos={};
// saved frames per category (keys = c1 frame names); the _c2 categories go to GT_main_c2 / special_defects_c2
let marks={crack:new Set(),special:new Set(),crack_c2:new Set(),special_c2:new Set()};
let view=[],pos=0,stepM=20,mode='dist',playing=false,fps=3,timer=null,showPv=false,pvT=null,drag=null;
// labeling: CL classes {main,sub}, LB my labels {key:{boxes,c1}}, OT other labelers {key:[{who,boxes}]}
let MR=[],MT=[],CL={main:[],sub:[]},LB={},OT={},WHO='',labC1=new Set(),othC1=new Set(),labN=0,showSt=true;
let subCls=0,mainCls=0,act='sub',undo=[],lastOne=0;  // subCls 0 = old PPT box (no class), 1..N = CL.sub[i-1]
let subCam='c1',HASC2=false;  // which sub camera is shown; frames (F, timeline, marks) are always c1
const img=$('img'),tl=$('tl'),ov=$('ov'),pre=[];
const isM=n=>marks.crack.has(n)||marks.special.has(n);  // c1 saves (old PPT boxes / memo belong to these)
const catOf=base=>subCam==='c2'?base+'_c2':base;          // Space / Q save to the camera being shown
const keep=n=>isM(n)||marks.crack_c2.has(n)||marks.special_c2.has(n)||labC1.has(n)||othC1.has(n);  // always kept in the spaced view (mine + others' labels)
const mkey=k=>'main/'+MN[k],skey=n=>'sub/'+n;
const sn=f=>subCam==='c2'?f.n.replace(/_c1\.jpg$/,'_c2.jpg'):f.n;  // sub image shown for frame f
function toggleCam(){
  if(!HASC2){toast('이 데이터에는 c2 사진이 없습니다','#ff8f00e0',1500);return}
  subCam=subCam==='c1'?'c2':'c1';drag=null;toast('서브 '+subCam.toUpperCase(),'#0277bde0');show()}
const clsOf=(cam,id)=>CL[cam].find(c=>c.id===id)||{ko:id,color:'#ffeb3b'};
function labBoxes(key){return (LB[key]=LB[key]||{boxes:[],c1:null}).boxes}
function rebuildLab(){labC1=new Set();labN=0;for(const k in LB){const v=LB[k];if(v.boxes.length){labN++;if(v.c1)labC1.add(v.c1)}}
  othC1=new Set();for(const k in OT)for(const o of OT[k]){  // c1 frame of other people's boxes (sub keys: derived from the image name)
    const c=o.c1||(k.startsWith('sub/')?k.slice(4).replace(/_c2\.jpg$/,'_c1.jpg'):null);if(c)othC1.add(c)}}
const labT={},labEdit={};  // labEdit[key] = time of my last edit (live sync leaves those keys alone for a while)
let LVER=0,lsT=null,lsBusy=false;
async function labelSync(){  // every 3 s: boxes other people drew / removed since LVER
  if(mode_!=='review'||lsBusy||document.hidden)return;lsBusy=true;
  try{const r=await (await fetch('/api/labels?since='+LVER)).json();
    if(!r.ok)return;
    if(r.ds&&r.ds!==DS){toast('호스트가 다른 데이터를 열었습니다. 다시 불러옵니다','#0277bde0',2000);startReview();return}
    LVER=r.ver;const now=Date.now();let redraw=false;
    const f=cur(),here=new Set([f?skey(sn(f)):'',MV.k!=null?mkey(MV.k):'']);
    const before=othC1.size,names=new Set();
    for(const k in r.ch){const old=JSON.stringify(OT[k]||[]);if(r.ch[k].length)OT[k]=r.ch[k];else delete OT[k];
      if(old!==JSON.stringify(OT[k]||[])){for(const o of (OT[k]||[]))names.add(o.who);if(here.has(k))redraw=true}}
    for(const k in r.mine){if(labT[k]||now-(labEdit[k]||0)<8000)continue;  // my own edit, still being saved
      const cur_=JSON.stringify((LB[k]||{boxes:[]}).boxes),nw=JSON.stringify(r.mine[k].boxes);
      if(cur_!==nw){LB[k]={boxes:r.mine[k].boxes,c1:r.mine[k].c1};if(here.has(k))redraw=true}}
    let mkChanged=false;
    if(r.marks)for(const c in r.marks){const S=new Set(r.marks[c]);if(!marks[c]||S.size!==marks[c].size||r.marks[c].some(x=>!marks[c].has(x))){marks[c]=S;mkChanged=true}}
    rebuildLab();
    if((othC1.size!==before||mkChanged)&&mode!=='all'){const at=view[pos];buildView(at)}
    if(mkChanged&&!drag&&!mdrag&&!playing)show();
    drawTL();
    if(names.size)toast('👥 '+[...names].join(', ')+' 님이 라벨을 바꿨습니다 (파란 표시)','#0277bde0',1500);
    WHOS=r.who||[];
    if(redraw&&!drag&&!mdrag){drawOv();mDraw()}
    $('b_people').textContent='👥 '+(WHOS.length||1);$('b_people').title='라벨을 그린 작업자: '+(WHOS.join(', ')||'-');
  }catch(e){}finally{lsBusy=false}}
let WHOS=[];
function saveLabel(cam,ref,W,H){
  const key=cam==='main'?mkey(ref):skey(ref),e=LB[key]||{boxes:[],c1:null};rebuildLab();labEdit[key]=Date.now();
  clearTimeout(labT[key]);
  labT[key]=setTimeout(async()=>{delete labT[key];
    try{const r=await post('/api/label',{cam,ref,w:W,h:H,boxes:e.boxes,n:e.c1});if(!r.ok)toast('라벨 저장 실패: '+r.err,'#ff8f00e0',1500)}
    catch(err){toast('라벨 저장 실패 (도구 창이 닫혔나요?)','#ff8f00e0',2000)}},300)}
function drawLab(c,b,s,ox,oy,cl,who,mine){  // mine: my box (solid); others dashed. Caption = class · author
  const x=ox+b.x*s,y=oy+b.y*s,w=b.w*s,h=b.h*s;c.save();c.lineWidth=2;c.strokeStyle=cl.color;
  if(!mine){c.setLineDash([5,4]);c.globalAlpha=.75}
  c.strokeRect(x,y,w,h);c.setLineDash([]);c.font='bold 12px sans-serif';
  const t=cl.ko+(who?' · '+who:'');who=mine?null:who;const tw=c.measureText(t).width+6,ty=y<16?y+h:y-16;
  c.fillStyle=who?'#000b':cl.color;c.fillRect(x-1,ty,tw,16);c.fillStyle=who?cl.color:'#000';c.fillText(t,x+2,ty+12);c.restore()}
function renderPal(){
  const sp=(i,txt,col)=>`<span data-p="sub" data-i="${i}" class="${subCls===i?'on':''}" style="border-color:${col};${subCls===i?'background:'+col:''}">${txt}</span>`;
  $('spal').innerHTML='<b>서브</b>'+sp(0,'0 불량표시(PPT)','#ff1744')+CL.sub.map((c,i)=>sp(i+1,`${i+1} ${c.ko}`,c.color)).join('');
  $('mpal').innerHTML='<b>Main</b>'+CL.main.map((c,i)=>`<span data-p="main" data-i="${i}" class="${mainCls===i?'on':''}" style="border-color:${c.color};${mainCls===i?'background:'+c.color:''}">${i+1} ${c.ko}</span>`).join('');
  $('spal').classList.toggle('act',act==='sub');$('mpal').classList.toggle('act',act==='main'&&showPv);
  $('mpal').style.opacity=showPv?1:.4}
$('pals').onclick=e=>{const s=e.target.closest('span[data-p]');if(!s)return;
  if(s.dataset.p==='sub')subCls=+s.dataset.i;else{mainCls=+s.dataset.i;if(!showPv){showPv=true;show()}}act=s.dataset.p;renderPal();saveState()};
function setAct(a){if(act!==a){act=a;renderPal()}}
const U=(kind,n)=>`/img/${kind}/${n}?d=${DS}${DQ()}`;
const CAT={crack:{label:'크랙 GT (c1)',badge:'★ GT',color:'#e53935'},special:{label:'특이 불량 (c1)',badge:'◆ 특이불량',color:'#8e24aa'},
  crack_c2:{label:'크랙 GT (c2)',badge:'★ GT c2',color:'#e53935'},special_c2:{label:'특이 불량 (c2)',badge:'◆ 특이불량 c2',color:'#8e24aa'}};
function fmtT(t){const s=Math.floor(t/1000),ms=t%1000;return String(Math.floor(s/3600)).padStart(2,'0')+':'+String(Math.floor(s/60)%60).padStart(2,'0')+':'+String(s%60).padStart(2,'0')+'.'+String(ms).padStart(3,'0')}
function buildView(keepIdx){
  if(mode==='all'){view=F.map((_,i)=>i)}else{
    view=[];let lastD=-1e9,lastT=-1e9;
    F.forEach((f,i)=>{const hp=f.lat!=null,mk=keep(f.n);
      if(i===0||(hp&&f.d-lastD>=stepM)||(!hp&&f.t-lastT>=3000)||mk){view.push(i);if(!mk||(hp&&f.d-lastD>=stepM)){lastD=f.d;lastT=f.t}}});
  }
  if(keepIdx!=null){let b=0;for(let k=0;k<view.length;k++){if(view[k]<=keepIdx)b=k;else break}pos=b}
  pos=Math.max(0,Math.min(pos,view.length-1));
}
function cur(){return F[view[pos]]}
function show(){
  const f=cur();if(!f)return;
  const wasSplit=document.body.classList.contains('split');
  document.body.classList.toggle('split',showPv);$('mp').classList.toggle('stereo',showSt);
  if(wasSplit!==showPv)requestAnimationFrame(()=>{placeOv();if(MV.img&&!MV.hasView)mFit();mDraw();drawStereoDepth()});
  const src=U('sub',sn(f));
  if(img.getAttribute('src')!==src){img.src=src}else placeOv();
  const kc=catOf('crack'),ks=catOf('special'),mc=marks[kc].has(f.n),ms=marks[ks].has(f.n);  // this camera's saves
  img.style.borderColor=mc?CAT[kc].color:ms?CAT[ks].color:'transparent';
  $('b_cam').innerHTML=`📷 서브 <b style="color:${subCam==='c2'?'#4fc3f7':'#fff'}">${subCam.toUpperCase()}</b>`;
  $('badge').innerHTML=`<span style="background:${subCam==='c2'?'#0277bd':'#455a64'}">${subCam.toUpperCase()}</span>`+(mc?`<span style="background:${CAT[kc].color}">${CAT[kc].badge}</span>`:'')+(ms?`<span style="background:${CAT[ks].color}">${CAT[ks].badge}</span>`:'');
  showMemo();
  // Main panel (full 65 MP image) and stereo: load only after you stop on a frame, never during autoplay
  if(f.n!==mLastN){mLastN=f.n;mOff=0}
  mShow();
  clearTimeout(pvT);
  if(showPv&&showSt){$('simg').style.opacity=.35;
    if(!playing)pvT=setTimeout(()=>{const g=cur();if(!g)return;
      const hasS=!!g.st;
      $('simg').style.display=hasS?'block':'none';$('snone').style.display=hasS?'none':'block';
      SD=null;drawStereoDepth();
      if(hasS){$('simg').onload=()=>{$('simg').style.opacity=1;drawStereoDepth()};$('simg').src=U('stereo',g.n);
        fetch(`/api/stereo_depth/${g.n}?d=${DS}${DQ()}`).then(r=>r.json()).then(r=>{if(cur()===g){SD={n:g.n,...r};drawStereoDepth()}}).catch(()=>{})}},300)}
  for(let k=1;k<=6;k++){const g=F[view[pos+k]];if(g){const im=pre[k]||(pre[k]=new Image());im.src=U('sub',sn(g))}}
  const match=f.m!=null?`Main <b>${MR[f.m]?'RADS':'ADS'}</b> ${MN[f.m]} (${f.dt>=0?'+':''}${f.dt}ms) · 저장: ${BEF?'앞 '+BEF+' + ':''}지금부터 ${AFT+1}장, ${SM}m 간격`:'<span class="warn">Main 매칭 없음</span>';
  const nb=subCam==='c1'?(boxes[f.n]||[]).length:0,nl=(LB[skey(sn(f))]||{boxes:[]}).boxes.length;
  $('info').innerHTML=`<b>${pos+1}/${view.length}</b> (원본 ${view[pos]+1}/${F.length}) · <b>${f.n}</b> · ${fmtT(f.t)} · ${f.v!=null?f.v+' km/h':'속도 ?'} · ${(f.d/1000).toFixed(2)} km · `+
   `${mode==='all'?'<b>전체 프레임</b>':'<b>'+stepM+' m 간격</b>'} · ${playing?'▶ '+fps+'장/s':'⏸'} · `+
   `<b style="color:#ef5350">GT ${subCam} ${marks[kc].size}</b> · <b style="color:#ce93d8">특이 ${subCam} ${marks[ks].size}</b> ·<b style="color:#81c784">라벨 ${labN}장</b> (${WHO})${nb?' · 표시 '+nb:''}${nl?' · 서브 라벨 '+nl:''} · ${match}`;
  renderPal();drawTL();saveState();
}
// ---------- Main labeling panel: zoom / pan / class boxes on the full-resolution Main image ----------
const mview=$('mview'),mcv=$('mcv');
let MV={k:null,img:null,small:null,s:1,ox:0,oy:0,keep:false,hasView:false},mOff=0,mLastN=null,mdrag=null,mpan=null,mLoadT=null;
function mK(){const f=cur();if(!f||f.m==null)return null;return Math.max(0,Math.min(MN.length-1,f.m+mOff))}
function mFit(){const im=MV.img;if(!im)return;const W=mview.clientWidth,H=mview.clientHeight;
  MV.s=Math.min(W/im.naturalWidth,H/im.naturalHeight);MV.ox=(W-im.naturalWidth*MV.s)/2;MV.oy=(H-im.naturalHeight*MV.s)/2;MV.hasView=true}
function mShow(){
  if(!showPv)return;
  const k=mK();mHead();
  if(k===MV.k&&(MV.img||k==null||MV.pend===k)){mDraw();return}
  MV.k=k;MV.img=null;MV.small=null;MV.pend=null;mDraw();clearTimeout(mLoadT);
  if(k==null||playing)return;
  MV.pend=k;
  mLoadT=setTimeout(()=>{if(MV.k!==k)return;const im=new Image();
    im.onload=async()=>{if(MV.k!==k)return;MV.img=im;if(!MV.keep||!MV.hasView)mFit();MV.keep=false;mDraw();mHead();
      try{const sw=Math.min(im.naturalWidth,2400);
        const bm=await createImageBitmap(im,{resizeWidth:sw,resizeHeight:Math.round(im.naturalHeight*sw/im.naturalWidth),resizeQuality:'medium'});
        if(MV.k===k){MV.small=bm;mDraw()}}catch(e){}};
    im.onerror=()=>{if(MV.k===k)$('mmsg').textContent='Main 이미지를 읽지 못했습니다'};
    im.src=`/img/main/${k}?d=${DS}${DQ()}`},250)}
function mStep(d){const f=cur();if(!showPv||!f||f.m==null)return;const nk=Math.max(0,Math.min(MN.length-1,f.m+mOff+d));
  if(nk===f.m+mOff)return;mOff=nk-f.m;MV.keep=true;mShow()}
function mHead(){
  const f=cur(),k=mK();
  if(k==null){$('mhead').innerHTML='<b>Main</b> · 이 시점에 매칭되는 Main 사진이 없습니다';return}
  const key=mkey(k),nb=(LB[key]||{boxes:[]}).boxes.length,no=(OT[key]||[]).length,dt=MT[k]-f.t;
  $('mhead').innerHTML=`<b>Main</b> <span class="src${MR[k]?' r':''}">${MR[k]?'RADS':'ADS'}</span> ${MN[k]} (${dt>=0?'+':''}${dt}ms${mOff?` · ${mOff>0?'+':''}${mOff}장`:''})`+
    ` · 내 박스 <b>${nb}</b>${no?` · 다른 작업자 ${no}명`:''} · <span style="color:#90a4ae">, . 앞뒤 장 · 휠 확대 · 우클릭 드래그 이동 · F/더블클릭 맞춤</span>`}
function mDraw(){
  if(!showPv)return;
  const W=mview.clientWidth,H=mview.clientHeight;if(mcv.width!==W||mcv.height!==H){mcv.width=W;mcv.height=H}
  const c=mcv.getContext('2d'),im=MV.img;c.fillStyle='#000';c.fillRect(0,0,W,H);
  $('mmsg').textContent=MV.k==null?'Main 매칭 없음':!im?(playing?'자동재생 중에는 Main 을 불러오지 않습니다':'Main 불러오는 중…'):'';
  if(!im)return;
  const dw=im.naturalWidth*MV.s,dh=im.naturalHeight*MV.s;
  c.drawImage(MV.small&&dw<=MV.small.width*1.2?MV.small:im,MV.ox,MV.oy,dw,dh);
  const key=mkey(MV.k);
  for(const o of OT[key]||[])for(const b of o.boxes)drawLab(c,b,MV.s,MV.ox,MV.oy,clsOf('main',b.cls),o.who);
  for(const b of (LB[key]||{boxes:[]}).boxes)drawLab(c,b,MV.s,MV.ox,MV.oy,clsOf('main',b.cls),WHO,true);
  if(mdrag){const b=norm(mdrag);c.setLineDash([6,4]);c.lineWidth=2;c.strokeStyle=(CL.main[mainCls]||{}).color||'#ffeb3b';
    c.strokeRect(MV.ox+b.x*MV.s,MV.oy+b.y*MV.s,b.w*MV.s,b.h*MV.s);c.setLineDash([])}}
function mToImg(e){const r=mcv.getBoundingClientRect(),im=MV.img;
  return {x:Math.max(0,Math.min(im.naturalWidth,(e.clientX-r.left-MV.ox)/MV.s)),y:Math.max(0,Math.min(im.naturalHeight,(e.clientY-r.top-MV.oy)/MV.s))}}
function mSave(){saveLabel('main',MV.k,MV.img.naturalWidth,MV.img.naturalHeight);mDraw();mHead();drawTL();show()}
mcv.addEventListener('mousedown',e=>{if(!MV.img)return;e.preventDefault();setAct('main');if(playing)setPlay(false);
  if(e.button===0){const p=mToImg(e);mdrag={a:p,b:p,k:MV.k}}
  else mpan={x:e.clientX,y:e.clientY,ox:MV.ox,oy:MV.oy,moved:false,btn:e.button}});
const BTNBIT=[1,4,2];  // e.button -> bit in e.buttons
window.addEventListener('mousemove',e=>{
  // mouseup can be lost (button released outside the window, focus lost): stop when the button is no longer held
  if(mpan&&!(e.buttons&BTNBIT[mpan.btn]||0)){mpan=null;return}
  if(mdrag&&!(e.buttons&1)){mdrag=null;mDraw();return}
  if(mdrag&&MV.img){mdrag.b=mToImg(e);mDraw()}
  else if(mpan){const dx=e.clientX-mpan.x,dy=e.clientY-mpan.y;if(Math.abs(dx)+Math.abs(dy)>3)mpan.moved=true;
    if(mpan.moved){MV.ox=mpan.ox+dx;MV.oy=mpan.oy+dy;mDraw()}}});
window.addEventListener('mouseup',e=>{
  if(mdrag){const b=norm(mdrag),k=mdrag.k;mdrag=null;
    if(k===MV.k&&MV.img&&b.w*MV.s>=6&&b.h*MV.s>=6&&CL.main[mainCls]){const key=mkey(k);
      labBoxes(key).push({cls:CL.main[mainCls].id,x:Math.round(b.x),y:Math.round(b.y),w:Math.round(b.w),h:Math.round(b.h)});
      LB[key].c1=cur().n;undo.push({t:'lab',cam:'main',ref:k,W:MV.img.naturalWidth,H:MV.img.naturalHeight,key});mSave()}
    else mDraw()}
  if(mpan){const p=mpan;mpan=null;
    if(!p.moved&&p.btn===2&&MV.img){const q=mToImg(e),bs=(LB[mkey(MV.k)]||{boxes:[]}).boxes;
      for(let i=bs.length-1;i>=0;i--){const b=bs[i];if(q.x>=b.x&&q.x<=b.x+b.w&&q.y>=b.y&&q.y<=b.y+b.h){bs.splice(i,1);mSave();break}}}}});
mcv.addEventListener('contextmenu',e=>e.preventDefault());
window.addEventListener('blur',()=>{if(mpan||mdrag){mpan=null;mdrag=null;mDraw()}});
mcv.addEventListener('wheel',e=>{if(!MV.img)return;e.preventDefault();
  const r=mcv.getBoundingClientRect(),cx=e.clientX-r.left,cy=e.clientY-r.top,im=MV.img;
  const lo=Math.min(mcv.width/im.naturalWidth,mcv.height/im.naturalHeight)*0.5,ns=Math.max(lo,Math.min(4,MV.s*(e.deltaY<0?1.25:0.8)));
  MV.ox=cx-(cx-MV.ox)*ns/MV.s;MV.oy=cy-(cy-MV.oy)*ns/MV.s;MV.s=ns;mDraw()},{passive:false});
mcv.addEventListener('dblclick',()=>{mFit();mDraw()});
mview.addEventListener('mouseenter',()=>setAct('main'));
ov.addEventListener('mouseenter',()=>setAct('sub'));
// ---- which of my own boxes is under the mouse (number keys then change its class) ----
let mouseXY=null;
window.addEventListener('mousemove',e=>{mouseXY={clientX:e.clientX,clientY:e.clientY}});
function hoverOwnBox(){
  const e=mouseXY;if(!e||drag||mdrag)return null;
  const pick=(bs,p)=>{let best=-1,area=Infinity;  // smallest box containing the point (nested boxes)
    bs.forEach((b,i)=>{if(p.x>=b.x&&p.x<=b.x+b.w&&p.y>=b.y&&p.y<=b.y+b.h&&b.w*b.h<area){best=i;area=b.w*b.h}});return best};
  if(showPv&&MV.img&&MV.k!=null){const r=mcv.getBoundingClientRect();
    if(e.clientX>=r.left&&e.clientX<=r.right&&e.clientY>=r.top&&e.clientY<=r.bottom){
      const bs=(LB[mkey(MV.k)]||{boxes:[]}).boxes,i=pick(bs,mToImg(e));return i<0?null:{cam:'main',bs,i}}}
  const f=cur(),r=imgRect();
  if(f&&img.naturalWidth&&e.clientX>=r.x&&e.clientX<=r.x+r.w&&e.clientY>=r.y&&e.clientY<=r.y+r.h){
    const ref=sn(f),bs=(LB[skey(ref)]||{boxes:[]}).boxes,i=pick(bs,toNat(e));
    return i<0?null:{cam:'sub',bs,i,ref,W:img.naturalWidth,H:img.naturalHeight}}
  return null}
function undoLast(){
  const u=undo.pop(),f=cur();
  if(!u){const bs=f&&subCam==='c1'&&boxes[f.n];if(bs&&bs.length){bs.pop();changed(f.n);show()}return}
  if(u.t==='old'){const bs=boxes[u.n];if(bs&&bs.length){bs.pop();changed(u.n)}}
  else{const bs=(LB[u.key]||{boxes:[]}).boxes;if(bs.length){bs.pop();saveLabel(u.cam,u.ref,u.W,u.H)}}
  mDraw();mHead();show()}
// ---- stereo distance overlay: boxes from georeference/*_stereo_c1.json, coloured by distance ----
let SD=null;
const SD_LABELS=12;  // label only the nearest N boxes (the rest are drawn without text)
const distColor=m=>m<5?'#ff1744':m<10?'#ff9100':m<15?'#ffea00':'#00e5ff';
function drawStereoDepth(){
  const cv=$('scv'),im=$('simg'),cap=$('sdist'),s=SD;
  const vis=im.style.display!=='none'&&im.complete&&im.naturalWidth>0;
  const w=vis?im.clientWidth:0,h=vis?im.clientHeight:0;
  cv.width=w;cv.height=h;cv.style.width=w+'px';cv.style.height=h+'px';
  cv.style.left=(vis?im.offsetLeft:0)+'px';cv.style.top=(vis?im.offsetTop:0)+'px';
  cap.style.display='none';
  if(!s||!vis)return;
  cap.style.display='block';
  if(!s.ok||!s.c.length){cap.textContent=s.ok?'거리 후보 없음':'스테레오 거리 정보 없음';return}
  const x=cv.getContext('2d'),c=s.c,med=c[Math.floor((c.length-1)/2)].m;
  x.lineWidth=1.5;
  for(const b of c){x.strokeStyle=distColor(b.m);x.strokeRect(b.x*w,b.y*h,b.w*w,b.h*h)}
  x.font='bold 11px sans-serif';x.textBaseline='top';const used=[];
  for(const b of c.slice(0,SD_LABELS)){
    const t=b.m.toFixed(1)+'m',tw=x.measureText(t).width+4,th=13;
    let tx=Math.min(Math.max(0,b.x*w),w-tw),ty=(b.y+b.h)*h+1;if(ty+th>h)ty=Math.max(0,b.y*h-th-1);
    if(used.some(u=>tx<u[0]+u[2]&&u[0]<tx+tw&&ty<u[1]+th&&u[1]<ty+th))continue;  // skip overlapping labels
    used.push([tx,ty,tw]);x.fillStyle='#000b';x.fillRect(tx,ty,tw,th);x.fillStyle=distColor(b.m);x.fillText(t,tx+2,ty+1)}
  cap.innerHTML=`거리 후보 ${c.length}개 · 가장 가까운 <b style="color:${distColor(c[0].m)}">${c[0].m.toFixed(2)} m</b> · 중앙값 ${med.toFixed(1)} m`;
}
addEventListener('resize',()=>drawStereoDepth());
function showMemo(){const f=cur(),m=f&&memos[f.n];$('memo').style.display=m?'block':'none';$('memo').textContent=m?'메모: '+m:''}
// ---------- box drawing overlay ----------
function imgRect(){const r=img.getBoundingClientRect(),b=6;return {x:r.left+b,y:r.top+b,w:Math.max(1,r.width-2*b),h:Math.max(1,r.height-2*b)}}
function placeOv(){if(mode_!=='review'){ov.style.width='0px';return}const r=imgRect();Object.assign(ov.style,{left:r.x+'px',top:r.y+'px',width:r.w+'px',height:r.h+'px'});ov.width=Math.round(r.w);ov.height=Math.round(r.h);drawOv()}
function norm(d){return {x:Math.min(d.a.x,d.b.x),y:Math.min(d.a.y,d.b.y),w:Math.abs(d.a.x-d.b.x),h:Math.abs(d.a.y-d.b.y)}}
function drawOv(){
  const c=ov.getContext('2d');c.clearRect(0,0,ov.width,ov.height);const f=cur();if(!f||!img.naturalWidth)return;
  const s=ov.width/img.naturalWidth;c.lineWidth=3;c.font='bold 16px sans-serif';
  if(subCam==='c1')(boxes[f.n]||[]).forEach((b,i)=>{c.strokeStyle='#ff1744';c.strokeRect(b.x*s,b.y*s,b.w*s,b.h*s);  // old PPT boxes: c1 only
    const ty=b.y*s<20?b.y*s+b.h*s:b.y*s-20;c.fillStyle='#ff1744';c.fillRect(b.x*s-1.5,ty,22,20);c.fillStyle='#fff';c.fillText(i+1,b.x*s+5,ty+16)});
  const sk=skey(sn(f));
  for(const o of OT[sk]||[])for(const b of o.boxes)drawLab(c,b,s,0,0,clsOf('sub',b.cls),o.who);
  for(const b of (LB[sk]||{boxes:[]}).boxes)drawLab(c,b,s,0,0,clsOf('sub',b.cls),WHO,true);
  if(drag){const b=norm(drag);c.setLineDash([6,4]);c.lineWidth=2;c.strokeStyle=subCls?(CL.sub[subCls-1]||{}).color||'#ffeb3b':'#ffeb3b';c.strokeRect(b.x*s,b.y*s,b.w*s,b.h*s);c.setLineDash([])}
}
function toNat(e){const r=imgRect(),s=img.naturalWidth/r.w;return {x:Math.max(0,Math.min(img.naturalWidth,(e.clientX-r.x)*s)),y:Math.max(0,Math.min(img.naturalHeight,(e.clientY-r.y)*s))}}
img.onload=placeOv;
img.onerror=()=>{if(subCam==='c2')toast('이 시점의 c2 사진이 없습니다','#ff8f00e0',1200)};
ov.addEventListener('mousedown',e=>{if(e.button!==0)return;e.preventDefault();
  if(!img.complete||!img.naturalWidth){toast('사진을 불러오는 중입니다','#000c',600);return}  // size unknown yet -> box would land at 0,0
  setAct('sub');if(playing)setPlay(false);const p=toNat(e);drag={a:p,b:p,n:cur().n,s:sn(cur())}});
window.addEventListener('mousemove',e=>{if(!drag)return;if(!(e.buttons&1)){drag=null;drawOv();return}drag.b=toNat(e);drawOv()});
window.addEventListener('blur',()=>{if(drag){drag=null;drawOv()}});
window.addEventListener('mouseup',()=>{if(!drag)return;const b=norm(drag),n=drag.n,sname=drag.s;drag=null;  // n = c1 frame, sname = image drawn on (c1 or c2)
  if(b.w>=8&&b.h>=8){const bx={x:Math.round(b.x),y:Math.round(b.y),w:Math.round(b.w),h:Math.round(b.h)};
    if(!subCls||!CL.sub[subCls-1]){  // old PPT box - c1 only
      if(sname!==n)toast('c2 사진에는 클래스 박스(1~10)만 그릴 수 있습니다','#ff8f00e0',1500);
      else{(boxes[n]=boxes[n]||[]).push(bx);undo.push({t:'old',n});changed(n)}}
    else{const key=skey(sname),W=img.naturalWidth,H=img.naturalHeight;labBoxes(key).push({cls:CL.sub[subCls-1].id,...bx});LB[key].c1=n;
      undo.push({t:'lab',cam:'sub',ref:sname,W,H,key});saveLabel('sub',sname,W,H)}}
  drawOv();show()});
ov.addEventListener('contextmenu',e=>{e.preventDefault();const f=cur(),p=toNat(e),hit=b=>p.x>=b.x&&p.x<=b.x+b.w&&p.y>=b.y&&p.y<=b.y+b.h;
  const lb=(LB[skey(sn(f))]||{boxes:[]}).boxes;
  for(let i=lb.length-1;i>=0;i--)if(hit(lb[i])){lb.splice(i,1);saveLabel('sub',sn(f),img.naturalWidth,img.naturalHeight);show();return}
  const bs=subCam==='c1'?boxes[f.n]||[]:[];
  for(let i=bs.length-1;i>=0;i--){if(hit(bs[i])){bs.splice(i,1);changed(f.n);break}}show()});
function changed(n){if(isM(n))saveAnnot(n)}
// render boxes into the full-resolution sub image (+ one zoomed crop per box) and send to the server
let annChain=Promise.resolve();
function saveAnnot(n){annChain=annChain.then(()=>_saveAnnot(n)).catch(e=>toast('표시 저장 실패: '+e,'#ff8f00e0'))}
async function _saveAnnot(n){
  const bs=(boxes[n]||[]).slice(),memo=memos[n]||'';let image=null;const crops=[];
  if(bs.length){
    const im=new Image();im.src=U('sub',n);await im.decode();
    const W=im.naturalWidth,H=im.naturalHeight,cv=document.createElement('canvas');cv.width=W;cv.height=H;
    const c=cv.getContext('2d');c.drawImage(im,0,0);
    const lw=Math.max(4,Math.round(W/300)),fs=Math.max(18,Math.round(W/50));c.font=`bold ${fs}px sans-serif`;
    bs.forEach((b,i)=>{c.lineWidth=lw;c.strokeStyle='#ff1744';c.strokeRect(b.x,b.y,b.w,b.h);
      const tw=c.measureText(String(i+1)).width+fs*0.6,th=fs*1.3,ty=b.y-th<0?b.y+b.h:b.y-th;
      c.fillStyle='#ff1744';c.fillRect(b.x-lw/2,ty,tw,th);c.fillStyle='#fff';c.fillText(String(i+1),b.x-lw/2+fs*0.3,ty+fs*1.05)});
    image=cv.toDataURL('image/jpeg',0.92);
    for(const b of bs){const m=Math.max(60,Math.max(b.w,b.h)*0.5);
      const x0=Math.max(0,Math.floor(b.x-m)),y0=Math.max(0,Math.floor(b.y-m)),x1=Math.min(W,Math.ceil(b.x+b.w+m)),y1=Math.min(H,Math.ceil(b.y+b.h+m));
      const cc=document.createElement('canvas');cc.width=x1-x0;cc.height=y1-y0;const k=cc.getContext('2d');
      k.drawImage(im,x0,y0,x1-x0,y1-y0,0,0,x1-x0,y1-y0);k.lineWidth=Math.max(3,lw-1);k.strokeStyle='#ff1744';k.strokeRect(b.x-x0,b.y-y0,b.w,b.h);
      crops.push(cc.toDataURL('image/jpeg',0.92))}
  }
  const r=await post('/api/annotate',{n,boxes:bs,memo,image,crops});
  if(!r.ok)toast('표시 저장 실패: '+r.err,'#ff8f00e0');
}
// ---------- marks ----------
function drawTL(){
  const w=tl.clientWidth,h=22;tl.width=w;tl.height=h;const c=tl.getContext('2d');
  c.fillStyle='#2a2a2a';c.fillRect(0,0,w,h);const N=F.length-1||1;
  F.forEach((f,i)=>{const x=Math.round(i/N*w);if(othC1.has(f.n)){c.fillStyle='#4fc3f7';c.fillRect(x,0,2,h)}if(labC1.has(f.n)){c.fillStyle='#66bb6a';c.fillRect(x,0,2,h)}if(marks[catOf('crack')].has(f.n)){c.fillStyle=CAT.crack.color;c.fillRect(x,0,2,h/2)}if(marks[catOf('special')].has(f.n)){c.fillStyle='#ce93d8';c.fillRect(x,h/2,2,h/2)}});
  c.fillStyle='#fff';c.fillRect(Math.round(view[pos]/N*w)-1,0,3,h);
}
tl.onclick=e=>{const r=tl.getBoundingClientRect();buildView(Math.round((e.clientX-r.left)/r.width*(F.length-1)));show()};
function go(d){pos=Math.max(0,Math.min(view.length-1,pos+d));show()}
let busy=false;
async function toggle(base){  // base 'crack' | 'special' -> saved for the camera being shown
  const cat=catOf(base),f=cur();if(!f||busy)return;const S=marks[cat],C=CAT[cat];busy=true;
  try{
    if(S.has(f.n)){const r=await post('/api/unmark',{n:f.n,cat});if(r.ok){S.delete(f.n);toast(C.label+' 해제')}}
    else{toast(C.label+' 저장 중...',C.color+'e0',60000);const r=await post('/api/mark',{n:f.n,cat});
      if(r.ok){S.add(f.n);toast(C.badge+' 저장 (Main '+r.n+'장'+(r.span?', '+r.span+' m':'')+')',C.color+'e0');
        if(cat===base&&((boxes[f.n]||[]).length||memos[f.n]))saveAnnot(f.n)}  // PPT boxes / memo: c1 only
      else toast('실패: '+r.err,'#ff8f00e0',1500)}
  }finally{busy=false}
  show();
}
function setPlay(p){playing=p;clearInterval(timer);if(p)timer=setInterval(()=>{if(pos>=view.length-1){setPlay(false);show();return}go(1)},1000/fps);if(mode_==='review')show()}
function jumpMark(dir){for(let k=pos+dir;k>=0&&k<view.length;k+=dir){if(keep(F[view[k]].n)){pos=k;show();return}}toast('저장/라벨한 사진 없음')}
let stT=null;function saveState(){clearTimeout(stT);stT=setTimeout(()=>post('/api/state',{idx:view[pos],stepM,mode,fps,showSt,subCls,mainCls,subCam}),500)}
$('b_export').onclick=async e=>{const b=e.currentTarget;b.blur();b.disabled=true;
  toast('라벨 내보내는 중... (라벨 있는 사진만 복사)','#000c',600000);
  try{await new Promise(r=>setTimeout(r,500));  // let pending label saves finish
    const r=await post('/api/export',{});toast('',null,1);
    if(r.ok){const t=Object.entries(r.counts).map(([k,v])=>`${k==='main'?'Main (도로 불량)':'서브 (도로 불량)'}: 사진 ${v.images}장, 박스 ${v.boxes}개`).join('\n');
      alert('YOLO 형식으로 내보냈습니다 (모든 작업자 합침):\n'+r.path+'\n\n'+t+(r.missing?`\n\n원본을 찾지 못한 사진 ${r.missing}장은 빠졌습니다`:''))}
    else alert(r.err)}
  catch(err){toast('',null,1);alert('내보내기 실패: '+err)}
  finally{b.disabled=false}};
function toggleHelp(){const el=$('help');el.style.display=el.style.display==='flex'?'none':'flex'}
// toolbar
$('b_help').onclick=e=>{e.currentTarget.blur();toggleHelp()};
$('b_cam').onclick=e=>{e.currentTarget.blur();toggleCam()};
$('b_setup').onclick=async e=>{e.currentTarget.blur();
  if(REMOTE){const n=await askName(ME,true);if(n!==ME){ME=n;location.reload()}return}  // remote: new name = new login
  showSetup(true);check()};
$('b_ds').onclick=e=>{e.currentTarget.blur();sessionStorage.removeItem('c1_ds');location.reload()};
$('b_people').onclick=e=>{e.currentTarget.blur();alert('나: '+WHO+'\n라벨을 그린 작업자: '+(WHOS.join(', ')||'-')+'\n\n다른 사람 박스는 점선으로 보이고 3초마다 새로 고쳐집니다.')};
$('b_folder').onclick=async e=>{e.currentTarget.blur();const r=await post('/api/openfolder',{});if(!r.ok)toast(r.err,'#ff8f00e0',1500)};
async function makePpt(cat,btn){btn.blur();btn.disabled=true;toast('PPT 만드는 중... (박스를 그린 사진만)','#000c',120000);
  try{const r=await post('/api/ppt',{cat});
    if(r.ok){toast('PPT 저장 완료','#2e7d32e0',1500);alert('PPT를 만들었습니다:\n'+r.path)}else{toast('',null,1);alert(r.err)}}
  finally{btn.disabled=false}}
$('b_ppt').onclick=e=>makePpt('crack',e.currentTarget);
$('b_ppt2').onclick=e=>makePpt('special',e.currentTarget);

document.addEventListener('keydown',e=>{
  if(mode_!=='review'||e.target.tagName==='INPUT')return;
  const k=e.key,s=e.shiftKey?10:1,f=cur();
  if(k===' '){e.preventDefault();if(!e.repeat)toggle('crack')}
  else if(k==='q'||k==='Q'){if(!e.repeat)toggle('special')}
  else if(k==='t'||k==='T'){e.preventDefault();if(!f)return;const v=prompt('메모 (PPT 설명용, 예: 가로 균열 / 포트홀)',memos[f.n]||'');if(v!==null){memos[f.n]=v.trim();changed(f.n);show()}}
  else if(k==='Backspace'||((e.ctrlKey||e.metaKey)&&(k==='z'||k==='Z'))){e.preventDefault();undoLast()}
  else if(/^[0-9]$/.test(k)&&!e.ctrlKey&&!e.altKey){let i=+k;const now=Date.now();
    if(i===0&&now-lastOne<700)i=10;  // '1' then '0' typed quickly -> class 10
    lastOne=i===1?now:0;
    const hv=i>=1?hoverOwnBox():null;  // cursor on one of MY boxes -> change that box's class instead
    if(hv){const c=CL[hv.cam][i-1];if(!c)return;const b=hv.bs[hv.i];
      if(b.cls!==c.id){b.cls=c.id;if(hv.cam==='main')mSave();else{saveLabel('sub',hv.ref,hv.W,hv.H);drawOv();show()}}
      toast('박스 클래스 → '+c.ko,c.color+'e0');return}
    if(act==='main'&&showPv){if(i>=1&&i<=CL.main.length){mainCls=i-1;toast('Main: '+CL.main[i-1].ko,CL.main[i-1].color+'e0')}}
    else if(i<=CL.sub.length){subCls=i;toast('서브: '+(i?CL.sub[i-1].ko:'불량 표시 (PPT용)'),(i?CL.sub[i-1].color:'#ff1744')+'e0')}
    renderPal();saveState()}
  else if(k===','||k==='<'){mStep(-1)}
  else if(k==='.'||k==='>'){mStep(1)}
  else if(k==='v'||k==='V'){showSt=!showSt;show();requestAnimationFrame(()=>{if(MV.img)mFit();mDraw();drawStereoDepth()})}
  else if(k==='ArrowRight'||k==='d'||k==='D'){e.preventDefault();go(s)}
  else if(k==='ArrowLeft'||k==='a'||k==='A'){e.preventDefault();go(-s)}
  else if(k==='p'||k==='P')setPlay(!playing)
  else if(k==='+'||k==='='){fps=Math.min(15,fps+1);if(playing)setPlay(true);else show()}
  else if(k==='-'||k==='_'){fps=Math.max(1,fps-1);if(playing)setPlay(true);else show()}
  else if(k===']'){stepM=Math.min(100,stepM+5);buildView(view[pos]);show();toast(stepM+' m 간격')}
  else if(k==='['){stepM=Math.max(5,stepM-5);buildView(view[pos]);show();toast(stepM+' m 간격')}
  else if(k==='Tab'){e.preventDefault();mode=mode==='all'?'dist':'all';buildView(view[pos]);show();toast(mode==='all'?'전체 프레임':stepM+' m 간격')}
  else if((k==='c'||k==='C')&&!e.ctrlKey&&!e.metaKey&&!e.altKey){toggleCam()}
  else if(k==='m'||k==='M'){showPv=!showPv;setAct(showPv?'main':'sub');MV.hasView=false;show()}
  else if((k==='f'||k==='F')&&!e.ctrlKey&&!e.metaKey&&!e.altKey){if(MV.img&&showPv){mFit();mDraw()}}  // reset zoom / pan
  else if(k==='n'||k==='N')jumpMark(1)
  else if(k==='b'||k==='B')jumpMark(-1)
  else if(k==='Home'){pos=0;show()}else if(k==='End'){pos=view.length-1;show()}
  else if(k==='h'||k==='H'||(k==='Escape'&&$('help').style.display==='flex'))toggleHelp()
});
window.onresize=()=>{drawTL();placeOv();if(MV.img)mFit();mDraw()};
async function startReview(){
  $('load').style.display='flex';
  const d=await (await fetch('/api/init')).json();
  DS=d.ds;F=d.n.map((n,i)=>({n,t:d.t[i],d:d.d[i],lat:d.hp[i]?1:null,v:d.v[i],m:d.m[i],dt:d.dt[i],st:d.st[i]}));
  MN=d.mainNames;MR=d.mainRads||[];MT=d.mainT||[];BEF=d.before;AFT=d.after;SM=d.stepMain;
  CL=d.classes||{main:[],sub:[]};WHO=d.labeler||'';LB={};OT=d.others||{};undo=[];LVER=d.ver||0;
  clearInterval(lsT);lsT=setInterval(labelSync,3000);
  for(const k in d.labels||{})LB[k]={boxes:d.labels[k].boxes||[],c1:d.labels[k].c1||null};
  rebuildLab();MV={k:null,img:null,small:null,s:1,ox:0,oy:0,keep:false,hasView:false};mLastN=null;mOff=0;
  marks={};for(const k of ['crack','special','crack_c2','special_c2'])marks[k]=new Set(d.marks[k]||[]);boxes={};memos={};
  for(const k in d.ann){boxes[k]=d.ann[k].boxes;memos[k]=d.ann[k].memo}
  const st=d.state||{};stepM=st.stepM||20;mode=st.mode||'dist';fps=st.fps||3;
  HASC2=!!d.hasC2;subCam=st.subCam==='c2'&&HASC2?'c2':'c1';
  showSt=st.showSt!==false;subCls=Math.min(st.subCls||0,CL.sub.length);mainCls=Math.min(st.mainCls||0,Math.max(0,CL.main.length-1));
  pos=0;buildView(st.idx||0);$('load').style.display='none';mode_='review';
  document.title='서브카메라 이미지 확인 - '+d.root;img.removeAttribute('src');show();
}
// ---------- boot ----------
(async()=>{
  let s=await (await fetch('/api/status')).json();defaults=s.defaults;
  REMOTE=!!s.remote;
  if(REMOTE){
    ME=s.me||'';
    if(!s.authed||!ME)ME=await askName(cleanName(localStorage.getItem('c1_who'))||s.ts_name||'',true);
    $('b_folder').style.display='none';$('b_setup').textContent='👤 이름 바꾸기';$('b_setup').title='작업자 이름 바꾸기';
    $('setup').style.display='none';$('load').style.display='flex';
    if(s.lib){LIBM=true;$('b_ds').style.display='';DSN=await pickDataset();
      $('load').textContent='불러오는 중...';await startReview();document.title=DSN+' - 라벨링 ('+ME+')';return}
    s=await (await fetch('/api/status')).json();
    while(!s.ready){$('load').textContent=s.loading?'호스트 PC 에서 데이터를 불러오는 중입니다...':'호스트 PC 에서 아직 데이터를 열지 않았습니다. 열리면 자동으로 시작합니다.';
      await new Promise(r=>setTimeout(r,3000));s=await (await fetch('/api/status')).json()}
    $('load').textContent='불러오는 중...';startReview();return}
  const p=s.paths||s.last;
  if(p){$('p_data').value=p.data||'';$('p_main1').value=(p.main1??p.main)||'';$('p_main2').value=p.main2||'';$('p_out').value=p.out||'';$('p_who').value=p.who||''}
  setOpts(p);
  if(s.ready)startReview();
  else{showSetup(false);check();if(s.loading){$('start').disabled=true;$('start').textContent='불러오는 중…';$('plog').style.display='block';poll()}}
})();
</script></body></html>'''


def main():
    ap = argparse.ArgumentParser(description='Run without arguments and choose the folders on screen.')
    ap.add_argument('root', nargs='?', default=None, help='(optional) data folder to open right away')
    ap.add_argument('--main', default=None, help=r'Main camera folder (default E:\ADS\main\YYYY_MM_DD)')
    ap.add_argument('--main2', default=None, help='second Main folder (ADS date folder or RADS maincam folder)')
    ap.add_argument('--out-base', default=None, help='results go to OUT_BASE\\<date folder>')
    ap.add_argument('--out', default=None,
                    help='results folder (default with only a data folder: <data>/<data name>_불량)')
    for k, v in OPTION_DEFAULTS.items():
        ap.add_argument('--' + k.replace('_', '-'), type=type(v), default=v)
    ap.add_argument('--who', default='', help='labeler name (label file name)')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--host', default='127.0.0.1',
                    help='address to listen on. Keep 127.0.0.1 with "tailscale serve 8765" (recommended); '
                         '0.0.0.0 lets other PCs on the network connect directly')
    ap.add_argument('--key', default=None,
                    help=f'password for browsers on other PCs (default: {KEY_FILE}, else {DEFAULT_KEY}; "" = none)')
    ap.add_argument('--allow-funnel', action='store_true',
                    help='also answer requests that come through tailscale funnel (public internet). Off by default')
    ap.add_argument('--allow-host', action='append', default=[],
                    help='extra host name allowed in the Host header (besides localhost, *.ts.net, IPs)')
    ap.add_argument('--no-browser', action='store_true')
    a = ap.parse_args()
    APP['key'] = (a.key if a.key is not None else default_key()).strip()
    APP['allow_funnel'] = a.allow_funnel
    # extra host names: --allow-host, plus ~/.c1_review/allow_hosts.txt (one per line), so the launcher keeps them
    try:
        saved = [x.strip() for x in (KEY_FILE.parent / 'allow_hosts.txt').read_text(encoding='utf-8').splitlines()]
    except OSError:
        saved = []
    APP['allow_hosts'] = tuple(sorted({h.lower() for h in a.allow_host + saved if h and not h.startswith('#')}))
    if APP['allow_hosts']:
        print('허용된 외부 주소: ' + ', '.join(APP['allow_hosts']))
    _load_sessions()
    url = f'http://127.0.0.1:{a.port}/'
    try:
        srv = Server((a.host, a.port), H)
    except OSError:
        print(f'이미 실행 중입니다. 브라우저에서 {url} 를 엽니다.')
        if not a.no_browser:
            webbrowser.open(url)
        return
    if a.root and is_library(a.root):  # parent folder with date folders: each person picks one after login
        LIB.update(root=Path(a.root).resolve(), out_base=a.out_base,
                   opts={k: getattr(a, k) for k in OPTION_DEFAULTS})
        if not APP['key']:
            print('오류: 비밀번호가 없습니다. --key 또는 ~/.c1_review/password.txt 로 정하세요')
            return
        print(f'날짜 폴더 {len(lib_names())}개: {LIB["root"]}  (접속 후 폴더를 고릅니다)')
    elif a.root:  # command-line shortcut, same as filling the setup screen
        root = Path(a.root)
        sg = suggest(str(root))
        main_dir = a.main or sg['main']
        if not main_dir and re.fullmatch(r'\d{8}', root.name):
            n = root.name
            guess = Path(r'E:\ADS\main') / f'{n[:4]}_{n[4:6]}_{n[6:]}'
            main_dir = str(guess) if guess.is_dir() else ''  # <data>/maincam is always read as well
        out = a.out or (str(Path(a.out_base) / root.name) if a.out_base else str(root / f'{root.name}_불량'))
        p = {'data': str(root), 'main1': main_dir or '', 'main2': a.main2 or '', 'out': out,
             'who': a.who or (load_settings().get('last') or {}).get('who') or 'host',
             **{k: getattr(a, k) for k in OPTION_DEFAULTS}}
        APP['loading'] = True
        threading.Thread(target=open_dataset, args=(p,), daemon=True).start()
    print(f'서브카메라 이미지 확인: {url}\n(이 창을 닫으면 도구가 종료됩니다)')
    print(f'여러 명이 접속하려면: tailscale serve --bg {a.port}  (같은 tailnet 사용자만)'
          + ('\n다른 PC 접속: 이름 + 비밀번호 입력' if APP['key'] else '\n(비밀번호 없음 - 주소를 아는 사람은 누구나 접속 가능)')
          + ('\n주의: 비밀번호가 짧습니다. --key 로 8자 이상을 권장합니다' if APP['key'] and len(APP['key']) < 8 else '')
          + ('' if a.allow_funnel else '\n인터넷 공개(funnel) 접속은 막혀 있습니다'))
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
