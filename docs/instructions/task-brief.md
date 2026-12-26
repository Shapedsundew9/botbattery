# How to Write a Task Brief

For a task file in `.harness/tasks/` that botbattery runs. The brief is all that the coder gets, and the reviewer judges by the
same text, so a fault in it passes the coder, the tests and the review alike.

## Size

- One result, in at most three source files besides the wiring in `cli.py`.
- About 40 requests and 35 minutes for the coder. The limits of the contract are for accidents, not for planning.
- At most 16,000 characters. If it needs more, the package is too large: split it.

## Content, in this order

1. **Result.** What a user can do afterwards, in two or three sentences.
2. **Not in this package.** What the next package builds and this one must not. Say to the reviewer that its absence is no defect.
3. **What exists.** The functions to use, by name and file, with what they do *not* do. Name the files that may change.
4. **Interfaces.** Signatures, table definitions, commands, messages and exit codes word for word, wherever a later package or a test
   depends on them. Leave the rest to the coder.
5. **Behaviour**, as numbered steps in the order in which they happen, with the reason for each rule that looks odd.
6. **Failure cases**, as a list: bad input, a kill between two steps, hostile content, nothing to do, done twice. One named test for
   each, with the expected result.
7. **Commands.** The tests of the changed modules only, with `env -i` and the variables they need. The harness runs the whole suite
   after the coder submits.
8. **Budget and secrets.** The number of tool calls and minutes. Never print the environment. Tests about secrets use made-up values
   and compare to booleans.

## Before it is run

- Check each fact against the code: names, signatures, exit codes, line formats. Start with `codegraph explore "<names>"`.
- Measure what you claim about data: run the query, or count the lines of a real log.
- Say what happens to old data, and in which order a change on disk and one in the database are made.
- Have a fresh reviewer attack the brief: what is false, what is missing, what can be read in two ways, and which wrong program would
  pass all the tests it asks for. Repair it once.
- Put one check in the phase file that uses the result as a user would. The workers cannot change it.
- A brief that depends on an earlier package is corrected after that package is merged.
