# OKR

## Objective
<One sentence: for whom, what, and to what level. Do not say how.>

## Constraints
<What must not change and what must not be used. This section is a note; constraints that must be enforced belong in the guardrail KRs below.>

## KR1 <main metric: one countable result>
- check: `<command: print only one number on the last line. Put scripts in the okr directory and write "$OKR_DIR/script">`
- target: >= <number>

## KR2 <guardrail: pass or fail only>
- check: `<command: exit code 0 means met>`

## Rules
- stall: 3
- patience: 6h
- budget: 48h
- review: 2
