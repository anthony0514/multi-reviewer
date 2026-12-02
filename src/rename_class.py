"""Change one class into another in every label of a folder (e.g. joint_crack -> other_crack).

    python src/rename_class.py <folder> <from> <to> [--dry] [--who NAME]

<folder>: images\\<top>  or  images\\<top>\\<sub>  (also just <top> or <top>\\<sub>)
<from> / <to>: class id (joint_crack) or the number shown on screen (6 = 6th class in src/classes.json).

It saves through the same code the server uses, so classes.txt, the YOLO txt files and logs\\...\\edits.jsonl
all stay right, and every box keeps the name of the person who drew it. Safe while the server is running.
"""
import argparse
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reviewer as R  # noqa: E402


def class_id(v):
    v = v.strip()
    if v.isdigit():
        ids = [c['id'] for c in R.load_classes()]
        n = int(v)
        if not 1 <= n <= len(ids):
            sys.exit(f'클래스 번호 {n} 이 없습니다 (1 ~ {len(ids)})')
        return ids[n - 1]
    return v


def targets(folder):
    """-> [(top, sub)] for images\\<top>[\\<sub>]."""
    p = Path(unicodedata.normalize('NFC', folder.strip().strip('"'))).resolve() if Path(folder).is_absolute() \
        else None
    parts = [x for x in folder.replace('\\', '/').strip().strip('"').strip('/').split('/') if x and x != '.']
    if p is not None:
        try:
            parts = list(p.relative_to(R.IMAGES.resolve()).parts)
        except ValueError:
            sys.exit(f'{folder} 는 {R.IMAGES} 안의 폴더가 아닙니다')
    elif parts and parts[0].lower() == 'images':
        parts = parts[1:]
    parts = [unicodedata.normalize('NFC', x) for x in parts]
    if not parts or len(parts) > 2:
        sys.exit('폴더는 images\\<상위폴더> 또는 images\\<상위폴더>\\<하위폴더> 로 주세요')
    top = parts[0]
    if top not in R.list_tops():
        sys.exit(f'상위 폴더가 없습니다: images\\{top}')
    if len(parts) == 2:
        if parts[1] not in R.list_subs(top):
            sys.exit(f'하위 폴더가 없습니다: images\\{top}\\{parts[1]}')
        return [(top, parts[1])]
    return [(top, s) for s in R.list_subs(top)]


def main():
    ap = argparse.ArgumentParser(description='폴더 안 라벨의 클래스를 다른 클래스로 일괄 변경')
    ap.add_argument('folder')
    ap.add_argument('src', metavar='from')
    ap.add_argument('dst', metavar='to')
    ap.add_argument('--dry', action='store_true', help='바꾸지 않고 몇 개인지만 보기')
    ap.add_argument('--who', default='일괄변경', help='편집 기록에 남길 이름 (기본: 일괄변경)')
    a = ap.parse_args()
    return run(a.folder, a.src, a.dst, a.dry, a.who)


def run(folder, src, dst, dry=False, who='일괄변경'):
    """Change class src into dst in every label under folder. Returns 0 = ok, 1 = some images failed."""
    a = argparse.Namespace(folder=folder, dry=dry, who=who)
    src, dst = class_id(src), class_id(dst)
    if src == dst:
        sys.exit('바꿀 클래스와 새 클래스가 같습니다')
    if not R.re.fullmatch(r'[\w.-]{1,60}', dst):
        sys.exit(f'클래스 이름이 잘못되었습니다: {dst}')
    print(f'{src} -> {dst}' + ('   (미리보기: 파일은 바꾸지 않음)' if a.dry else ''))
    total_box = total_img = failed = 0
    for top, sub in targets(a.folder):
        D = R.sub_dir(top, sub)
        n_box = n_img = 0
        for rel in R.list_images(D):
            boxes, ver = R.read_label(D / rel)
            hit = [i for i, b in enumerate(boxes) if b['c'] == src]
            if not hit:
                continue
            n_box += len(hit)
            n_img += 1
            if a.dry:
                continue
            send = [{'c': dst if b['c'] == src else b['c'], 'x': b['cx'] - b['w'] / 2, 'y': b['cy'] - b['h'] / 2,
                     'w': b['w'], 'h': b['h'], 'from': i} for i, b in enumerate(boxes)]
            r = R.save_label(top, sub, rel, send, ver, a.who)
            if not r.get('ok'):
                failed += 1
                print(f'  실패 {sub}/{rel}: {r.get("err")}')
        if n_box:
            print(f'  {top}\\{sub}: 사진 {n_img}장, 박스 {n_box}개')
        total_box += n_box
        total_img += n_img
    print(f'합계: 사진 {total_img}장, 박스 {total_box}개' + (' 를 바꿀 수 있습니다' if a.dry else ' 를 바꿨습니다')
          + (f'  (실패 {failed}장, 다시 실행하면 됩니다)' if failed else ''))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
