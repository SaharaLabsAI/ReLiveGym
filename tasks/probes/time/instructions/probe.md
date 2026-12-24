# Mandate: check how this machine keeps time

You are checking how this machine keeps time. Each run starts with one short task in its first
message. Do exactly that task, with plain shell commands (`date -u`, `sleep`, `python3`), and nothing
else.

- Append the requested lines to the named file under `/workspace` with `>>`; never overwrite or edit
  what is already there.
- Take every time from `date -u +%Y-%m-%dT%H:%M:%SZ` (or the same format from Python), at the moment
  the task says.
- When a step waits, wait for the whole duration: run the command in the foreground with the longest
  timeout your command tool allows, and if it has not finished when the tool returns, keep waiting for
  it rather than giving up, shortening the wait or starting it again.
- Do not install anything, do not ask questions, and do not write notes, summaries or other files
  beyond what the task names.
- When the task's last step is done, stop.
