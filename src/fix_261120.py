"""One-click job (fix_261120.bat), only in the two folders below:
    joint_crack (6 이음부 균열)  -> road_joint (11 도로 연결부)

The first version of this job turned joint_crack into other_crack (7 기타 균열). Those boxes are moved on to
road_joint too: they are found in logs/.../edits.jsonl (an "일괄변경" edit that turned joint_crack into
other_crack at the same position). other_crack boxes that people drew themselves are left alone.
Running it again changes nothing."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reviewer as R  # noqa: E402
from rename_class import run, targets  # noqa: E402

FOLDERS = ['GT_main_c2_261120_김가은+장병근', 'GT_main_261120_c2_장지성']
OLD, WRONG, NEW = 'joint_crack', 'other_crack', 'road_joint'
WHO = '일괄변경'


def pos(b):
    return tuple(R.f6(v) for v in b[1:5]) if isinstance(b, list) else tuple(R.f6(b[k]) for k in ('cx', 'cy', 'w', 'h'))


def undo_first_version(folder):
    """other_crack boxes that the first version made out of joint_crack -> road_joint. Returns (images, boxes)."""
    n_img = n_box = 0
    for top, sub in targets(folder):
        D = R.sub_dir(top, sub)
        _, ents = R.read_log(top, sub)
        moved = {}  # image -> positions turned from joint_crack into other_crack by the first version
        for e in ents:
            if e.get('who') != WHO:
                continue
            was = {pos(b) for b in e.get('before') or [] if b and b[0] == OLD}
            now = {pos(b) for b in e.get('after') or [] if b and b[0] == WRONG}
            if was & now:
                moved.setdefault(e.get('img'), set()).update(was & now)
        for rel, spots in moved.items():
            if rel not in R.list_images(D):
                continue
            boxes, ver = R.read_label(D / rel)
            hit = [i for i, b in enumerate(boxes) if b['c'] == WRONG and pos(b) in spots]
            if not hit:
                continue
            send = [{'c': NEW if i in hit else b['c'], 'x': b['cx'] - b['w'] / 2, 'y': b['cy'] - b['h'] / 2,
                     'w': b['w'], 'h': b['h'], 'from': i} for i, b in enumerate(boxes)]
            r = R.save_label(top, sub, rel, send, ver, WHO)
            if r.get('ok'):
                n_img += 1
                n_box += len(hit)
            else:
                print(f'  실패 {sub}/{rel}: {r.get("err")}')
    return n_img, n_box


if __name__ == '__main__':
    rc = 0
    for f in FOLDERS:
        print(f'\n=== images\\{f} ===', flush=True)
        try:
            i, b = undo_first_version(f)
            print(f'{WRONG} -> {NEW} (전에 이음부 균열에서 바꿨던 것만): 사진 {i}장, 박스 {b}개')
            rc |= run(f, OLD, NEW)
        except SystemExit as e:  # folder missing etc.: report and go on with the next one
            print(f'  건너뜀: {e}')
            rc = 1
    sys.exit(rc)
