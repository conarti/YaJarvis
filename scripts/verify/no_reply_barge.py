#!/usr/bin/env python3
"""Repro check: a conversation requested the model and never produced first voice.

Exit 1 when the bug is present. Exit 0 when every requested conversation
produced a first voice. Exit 2 on usage error.

Usage:
  no_reply_barge.py LOG [LOG ...]

A conversation starts at an activation line («активация (слово» or
«активация (двойное» or «активация (кнопка») and ends at the next activation
or an end marker. A request is «запрошена модель» in that span.
"""
import sys
from pathlib import Path

ENDS = ("разговор: тишина", "разговор прерван", "молчу", "люди говорят между собой")


def is_activation(line):
    return "Джарвис: активация (" in line


def conversations(lines):
    convs = []
    cur = None
    for line in lines:
        if is_activation(line):
            if cur is not None:
                convs.append(cur)
            cur = {"start": line.strip(), "request": False, "voice": False, "barge_before_voice": 0, "end": ""}
            continue
        if cur is None:
            continue
        if "запрошена модель" in line:
            cur["request"] = True
        if "первый голос" in line:
            cur["voice"] = True
        if "голос поверх ответа" in line and not cur["voice"]:
            cur["barge_before_voice"] += 1
        if any(e in line for e in ENDS):
            cur["end"] = line.strip()
            convs.append(cur)
            cur = None
    if cur is not None:
        convs.append(cur)
    return convs


def main(argv):
    if len(argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    bad = 0
    total = 0
    for name in argv[1:]:
        lines = Path(name).read_text(errors="replace").splitlines()
        for c in conversations(lines):
            if not c["request"]:
                continue
            total += 1
            status = "NO_REPLY" if not c["voice"] else "replied"
            if not c["voice"]:
                bad += 1
            print(f"{status} barge_before_voice={c['barge_before_voice']} start={c['start'][:110]}")
    print(f"requested={total} no_reply={bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
