#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
openwifi_build.py -- compile openwifi's receiver (Verilog, github.com/open-sdr/openofdm, branch dot11zynq; Apache-2.0,
not part of this repository) with Verilator, the stand-ins of xilinx_sim.v for the Xilinx parts, and rx_sim.cpp.

    python3 openwifi_build.py --rx <openofdm checkout> --work <dir> [--define VITERBI_DELAY=200 ...]

The sources are compiled as they are.  Made in the work directory, as openwifi's own Vivado script does: the header with
the revision, an empty one for options, and the three tables from their .coe files.
"""
import argparse
import glob
import math
import os
import re
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
ROMS = {"rot_lut": "verilog/rot_lut.coe", "deinter_lut": "verilog/deinter_lut.coe", "atan_lut": "verilog/Xilinx/zynq/atan_lut/atan_lut.coe"}


def rom(name, coe, work):
    """A table as a module: a read port, or two, a clock late."""
    text = open(coe).read()
    if not re.search(r"radix\s*=\s*2\s*;", text):
        raise SystemExit("%s: not binary" % coe)
    words = re.findall(r"[01]+", text.split("vector")[1])
    mem = os.path.join(work, name + ".mem")
    with open(mem, "w") as f:
        f.write("\n".join(words) + "\n")
    w, a = len(words[0]), math.ceil(math.log2(len(words)))
    return """module %s (input clka, input [%d:0] addra, output reg [%d:0] douta, input clkb, input [%d:0] addrb, output reg [%d:0] doutb);
    reg [%d:0] mem [0:%d];
    initial $readmemb("%s", mem);
    always @(posedge clka) douta <= mem[addra];
    always @(posedge clkb) doutb <= mem[addrb];
endmodule
""" % (name, a - 1, w - 1, a - 1, w - 1, w - 1, 2 ** a - 1, mem)


def build(rx, work, defines=(), jobs=8):
    """-> the program"""
    rx, work = os.path.abspath(rx), os.path.abspath(work)
    os.makedirs(work, exist_ok=True)

    def put(name, text):
        with open(os.path.join(work, name), "w") as f:
            f.write(text)
    put("openofdm_rx_pre_def.v", "")
    put("openofdm_rx_git_rev.v", "`define OPENOFDM_RX_GIT_REV 32'h0\n")
    put("roms.v", "`timescale 1ns/1ps\n" + "".join(rom(n, os.path.join(rx, c), work) for n, c in ROMS.items()))
    src = sorted(f for f in glob.glob(os.path.join(rx, "verilog", "*.v")) if not re.search(r"_tb\.v$|/common_|/rand_gen|/usrp", f))
    cmd = ["verilator", "--cc", "--exe", "--build", "-j", str(jobs), "-O3", "-CFLAGS", "-O2", "--default-language", "1364-2005", "-Wno-fatal",
           "-Wno-lint", "-Wno-style", "--x-assign", "fast", "-Wno-BLKANDNBLK", "--top-module", "openofdm_rx", "--Mdir", os.path.join(work, "obj"), "-o", "rx_sim",
           "-I" + work, "-I" + os.path.join(rx, "verilog")] + ["-D" + d for d in defines]
    cmd += src + [os.path.join(HERE, "xilinx_sim.v"), os.path.join(work, "roms.v"), os.path.join(HERE, "rx_sim.cpp")]
    r = subprocess.run(cmd, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    put("build.log", r.stdout)
    if r.returncode:
        raise SystemExit("\n".join([l for l in r.stdout.splitlines() if "rror" in l][:20]) + "\n(%s/build.log)" % work)
    return os.path.join(work, "obj", "rx_sim")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rx", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--define", action="append", default=[])
    a = ap.parse_args()
    print(build(a.rx, a.work, a.define))
