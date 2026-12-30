#!/usr/bin/env python3
"""Handle valid SMAP RX FIFO 16-bit register writes explicitly."""

from pathlib import Path


def find_smap_cpp(root: Path) -> Path:
    for path in root.rglob("smap.cpp"):
        if "DEV9" in path.parts:
            return path
    raise FileNotFoundError("Could not locate pcsx2/DEV9/smap.cpp")


root = Path.cwd()
smap = find_smap_cpp(root)
text = smap.read_text(encoding="utf-8")

anchor = """\t\tcase SMAP_R_TXFIFO_WR_PTR:
\t\t\tDevCon.WriteLn("DEV9: SMAP: SMAP_R_TXFIFO_WR_PTR 16bit write %x", value);
\t\t\tdev9Ru16(addr) = value;
\t\t\treturn;
"""

replacement = """\t\tcase SMAP_R_RXFIFO_CTRL:
\t\t\tdev9Ru16(addr) = value;
\t\t\treturn;

\t\tcase SMAP_R_RXFIFO_RD_PTR:
\t\t\tdev9Ru32(addr) = value & 16383;
\t\t\treturn;

\t\tcase SMAP_R_RXFIFO_SIZE:
\t\t\tdev9Ru32(addr) = value & 16383;
\t\t\treturn;

\t\tcase SMAP_R_RXFIFO_FRAME_CNT:
\t\t\tdev9Ru16(addr) = value;
\t\t\treturn;

\t\tcase SMAP_R_RXFIFO_FRAME_DEC:
\t\t\t{
\t\t\t\tu16 count = dev9Ru8(SMAP_R_RXFIFO_FRAME_CNT);
\t\t\t\tif (count > 0)
\t\t\t\t\tdev9Ru8(SMAP_R_RXFIFO_FRAME_CNT) = count - 1;
\t\t\t\tdev9Ru16(addr) = value;
\t\t\t\treturn;
\t\t\t}

\t\tcase SMAP_R_TXFIFO_WR_PTR:
\t\t\tDevCon.WriteLn("DEV9: SMAP: SMAP_R_TXFIFO_WR_PTR 16bit write %x", value);
\t\t\tdev9Ru16(addr) = value;
\t\t\treturn;
"""

if replacement in text:
    print("[OK] SMAP RX FIFO 16-bit register writes already patched")
elif anchor not in text:
    raise SystemExit("Could not locate SMAP 16-bit write switch")
else:
    smap.write_text(text.replace(anchor, replacement), encoding="utf-8")
    print("[PATCHED] smap.cpp: handled SMAP RX FIFO 16-bit register writes")
