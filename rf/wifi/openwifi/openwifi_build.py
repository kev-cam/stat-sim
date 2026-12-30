#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
openwifi_build.py -- compile openwifi with Verilator: its receiver (github.com/open-sdr/openofdm, branch dot11zynq;
Apache-2.0) with the stand-ins of xilinx_sim.v and rx_sim.cpp, its transmitter (github.com/open-sdr/openwifi-hw; AGPL-3.0)
with tx_sim.cpp.  Neither is part of this repository.

    python3 openwifi_build.py --rx <openofdm checkout> --work <dir> [--define VITERBI_DELAY=200 ...]
    python3 openwifi_build.py --tx <openwifi-hw checkout> --work <dir>

The sources are compiled as they are.  Made in the work directory, as openwifi's own Vivado script does: the headers with
the revision, empty ones for options, and the receiver's three tables from their .coe files.
"""
import argparse
import glob
import math
import os
import re
import shutil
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


def put(work, name, text):
    with open(os.path.join(work, name), "w") as f:
        f.write(text)


def verilate(top, program, sources, include, work, defines, jobs):
    cmd = ["verilator", "--cc", "--exe", "--build", "-j", str(jobs), "-O3", "-CFLAGS", "-O2", "--default-language", "1364-2005", "-Wno-fatal",
           "-Wno-lint", "-Wno-style", "--x-assign", "fast", "-Wno-BLKANDNBLK", "--top-module", top, "--Mdir", os.path.join(work, "obj"), "-o", program,
           "-I" + work, "-I" + include] + ["-D" + d for d in defines] + sources + [os.path.join(HERE, program + ".cpp")]
    r = subprocess.run(cmd, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    put(work, "build.log", r.stdout)
    if r.returncode:
        raise SystemExit("\n".join([l for l in r.stdout.splitlines() if "rror" in l][:20]) + "\n(%s/build.log)" % work)
    return os.path.join(work, "obj", program)


def build(rx, work, defines=(), jobs=8):
    """The receiver -> the program"""
    rx, work = os.path.abspath(rx), os.path.abspath(work)
    os.makedirs(work, exist_ok=True)
    put(work, "openofdm_rx_pre_def.v", "")
    put(work, "openofdm_rx_git_rev.v", "`define OPENOFDM_RX_GIT_REV 32'h0\n")
    put(work, "roms.v", "`timescale 1ns/1ps\n" + "".join(rom(n, os.path.join(rx, c), work) for n, c in ROMS.items()))
    src = sorted(f for f in glob.glob(os.path.join(rx, "verilog", "*.v")) if not re.search(r"_tb\.v$|/common_|/rand_gen|/usrp", f))
    return verilate("openofdm_rx", "rx_sim", src + [os.path.join(HERE, "xilinx_sim.v"), os.path.join(work, "roms.v")], os.path.join(rx, "verilog"), work, defines, jobs)


def build_tx(hw, work, defines=(), jobs=8):
    """The transmitter (nothing of Xilinx's in it) -> the program; it is to be run in `work`, where its tables are"""
    src, work = os.path.join(os.path.abspath(hw), "ip", "openofdm_tx", "src"), os.path.abspath(work)
    os.makedirs(work, exist_ok=True)
    put(work, "openofdm_tx_pre_def.v", "")
    put(work, "openofdm_tx_git_rev.v", "`define OPENOFDM_TX_GIT_REV 32'h0\n")
    for f in glob.glob(os.path.join(src, "*.mem")):
        shutil.copy(f, work)
    return verilate("openofdm_tx", "tx_sim", sorted(f for f in glob.glob(os.path.join(src, "*.v")) if not f.endswith("_tb.v")), src, work, defines, jobs)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--rx")
    what.add_argument("--tx")
    ap.add_argument("--work", required=True)
    ap.add_argument("--define", action="append", default=[])
    a = ap.parse_args()
    print(build(a.rx, a.work, a.define) if a.rx else build_tx(a.tx, a.work, a.define))
