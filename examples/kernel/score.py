"""Print the cycle count of perf_takehome.py, after one check of its output values.

A quick local score for the agents. tests/submission_tests.py makes all eight checks.
"""

import sys
from pathlib import Path

sys.path.insert(1, str(Path(__file__).resolve().parent / "tests"))

from frozen_problem import N_CORES, Input, Machine, Tree, build_mem_image, reference_kernel2  # noqa: E402
from perf_takehome import KernelBuilder  # noqa: E402

forest = Tree.generate(10)
given = Input.generate(forest, 256, 16)
memory = build_mem_image(forest, given)
builder = KernelBuilder()
builder.build_kernel(forest.height, len(forest.values), len(given.indices), 16)
machine = Machine(memory, builder.instrs, builder.debug_info(), n_cores=N_CORES)
machine.enable_pause = machine.enable_debug = False
machine.run()
for expected in reference_kernel2(memory):
    pass
start = expected[6]
if machine.mem[start : start + len(given.values)] != expected[start : start + len(given.values)]:
    sys.exit("Incorrect output values")
print(machine.cycle)
