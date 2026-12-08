"""Run the disposable SDDM guest with the real GPS Main profile."""

import sys
from run_sddm import main

if __name__ == "__main__":
    sys.exit(main(main_profile=True))
