"""Quick offline replay of the new account quota across a release transition."""
import argparse
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_v2_rollback


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', required=True, type=Path)
    parser.add_argument('--previous', required=True, type=Path)
    parser.add_argument('--candidate', required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='ozon-quota-pair-') as directory:
        root = Path(directory)
        check_v2_rollback.check_finance(args.python, args.previous, args.candidate, root)
        check_v2_rollback.check_cooldowns(args.python, args.previous, args.candidate, root)


if __name__ == '__main__':
    main()
