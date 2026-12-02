"""One-click job (fix_261120.bat): joint_crack (6 이음부 균열) -> other_crack (7 기타 균열),
only in these image folders. Running it again changes nothing (no joint_crack left)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rename_class import run  # noqa: E402

FOLDERS = ['GT_main_c2_261120_김가은+장병근', 'GT_main_261120_c2_장지성']

if __name__ == '__main__':
    rc = 0
    for f in FOLDERS:
        print(f'\n=== images\\{f} ===', flush=True)
        try:
            rc |= run(f, 'joint_crack', 'other_crack')
        except SystemExit as e:  # folder missing etc.: report and go on with the next one
            print(f'  건너뜀: {e}')
            rc = 1
    sys.exit(rc)
