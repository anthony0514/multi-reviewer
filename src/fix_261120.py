"""One-click job (fix_261120.bat), only in the two folders below:
    other_crack (7 기타 균열)   -> road_joint (11 도로 연결부)   - every box
    joint_crack (6 이음부 균열) -> road_joint (11 도로 연결부)   - every box
It first prints how many boxes of each class the folder has, so you can see what is there.
Running it again changes nothing."""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reviewer as R  # noqa: E402
from rename_class import run, targets  # noqa: E402

FOLDERS = ['GT_main_c2_261120_김가은+장병근', 'GT_main_261120_c2_장지성']
MOVE = [('other_crack', 'road_joint'), ('joint_crack', 'road_joint')]


def class_counts(folder):
    n_sub, cnt = 0, Counter()
    for top, sub in targets(folder):
        D = R.sub_dir(top, sub)
        n_sub += 1
        for rel in R.list_images(D):
            cnt.update(b['c'] for b in R.read_label(D / rel)[0])
    return n_sub, cnt


def show_counts(title, n_sub, cnt):
    no = {c['id']: i + 1 for i, c in enumerate(R.load_classes())}
    ko = {c['id']: c.get('ko', '') for c in R.load_classes()}
    print(f'{title} (하위 폴더 {n_sub}개): ' + (', '.join(
        f'{no.get(c, "?")}번 {ko.get(c) or c}({c}) {n}개' for c, n in sorted(cnt.items(), key=lambda x: no.get(x[0], 99)))
        or '박스 없음'), flush=True)


if __name__ == '__main__':
    rc = 0
    for f in FOLDERS:
        print(f'\n=== images\\{f} ===', flush=True)
        try:
            show_counts('지금 박스', *class_counts(f))
            for src, dst in MOVE:
                rc |= run(f, src, dst)
            show_counts('바꾼 뒤', *class_counts(f))
        except SystemExit as e:  # folder missing etc.: report and go on with the next one
            print(f'  건너뜀: {e}')
            rc = 1
    sys.exit(rc)
