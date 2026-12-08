"""Deterministic driver gates for clipboard launch/socket race verification."""

import json
import os
import select

from control import RUNTIME, Refused, fixture_only


def path(stage, permit):
    return RUNTIME / f"clipboard-test-{stage}-{permit}"


def hold(stage, permit, invocation=None):
    fixture_only()
    gate = path(stage, permit)
    os.mkfifo(gate, mode=0o600)
    with os.fdopen(os.open(gate, os.O_RDWR | os.O_NONBLOCK), "rb") as reader:
        temporary = gate.with_suffix(".tmp")
        temporary.write_text(json.dumps({"pid": os.getpid(), "invocation": invocation}))
        temporary.replace(gate.with_suffix(".ready"))
        if not select.select([reader], [], [], 60)[0] or reader.read(1) != b"+":
            raise Refused(f"clipboard test gate expired: {stage}")
