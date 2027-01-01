"""Route maintenance commands before the legacy CLI imports live storage."""

import sys


def main():
    if sys.argv[1:2] == ["split-vectors"]:
        from .split_vectors import split_vectors
        split_vectors.main(args=sys.argv[2:], prog_name="sbpeye split-vectors")
    elif sys.argv[1:3] == ["circulars", "mirror"]:
        from .mirror import mirror
        mirror.main(args=sys.argv[3:], prog_name="sbpeye circulars mirror")
    else:
        from .commands import main as legacy_main
        legacy_main()


if __name__ == "__main__":
    main()
