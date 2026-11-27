# Live-run security checklist

The Overseer does this checklist for each live-run script before a start.

The Overseer does this checklist for each script before it asks Fuxiao to click Yes on a permission prompt (or to approve a start in chat). The result goes to Fuxiao with the evidence.

- If each item passes: say "checklist passed" and give the evidence lines.
- If an item does not pass or cannot be checked: still ask, but name the item and its risk in plain words.

Do the checks yourself (read the file, run `shasum`, `grep`, `bash -n`). Do not copy a session's statement as evidence.

## The items

| # | Item | Evidence to give |
| --- | --- | --- |
| 1 | Identity. The file that will run is the file that was reviewed. | The path, the sha256 now, and the same sha256 in the review record. |
| 2 | Review. A second reader (a review workflow) read this exact version. No blocker is open. | The review file, its verdict, and the count of open points. |
| 3 | Scope. It changes only Fuxiao's own test projects. No shared CI project, no production, no organization-level change. | Each project ID and cluster name in the file. |
| 4 | Lease. The script checks the project lease and its holder before a change. | The line numbers of the lease check. |
| 5 | Changes. The list of what it writes (cluster objects, images, repository files). It deletes only what it made. No `helm rollback`, and no destroy that is not the script's stated purpose. | The write commands found, by kind. |
| 6 | Secrets. No token, key file or Secret data goes to a log, an argument list or a message. No `set -x`. | The grep results. |
| 7 | Outside effects. No chat post. No write to a public repository. GitHub writes only to the named test repository. | The repositories and channels that the file names. |
| 8 | Way back. A restore step and an end check exist. Signals are handled. A stop is one `kill -TERM`. | The line numbers of the traps, the restore and the end check. |
| 9 | Time and cost. The expected length and the hard limit. A run of more than 2 hours: tell Fuxiao to keep the lid open. | The limits in the file. |
| 10 | Start form. The run starts only through the launcher (rule 48): one start line, exactly as the Overseer sent it. The registry entry names the script, each argument, each file and folder that the script reads, and the output file. | The exact start line, the run id, and the sha256 of each registered file. |
| 11 | State now. The preflight passed a short time ago, the install is free, and the time window is open. | The preflight result line and its time. |
| 12 | Fail closed at the start. The script sets its own strict mode (`set -e` or a check on each step) before the first change, and a failed `source` line ends it (`source … || exit 1`). | The line numbers of the strict mode and of each `source` line. |
| 13 | No text runs as a command by accident (rule 49). (a) No tool call and no script passes test text or built text through a shell heredoc or a shell string; such text goes through a file write. (b) A heredoc in a script file has a fixed body, and no line of the body can be its delimiter. (c) A test text uses a command name that does not exist on this machine. (d) A test that lets a shell run built text uses a private PATH (only its stand-ins and the few programs that it needs), `CLOUDSDK_CORE_PROJECT=no-such-project-for-tests` and `KUBECONFIG=/dev/null`. This item also applies to a review agent that tests the script. | Each heredoc in the script and its test, with what its body holds; the PATH line and the two variables of the test; the grep for real program names in test texts. |
| 14 | No browser and no GUI app with a changed HOME. The script, its helpers and its dry test start no browser or GUI app while `HOME` is another folder. With another `HOME`, macOS shows a system dialog on the human's screen. A dry test can change `HOME` only if it starts no such program. | Each line that sets `HOME`; the grep for `Google Chrome`, `--headless`, `chromedriver`, `playwright`, `open -a` and `osascript` in each file. |
| 15 | A gate that reads the state of the machine fails closed (rule 67). Each gate that reads the process list, the open ports, a pid file or a log folder (`ps`, `pgrep`, `lsof`, `ls` of a folder) stops when the read itself fails. A failed read must not look like "nothing runs" or "the port is free". The dry test has a case for the failed read. Rule 67 (c) applies to such a gate. | Each line that reads `ps`, `pgrep` or `lsof` (a scan of the files of the spec lists them), with what the gate does on a failed read; the test case for it. |

## Why items 13 to 15 are there

Each of these items guards against a class of mistake:

- Item 13: a line of a test text can close a shell heredoc early, and the shell then runs the next lines as commands.
- Item 14: a browser that starts with `HOME` set to another folder makes the system show a dialog on the human's screen.
- Item 15: a gate whose read of the process list fails gets an empty text, and the gate then says that nothing runs.

## What the result looks like

The two blocks below are examples. The first example is a result where each item passes:

```
CHECKLIST for <session> <script> (<purpose>)
1 identity: pass - sha256 <...> = review <file>
2 review: pass - <verdict>, 0 blockers
...
RESULT: passed 15 of 15 -> please click Yes in window <ws> if the prompt shows exactly the start line.
```

The second example is a result where two items do not pass:

```
RESULT: 13 of 15. NOT PASSED: 6 secrets (the token goes into one argument list, line 212: it can show in the process list). 8 way back (no trap for HUP).
You can still click Yes; these are the risks.
```
