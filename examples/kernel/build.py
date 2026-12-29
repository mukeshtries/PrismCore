"""Runs inside the sandboxed child. Builds the candidate's kernel and writes the program as data.

Debug slots are dropped. The driver runs with debugging off, where they do nothing, and a bundle
left empty still holds its place in the program, so jumps and the cycle count are unchanged.
"""

import json
import sys

from perf_takehome import KernelBuilder

builder = KernelBuilder()
builder.build_kernel(*map(int, sys.argv[1:]))
program = [
    {engine: [list(slot) for slot in slots] for engine, slots in bundle.items() if engine != "debug"}
    for bundle in builder.instrs
]
with open("program.json", "w") as out:
    json.dump(program, out)
