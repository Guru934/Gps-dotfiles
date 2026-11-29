"""Endpoint validation for the designated direct-exec guest Hyprland unit."""

import os
from pathlib import Path
import re
import socket
import stat
import struct


class EndpointError(Exception):
    pass


def is_compositor(process):
    return os.path.samestat((process / "exe").stat(), Path("/usr/bin/Hyprland").stat())


def name_pair(recorded):
    if recorded is None:
        display = os.getenv("WAYLAND_DISPLAY", "")
        signature = os.getenv("HYPRLAND_INSTANCE_SIGNATURE", "")
    else:
        display, signature = recorded["display"], recorded["signature"]
    if (not re.fullmatch(r"wayland-[0-9]+", display)
            or not re.fullmatch(r"[0-9a-f]{40}_[0-9]+_[0-9]+", signature)):
        raise EndpointError("unknown endpoint name")
    return display, signature


def endpoints(runtime, pid, recorded):
    display, signature = name_pair(recorded)
    instance = runtime / "hypr" / signature
    verified = []
    try:
        directories = [path.lstat() for path in (instance.parent, instance)]
        if any(not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
               or info.st_mode & 0o022 for info in directories):
            raise EndpointError("unsafe-runtime")
        for path in (runtime / display, instance / ".socket.sock"):
            before = path.lstat()
            if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
                raise EndpointError("unknown endpoint")
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(str(path))
                creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                peer, uid, _ = struct.unpack("3i", creds)
            if (peer, uid) != (pid, os.getuid()) or not os.path.samestat(before, path.lstat()):
                raise EndpointError("unknown endpoint peer")
            verified.append([before.st_dev, before.st_ino])
        if any(not os.path.samestat(info, path.lstat())
               for info, path in zip(directories, (instance.parent, instance))):
            raise EndpointError("unknown endpoint directory")
    except (FileNotFoundError, ConnectionRefusedError):
        raise EndpointError("socket-missing") from None
    return {"display": display, "signature": signature, "identities": verified}
