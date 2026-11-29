"""Run the diskless SDDM guest with Main and an independent Island."""

import sys
from run_sddm import main

if __name__ == "__main__":
    sys.exit(main(main_profile=True, island_profile=True))
