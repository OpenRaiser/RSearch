# OKR

## Objective
<One sentence: for whom, what, and to what level. Do not say how.>

## Constraints
<What must not change or be used. Notes here are informational only; enforce hard constraints as guardrail KRs below.>

## KR1 <Main metric: a countable result>
- check: `<command: last stdout line prints one number. Put scripts in okr/ and invoke via "$OKR_DIR/script">`
- target: >= <number>

## KR2 <Guardrail: pass or fail>
- check: `<command: exit code 0 means met>`

## Rules
- stall: 3
- patience: 6h
- review: 2
