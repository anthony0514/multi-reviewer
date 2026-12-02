"""multi-reviewer: several people edit YOLO labels of the same image folders through a browser.

Folders (always next to this repository, created when missing):
    images/<top>/<sub>/<image>.jpg          images to label (main images only; subcam/ and .files are skipped)
    images/<top>/<sub>/<image>.txt          YOLO label of that image - everyone's boxes in ONE file
    images/<top>/<sub>/classes.txt          class order of the YOLO indexes in that folder
    images/<top>/<sub>/frames.csv           (optional) offsets written by the old extraction tool
    logs/<top>/<sub>/edits.jsonl            who changed what, one line per edit (also: who drew each box)

Run:  python src/reviewer.py [--port 8765] [--host 0.0.0.0]
Everyone logs in with a name + the password in ~/.c1_review/password.txt (or C1_REVIEW_KEY / --key).
Python standard library only.
"""
import argparse, csv, hashlib, hmac, json, os, re, secrets, socket, subprocess, sys, threading, time, unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BASE = Path(__file__).resolve().parent.parent
IMAGES = BASE / 'images'
LOGS = BASE / 'logs'
TOOL_DIR = Path(__file__).resolve().parent
CONF = Path.home() / '.c1_review'
KEY_FILE = CONF / 'password.txt'
SESSIONS_FILE = CONF / 'sessions.json'
IMG_EXT = ('.jpg', '.jpeg', '.png')
SKIP_DIRS = {'sensor'}            # sub folders of a frame folder that hold no images to label
MAX_BOXES = 500
APP = {'key': '', 'allow_hosts': (), 'allow_funnel': False}


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def safe_name(s):
    """Labeler name -> safe text (Korean kept). NFC: macOS gives decomposed Korean, which would look like another name."""
    s = unicodedata.normalize('NFC', s or '')
    return re.sub(r'[^\w.-]+', '_', s.strip()).strip('._')[:40]


def default_key():
    if os.environ.get('C1_REVIEW_KEY') is not None:
        return os.environ['C1_REVIEW_KEY']
    try:
        return KEY_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


# ---------------- classes ----------------
_DEFAULT_CLASSES = [  # road surface defects (1차 라벨링 10 classes, FHWA LTPP)
    {'id': 'pothole', 'ko': '포트홀', 'color': '#ff4081'},
    {'id': 'longitudinal_crack', 'ko': '종방향 균열', 'color': '#ff5252'},
    {'id': 'transverse_crack', 'ko': '횡방향 균열', 'color': '#ffab40'},
    {'id': 'block_crack', 'ko': '블록 균열', 'color': '#b2ff59'},
    {'id': 'alligator_crack', 'ko': '거북등 균열', 'color': '#ffd740'},
    {'id': 'joint_crack', 'ko': '이음부 균열', 'color': '#40c4ff'},
    {'id': 'other_crack', 'ko': '기타 균열', 'color': '#b388ff'},
    {'id': 'water_ponding', 'ko': '물고임', 'color': '#18ffff'},
    {'id': 'rutting', 'ko': '러팅', 'color': '#e040fb'},
    {'id': 'patching', 'ko': '패칭', 'color': '#ffffff'},
]


def load_classes():
    """src/classes.json: [{id, ko, color}] (the old {"main": [...], "sub": [...]} form also works).
    'id' is what goes into classes.txt - keep it once labeling has started; names / colours may change."""
    try:
        d = json.loads((TOOL_DIR / 'classes.json').read_text(encoding='utf-8'))
        if isinstance(d, dict):
            d = d.get('classes') or d.get('main') or []
        res = [c for c in d if isinstance(c, dict) and re.fullmatch(r'[\w.-]{1,60}', str(c.get('id', '')))]
        if res:
            return res
    except (OSError, ValueError):
        pass
    return _DEFAULT_CLASSES


# ---------------- folders / labels ----------------
_LOCKS = {}
_LOCKS_LOCK = threading.Lock()


def folder_lock(top, sub):
    with _LOCKS_LOCK:
        return _LOCKS.setdefault((top, sub), threading.Lock())


def nfc(s):
    return unicodedata.normalize('NFC', s)


def _visible_dirs(p):
    try:
        return sorted(nfc(e.name) for e in os.scandir(p) if e.is_dir() and not e.name.startswith(('.', '_')))
    except OSError:
        return []


def list_tops():
    return _visible_dirs(IMAGES)


def list_subs(top):
    return _visible_dirs(IMAGES / top) if top in list_tops() else []


def sub_dir(top, sub):
    """images/<top>/<sub> for names that really exist there (never a path from the browser as-is)."""
    if top not in list_tops() or sub not in list_subs(top):
        return None
    return IMAGES / top / sub


def list_images(D):
    """Main image files of one frame folder (no sub folders such as subcam/, no names starting with '.').
    Returns file names."""
    try:
        ents = sorted(os.scandir(D), key=lambda e: e.name)
    except OSError:
        return []
    return [nfc(e.name) for e in ents
            if e.is_file() and not e.name.startswith('.') and e.name.lower().endswith(IMG_EXT)]


def image_path(top, sub, rel):
    D = sub_dir(top, sub)
    if D is None or rel not in list_images(D):
        return None
    return D / rel


def read_frames_csv(D):
    """frames.csv of the old extraction tool -> {rel: {'off': frame offset, 'dist': metres}}."""
    res = {}
    try:
        with open(D / 'frames.csv', encoding='utf-8-sig', newline='') as fh:
            for r in csv.DictReader(fh):
                f = (r.get('file') or '').replace('\\', '/')
                if f:
                    res[f] = {'cam': r.get('camera') or '', 'off': r.get('frame_offset') or '',
                              'dist': r.get('dist_offset_m') or ''}
    except (OSError, ValueError):
        pass
    return res


def read_class_ids(folder):
    """Class order (YOLO index -> id) of one image folder: its classes.txt, else src/classes.json."""
    try:
        ids = [x.strip() for x in (folder / 'classes.txt').read_text(encoding='utf-8').splitlines() if x.strip()]
        if ids:
            return ids
    except OSError:
        pass
    return [c['id'] for c in load_classes()]


def f6(v):
    return f'{float(v):.6f}'


def box_key(b):
    return (b['c'], f6(b['cx']), f6(b['cy']), f6(b['w']), f6(b['h']))


def read_label(img):
    """YOLO txt next to an image -> (boxes [{c, cx, cy, w, h}], version). version '' = no file."""
    txt = img.with_suffix('.txt')
    try:
        raw = txt.read_bytes()
    except OSError:
        return [], ''
    ids = read_class_ids(img.parent)
    boxes = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        p = line.split()
        if len(p) < 5:
            continue
        try:
            i, cx, cy, w, h = int(float(p[0])), *map(float, p[1:5])
        except ValueError:
            continue
        boxes.append({'c': ids[i] if 0 <= i < len(ids) else f'class{i}', 'cx': cx, 'cy': cy, 'w': w, 'h': h})
    return boxes, hashlib.sha1(raw).hexdigest()[:12]


def _atomic_write(p, text):
    tmp = p.with_name(p.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(text)
    os.replace(tmp, p)


def write_label(img, boxes):
    txt = img.with_suffix('.txt')
    if not boxes:
        try:
            txt.unlink()
        except OSError:
            pass
        return ''
    ids0 = read_class_ids(img.parent)
    ids = list(ids0)

    def index(c):
        if c in ids:
            return ids.index(c)
        m = re.fullmatch(r'class(\d+)', c)   # index that classes.txt has no name for: keep the number
        if m and int(m.group(1)) >= len(ids):
            return int(m.group(1))
        ids.append(c)
        return len(ids) - 1
    lines = [f"{index(b['c'])} {f6(b['cx'])} {f6(b['cy'])} {f6(b['w'])} {f6(b['h'])}\n" for b in boxes]
    if ids != ids0 or not (img.parent / 'classes.txt').is_file():
        _atomic_write(img.parent / 'classes.txt', '\n'.join(ids) + '\n')
    text = ''.join(lines)
    _atomic_write(txt, text)
    return hashlib.sha1(text.encode()).hexdigest()[:12]


# ---------------- logs: who changed what ----------------
_LOGCACHE = {}  # (top, sub) -> (size, mtime, {img: [after boxes with 'by']}, [entries])


def log_file(top, sub):
    return LOGS / top / sub / 'edits.jsonl'


def checks_file(top):
    return LOGS / top / 'checks.json'


def read_checks(top):
    """{who: {sub folder: time checked}} - each person's own "I finished this folder" marks (V key)."""
    try:
        d = json.loads(checks_file(top).read_text(encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


_CHK_LOCK = threading.Lock()


def set_check(top, sub, who, on):
    if sub_dir(top, sub) is None:
        return {'ok': False, 'err': '그런 폴더가 없습니다'}
    with _CHK_LOCK:
        d = read_checks(top)
        mine = d.setdefault(who, {})
        if on:
            mine[sub] = time.strftime('%Y-%m-%d %H:%M:%S')
        else:
            mine.pop(sub, None)
        p = checks_file(top)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=0), encoding='utf-8')
        os.replace(tmp, p)
    return {'ok': True, 'checked': sorted(mine)}


def read_log(top, sub):
    """-> ({img: last 'after' list}, all entries). Cached until the file changes."""
    p = log_file(top, sub)
    try:
        st = p.stat()
    except OSError:
        return {}, []
    c = _LOGCACHE.get((top, sub))
    if c and c[0] == st.st_size and c[1] == st.st_mtime_ns:
        return c[2], c[3]
    last, ents = {}, []
    with open(p, encoding='utf-8') as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ents.append(e)
            if isinstance(e.get('after'), list) and e.get('img'):
                last[e['img']] = e['after']
    _LOGCACHE[(top, sub)] = (st.st_size, st.st_mtime_ns, last, ents)
    return last, ents


def attribute(boxes, after):
    """Give each box the name of who drew it, from the last logged state of that image ('' = unknown /
    drawn before logging started)."""
    who = {}
    for a in after or []:
        try:
            who.setdefault((a[0], f6(a[1]), f6(a[2]), f6(a[3]), f6(a[4])), a[5])
        except (IndexError, TypeError, ValueError):
            pass
    for b in boxes:
        b['by'] = who.get(box_key(b), '')
    return boxes


def append_log(top, sub, entry):
    p = log_file(top, sub)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, 'a', encoding='utf-8', newline='\n') as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + '\n')


# ---------------- folder views for the page ----------------
ACTIVE = {}  # (top, sub) -> {who: last seen}
WHERE = {}   # who -> (top, sub, image, last seen): which image each person is looking at
SEEN_SEC = 20


def people():
    """Everyone seen in the last SEEN_SEC seconds and the image they are on (with its 1-based number)."""
    now, res = time.time(), []
    for who, (top, sub, f, t) in sorted(WHERE.items()):
        if now - t >= SEEN_SEC:
            continue
        D = sub_dir(top, sub)
        rels = list_images(D) if D else []
        res.append({'who': who, 'top': top, 'sub': sub, 'f': f if f in rels else '',
                    'idx': rels.index(f) + 1 if f in rels else 0, 'n': len(rels), 'ago': int(now - t)})
    return res


def here(top, sub, me):
    """Other people in this folder and their image."""
    now = time.time()
    return [{'who': w, 'f': f} for w, (t0, s0, f, t) in sorted(WHERE.items())
            if w != me and t0 == top and s0 == sub and now - t < SEEN_SEC]


def active_names(match):
    now = time.time()
    return sorted({w for k, d in ACTIVE.items() if match(k) for w, t in d.items() if now - t < 20})


def folder_signature(top, sub):
    D = sub_dir(top, sub)
    h = hashlib.sha1()
    for rel in list_images(D):
        try:
            st = (D / rel).with_suffix('.txt').stat()
            h.update(f'{rel}|{st.st_mtime_ns}|{st.st_size};'.encode())
        except OSError:
            h.update(f'{rel}|-;'.encode())
    try:
        st = log_file(top, sub).stat()
        h.update(f'log|{st.st_size}|{st.st_mtime_ns}'.encode())
    except OSError:
        pass
    return h.hexdigest()[:16]


def folder_view(top, sub):
    D = sub_dir(top, sub)
    frames = read_frames_csv(D)
    last, _ = read_log(top, sub)
    imgs = []
    for rel in list_images(D):
        boxes, ver = read_label(D / rel)
        fr = frames.get(rel, {})
        imgs.append({'f': rel, 'ver': ver, 'boxes': attribute(boxes, last.get(rel)),
                     'off': fr.get('off', ''), 'dist': fr.get('dist', '')})
    return {'ok': True, 'top': top, 'sub': sub, 'v': folder_signature(top, sub), 'images': imgs}


_SUBCACHE = {}  # (top, sub) -> (signature, summary)


def sub_summary(top, sub):
    sig = folder_signature(top, sub)
    c = _SUBCACHE.get((top, sub))
    if c and c[0] == sig:
        return c[1]
    D = sub_dir(top, sub)
    rels = list_images(D)
    n_lab = n_box = 0
    for rel in rels:
        b, _ = read_label(D / rel)
        if b:
            n_lab += 1
            n_box += len(b)
    _, ents = read_log(top, sub)
    s = {'name': sub, 'n_img': len(rels), 'n_lab': n_lab, 'n_box': n_box,
         'editors': sorted({e.get('who') for e in ents if e.get('who')})}
    _SUBCACHE[(top, sub)] = (sig, s)
    return s


def save_label(top, sub, rel, boxes, base, who):
    img = image_path(top, sub, rel)
    if img is None:
        log(f'저장 거부 ({who}): 목록에 없는 사진 {top}/{sub}/{rel}  (images: {IMAGES})')
        return {'ok': False, 'missing': True, 'err': f'이 서버에 그 사진이 없습니다: {sub}/{rel}. 폴더를 다시 불러옵니다'}
    if not isinstance(boxes, list) or len(boxes) > MAX_BOXES:
        return {'ok': False, 'err': '박스 목록이 잘못되었습니다'}
    clean = []
    for b in boxes:
        try:
            c = str(b['c'])
            x, y, w, h = (min(1.0, max(0.0, float(b[k]))) for k in ('x', 'y', 'w', 'h'))
        except (KeyError, TypeError, ValueError):
            return {'ok': False, 'err': '박스 값이 잘못되었습니다'}
        if not re.fullmatch(r'[\w.-]{1,60}', c):
            return {'ok': False, 'err': '클래스 이름이 잘못되었습니다'}
        w, h = min(w, 1.0 - x), min(h, 1.0 - y)
        if w <= 0 or h <= 0:
            continue
        fr = b.get('from')
        clean.append({'c': c, 'cx': x + w / 2, 'cy': y + h / 2, 'w': w, 'h': h,
                      'from': fr if isinstance(fr, int) and not isinstance(fr, bool) else None})
    with folder_lock(top, sub):
        old, ver = read_label(img)
        last, _ = read_log(top, sub)
        attribute(old, last.get(rel))
        if (base or '') != ver:  # someone else saved this image after this browser loaded it
            return {'ok': False, 'conflict': True, 'ver': ver, 'boxes': old,
                    'err': '다른 사람이 먼저 이 사진을 고쳤습니다. 최신 내용으로 다시 불러왔습니다'}
        prev, used = {box_key(b): b.get('by', '') for b in old}, set()
        for b in clean:
            fr = b.pop('from', None)
            if fr is not None and 0 <= fr < len(old) and fr not in used:  # moved / retyped: same box, same author
                used.add(fr)
                b['by'] = old[fr].get('by', '')
            else:
                b['by'] = prev.get(box_key(b), who)  # unchanged boxes keep their author
        new_ver = write_label(img, clean)
        okeys, nkeys = {box_key(b) for b in old}, {box_key(b) for b in clean}
        row = lambda b: [b['c'], round(b['cx'], 6), round(b['cy'], 6), round(b['w'], 6), round(b['h'], 6), b.get('by', '')]
        added, removed = len(nkeys - okeys), len(okeys - nkeys)
        if added or removed:
            act = 'add' if not removed else 'delete' if not added else 'edit'
            append_log(top, sub, {'t': time.strftime('%Y-%m-%d %H:%M:%S'), 'who': who, 'img': rel, 'action': act,
                                  'added': added, 'removed': removed,
                                  'before': [row(b) for b in old], 'after': [row(b) for b in clean]})
    return {'ok': True, 'ver': new_ver, 'boxes': clean}


# ---------------- self update: restart on code change, git pull, page version ----------------
CODE = Path(__file__).resolve()
BUILD = hashlib.sha1(CODE.read_bytes()).hexdigest()[:10]   # code this process runs
RESTART_CODE = 3                                           # child exit code = "start me again"
_STOP = {'restart': False}


def build_tag():
    """Version the pages compare: running code + classes.json (pages reload when either changes)."""
    try:
        c = hashlib.sha1((TOOL_DIR / 'classes.json').read_bytes()).hexdigest()[:6]
    except OSError:
        c = '-'
    return f'{BUILD}.{c}'


def _code_sig():
    st = CODE.stat()
    return st.st_mtime_ns, st.st_size


def watch_code(srv):
    """When reviewer.py changes (git pull, edit): check it compiles, then stop so the supervisor starts it again.
    A file with errors is left alone and the current server keeps running."""
    seen = _code_sig()
    while True:
        time.sleep(2)
        try:
            now = _code_sig()
        except OSError:
            continue
        if now == seen:
            continue
        time.sleep(1.5)  # let the writer finish
        try:
            seen = _code_sig()
            new = CODE.read_bytes()
            compile(new, str(CODE), 'exec')
        except (OSError, SyntaxError, ValueError) as e:
            log(f'코드가 바뀌었지만 오류가 있어 다시 시작하지 않습니다 (지금 서버 유지): {e}')
            continue
        if hashlib.sha1(new).hexdigest()[:10] == BUILD:
            continue  # same content (touched only)
        log('코드가 바뀌어 서버를 다시 시작합니다...')
        _STOP['restart'] = True
        srv.shutdown()
        return


def git(*args, timeout=90):
    return subprocess.run(['git', '-C', str(BASE), *args], capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=timeout)


def git_pull_once():
    """Fast-forward to the upstream branch when it has new commits. Returns a short message or ''."""
    if not (BASE / '.git').exists():
        return ''
    if git('fetch', '--quiet').returncode:
        return ''
    head = git('rev-parse', 'HEAD').stdout.strip()
    up = git('rev-parse', '@{u}').stdout.strip()
    if not up or not head or head == up:
        return ''
    if git('merge-base', 'HEAD', '@{u}').stdout.strip() != head:
        return '자동 업데이트 건너뜀: 이 PC 에만 있는 커밋이 있습니다 (git status 확인)'
    r = git('pull', '--ff-only', '--quiet')
    if r.returncode:
        return '자동 업데이트 실패: ' + (r.stderr.strip().splitlines() or ['?'])[-1][:200]
    return f'자동 업데이트: {head[:7]} -> {up[:7]}'


def auto_pull(every):
    while True:
        time.sleep(every)
        try:
            msg = git_pull_once()
        except FileNotFoundError:
            log('git 을 찾을 수 없어 자동 업데이트를 끕니다')
            return
        except (OSError, subprocess.SubprocessError) as e:
            msg = f'자동 업데이트 확인 실패: {e}'
        if msg:
            log(msg)


def supervise(argv):
    """run.bat starts this: run the server as a child process and start it again whenever it asks
    (code changed). If new code fails to start, try again every 30 s (pulling fixes) instead of giving up."""
    restarted = False
    while True:
        t0 = time.time()
        try:
            rc = subprocess.call([sys.executable, str(CODE), '--child', *argv])
        except KeyboardInterrupt:
            return 0
        if rc == RESTART_CODE:
            print(time.strftime('%H:%M:%S'), '새 코드로 다시 시작합니다', flush=True)
            restarted = True
            continue
        if restarted and rc not in (0, None) and time.time() - t0 < 60:
            print(time.strftime('%H:%M:%S'), f'새 코드가 시작되지 않았습니다 (종료 코드 {rc}). 30초 뒤 업데이트를 확인하고 다시 시도합니다',
                  flush=True)
            try:
                time.sleep(30)
                msg = git_pull_once()
                if msg:
                    print(time.strftime('%H:%M:%S'), msg, flush=True)
            except KeyboardInterrupt:
                return 0
            except (OSError, subprocess.SubprocessError):
                pass
            continue
        return rc


# ---------------- protection for a server reachable from other PCs ----------------
SESSION_DAYS = 30
LOGIN_FAIL_MAX, LOGIN_FAIL_LOCK = 5, 15 * 60      # 5 wrong passwords from one person -> 15 min lock
LOGIN_FAIL_GLOBAL = 30                             # 30 wrong passwords from anyone in 15 min -> logins closed 15 min
MAX_BODY = 1 << 20
RATE = {'get': (80, 400), 'post': (20, 80)}        # (per second, burst) per person
MAX_CONN = 96
_SEC = threading.Lock()
_sessions, _fails, _buckets = {}, {}, {}


def _key_tag():
    return hashlib.sha256(('c1review|' + (APP.get('key') or '')).encode()).hexdigest()[:16]


def _load_sessions():
    try:
        with open(SESSIONS_FILE, encoding='utf-8') as fh:
            d = json.load(fh)
        if d.get('_k') != _key_tag():   # password changed -> everyone logs in again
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
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, SESSIONS_FILE)
    except OSError:
        pass


def _rate_ok(client, kind):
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
        if len(_buckets) > 5000:
            for k in [k for k, v in _buckets.items() if now - v[1] > 600]:
                _buckets.pop(k, None)
        return True


OUR_SCRIPTS = ('reviewer.py', 'c1_review.py')


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, timeout=15).stdout.decode('utf-8', 'replace')


def port_owner(port):
    """PID of the process listening on this TCP port, or None."""
    try:
        if os.name == 'nt':
            for line in _run(['netstat', '-ano', '-p', 'TCP']).splitlines():
                p = line.split()
                if (len(p) >= 5 and p[1].rsplit(':', 1)[-1] == str(port)
                        and (p[3].upper() == 'LISTENING' or p[2] in ('0.0.0.0:0', '[::]:0'))):
                    return int(p[4])
            return None
        out = _run(['lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-t']).split()
        return int(out[0]) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def proc_info(pid):
    """(parent pid, command line) of a process; (0, '') when unknown."""
    try:
        if os.name == 'nt':
            out = _run(['powershell', '-NoProfile', '-Command',
                        f'$p = Get-CimInstance Win32_Process -Filter "ProcessId={int(pid)}"; '
                        f'if ($p) {{ "$($p.ParentProcessId)`t$($p.CommandLine)" }}']).strip()
            pp, _, cmd = out.partition('\t')
        else:
            pp, _, cmd = _run(['ps', '-o', 'ppid=,command=', '-p', str(int(pid))]).strip().partition(' ')
        return int(pp.strip() or 0), cmd.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0, ''


def kill_pid(pid):
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)], capture_output=True, timeout=15)
        else:
            os.kill(pid, 15)
    except (OSError, subprocess.SubprocessError):
        pass


def free_port(port):
    """Port taken? If it is an old multi-reviewer (or c1_review) server, stop it - and its supervisor, so that one
    does not start it again - and wait until the port is free. Anything else is left alone. True = port is free."""
    pid = port_owner(port)
    if not pid:
        return True
    if pid == os.getpid():
        return False
    ppid, cmd = proc_info(pid)
    if not any(x in cmd for x in OUR_SCRIPTS):
        print(f'포트 {port} 를 다른 프로그램(PID {pid})이 쓰고 있어서 끄지 않았습니다: {cmd[:160] or "?"}', flush=True)
        return False
    targets = [pid]
    if ppid and ppid not in (os.getpid(), os.getppid()):
        _, pcmd = proc_info(ppid)
        if any(x in pcmd for x in OUR_SCRIPTS):
            targets.insert(0, ppid)
    print(time.strftime('%H:%M:%S'), f'포트 {port} 를 이전 서버가 쓰고 있어서 끕니다 (PID {", ".join(map(str, targets))})',
          flush=True)
    for t in targets:
        kill_pid(t)
    for _ in range(30):
        time.sleep(0.5)
        if not port_owner(port):
            time.sleep(0.5)
            return True
    return False


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on simultaneous connections."""
    daemon_threads = True
    request_queue_size = 64
    # On Windows SO_REUSEADDR lets a SECOND server bind the same port and requests get split between the two
    # (one may have other files -> "no such image"). Bind exclusively there so a second start fails clearly.
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt' and hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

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
    timeout = 20
    server_version = 'reviewer'
    sys_version = ''

    def log_message(self, *a):
        pass

    def _client(self):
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
        """Refuse foreign Host names (DNS rebinding)."""
        host = (self.headers.get('Host') or '').strip().lower()
        name = host.rsplit(':', 1)[0].strip('[]') if host.count(':') <= 1 or host.startswith('[') else host
        if not name:
            return False
        if name in ('localhost', '127.0.0.1', '::1') or name.endswith('.ts.net') or '.' not in name:
            return True
        if re.fullmatch(r'[\d.]+', name) or ':' in name:
            return True
        return name in APP['allow_hosts']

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

    def _who(self):
        ses = self._session()
        return safe_name(ses['name']) if ses else ''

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
        if not hmac.compare_digest(pw.encode(), APP['key'].encode()):
            with _SEC:
                _fails.setdefault(client, []).append(now)
            log(f'로그인 실패: {client} (이름 {name})')
            time.sleep(1.0)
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
        if self.headers.get('Tailscale-Funnel-Request') and not APP['allow_funnel']:
            self._send(403, {'err': 'public (funnel) access is turned off'})
            return True
        if not self._host_ok():
            self._send(421, {'err': 'unknown host'})
            return True
        if not _rate_ok(self._client(), kind):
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
        self.send_header('Cache-Control', 'private, max-age=86400' if cache else 'no-store')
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
            pass

    def do_GET(self):
        u = urlparse(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        arg = lambda k: unicodedata.normalize('NFC', (q.get(k) or [''])[0])
        if self._guard('get'):
            return
        if path == '/':
            return self._send(200, PAGE, 'text/html; charset=utf-8')
        if path == '/api/status':
            who = self._who()
            return self._send(200, {'authed': bool(who), 'me': who, 'build': build_tag()})
        who = self._who()
        if not who:
            return self._send(401, {'err': 'login required'})
        if path == '/api/tops':
            return self._send(200, {'ok': True, 'classes': load_classes(), 'tops': [
                {'name': t, 'n_sub': len(list_subs(t)), 'who': active_names(lambda k, t=t: k[0] == t)}
                for t in list_tops()]})
        if path == '/api/people':
            return self._send(200, {'ok': True, 'me': who, 'people': people()})
        top, sub = arg('top'), arg('sub')
        if path == '/api/subs':
            if top not in list_tops():
                return self._send(404, {'err': 'no such folder'})
            subs, mine = [], read_checks(top).get(who, {})
            for s in list_subs(top):
                d = dict(sub_summary(top, s))
                d['who'] = active_names(lambda k, s=s: k == (top, s))
                d['chk'] = s in mine
                subs.append(d)
            return self._send(200, {'ok': True, 'subs': subs})
        if sub_dir(top, sub) is None:
            return self._send(404, {'err': 'no such folder'})
        if path == '/api/folder':
            ACTIVE.setdefault((top, sub), {})[who] = time.time()
            WHERE[who] = (top, sub, arg('f'), time.time())
            extra = {'build': build_tag(), 'here': here(top, sub, who)}
            if arg('v') and arg('v') == folder_signature(top, sub):
                return self._send(200, dict(ok=True, same=True, **extra))
            return self._send(200, dict(folder_view(top, sub), **extra))
        if path == '/api/log':
            _, ents = read_log(top, sub)
            return self._send(200, {'ok': True, 'log': [{k: e.get(k) for k in ('t', 'who', 'img', 'action', 'added', 'removed')}
                                                        for e in ents[-300:]]})
        if path == '/img':
            p = image_path(top, sub, arg('f'))
            if p is None:
                return self._send(404, {'err': 'not found'})
            try:
                data = p.read_bytes()
            except OSError:
                return self._send(404, {'err': 'not found'})
            return self._send(200, data, 'image/png' if p.suffix.lower() == '.png' else 'image/jpeg', cache=True)
        self._send(404, {'err': 'not found'})

    def do_POST(self):
        path = urlparse(self.path).path
        self.close_connection = True
        if self._guard('post'):
            return
        if self.headers.get('X-Requested-With') != 'c1':   # CSRF: other sites cannot send this header
            return self._send(403, {'ok': False, 'err': 'bad request origin'})
        try:
            ln = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            ln = -1
        if ln < 0 or ln > MAX_BODY:
            return self._send(413, {'ok': False, 'err': '요청이 너무 큽니다'})
        try:
            body = json.loads(self.rfile.read(ln) or b'{}')
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return self._send(400, {'err': 'bad json'})
        if path == '/api/login':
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
        who = self._who()
        if not who:
            return self._send(401, {'ok': False, 'err': 'login required'})
        if path == '/api/check':
            nf = lambda k: unicodedata.normalize('NFC', str(body.get(k) or ''))
            try:
                r = set_check(nf('top'), nf('sub'), who, bool(body.get('on')))
            except OSError as e:
                log(f'체크 저장 실패 ({who}): {e}')
                r = {'ok': False, 'err': '체크를 저장하지 못했습니다 (파일 오류)'}
            return self._send(200, r)
        if path == '/api/save':
            nf = lambda k: unicodedata.normalize('NFC', str(body.get(k) or ''))
            try:
                r = save_label(nf('top'), nf('sub'), nf('f'), body.get('boxes'), str(body.get('base') or ''), who)
            except OSError as e:
                log(f'저장 실패 ({who}): {e}')
                r = {'ok': False, 'err': '저장하지 못했습니다 (파일 오류)'}
            return self._send(200, r)
        self._send(404, {'ok': False, 'err': 'not found'})


PAGE = r'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>multi-reviewer</title>
<style>
*{box-sizing:border-box}html,body{margin:0;height:100%;background:#111;color:#ddd;font:13px/1.4 system-ui,"Malgun Gothic",sans-serif;overflow:hidden}
button{font:inherit;cursor:pointer}
#top{position:absolute;left:0;right:0;top:0;height:36px;display:flex;align-items:center;gap:8px;padding:0 10px;background:#1b2226;border-bottom:1px solid #333}
#top .t{font-weight:700;color:#fff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#top .sp{flex:1}
.tb{background:#263238;color:#eceff1;border:1px solid #455a64;border-radius:5px;padding:3px 10px;white-space:nowrap}
.tb:hover{background:#37474f}
#side{position:absolute;left:0;top:36px;bottom:0;width:250px;overflow:auto;background:#161b1e;border-right:1px solid #333}
#side .it{padding:6px 10px;border-bottom:1px solid #222;cursor:pointer}
#side .it:hover{background:#1f272b}#side .it.on{background:#0d47a1}
#side .it .n{color:#fff}#side .it small{color:#90a4ae;display:block}
#side .it .lab{color:#81c784}#side .it .act{color:#ffd54f}
#mainA{position:absolute;left:250px;right:0;top:36px;bottom:0;display:flex;flex-direction:column}
#strip{flex:none;display:flex;gap:4px;padding:4px 6px;overflow-x:auto;background:#1a1f22;border-bottom:1px solid #333}
#strip button{flex:none;background:#263238;color:#cfd8dc;border:1px solid #455a64;border-radius:4px;padding:2px 8px;font-size:12px}
#strip button.on{background:#1e88e5;color:#fff;border-color:#1e88e5}
#strip button .c{color:#81c784;font-weight:700;margin-left:4px}#strip button.on .c{color:#fff}
#strip button.ctr{outline:1px solid #ffd54f}
#sideH{position:sticky;top:0;z-index:1;display:flex;align-items:center;gap:8px;padding:5px 8px;background:#1b2226;border-bottom:1px solid #333}
#sortSel{background:#263238;color:#cfd8dc;border:1px solid #455a64;border-radius:4px;font-size:12px}
#chkN{color:#a5d6a7;font-size:12px}
#side .it.chk{background:#13261a}#side .it.chk.on{background:#0d47a1}#side .it .k{color:#81c784;margin-right:4px}
#pal{flex:none;display:flex;gap:3px;padding:4px 6px;overflow-x:auto;background:#1a1f22;border-bottom:1px solid #333}
#pal span{flex:none;padding:0 7px;border-radius:3px;border:1px solid #555;cursor:pointer;color:#ccc;white-space:nowrap;font-size:12px}
#pal span.on{color:#000;font-weight:700}
#view{flex:1;position:relative;overflow:hidden;background:#000;cursor:crosshair;min-height:0}
#cv{position:absolute;left:0;top:0}
#msg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#90a4ae;font-size:15px;pointer-events:none;text-align:center;padding:20px}
#info{flex:none;padding:3px 8px;background:#1a1f22;border-top:1px solid #333;font-size:12px;color:#b0bec5;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#toast{position:fixed;left:50%;top:50px;transform:translateX(-50%);padding:8px 16px;border-radius:6px;color:#fff;font-weight:700;display:none;z-index:50;max-width:80vw}
.ov{position:fixed;inset:0;background:#000c;display:none;align-items:center;justify-content:center;z-index:40}
.card{background:#263238;padding:22px 26px;border-radius:8px;color:#fff;font:15px sans-serif;width:440px;max-height:85vh;overflow:auto}
.card input{width:100%;padding:8px;font-size:15px;margin-top:8px}
.card .pick{display:block;width:100%;text-align:left;padding:9px 12px;margin:4px 0;font-size:15px;border-radius:5px;border:1px solid #455a64;background:#37474f;color:#fff}
.card .pick:hover{background:#0277bd}.card .pick small{color:#b0bec5}
#help .card{width:560px;font-size:14px}#help td{padding:2px 10px 2px 0;vertical-align:top}#help td:first-child{color:#ffd54f;white-space:nowrap}
#logv .card{width:700px;font:12px/1.5 Consolas,monospace}
#strip button .w{color:#ffd54f;margin-left:4px;font-size:11px}
#pp .card{width:620px}.pr{display:flex;align-items:center;gap:10px;padding:7px 4px;border-bottom:1px solid #37474f}
.pr .nm{font-weight:700;min-width:80px}.pr .loc{flex:1;color:#b0bec5;font-size:13px;word-break:break-all}.pr .me{color:#81c784;font-size:12px}
.card .btn{padding:4px 12px;border-radius:4px;border:1px solid #455a64;background:#37474f;color:#fff}.card .btn:hover{background:#0277bd}
.card .btn.red{background:#c62828;border-color:#c62828}
</style></head><body>
<div id="top"><span class="t" id="title">multi-reviewer</span><span class="sp"></span>
  <button class="tb" id="b_top" title="다른 상위 폴더">📁 폴더</button>
  <button class="tb" id="b_log" title="이 폴더 편집 기록">🧾 기록</button>
  <button class="tb" id="b_people" title="지금 접속한 사람과 보고 있는 사진">👥</button>
  <button class="tb" id="b_me" title="내 정보 / 로그아웃">👤</button>
  <button class="tb" id="b_help" title="단축키 (H)">❓</button></div>
<div id="side"><div id="sideH"><select id="sortSel" title="폴더 정렬">
  <option value="name">이름순</option><option value="box">박스 많은순</option><option value="unchk">미확인 먼저</option></select>
  <span id="chkN"></span></div><div id="sideL"></div></div>
<div id="mainA"><div id="strip"></div><div id="pal"></div>
  <div id="view"><canvas id="cv"></canvas><div id="msg">불러오는 중...</div></div>
  <div id="info"></div></div>
<div id="toast"></div>
<div class="ov" id="login"><div class="card"><b>라벨링 접속</b><br><small style="color:#90a4ae">이름은 편집 기록과 박스에 표시됩니다. 사람마다 다르게 적어주세요.</small>
  <input id="l_name" autocomplete="username" spellcheck="false" placeholder="이름 (예: 안재현)">
  <input id="l_pw" type="password" autocomplete="current-password" placeholder="비밀번호">
  <div id="l_err" style="color:#ff8a80;margin-top:6px;min-height:1em"></div>
  <div style="text-align:right;margin-top:6px"><button id="l_ok">접속</button></div></div></div>
<div class="ov" id="tops"><div class="card"><b>작업할 폴더</b> <small id="t_me" style="color:#90a4ae"></small><div id="t_list" style="margin-top:8px"></div></div></div>
<div class="ov" id="help"><div class="card"><b>단축키</b><table style="margin-top:8px">
<tr><td>왼쪽 드래그</td><td>박스 그리기 (선택된 클래스, 박스 안에서도)</td></tr>
<tr><td>박스 위에서 우클릭 드래그</td><td>박스 옮기기</td></tr>
<tr><td>박스 모서리 왼쪽 드래그</td><td>박스 크기 바꾸기 (마우스를 올리면 모서리에 네모 표시)</td></tr>
<tr><td>1 ~ 9, 0, ` (₩ = 10), - (= 11), 1 1 빠르게 = 11</td><td>클래스 고르기. 박스 위에 마우스를 두고 누르면 그 박스 클래스를 바꿈</td></tr>
<tr><td>R, Delete</td><td>마우스 아래 박스 지우기</td></tr>
<tr><td>휠 / 빈 곳 우클릭 드래그</td><td>확대·축소 / 화면 이동</td></tr>
<tr><td>F</td><td>화면 맞춤</td></tr>
<tr><td>A D, ← →</td><td>이전 / 다음 사진</td></tr>
<tr><td>W S, ↑ ↓</td><td>이전 / 다음 폴더</td></tr>
<tr><td>Z, Backspace</td><td>내 편집 되돌리기 (100개까지, 다른 폴더 것도)</td></tr>
<tr><td>Y</td><td>되돌린 것 다시 하기 (100개까지)</td></tr>
<tr><td>Space</td><td>지금 폴더 "확인함" 체크 / 해제 (사람마다 따로)</td></tr>
<tr><td>C / V</td><td>이 사진 박스 전체 복사 / 지금 사진에 전체 붙여넣기 (내 클립보드, 같은 박스는 건너뜀, Z 로 되돌리기)</td></tr>
<tr><td>정렬 (폴더 목록 위)</td><td>폴더 이름순 / 박스 많은순 / 미확인 먼저. W S 도 이 순서로 움직임</td></tr>
<tr><td>H</td><td>이 도움말</td></tr></table>
<p style="color:#90a4ae">고치면 바로 저장됩니다 (사진 옆 YOLO txt). 누구나 모든 박스를 고칠 수 있고, 누가 고쳤는지는 logs 에 남습니다.
박스 옆 이름 = 그 박스를 그린 사람. 다른 사람이 고친 내용은 3초 안에 보입니다.</p></div></div>
<div class="ov" id="mev"><div class="card"><b>내 정보</b>
  <div style="margin-top:10px">이름: <b id="me_n"></b></div><div id="me_loc" style="color:#b0bec5;font-size:13px;margin-top:4px"></div>
  <div style="text-align:right;margin-top:16px"><button class="btn" id="me_x">닫기</button> <button class="btn red" id="me_out">로그아웃</button></div></div></div>
<div class="ov" id="pp"><div class="card"><b>지금 접속한 사람</b> <small style="color:#90a4ae">보고 있는 사진 (20초 안에 활동)</small>
  <div id="pp_l" style="margin-top:8px"></div></div></div>
<div class="ov" id="logv"><div class="card"><b>편집 기록</b> <small id="lg_t" style="color:#90a4ae"></small><div id="lg" style="margin-top:8px;white-space:pre-wrap"></div></div></div>
<script>
const $=id=>document.getElementById(id);
const _fetch=window.fetch.bind(window);
let ME='',relogin=false;
window.fetch=async(u,o={})=>{o.headers=Object.assign({'X-Requested-With':'c1'},o.headers||{});
  const r=await _fetch(u,o);
  if(r.status===401&&ME&&!relogin){relogin=true;toast('다시 로그인해 주세요','#ff8f00e0',3000);await login();location.reload()}
  if(r.status===429)toast('요청이 너무 많습니다. 잠시 기다려 주세요','#ff8f00e0',2000);
  return r};
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
async function getj(u){return (await fetch(u)).json()}
function toast(t,c,ms){const el=$('toast');el.textContent=t;el.style.background=c||'#000c';el.style.display='block';clearTimeout(el._t);el._t=setTimeout(()=>el.style.display='none',ms||900)}
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const cleanName=v=>(v||'').trim().replace(/[^\w.\-가-힣]+/g,'_').replace(/^[._]+|[._]+$/g,'').slice(0,40);
const qs=o=>Object.entries(o).map(([k,v])=>k+'='+encodeURIComponent(v)).join('&');
function show(id,on){$(id).style.display=on?'flex':'none'}

// ---------- login / folder pick ----------
function login(){return new Promise(res=>{show('login',true);const n=$('l_name'),p=$('l_pw');
  n.value=localStorage.getItem('mr_who')||ME||'';p.value='';$('l_err').textContent='';setTimeout(()=>(n.value?p:n).focus(),0);
  $('l_ok').onclick=async()=>{const name=cleanName(n.value);if(!name){$('l_err').textContent='이름을 입력하세요';return}
    const r=await post('/api/login',{name,pw:p.value});if(!r.ok){$('l_err').textContent=r.err;p.select();return}
    localStorage.setItem('mr_who',r.name);ME=r.name;show('login',false);res(r.name)};
  n.onkeydown=p.onkeydown=e=>{e.stopPropagation();if(e.key==='Enter')$('l_ok').onclick()}})}
let CL=[],CLI={};
function pickTop(){return new Promise(async res=>{show('tops',true);$('t_me').textContent='('+ME+')';
  const r=await getj('/api/tops');CL=r.classes||[];const L=$('t_list');L.textContent='';
  if(!r.tops.length)L.textContent='images 폴더 안에 폴더가 없습니다.';
  for(const t of r.tops){const b=document.createElement('button');b.className='pick';b.textContent=t.name+' ';
    const sm=document.createElement('small');sm.textContent=t.n_sub+'개 폴더'+(t.who.length?' · 작업 중: '+t.who.join(', '):'');b.appendChild(sm);
    b.onclick=()=>{show('tops',false);sessionStorage.setItem('mr_top',t.name);res(t.name)};L.appendChild(b)}})}

// ---------- state ----------
let TOP='',SUBS=[],SUB='',FV=null,IMGS=[],IDX=0,cls=0,lastOne=0,HERE=[];
let CHK=new Set(),SORT=localStorage.getItem('mr_sort')||'name',ORDER=[];  // my checked folders (Space), folder list order
let HIST={u:[],r:[]};const HMAX=100;  // my own edits: undo / redo, 100 each, kept in this browser per name + folder
const V={img:null,s:1,ox:0,oy:0,W:0,H:0,f:''};
const cv=$('cv'),view=$('view');
const cur=()=>IMGS[IDX];
const clsOf=id=>CLI[id]||{id,ko:id,color:'#9e9e9e'};
function savePos(){if(TOP&&SUB)localStorage.setItem('mr_pos_'+TOP,JSON.stringify({sub:SUB,f:cur()?cur().f:''}))}

async function loadSubs(keep){const r=await getj('/api/subs?'+qs({top:TOP}));if(!r.ok)return;
  SUBS=r.subs;if(!chkBusy)CHK=new Set(SUBS.filter(s=>s.chk).map(s=>s.name));sortSubs(!ORDER.length);drawSide(keep)}
// folder list order. The order is only recomputed when the sort is chosen (or first load), so checking a folder
// does not make the list jump under the mouse; W / S follow the list as shown.
function sortSubs(recompute){
  if(recompute){const by={box:(a,b)=>b.n_box-a.n_box,unchk:(a,b)=>(CHK.has(a.name)?1:0)-(CHK.has(b.name)?1:0)}[SORT];
    const nm=(a,b)=>a.name<b.name?-1:a.name>b.name?1:0;ORDER=SUBS.slice().sort((a,b)=>(by?by(a,b):0)||nm(a,b)).map(s=>s.name)}
  const pos={};ORDER.forEach((n,i)=>pos[n]=i);
  SUBS=SUBS.map((s,i)=>({s,i})).sort((a,b)=>(pos[a.s.name]??1e9)-(pos[b.s.name]??1e9)||a.i-b.i).map(x=>x.s)}
function drawSide(keep){const S=$('side'),L=$('sideL'),st=S.scrollTop;L.textContent='';
  for(const s of SUBS){const d=document.createElement('div');const ck=CHK.has(s.name);d.className='it'+(s.name===SUB?' on':'')+(ck?' chk':'');
    d.innerHTML=`<span class="n">${ck?'<span class="k">✔</span>':''}${esc(s.name)}</span><small>${s.n_lab?`<span class="lab">라벨 ${s.n_lab}/${s.n_img}장 · ${s.n_box}박스</span>`:`사진 ${s.n_img}장`}${s.who.length?` · <span class="act">● ${esc(s.who.join(', '))}</span>`:''}</small>`;
    d.onclick=()=>openSub(s.name);L.appendChild(d)}
  $('chkN').textContent=`✔ ${SUBS.filter(s=>CHK.has(s.name)).length}/${SUBS.length} 확인`;
  if(keep)S.scrollTop=st;else{const on=L.querySelector('.on');if(on)on.scrollIntoView({block:'center'})}}
async function openSub(name,f){SUB=name;FV=null;drawSide(true);const on=$('side').querySelector('.on');if(on)on.scrollIntoView({block:'nearest'});
  await syncFolder(true);const i=f?IMGS.findIndex(x=>x.f===f):-1;  // a new folder always starts at the first image
  setImg(i<0?0:i);if(i<0)$('strip').scrollLeft=0}
function stepSub(d){const i=SUBS.findIndex(s=>s.name===SUB)+d;if(i>=0&&i<SUBS.length)openSub(SUBS[i].name)}

// ---------- live sync ----------
const pending={};  // f -> save in progress (sync leaves that image alone)
let syncing=false;
// new server version (code / classes changed): reload once nothing is being saved or dragged
let BUILD0='',reloadT=null,offline=0;
function checkBuild(b){if(!b)return;if(!BUILD0){BUILD0=b;return}
  if(b===BUILD0||reloadT)return;toast('새 버전으로 업데이트되었습니다. 잠시 뒤 새로고침합니다...','#1565c0e0',600000);
  reloadT=setInterval(()=>{if(Object.keys(pending).length||drag||move||pan)return;clearInterval(reloadT);savePos();location.reload()},500)}
async function syncFolder(full){if(!SUB||syncing&&!full)return;syncing=true;
  try{const r=await getj('/api/folder?'+qs({top:TOP,sub:SUB,v:full||!FV?'':FV.v,f:cur()?cur().f:''}));
    if(offline>=2)toast('서버에 다시 연결되었습니다','#2e7d32e0',1500);offline=0;
    checkBuild(r.build);
    if(r.here&&JSON.stringify(r.here)!==JSON.stringify(HERE)){HERE=r.here;if(r.same)drawStrip()}
    if(!r.ok||r.same)return;
    if(r.top!==TOP||r.sub!==SUB)return;
    const old={};for(const x of IMGS)old[x.f]=x;
    FV=r;IMGS=r.images.map((x,i)=>{const o=old[x.f];const y=o&&pending[x.f]?o:x;y.n=i+1;return y});
    drawStrip();redraw();info()}
  catch(e){if(++offline===2)toast('서버에 연결할 수 없습니다. 다시 시작 중일 수 있습니다...','#ff8f00e0',600000)}
  finally{syncing=false}}
setInterval(()=>{if(!document.hidden)syncFolder(false)},3000);
setInterval(()=>{if(!document.hidden&&TOP)loadSubs(true)},10000);

// ---------- my checks (Space, per folder) / folder sort ----------
let chkBusy=0;
$('sortSel').value=SORT;
$('sortSel').onchange=e=>{SORT=e.target.value;localStorage.setItem('mr_sort',SORT);e.target.blur();sortSubs(true);drawSide(false)};
async function toggleCheck(){if(!SUB)return;const sub=SUB,on=!CHK.has(sub);
  if(on)CHK.add(sub);else CHK.delete(sub);drawSide(true);info();toast(on?'✔ 폴더 확인: '+sub:'폴더 확인 해제: '+sub,on?'#2e7d32e0':'#000c',1200);
  chkBusy++;try{const r=await post('/api/check',{top:TOP,sub,on});
    if(!r.ok){toast('체크 저장 실패: '+(r.err||''),'#c62828e0',3000);if(on)CHK.delete(sub);else CHK.add(sub);drawSide(true);info()}}
  catch(e){toast('체크 저장 실패 (서버 연결)','#c62828e0',3000)}finally{chkBusy--}}

// ---------- copy / paste all boxes (C / V) ----------
// Each person has their own clipboard: kept in this browser under the login name, so another person logging in
// on the same PC does not see or paste it. Coordinates are 0~1, so it works between images of any size.
const clipKey=()=>'mr_clip|'+ME;
function getClip(){try{const c=JSON.parse(localStorage.getItem(clipKey())||'null');return c&&Array.isArray(c.boxes)?c:null}catch(e){return null}}
function copyBoxes(){const x=cur();if(!x)return;
  if(!x.boxes.length)return toast('이 사진에는 복사할 박스가 없습니다');
  const c={boxes:x.boxes.map(b=>({c:b.c,cx:b.cx,cy:b.cy,w:b.w,h:b.h})),from:TOP+' / '+SUB+' / '+x.f};
  try{localStorage.setItem(clipKey(),JSON.stringify(c))}catch(e){return toast('복사하지 못했습니다','#c62828e0',2000)}
  toast('박스 '+c.boxes.length+'개 복사 (V 로 붙여넣기)','#1565c0e0',1500);info()}
function pasteBoxes(){const x=cur(),c=getClip();if(!x)return;
  if(!c||!c.boxes.length)return toast('복사한 박스가 없습니다. 먼저 C 로 복사하세요');
  const k=b=>[b.c,b.cx,b.cy,b.w,b.h].map(v=>typeof v==='number'?v.toFixed(4):v).join('|'),have=new Set(x.boxes.map(k));
  const add=c.boxes.filter(b=>!have.has(k(b))).map(b=>({c:b.c,cx:b.cx,cy:b.cy,w:b.w,h:b.h,by:ME}));
  if(!add.length)return toast('이미 같은 박스가 모두 있습니다');
  if(x.boxes.length+add.length>500)return toast('박스가 너무 많아집니다 (최대 500)','#c62828e0',2000);
  commit(x,[...x.boxes,...add]);
  toast('박스 '+add.length+'개 붙여넣기'+(add.length<c.boxes.length?' (같은 박스 '+(c.boxes.length-add.length)+'개 건너뜀)':'')+'  ·  Z 로 되돌리기','#2e7d32e0',1800)}

// ---------- strip / palette / info ----------
function drawStrip(){const S=$('strip');S.textContent='';
  IMGS.forEach((x,i)=>{const b=document.createElement('button');b.className=(i===IDX?'on':'')+(x.off==='0'?' ctr':'');
    const sub=x.f.includes('/'),dist=x.dist!==''&&x.dist!=null?(+x.dist>=0?'+':'')+(+x.dist).toFixed(1)+'m':'';
    const w=HERE.filter(h=>h.f===x.f).map(h=>h.who);
    b.innerHTML=`<b>${i+1}</b> `+esc(sub?x.f.split('/')[0]:'main')+(dist?' '+esc(dist):'')+(x.boxes.length?`<span class="c">${x.boxes.length}</span>`:'')+(w.length?`<span class="w">👤${esc(w.join(','))}</span>`:'');
    b.title=x.f;b.onclick=()=>setImg(i);S.appendChild(b)});
  const on=S.querySelector('.on');if(on)on.scrollIntoView({block:'nearest',inline:'nearest'})}
function drawPal(){$('pal').innerHTML=CL.map((c,i)=>`<span data-i="${i}" class="${cls===i?'on':''}" style="border-color:${c.color};${cls===i?'background:'+c.color:''}">${i+1} ${esc(c.ko||c.id)}</span>`).join('')}
$('pal').onclick=e=>{const s=e.target.closest('span[data-i]');if(s){cls=+s.dataset.i;drawPal();localStorage.setItem('mr_cls',cls)}};
function info(){const x=cur();if(!x){$('info').textContent='';return}
  const by={};for(const b of x.boxes)by[b.by||'?']=(by[b.by||'?']||0)+1;
  $('info').textContent=`${TOP} / ${SUB} / ${x.f}   ${V.W?V.W+'×'+V.H:''}   박스 ${x.boxes.length}`+(x.boxes.length?'  ('+Object.entries(by).map(([k,v])=>(k==='?'?'기존':k)+' '+v).join(', ')+')':'')+`   ·   사진 ${IDX+1}/${IMGS.length}  ·  폴더 ${CHK.has(SUB)?'✔ 확인함':'미확인 (Space)'}`+((c=>c&&c.boxes.length?`  ·  📋 ${c.boxes.length}개 (V)`:'')(getClip()))+'  ·  H 단축키';
  $('title').textContent=`${TOP} / ${SUB}  (${ME})`}

// ---------- image view ----------
let loadT=null;
function setImg(i){if(!IMGS.length){IDX=0;V.img=null;$('msg').textContent='이 폴더에 사진이 없습니다';$('msg').style.display='flex';redraw();info();drawStrip();return}
  IDX=Math.max(0,Math.min(IMGS.length-1,i));const x=cur();drawStrip();info();savePos();
  const key=SUB+'|'+x.f;if(V.f===key&&V.img){redraw();return}
  V.img=null;V.f=key;$('msg').textContent='사진 불러오는 중...';$('msg').style.display='flex';redraw();
  const im=new Image(),f=x.f;im.onload=()=>{if(V.f!==key)return;V.img=im;V.W=im.naturalWidth;V.H=im.naturalHeight;$('msg').style.display='none';fit();redraw();info();prefetch()};
  im.onerror=()=>{if(V.f===key)$('msg').textContent='사진을 열 수 없습니다'};
  im.src='/img?'+qs({top:TOP,sub:SUB,f})}
function prefetch(){const n=IMGS[IDX+1];if(n){const im=new Image();im.src='/img?'+qs({top:TOP,sub:SUB,f:n.f})}}
function fit(){if(!V.img)return;const W=view.clientWidth,H=view.clientHeight;V.s=Math.min(W/V.W,H/V.H);V.ox=(W-V.W*V.s)/2;V.oy=(H-V.H*V.s)/2;V.fitted=true}
function toPx(b){return{x:(b.cx-b.w/2)*V.W,y:(b.cy-b.h/2)*V.H,w:b.w*V.W,h:b.h*V.H}}
function redraw(){const W=view.clientWidth,H=view.clientHeight;if(cv.width!==W||cv.height!==H){cv.width=W;cv.height=H}
  const c=cv.getContext('2d');c.fillStyle='#000';c.fillRect(0,0,W,H);if(!V.img)return;
  c.imageSmoothingQuality='high';c.drawImage(V.img,V.ox,V.oy,V.W*V.s,V.H*V.s);
  const x=cur(),ca=move&&move.rs?{i:move.i}:cornerAt(),hv=ca?ca.i:hoverBox();
  (x?x.boxes:[]).forEach((b,i)=>{const p=toPx(b),cl=clsOf(b.c);const X=V.ox+p.x*V.s,Y=V.oy+p.y*V.s,w=p.w*V.s,h=p.h*V.s;
    c.save();c.lineWidth=i===hv?3:2;c.strokeStyle=cl.color;if(b.by&&b.by!==ME)c.setLineDash([6,4]);c.strokeRect(X,Y,w,h);c.setLineDash([]);
    c.font='bold 12px sans-serif';const t=(cl.ko||cl.id)+(b.by?' · '+b.by:''),tw=c.measureText(t).width+6,ty=Y<16?Y+h:Y-16;
    c.fillStyle=cl.color;c.fillRect(X-1,ty,tw,16);c.fillStyle='#000';c.fillText(t,X+2,ty+12);
    if(i===hv){c.fillStyle=cl.color;c.strokeStyle='#000';c.lineWidth=1;  // corner handles: left-drag one to resize
      for(const [hx,hy] of [[X,Y],[X+w,Y],[X,Y+h],[X+w,Y+h]]){c.fillRect(hx-4,hy-4,8,8);c.strokeRect(hx-4,hy-4,8,8)}}
    c.restore()});
  if(drag){const b=norm(drag);c.strokeStyle=(CL[cls]||{}).color||'#fff';c.setLineDash([4,3]);c.lineWidth=2;
    c.strokeRect(V.ox+b.x*V.s,V.oy+b.y*V.s,b.w*V.s,b.h*V.s);c.setLineDash([])}}
function toImg(e){const r=cv.getBoundingClientRect();return{x:Math.max(0,Math.min(V.W,(e.clientX-r.left-V.ox)/V.s)),y:Math.max(0,Math.min(V.H,(e.clientY-r.top-V.oy)/V.s))}}
const norm=d=>({x:Math.min(d.a.x,d.b.x),y:Math.min(d.a.y,d.b.y),w:Math.abs(d.b.x-d.a.x),h:Math.abs(d.b.y-d.a.y)});
let mouse=null;
// box corner under the mouse (within 8 screen px) -> {i, kx, ky}: kx/ky 0 = left/top corner, 1 = right/bottom
function cornerAt(){const x=cur();if(!x||!V.img||!mouse)return null;const r=cv.getBoundingClientRect();
  const mx=mouse.x-r.left,my=mouse.y-r.top;let best=null,bd=8.01;
  x.boxes.forEach((b,i)=>{const p=toPx(b);for(const kx of [0,1])for(const ky of [0,1]){
    const d=Math.hypot(V.ox+(p.x+kx*p.w)*V.s-mx,V.oy+(p.y+ky*p.h)*V.s-my);if(d<bd){bd=d;best={i,kx,ky}}}});
  return best}
function hoverBox(){const x=cur();if(!x||!V.img||!mouse)return -1;const r=cv.getBoundingClientRect();
  if(mouse.x<r.left||mouse.x>r.right||mouse.y<r.top||mouse.y>r.bottom)return -1;
  const q={x:(mouse.x-r.left-V.ox)/V.s,y:(mouse.y-r.top-V.oy)/V.s};let best=-1,ba=1e18;
  x.boxes.forEach((b,i)=>{const p=toPx(b);if(q.x>=p.x&&q.x<=p.x+p.w&&q.y>=p.y&&q.y<=p.y+p.h&&p.w*p.h<ba){best=i;ba=p.w*p.h}});return best}

// ---------- saving ----------
const chain={};
const bkey=b=>[b.c,(+b.cx).toFixed(6),(+b.cy).toFixed(6),(+b.w).toFixed(6),(+b.h).toFixed(6)].join('|');
const plain=b=>({c:b.c,cx:b.cx,cy:b.cy,w:b.w,h:b.h});
const hkey=()=>'mr_hist|'+ME+'|'+TOP;
function loadHist(){try{HIST=JSON.parse(localStorage.getItem(hkey())||'{"u":[],"r":[]}')}catch(e){HIST={u:[],r:[]}}}
function saveHist(){HIST.u=HIST.u.slice(-HMAX);HIST.r=HIST.r.slice(-HMAX);try{localStorage.setItem(hkey(),JSON.stringify(HIST))}catch(e){}}
function diff(before,after){  // boxes only in after (add) / only in before (rem), counted per key
  const cnt={};for(const b of before){const k=bkey(b);cnt[k]=(cnt[k]||0)+1}
  const add=[];for(const b of after){const k=bkey(b);if(cnt[k])cnt[k]--;else add.push(plain(b))}
  const cnt2={};for(const b of after){const k=bkey(b);cnt2[k]=(cnt2[k]||0)+1}
  const rem=[];for(const b of before){const k=bkey(b);if(cnt2[k])cnt2[k]--;else rem.push(plain(b))}
  return {add,rem}}
// boxes: new list [{c,cx,cy,w,h,by,_from?}]  (_from = index of the same box before a move / class change)
// o.before: list to diff against (default: current), o.hist: 'new' (default) | 'undo' | 'redo' | false
function commit(x,boxes,o={}){
  const before=(o.before||x.boxes).map(b=>({...b}));x.boxes=boxes;
  const d=diff(before,boxes);
  if(!d.add.length&&!d.rem.length){redraw();return}
  const h=o.hist===undefined?'new':o.hist;
  if(h){const ent={sub:SUB,f:x.f,add:d.add,rem:d.rem};
    if(h==='new'){HIST.u.push(ent);HIST.r=[]}else if(h==='undo')HIST.r.push(ent);else HIST.u.push(ent);saveHist()}
  redraw();drawStrip();info();
  pending[x.f]=(pending[x.f]||0)+1;const sub=SUB,f=x.f;
  chain[f]=(chain[f]||Promise.resolve()).then(async()=>{
    const send=x.boxes.map(b=>{const r={c:b.c,x:b.cx-b.w/2,y:b.cy-b.h/2,w:b.w,h:b.h};if(Number.isInteger(b._from))r.from=b._from;return r});
    let r=null;  // server restarting (update): keep trying for ~3 minutes so the edit is not lost
    for(let t=0;t<90&&!r;t++){try{r=await post('/api/save',{top:TOP,sub,f,base:x.ver,boxes:send})}
      catch(e){if(t===0)toast('서버에 연결할 수 없습니다. 저장을 다시 시도합니다...','#ff8f00e0',4000);await new Promise(z=>setTimeout(z,2000))}}
    if(!r)r={ok:false,err:'서버에 연결할 수 없습니다'};
    if(r.ok){x.ver=r.ver;x.boxes=r.boxes}
    else if(r.conflict){x.ver=r.ver;x.boxes=r.boxes;toast(r.err,'#ff8f00e0',3000)}
    else{toast('저장 실패: '+(r.err||''),'#c62828e0',4000);if(r.missing&&sub===SUB)syncFolder(true)}
    if(sub===SUB){redraw();drawStrip();info()}
  }).finally(()=>{pending[f]--;if(!pending[f])delete pending[f]})}
// apply an edit backwards (undo: take out what it added, put back what it removed) or forwards (redo).
// Only those boxes change, so other people's edits made since then stay.
async function replay(which){
  const from=which==='undo'?HIST.u:HIST.r,e=from[from.length-1];
  if(!e)return toast(which==='undo'?'되돌릴 편집이 없습니다':'다시 할 편집이 없습니다');
  if(e.sub!==SUB){if(!SUBS.some(s=>s.name===e.sub)){from.pop();saveHist();return toast('그 폴더가 없어졌습니다')}await openSub(e.sub,e.f)}
  const i=IMGS.findIndex(y=>y.f===e.f);if(i<0){from.pop();saveHist();return toast('그 사진이 없어졌습니다')}
  if(i!==IDX)setImg(i);
  // every entry = what that change did; reversing it = take out its 'add', put back its 'rem'. The reversal's
  // own diff goes on the other stack, so redo is the same operation applied to an undo.
  const x=IMGS[i],take=e.add,put=e.rem;
  const gone=new Set(),slots=[];
  for(const t of take){const k=bkey(t),j=x.boxes.findIndex((b,jj)=>!gone.has(jj)&&bkey(b)===k);if(j>=0){gone.add(j);slots.push(j)}}
  if(!slots.length&&take.length&&!put.length){from.pop();saveHist();return toast('이미 다른 사람이 바꿔서 되돌릴 것이 없습니다')}
  // a box taken out and a box put back pair up in the same place (move / class change): keeps its author
  const repl={};put.slice(0,slots.length).forEach((p,n)=>{repl[slots[n]]={...p,by:ME,_from:slots[n]}});
  const out=[];x.boxes.forEach((b,j)=>{if(repl[j])out.push(repl[j]);else if(!gone.has(j))out.push({...b})});
  for(const p of put.slice(slots.length))out.push({...p,by:ME});
  from.pop();commit(x,out,{hist:which});toast(which==='undo'?'되돌림 (남은 '+HIST.u.length+')':'다시 함 (남은 '+HIST.r.length+')')}
function delHover(){const i=hoverBox(),x=cur();if(!x||i<0)return toast('지울 박스 위에 마우스를 올리세요');commit(x,x.boxes.filter((_,j)=>j!==i))}

// ---------- mouse ----------
let drag=null,pan=null,move=null;
function endMove(cancel){const m=move;move=null;pending[m.x.f]--;if(!pending[m.x.f])delete pending[m.x.f];
  if(cancel||!m.moved){m.x.boxes=m.before;redraw();return}
  const boxes=m.x.boxes.map((b,j)=>j===m.i?{...b,_from:m.i}:b);commit(m.x,boxes,{before:m.before})}
cv.addEventListener('mousedown',e=>{mouse={x:e.clientX,y:e.clientY};if(!V.img)return;e.preventDefault();
  // left = draw a new box (left on a box corner = resize it); right on a box = move it; right on empty space (or middle) = pan
  const i=e.button===2?hoverBox():-1,x=cur();
  const ca=e.button===0?cornerAt():null;
  if(ca&&x){move={x,i:ca.i,rs:ca,a:toImg(e),before:x.boxes.map(b=>({...b})),moved:false,btn:0};pending[x.f]=(pending[x.f]||0)+1}
  else if(e.button===0)drag={a:toImg(e),b:toImg(e)};
  else if(i>=0&&x){move={x,i,a:toImg(e),before:x.boxes.map(b=>({...b})),moved:false,btn:e.button};pending[x.f]=(pending[x.f]||0)+1}
  else pan={x:e.clientX,y:e.clientY,ox:V.ox,oy:V.oy,moved:false,btn:e.button}});
const BIT=[1,4,2];
window.addEventListener('mousemove',e=>{mouse={x:e.clientX,y:e.clientY};
  if(pan&&!(e.buttons&(BIT[pan.btn]||0))){pan=null;return}   // button released outside the window
  if(drag&&!(e.buttons&1)){drag=null;redraw();return}
  if(move&&!(e.buttons&(BIT[move.btn]||0))){endMove(true);return}
  if(move&&move.rs){const p=toImg(e),o=move.before[move.i],k=move.rs;
    if(Math.abs(p.x-move.a.x)*V.s+Math.abs(p.y-move.a.y)*V.s>2)move.moved=true;
    if(move.moved){const fx=k.kx?o.cx-o.w/2:o.cx+o.w/2,fy=k.ky?o.cy-o.h/2:o.cy+o.h/2,nx=p.x/V.W,ny=p.y/V.H;  // f = the corner that stays
      let w=Math.abs(nx-fx),h=Math.abs(ny-fy);const mw=2/V.W,mh=2/V.H;
      const cx=w<mw?fx+(k.kx?mw:-mw)/2:(fx+nx)/2,cy=h<mh?fy+(k.ky?mh:-mh)/2:(fy+ny)/2;w=Math.max(w,mw);h=Math.max(h,mh);
      move.x.boxes=move.before.map((b,j)=>j===move.i?{...b,cx,cy,w,h}:b);redraw()}return}
  if(move){const p=toImg(e),o=move.before[move.i],dx=(p.x-move.a.x)/V.W,dy=(p.y-move.a.y)/V.H;
    if(Math.abs(dx*V.W*V.s)+Math.abs(dy*V.H*V.s)>3)move.moved=true;
    if(move.moved){const cx=Math.min(1-o.w/2,Math.max(o.w/2,o.cx+dx)),cy=Math.min(1-o.h/2,Math.max(o.h/2,o.cy+dy));
      move.x.boxes=move.before.map((b,j)=>j===move.i?{...b,cx,cy}:b);redraw()}return}
  if(drag){drag.b=toImg(e);redraw()}
  else if(pan){const dx=e.clientX-pan.x,dy=e.clientY-pan.y;if(Math.abs(dx)+Math.abs(dy)>3)pan.moved=true;
    if(pan.moved){V.ox=pan.ox+dx;V.oy=pan.oy+dy;V.fitted=false;redraw()}}
  else if(V.img&&e.target===cv){const ca=cornerAt();cv.style.cursor=ca?(ca.kx===ca.ky?'nwse-resize':'nesw-resize'):'crosshair';redraw()}});
window.addEventListener('mouseup',e=>{mouse={x:e.clientX,y:e.clientY};  // act on where the click happened
  if(move){endMove(false);return}
  if(drag){const b=norm(drag);drag=null;const x=cur();
    if(x&&V.img&&b.w*V.s>=6&&b.h*V.s>=6&&CL[cls]){
      commit(x,[...x.boxes,{c:CL[cls].id,cx:(b.x+b.w/2)/V.W,cy:(b.y+b.h/2)/V.H,w:b.w/V.W,h:b.h/V.H,by:ME}])}
    else redraw()}
  if(pan)pan=null});
window.addEventListener('blur',()=>{if(move)endMove(true);if(drag||pan){drag=null;pan=null;redraw()}});
cv.addEventListener('contextmenu',e=>e.preventDefault());
cv.addEventListener('wheel',e=>{if(!V.img)return;e.preventDefault();const r=cv.getBoundingClientRect(),cx=e.clientX-r.left,cy=e.clientY-r.top;
  // zoom by how far the wheel / touchpad moved. (Before: every event was a full 0.8x step, and a sideways
  // scroll (deltaY 0) counted as zoom out - a touchpad sends dozens of events, so the view shrank all at once.)
  const dy=e.deltaY*(e.deltaMode===1?16:e.deltaMode===2?400:1);if(!dy)return;
  const f=Math.max(0.8,Math.min(1.25,Math.exp(-dy*0.002)));
  const lo=Math.min(cv.width/V.W,cv.height/V.H)*0.5,ns=Math.max(lo,Math.min(8,V.s*f));
  V.ox=cx-(cx-V.ox)*ns/V.s;V.oy=cy-(cy-V.oy)*ns/V.s;V.s=ns;V.fitted=false;redraw()},{passive:false});
// (no double-click fit any more: two quick left clicks while drawing reset the zoom. F fits.)
// window size changed: keep the zoom you set; only a view that was fitted is fitted again
window.addEventListener('resize',()=>{if(V.fitted)fit();redraw()});

// ---------- keys ----------
document.addEventListener('keydown',e=>{
  if(e.target.tagName==='INPUT'||$('login').style.display==='flex'||$('tops').style.display==='flex')return;
  // letter shortcuts by key position, so they also work while the Korean input mode is on (z -> ㅋ)
  const k=e.code&&/^Key[A-Z]$/.test(e.code)&&!/^[a-zA-Z]$/.test(e.key)?e.code.slice(3).toLowerCase():e.key;
  if(k==='Escape'){show('help',false);show('logv',false);show('mev',false);closePeople();if(move)endMove(true);if(drag){drag=null;redraw()}return}
  const tick=e.code==='Backquote'||k==='`'||k==='₩';  // ` (₩ on Korean keyboards) = class 10
  const minus=e.code==='Minus'||k==='-';                // - = class 11
  if((tick||minus||/^[0-9]$/.test(k))&&!e.ctrlKey&&!e.metaKey&&!e.altKey){let i=tick?10:minus?11:+k;const now=Date.now();
    if(i===0&&now-lastOne<700)i=10;else if(i===1&&now-lastOne<700)i=11;  // 1 then 0 fast = 10, 1 then 1 fast = 11
    lastOne=i===1?now:0;if(i===0)i=10;
    const c=CL[i-1];if(!c)return;const hv=hoverBox(),x=cur();
    if(hv>=0&&x){if(x.boxes[hv].c!==c.id){const bs=x.boxes.map(b=>({...b}));bs[hv].c=c.id;bs[hv]._from=hv;commit(x,bs)}toast('박스 클래스 → '+(c.ko||c.id),c.color+'e0');return}
    cls=i-1;drawPal();localStorage.setItem('mr_cls',cls);toast(c.ko||c.id,c.color+'e0');return}
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  if(k==='z'||k==='Z'||k==='Backspace'){e.preventDefault();replay('undo');return}
  if(k==='y'||k==='Y'){e.preventDefault();replay('redo');return}
  if(k==='ArrowRight'||k==='d'||k==='D'){e.preventDefault();setImg(IDX+1)}
  else if(k==='ArrowLeft'||k==='a'||k==='A'){e.preventDefault();setImg(IDX-1)}
  else if(k==='ArrowDown'||k==='s'||k==='S'){e.preventDefault();stepSub(1)}
  else if(k==='ArrowUp'||k==='w'||k==='W'){e.preventDefault();stepSub(-1)}
  else if(k==='f'||k==='F'){fit();redraw()}
  else if(k==='r'||k==='R'||k==='Delete'){delHover()}
  else if(k===' '||e.code==='Space'){e.preventDefault();if(!e.repeat)toggleCheck()}
  else if(k==='c'||k==='C'){if(!e.repeat)copyBoxes()}
  else if(k==='v'||k==='V'){if(!e.repeat)pasteBoxes()}
  else if(k==='h'||k==='H'){show('help',$('help').style.display!=='flex')}});
for(const id of ['help','logv'])$(id).onclick=e=>{if(e.target.id===id)show(id,false)};

// ---------- toolbar ----------
$('b_help').onclick=e=>{e.currentTarget.blur();show('help',true)};
$('b_top').onclick=e=>{e.currentTarget.blur();sessionStorage.removeItem('mr_top');location.reload()};
const where=()=>TOP+(SUB?' / '+SUB:'')+(cur()?'  ·  사진 '+(IDX+1)+'/'+IMGS.length+' ('+cur().f+')':'');
$('b_me').onclick=e=>{e.currentTarget.blur();$('me_n').textContent=ME;$('me_loc').textContent='보는 곳: '+where();show('mev',true)};
$('me_x').onclick=()=>show('mev',false);
$('me_out').onclick=async()=>{await post('/api/logout');localStorage.removeItem('mr_who');location.reload()};
// who is looking at which image + jump there
let ppT=null;
async function drawPeople(){const r=await getj('/api/people');if(!r.ok)return;const L=$('pp_l');L.textContent='';
  if(!r.people.length)L.textContent='아무도 없습니다';
  for(const p of r.people){const d=document.createElement('div');d.className='pr';
    const loc=p.top+' / '+p.sub+(p.idx?'  ·  사진 '+p.idx+'/'+p.n+' ('+p.f+')':'');
    d.innerHTML=`<span class="nm">${esc(p.who)}</span><span class="loc">${esc(loc)}</span>`;
    if(p.who===ME){const m=document.createElement('span');m.className='me';m.textContent='나';d.appendChild(m)}
    else{const b=document.createElement('button');b.className='btn';b.textContent='이동';b.onclick=()=>goTo(p);d.appendChild(b)}
    L.appendChild(d)}}
async function goTo(p){closePeople();
  if(p.top!==TOP){savePos();sessionStorage.setItem('mr_top',p.top);localStorage.setItem('mr_pos_'+p.top,JSON.stringify({sub:p.sub,f:p.f}));location.reload();return}
  if(p.sub!==SUB){if(!SUBS.some(s=>s.name===p.sub))await loadSubs(true);await openSub(p.sub,p.f);return}
  const i=IMGS.findIndex(x=>x.f===p.f);if(i>=0)setImg(i)}
function closePeople(){show('pp',false);clearInterval(ppT);ppT=null}
$('b_people').onclick=e=>{e.currentTarget.blur();show('pp',true);drawPeople();clearInterval(ppT);ppT=setInterval(drawPeople,2000)};
$('pp').onclick=e=>{if(e.target.id==='pp')closePeople()};
$('mev').onclick=e=>{if(e.target.id==='mev')show('mev',false)};
$('b_log').onclick=async e=>{e.currentTarget.blur();if(!SUB)return;const r=await getj('/api/log?'+qs({top:TOP,sub:SUB}));
  $('lg_t').textContent=SUB+' (최근 '+r.log.length+'개)';
  const A={add:'추가',delete:'삭제',edit:'수정'};
  $('lg').textContent=r.log.length?r.log.slice().reverse().map(x=>`${x.t}  ${x.who}  ${A[x.action]||x.action}  ${x.img}  (+${x.added} -${x.removed})`).join('\n'):'아직 기록이 없습니다';
  show('logv',true)};

// ---------- boot ----------
(async()=>{
  const s=await getj('/api/status');ME=s.me||'';BUILD0=s.build||'';
  if(!s.authed)await login();
  let t=sessionStorage.getItem('mr_top');
  const r=await getj('/api/tops');CL=r.classes||[];
  if(!t||!r.tops.some(x=>x.name===t))t=await pickTop();
  TOP=t;loadHist();CLI={};for(const c of CL)CLI[c.id]=c;cls=Math.min(+(localStorage.getItem('mr_cls')||0),CL.length-1);drawPal();
  await loadSubs();
  if(!SUBS.length){$('msg').textContent='이 폴더 안에 하위 폴더가 없습니다';info();$('title').textContent=TOP+'  ('+ME+')';return}
  let pos={};try{pos=JSON.parse(localStorage.getItem('mr_pos_'+TOP)||'{}')}catch(e){}
  const sub=SUBS.some(x=>x.name===pos.sub)?pos.sub:SUBS[0].name;
  await openSub(sub,pos.f);
})();
</script></body></html>'''


def main():
    ap = argparse.ArgumentParser(description='multi-reviewer: shared YOLO label editing for images/ (logs in logs/)')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--host', default='0.0.0.0', help='address to listen on (127.0.0.1 = this PC only)')
    ap.add_argument('--key', default=None, help=f'login password (default: {KEY_FILE} or C1_REVIEW_KEY)')
    ap.add_argument('--allow-host', action='append', default=[],
                    help='extra host name allowed in the Host header (besides localhost, *.ts.net, IPs)')
    ap.add_argument('--allow-funnel', action='store_true', help='also answer tailscale funnel (public) requests')
    ap.add_argument('--pull-every', type=float, default=5,
                    help='minutes between automatic "git pull" checks (0 = off). New code restarts the server')
    ap.add_argument('--no-restart', action='store_true', help='run the server directly (no automatic restart)')
    ap.add_argument('--child', action='store_true', help=argparse.SUPPRESS)
    a = ap.parse_args()
    if not a.child and not a.no_restart:
        raise SystemExit(supervise([x for x in sys.argv[1:]]))
    APP['key'] = (a.key if a.key is not None else default_key()).strip()
    if not APP['key']:
        print(f'오류: 비밀번호가 없습니다. init.bat 을 실행하거나 {KEY_FILE} 를 만드세요')
        raise SystemExit(1)
    try:
        saved = [x.strip() for x in (CONF / 'allow_hosts.txt').read_text(encoding='utf-8').splitlines()]
    except OSError:
        saved = []
    APP['allow_hosts'] = tuple(sorted({h.lower() for h in a.allow_host + saved if h and not h.startswith('#')}))
    APP['allow_funnel'] = a.allow_funnel
    IMAGES.mkdir(exist_ok=True)
    LOGS.mkdir(exist_ok=True)
    _load_sessions()
    try:
        try:
            srv = Server((a.host, a.port), H)
        except OSError:
            if not free_port(a.port):
                raise
            srv = Server((a.host, a.port), H)
    except OSError as e:
        print(f'포트 {a.port} 를 열 수 없습니다: {e}\n'
              f'이미 다른 서버(다른 창, 백그라운드, 다른 폴더의 multi-reviewer)가 이 포트를 쓰고 있을 수 있습니다. 그 서버를 끄고 다시 실행하세요.',
              flush=True)
        raise SystemExit(1)
    tops = list_tops()
    print(f'images: {IMAGES}  (폴더 {len(tops)}개: {", ".join(tops[:8])}{" ..." if len(tops) > 8 else ""})')
    print(f'logs:   {LOGS}')
    if APP['allow_hosts']:
        print('허용된 외부 주소: ' + ', '.join(APP['allow_hosts']))
    print(f'접속: http://127.0.0.1:{a.port}/  (다른 PC: http://이PC의IP:{a.port}/)  이 창을 닫으면 서버가 꺼집니다')
    print(f'버전 {BUILD}' + (f'  ·  자동 업데이트: {a.pull_every:g}분마다 git pull' if a.pull_every > 0 else '  ·  자동 업데이트 꺼짐'),
          flush=True)
    if a.child:
        threading.Thread(target=watch_code, args=(srv,), daemon=True).start()
        if a.pull_every > 0:
            threading.Thread(target=auto_pull, args=(a.pull_every * 60,), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    srv.server_close()
    if _STOP['restart']:
        raise SystemExit(RESTART_CODE)


if __name__ == '__main__':
    main()
