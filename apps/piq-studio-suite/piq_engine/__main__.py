from . import run_self_test
import sys

if __name__ == "__main__":
    ok = run_self_test()
    sys.exit(0 if ok else 1)
