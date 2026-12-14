"""Command line for .shrink files.

    python shrink_cli.py pack <path> [out.shrink]
    python shrink_cli.py unpack <file.shrink> [folder]
    python shrink_cli.py info <file.shrink>
"""

from __future__ import annotations

import sys
from pathlib import Path

import shrink_format as sf


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd, target = argv[1], Path(argv[2]) if len(argv) > 2 else None

    if cmd == "pack":
        if target is None:
            print("usage: pack <path> [out.shrink]")
            return 2
        out = Path(argv[3]) if len(argv) > 3 else Path(f"{target.name}{sf.EXT}")
        res = sf.pack(target, out)
        print(f"packed {res['files']} files: {sf.human(res['raw'])} -> {sf.human(res['size'])} "
              f"({res['ratio']:.2f}x)  verified={res['verified']}")
        print(f"output: {out}")
        return 0 if res["verified"] else 1

    if cmd == "unpack":
        if target is None:
            print("usage: unpack <file.shrink> [folder]")
            return 2
        dest = Path(argv[3]) if len(argv) > 3 else Path(target.stem + "-restored")
        res = sf.unpack(target, dest)
        print(f"restored {res['count']} files ({sf.human(res['raw'])}) into {dest}")
        print(f"verified={res['verified']}")
        if res["bad"]:
            print("bad files:", ", ".join(res["bad"][:10]))
        return 0 if res["ok"] else 1

    if cmd == "info":
        if target is None:
            print("usage: info <file.shrink>")
            return 2
        data = sf.info(target)
        print(f"root: {data['root']}  kind: {data['kind']}  files: {data['count']}")
        print(f"{sf.human(data['raw'])} -> {sf.human(data['size'])} ({data['ratio']:.2f}x)")
        for name in data["files"][:20]:
            print("  ", name)
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
