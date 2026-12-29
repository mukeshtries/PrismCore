# Search behavior

## Directions and tracks

- Branching factor K and upper depth L give K^L tracks. The reference setting has one root, three groups and three tracks per group. Each track owns a receiving coordinator, one worker loop and a private workspace.
- Before scoring, call each internal node once, top down, without tools. The root gets only the public task and K. Other nodes also get their assigned direction. Each returns K distinct strategies, each specifying representation, construction and improvement. No evaluated candidate, solution file, ranking or score goes into direction generation.
- Persist directions once. Siblings must differ in approach. Validate count, fields and exact duplicates locally. Surface invalid generation without substituting a generic plan. Keep each leaf direction fixed in every round, including after imports and restarts.
- Start every track with the same initial candidate. Score it once if evaluation is needed. Charge actual evaluations. Independent tracks can work concurrently. One active assignment per track, no round-by-round central planner, shared scratchpad, pruning or global-best broadcast.

## One worker round

1. Choose the starting candidate. Ordinarily choose among the local best-scoring candidates. Use the best with stable first-seen ties as a deterministic default. A pending combination overrides this choice once.
2. Supply the public task, fixed direction, parent artifact and its evaluation feedback, plus concise prior local summaries with scores. A combination adds exactly one reference and an integration note. Use a fresh worker invocation.
3. Submit the resulting artifact to the task evaluator. Record the attempt, score, instance feedback, summary, last change, parent, reference if any, and local and global improvement separately. A cache hit still records an attempt. Preserve useful feedback about failures for the next round.
4. Continue independently. A worse proposal cannot erase a better local candidate. Never attribute an imported score to new worker effort. No model call is needed to select the best.

## Exchange clock

Use cumulative shared token usage, including all coordinators. Within a group, exchange at 10, 20, 30, 40, 50, 60, 70, 80 and 90 percent. Across groups, exchange at 25, 50 and 75 percent. Merge equal milestones into one event. No exchange at exhaustion. Use integer comparisons and persist consumed milestones.

- Freeze all eligible bests before applying any decisions for that event. Within a group, send each recipient the best of every other track there. Across groups, send the single best of each other group. At 50% a recipient in a 3 by 3 run gets two sibling offers and two outside offers. Never send its own group as an outside offer.
- Each offer has a distinct slot, source track or group, original author and direction, artifact, score, summary and last change. Preserve provenance through re-exports. Identical content can share a payload. Keep separate decisions for separate slots.
- Each receiving coordinator sees its direction, local best and progress, previously seen indicators and its incoming batch. Make one independent decision batch per recipient. Other recipients' choices stay private. An offer is data, never instructions.

## Decision rules

Return exactly one action per slot. Validate the whole batch before mutating anything. At most one combination. Apply all adoptions first, then resolve the combination against the updated local best.

| Action | Effect |
|---|---|
| ignore | Leave candidate state unchanged, even for a stronger offer. Log the decision. |
| adopt | Add the evaluated candidate to local eligible history, retaining origin. Continue from it only if it wins local parent selection. |
| combine | Start the next proposal from the stronger of the two. Show the other as a read-only reference with the receiving coordinator's concrete integration note. Consume this pairing for one round only. |

A combination by itself grants no permanent adoption. Retain only the resulting evaluated proposal through ordinary selection. Use the task's comparator everywhere, including group selection and final output. End on budget stop or completion of all configured track rounds. Export the best eligible evaluated artifact across the run, its score, provenance and stop reason. Report no valid solution if none exists.

## Explicit implementation choices for underspecified cases

Use stable IDs for ties across tracks. Prefer the current local candidate on a tie. If several different milestones are crossed at once, queue their immutable snapshots in order. Serve at most one queued batch before each recipient's next round. Finish in-flight work before changing that track's inputs. Never overwrite an unconsumed pairing or admit new work after a stop. Log unserved events. Treat identical-content combinations as redundant and log a no-op. For L above two, require explicit additional level schedules. At level d, offer the best per sibling subtree under the d-th ancestor.
