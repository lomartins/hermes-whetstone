"""Command-line entry point for Whetstone and its memory engine."""
import sys


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == 'memory':
        from .memory.cli import main as memory_main
        return memory_main(args[1:])
    if args and args[0] == 'privacy':
        from .improver.privacy import main as privacy_main
        return privacy_main(args[1:])
    if args and args[0] == 'undo':
        from .improver.cycle import undo_main
        return undo_main(args[1:])
    if args and args[0] == 'verify-commit':
        import argparse
        from pathlib import Path
        from .improver.publish import verify_commit
        parser = argparse.ArgumentParser(prog='whetstone verify-commit')
        parser.add_argument('tip')
        parser.add_argument('--repo', type=Path, default=Path.cwd())
        options = parser.parse_args(args[1:])
        passed = verify_commit(options.repo, options.tip)
        print('Exact commit tests:', 'passed' if passed else 'failed or unavailable')
        return int(not passed)
    from .improver.cycle import main as improver_main
    return improver_main(args)


if __name__ == '__main__':
    raise SystemExit(main())