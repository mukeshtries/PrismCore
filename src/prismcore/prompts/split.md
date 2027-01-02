Generate {K} distinct directions for solving the task below. Each should have a real chance of leading to the best solution.

Separate agents will explore the directions in parallel, and each agent sees only its own. Together they decide how much of the solution space the search covers, so they should differ in how they solve the problem and not only in details or settings. If a parent direction is given, each one is a different way to pursue it. An analysis, if given, is evidence and not a limit on what you may propose.

For each direction, give:

- `representation`: how a solution is expressed or structured.
- `construction`: how a first valid solution is built.
- `improvement`: how it is then made better.

Make each direction specific enough to act on and complete on its own, and leave the details to the agent that follows it. You have no tools. Return only the directions.

# Task

{public_task}
{parent_direction}
