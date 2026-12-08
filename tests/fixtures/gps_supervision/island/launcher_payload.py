"""Non-single-instance application started by the guest desktop entry."""

import os
from pathlib import Path
import socket
import sys


def main():
    name, *_ = sys.argv[1:]
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / f"island-app-{name}"
    with socket.socket(socket.AF_UNIX) as endpoint:
        endpoint.bind(str(path))
        endpoint.listen()
        while True:
            connection, _ = endpoint.accept()
            with connection:
                connection.settimeout(2)
                if connection.recv(16) == b"ping":
                    connection.sendall(b"pong")


if __name__ == "__main__":
    main()
