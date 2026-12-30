#!/usr/bin/env python3
"""
patch_dev9_rx_flow.py
Backports Reliquary-style queued frame delivery & interrupt pacing to ARMSX2 DEV9:
  1. Uses dev9Ru32(SMAP_R_RXFIFO_RD_PTR) + dev9.rxfifo_wr_ptr for accurate ring math
  2. Enforces single-frame-per-DMA-cycle drip + 4KB SMAP RX ring backpressure
  3. Adds an IRQ edge-trigger guard in smap.cpp so SMAP RX interrupts don't storm the IOP
  4. Sets SO_RCVBUF=8192 and TCP_NODELAY on host TCP sockets
  5. Caps DEV9 emulated TCP receive window from 16384 -> 8192 bytes
"""

import os
import re
import sys
from pathlib import Path


def get_search_root() -> Path:
    src = Path.cwd() / "src"
    return src if src.is_dir() else Path.cwd()


def find_file(root: Path, filename_lower: str) -> Path:
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            if fn.lower() == filename_lower and "dev9" in dirpath.lower():
                return Path(dirpath) / fn
    raise FileNotFoundError(f"Could not locate {filename_lower} under {root}/**/DEV9")


def patch_smap(smap_h: Path, smap_cpp: Path) -> None:
    h_txt = smap_h.read_text(encoding="utf-8")
    cpp_txt = smap_cpp.read_text(encoding="utf-8")

    if "smap_can_accept_frame" in cpp_txt:
        print("[OK] smap.cpp already patched with single-frame drip & IRQ guard")
        return

    # Keep exact SMAP RX pointer detection (dev9Ru32(SMAP_R_RXFIFO_RD_PTR) + dev9.rxfifo_wr_ptr)
    m = re.search(
        r"SMAP DMA READ START:.*?"
        r"(dev9(?:Ru32|Rs32)\s*\(\s*SMAP_R_RXFIFO_RD_PTR\s*\)|[^,\n;]*rxfifo_rd_ptr)"
        r"\s*,\s*"
        r"(dev9\.rxfifo_wr_ptr|[^,\n;]*rxfifo_wr_ptr)",
        cpp_txt,
        re.DOTALL,
    )
    if m:
        rd_expr, wr_expr = m.group(1).strip(), m.group(2).strip()
    else:
        rd_expr = "dev9Ru32(SMAP_R_RXFIFO_RD_PTR)"
        wr_expr = "dev9.rxfifo_wr_ptr"

    print(f"[INFO] Detected SMAP RX pointers: rd={rd_expr}, wr={wr_expr}")

    decls = """
u32 smap_rx_free_bytes();
bool smap_can_accept_frame();
void smap_mark_frame_enqueued();
"""
    if "smap_can_accept_frame" not in h_txt:
        if "#endif" in h_txt:
            idx = h_txt.rfind("#endif")
            h_txt = h_txt[:idx] + decls + "\n" + h_txt[idx:]
        else:
            h_txt += decls
        smap_h.write_text(h_txt, encoding="utf-8")
        print(f"[PATCHED] {smap_h}")

    if "#include <atomic>" not in cpp_txt:
        cpp_txt = "#include <atomic>\n" + cpp_txt

    atomic_state = """namespace
{
\tstd::atomic<bool> g_smap_frame_drip_pending{false};
\tstd::atomic<bool> g_smap_rx_irq_in_flight{false};
}
"""
    if "g_smap_frame_drip_pending" not in cpp_txt:
        include_end = cpp_txt.index("#include <atomic>") + len("#include <atomic>")
        cpp_txt = cpp_txt[:include_end] + "\n" + atomic_state + cpp_txt[include_end:]

    helper_impl = f"""
u32 smap_rx_free_bytes()
{{
\tconst u32 ring_size = 16384;
\tu32 rd = static_cast<u32>({rd_expr}) & 0x3FFF;
\tu32 wr = static_cast<u32>({wr_expr}) & 0x3FFF;
\tu32 used = (wr >= rd) ? (wr - rd) : (ring_size - rd + wr);
\tif (used >= ring_size - 4)
\t\treturn 0;
\treturn (ring_size - 4) - used;
}}

bool smap_can_accept_frame()
{{
\tif (smap_rx_free_bytes() < 4096)
\t\treturn false;
\tif (g_smap_frame_drip_pending.load(std::memory_order_acquire))
\t\treturn false;
\treturn true;
}}

void smap_mark_frame_enqueued()
{{
\tg_smap_frame_drip_pending.store(true, std::memory_order_release);
}}
"""

    dma_read_pattern = re.compile(
        r"(void\s+(?:CALLBACK\s+)?(?:DEV9readDMA8Mem|smap_readDMA8Mem)\s*\([^)]*\)\s*\{)",
        re.MULTILINE,
    )
    dma_release = (
        r"\1\n"
        r"\tg_smap_frame_drip_pending.store(false, std::memory_order_release);\n"
        r"\tg_smap_rx_irq_in_flight.store(false, std::memory_order_release);\n"
    )
    cpp_txt, dma_cnt = dma_read_pattern.subn(dma_release, cpp_txt, count=1)
    if dma_cnt:
        print("[PATCHED] smap.cpp: released single-frame drip gate inside DEV9readDMA8Mem")
    else:
        print("[WARN] Could not hook DEV9readDMA8Mem; drip gate will rely on RX drain threshold")

    rx_irq_pattern = re.compile(r"(DEV9irq\s*\(\s*1\s*<<\s*6\s*\)\s*;)")
    rx_irq_guard = (
        r"if (!g_smap_rx_irq_in_flight.exchange(true, std::memory_order_acq_rel)) { \1 }"
    )
    cpp_txt, irq_cnt = rx_irq_pattern.subn(rx_irq_guard, cpp_txt)
    if irq_cnt:
        print(f"[PATCHED] smap.cpp: added edge-trigger guard to {irq_cnt} SMAP RX IRQ call(s)")

    cpp_txt = cpp_txt.rstrip() + "\n" + helper_impl
    smap_cpp.write_text(cpp_txt, encoding="utf-8")
    print(f"[PATCHED] {smap_cpp}")


def patch_sockets(sockets_cpp: Path, smap_h: Path) -> None:
    txt = sockets_cpp.read_text(encoding="utf-8")

    if "smap_can_accept_frame" in txt:
        print("[OK] sockets.cpp already patched with single-frame drip & socket tuning")
        return

    rel_smap_h = os.path.relpath(smap_h, sockets_cpp.parent).replace("\\", "/")
    if not re.search(r'#include\s+["<].*smap\.h[">]', txt):
        txt = re.sub(
            r'(#include\s+["<][^">]+[">]\s*\n)',
            rf'\1#include "{rel_smap_h}"\n',
            txt,
            count=1,
        )

    recv_pattern = re.compile(
        r"(bool\s+SocketAdapter::recv\s*\([^)]*\)\s*\{)",
        re.MULTILINE,
    )
    guard = (
        r"\1\n"
        r"\t// Reliquary-style paced delivery: 1 frame per cycle & >= 4KB SMAP RX ring headroom\n"
        r"\tif (!smap_can_accept_frame())\n"
        r"\t\treturn false;\n"
    )
    new_txt, count = recv_pattern.subn(guard, txt, count=1)
    if count == 0:
        raise RuntimeError("Could not find bool SocketAdapter::recv(...) in sockets.cpp")

    recv_start = new_txt.find("bool SocketAdapter::recv")
    if recv_start != -1:
        recv_end = new_txt.find("\nbool SocketAdapter::send", recv_start)
        if recv_end == -1:
            recv_end = len(new_txt)
        head = new_txt[:recv_start]
        recv_body = new_txt[recv_start:recv_end]
        tail = new_txt[recv_end:]
        recv_body = recv_body.replace(
            "if (NetAdapter::recv(pkt))\n\t\treturn true;",
            "__SMAP_MARKED_NET_ADAPTER_RECV__",
        )
        recv_body, ret_cnt = re.subn(
            r"\breturn\s+true\s*;",
            "smap_mark_frame_enqueued();\n\t\t\treturn true;",
            recv_body,
        )
        recv_body = recv_body.replace(
            "__SMAP_MARKED_NET_ADAPTER_RECV__",
            "if (NetAdapter::recv(pkt))\n"
            "\t\t{\n"
            "\t\t\tsmap_mark_frame_enqueued();\n"
            "\t\t\treturn true;\n"
            "\t\t}",
        )
        if ret_cnt:
            new_txt = head + recv_body + tail
            print(f"[PATCHED] sockets.cpp: armed single-frame drip on {ret_cnt} recv success return(s)")

    sock_create = re.compile(r"(socket\s*\(\s*AF_INET\s*,\s*SOCK_STREAM\s*,[^;]+;)")
    sock_opts = (
        r"\1\n"
        r"\t\t{\n"
        r"\t\t\tint rcvbuf = 8192;\n"
        r"\t\t\tint nodelay = 1;\n"
        r"\t\t\tsetsockopt(sock, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char*>(&rcvbuf), sizeof(rcvbuf));\n"
        r"\t\t\tsetsockopt(sock, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));\n"
        r"\t\t}\n"
    )
    new_txt, sc = sock_create.subn(sock_opts, new_txt, count=1)
    if sc:
        print("[PATCHED] sockets.cpp: added SO_RCVBUF=8192 and TCP_NODELAY")

    sockets_cpp.write_text(new_txt, encoding="utf-8")
    print(f"[PATCHED] {sockets_cpp}")


def patch_tcp_window(root: Path) -> None:
    total_patched = 0
    for dirpath, _, filenames in os.walk(root):
        if "dev9" not in dirpath.lower():
            continue
        for fn in filenames:
            if not fn.lower().endswith((".cpp", ".h")):
                continue
            if "tcp" not in fn.lower() and "tcp" not in dirpath.lower():
                continue

            fpath = Path(dirpath) / fn
            txt = fpath.read_text(encoding="utf-8", errors="ignore")
            new_txt, c1 = re.subn(
                r"\b(window(?:Size)?\s*(?:=|\()\s*)16384\b",
                r"\g<1>8192",
                txt,
            )
            new_txt, c2 = re.subn(
                r"\b(window(?:Size)?\s*(?:=|\()\s*)0x4000\b",
                r"\g<1>0x2000",
                new_txt,
                flags=re.IGNORECASE,
            )
            if (c1 + c2) > 0:
                fpath.write_text(new_txt, encoding="utf-8")
                total_patched += c1 + c2
                print(f"[PATCHED] {fpath} (updated {c1 + c2} TCP window occurrence(s) -> 8192)")

    if total_patched == 0:
        print("[WARN] No 16384 window constant found in DEV9 TCP files")


def main() -> None:
    root = get_search_root()
    smap_h = find_file(root, "smap.h")
    smap_cpp = find_file(root, "smap.cpp")
    sockets_cpp = find_file(root, "sockets.cpp")

    patch_smap(smap_h, smap_cpp)
    patch_sockets(sockets_cpp, smap_h)
    patch_tcp_window(root)
    print("[DONE] Reliquary-style single-frame drip + IRQ edge-trigger guard applied.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
