---
name: asterism-positions
description: The position table - list positions, set up a project, add a position. Use it to find out which positions exist and who reports to whom, or to add a new position.
---

# The position table

The position table is `POSITIONS.md` in the project root. It is the single source of position definitions.

## Look at it

```bash
asterism table show     # JSON: superior, duties, session limit and so on for every position
asterism table check    # validate the table; problems are listed one by one
asterism whoami         # position, superior and subordinates of the current session
```

## First use in a project

```bash
asterism init --root <project root>
```

This puts the default table in the project root and creates the `.asterism/` state directory. Existing files are not overwritten. It ends with the summary of the `asterism doctor` checks; whether the machine and the project are ready is what `asterism doctor` says, see `asterism-doctor`.

## Add a position

Every added position goes into this table. Add it with the script, which validates it first:

```bash
asterism hr add-position supervisor-frontend --parent manager --duty "Splits and checks frontend features" --cap 2
```

Optional arguments: `--after close|keep`, `--reuse resume|new`, `--launcher auto|claude-bg|orca-tab|tmux`, `--mode <permission mode>`, `--model <model>`.

Without Bash access, send hr a piece of mail whose body is JSON instead; see `asterism-hr`.

## What the columns mean

The table file explains them. Do not rename the header columns, and run `asterism table check` after editing the table by hand.
