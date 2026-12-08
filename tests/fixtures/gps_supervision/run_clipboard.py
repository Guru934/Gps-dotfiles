"""Run the diskless SDDM guest with Main, Island, and supervised clipboard text watcher."""

import sys
from run_sddm import main

if __name__ == "__main__":
    sys.exit(main(main_profile=True, island_profile=True, clipboard_profile=True))
