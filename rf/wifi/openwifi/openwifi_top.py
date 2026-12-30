#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
openwifi_top.py -- a top for openwifi's five blocks (rx_intf, openofdm_rx, xpu, openofdm_tx, tx_intf), wired as its own Vivado
block design (boards/<board>/src/system.bd) wires them.  Left out: the side channel (a recorder), the DMA engines, the buses.

Of the top: `clk` (100 MHz), `resetn`, the radio's side as in the block design, the streams to and from the DMA engines, one
register port with a `block` to choose, and every wire between the blocks as an output.
"""
import json
import re

BLOCKS = ("rx_intf", "openofdm_rx", "xpu", "openofdm_tx", "tx_intf")        # in the order of `block`
CLOCKS, RESETS = re.compile(r"(^|_)(aclk|clk|bb_clk|acc_clk)$"), re.compile(r"aresetn$|arestn$")
AXI = re.compile(r"^s00_axi_(\w+)$")


def number(text, names):
    text = re.sub(r"\d*'[dD](\d+)", r"\1", re.sub(r"\d*'[hH]([0-9a-fA-F]+)", lambda m: str(int(m[1], 16)), text))
    return int(eval(text.replace("/", "//"), {"__builtins__": {}}, names))


def ports(path, module):
    """{port: (direction, width)} of a module with its ports declared in the header"""
    text = re.sub(r"/\*.*?\*/", "", open(path, errors="replace").read(), flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    m = re.search(r"\bmodule\s+%s\s*(#\s*\((.*?)\)\s*)?\(\s*(?=(`\w+\s*)?(input|output)\b)(.*?)\)\s*;" % module, text, re.S)
    if not m:
        raise SystemExit("%s: no module %s" % (path, module))
    names = {}
    for n, v in re.findall(r"(\w+)\s*=\s*([^,]+?)\s*(?:,|$)", m[2] or ""):
        try:
            names[n] = number(v, names)
        except Exception:
            pass                    # a string
    out, way, width = {}, None, 1
    for part in m[5].split(","):
        p = re.match(r"\s*(?:`\w+\s*)*(?:(input|output)\b)?\s*(?:wire|reg)?\s*(?:signed)?\s*(?:\[(.*?):(.*?)\])?\s*(\w+)\s*$", part, re.S)
        if not p:
            raise SystemExit("%s: port not understood: %s" % (path, part.strip()))
        if p[1]:
            way, width = p[1], 1
        if p[2]:
            width = number(p[2], names) - number(p[3], names) + 1
        out[p[4]] = (way, width)
    return out


def design(path):
    """The part of the block design that has the blocks: its nets, its slices"""
    def find(c):
        if "xpu_0" in c.get("components", {}):
            return c
        for v in c.get("components", {}).values():
            r = find(v) if "components" in v else None
            if r:
                return r
    c = find(json.load(open(path))["design"])
    slices = {}
    for n, v in c["components"].items():
        if "xlslice" in v.get("vlnv", ""):
            q = {k: int(w["value"]) for k, w in v.get("parameters", {}).items() if k.startswith("DIN")}
            slices[n] = (q.get("DIN_FROM", 0), q.get("DIN_TO", 0))
    return {n: v["ports"] for n, v in c["nets"].items()}, slices


def top(bd, sources):
    """sources: {block: its file} -> the text of module openwifi_top"""
    nets, slices = design(bd)
    decl = {b: ports(sources[b], b) for b in BLOCKS}
    pins = {b: {} for b in BLOCKS}
    head = ["input clk", "input resetn", "input [2:0] block", "input [7:0] awaddr", "input awvalid", "input [31:0] wdata", "input wvalid", "input bready",
            "input [7:0] araddr", "input arvalid", "input rready", "output reg awready", "output reg wready", "output reg bvalid", "output reg arready",
            "output reg rvalid", "output reg [31:0] rdata"]
    body = []
    open_ = []
    source_of = {}              # slice output -> expression
    for n, ends in nets.items():
        for e in ends:
            m = re.match(r"(xlslice\w*)/Din$", e)
            if m:
                source_of[m[1] + "/Dout"] = "%s[%d:%d]" % ((n,) + slices[m[1]])
    for n, ends in nets.items():
        mine = [(e.split("_0/")[0], e.split("/")[1]) for e in ends if "/" in e and e.split("_0/")[0] in BLOCKS]
        mine = [(b, p) for b, p in mine if not CLOCKS.search(p) or p in ("adc_clk", "dac_clk", "ps_clk")]
        mine = [(b, p) for b, p in mine if not RESETS.search(p)]
        if not mine:
            continue
        sliced = [source_of[e] for e in ends if e in source_of]
        const = any(e.startswith("xlconstant") for e in ends)
        drive = [(b, p) for b, p in mine if decl[b][p][0] == "output"]
        width = decl[drive[0][0]][drive[0][1]][1] if drive else max(decl[b][p][1] for b, p in mine)
        if len(drive) > 1:
            raise SystemExit("%s: two drivers" % n)
        if sliced:
            wire = sliced[0]
        elif const:
            wire = "%d'd0" % width
        else:
            wire = n
            name = next((e for e in ends if "/" not in e), n) if not drive else n
            if not drive:
                wire = name
            head.append("%s [%d:0] %s" % ("output" if drive else "input", width - 1, wire))
        for b, p in mine:
            pins[b][p] = wire
    for i, b in enumerate(BLOCKS):
        for p, (way, width) in decl[b].items():
            if p in pins[b]:
                continue
            a = AXI.match(p)
            if a and a[1] not in ("aclk", "aresetn"):
                k = a[1]
                if way == "output":
                    pins[b][p] = "%s_%s" % (b, k) if k in ("awready", "wready", "bvalid", "arready", "rvalid", "rdata") else ""
                    if pins[b][p]:
                        body.append("wire [%d:0] %s;" % (width - 1, pins[b][p]))
                else:
                    pins[b][p] = {"awprot": "3'd0", "arprot": "3'd0", "wstrb": "4'hf", "awaddr": "awaddr[%d:0]" % (width - 1), "araddr": "araddr[%d:0]" % (width - 1),
                                  "awvalid": "awvalid & block == %d" % i, "wvalid": "wvalid & block == %d" % i, "arvalid": "arvalid & block == %d" % i}.get(k, k)
            elif "axis_" in p and not p.endswith(("aclk", "aresetn")):
                pins[b][p] = "%s_%s" % (b, p)
                head.append("%s [%d:0] %s_%s" % (way, width - 1, b, p))
            elif RESETS.search(p):
                pins[b][p] = "resetn"
            elif CLOCKS.search(p):
                pins[b][p] = "clk"
            elif way == "input":
                pins[b][p] = "%d'd0" % width          # as Vivado does with an input left open
                open_.append("%s.%s" % (b, p))
            else:
                pins[b][p] = ""
    out = ["// made by openwifi_top.py from openwifi's block design", "// inputs it leaves open: " + ", ".join(open_), "`timescale 1ns/1ps", "module openwifi_top (", "    " + ",\n    ".join(head), ");"]
    out += ["    " + l for l in body]
    for b in BLOCKS:
        out.append("    %s %s_0 (\n        %s\n    );" % (b, b, ",\n        ".join(".%s(%s)" % (p, pins[b][p]) for p in decl[b])))
    out.append("    always @* case (block)")
    for i, b in enumerate(BLOCKS):
        out.append("        %d: begin %s end" % (i, " ".join("%s = %s_%s;" % (k, b, k) for k in ("awready", "wready", "bvalid", "arready", "rvalid", "rdata"))))
    out += ["        default: {awready, wready, bvalid, arready, rvalid, rdata} = 0;", "    endcase", "endmodule", ""]
    return "\n".join(out)


if __name__ == "__main__":
    import sys
    hw, rx = sys.argv[1:3]
    print(top(hw + "/boards/zcu102_fmcs2/src/system.bd", {b: rx + "/verilog/openofdm_rx.v" if b == "openofdm_rx" else "%s/ip/%s/src/%s.v" % (hw, b, b) for b in BLOCKS}))
