# Replay a local browser check

From the directory containing the `agency` package, run the following command.

```sh
python3 -B -m agency showcase --out "form replay"
```

Open `form replay/index.html` with JavaScript enabled. The file includes the eight browser screenshots and the relevant workflow records. You can move this HTML file by itself. Viewing it sends no requests and starts no services. To repeat the measurement, choose a fresh output directory.

## What to look for

1. In **Compare forms**, compare the blank message. The first form deliberately fails the placement rule. The second puts “Please enter a message.” beside the Message label. The panels show saved screenshots. Use the case buttons to change the example.
2. In **Workflow**, open the builder task. Compare the initial pause with the run where the example supplies the Message field. The sign-in and wording tasks can proceed while the checker waits for the layout. Step numbers restart on each run.
3. In **Evidence**, inspect the outgoing body and the matching receiver count. The signed-out visitor gets a sign-in prompt. Each valid signed-in attempt carries a different marker. The cumulative receiver total restarts on the second version.

| Case | Matching submissions | Total per version so far |
| --- | ---: | ---: |
| Signed in, blank message | 0 | 0 |
| Signed out, valid message | 0 | 0 |
| Signed in, first valid message | 1 | 1 |
| Signed in, second valid message | 1 | 2 |

The coordinator trace records local scripted work. The browser separately measures two built-in fictional forms. These measurements cover those fixtures only. No live account, service ticket, model response or production change is involved.

## Requirements and boundaries

Use Python 3.10 or newer and a local Chrome or Chromium executable that supports headless mode and DevTools pipes. Tested on Linux with Google Chrome. The browser runner uses POSIX file descriptors and requires a functioning browser sandbox. If automatic discovery fails, append `--browser /absolute/path/to/trusted-browser`. This runs the specified executable. A missing browser or failed check stops the command. Use `python3 -m agency demo` for the separate browser-free walkthrough.

The browser uses a temporary profile and a private DevTools pipe. Each revision gets a fresh HTTP receiver bound to IPv4 loopback, a random route and a health check tied to that run and revision. The fixture loads no third-party assets. A content security policy limits connections, while request interception allows only the form GET and the submission POST on the exact local route. Counts cover the measured browser target. They exclude the runner’s separate health checks and do not audit system-wide network activity.

The checker waits for the submit handler and receiver response, checks the rendered text and geometry, and matches the browser payloads to receiver records. Each revision must pass both positive controls. Chrome exits and the receivers close before the report is written. If a run stops during file output, choose a new directory before retrying.

## Run the checks

```sh
python3 -B -m unittest discover -s tests -p 'test_showcase*.py' -v
AGENCY_TEST_BROWSER=1 python3 -B -m unittest discover -s tests -p 'test_showcase*.py' -v
```

The first command checks the guard, receiver identity, missing-browser failure and output protection. The second also exercises real browser captures and planted failures, including duplicate or misplaced hints, duplicate requests, wrong or replayed markers and a forbidden second loopback origin. The fixtures use synthetic values throughout.
