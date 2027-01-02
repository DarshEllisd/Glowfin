# Run the web app in the background with `glowfin start` and `glowfin stop`

- **Status:** accepted
- **Date:** 2027-01-02
- **Issue:** #161
- **Author:** @DarshEllisd

## Context

`glowfin serve` blocks the terminal, prints a line per request, and stops when the terminal closes. Starting a process in the background is easy. The hard part is finding it again: `stop` must end the right app, even after a crash or on another port.

## Options

- **Do nothing, or only make `serve` quiet:** the terminal stays blocked.
- **`serve --detach`:** easy to miss, and still needs a way to stop.
- **`serve` in the background by default:** breaks Docker, services and scripts.
- **Start when needed, or at login:** runs a program people didn't ask for, or differs per system.
- **`start` and `stop`:** easy to remember and breaks nothing, for two more commands.

To find the app, a process ID file killed another program in tests, and asking the port let a request without an ID stop the app. A separate lock file with a repair thread survived deleted files, but adds code for something people rarely do.

## Decision

We will add `glowfin start` and `glowfin stop`, with one file, `server.json`, that the app keeps locked while it runs.

1. **Finding it:** `server.json` is in the data folder and readable only by the user. It holds the address, process ID, version and a random ID for this run. The lock says whether the app runs. If the file is damaged, `start` and `stop` say so. `glowfin serve` locks the same file, so `stop` also stops an app started with `serve`.
2. **Stopping:** `stop` sends the ID to the app in a header, which a web page can't know. Open requests get 5 s, then indexing gets up to 30 s. After 40 s `stop` ends the process, only if the lock is still held and the ID matches.
3. **Starting:** `start` checks the port, downloads missing models in the terminal, then starts the app and waits until it answers. It uses `start_new_session` on Linux and macOS, and `CREATE_NO_WINDOW` on Windows.
4. **Settings:** `start`, `stop` and an app started with `start` ignore a project's `.glowfin.toml` and `.env`, including for choosing the data folder. Only the user's own settings count. If no API key is saved, `start` says so and mentions `glowfin config set-key`.
5. **Network:** `127.0.0.1` by default. Any other address needs an API token.
6. **Upgrades:** if another version is running, `start` says so and asks for `glowfin stop` first. The format of `server.json` and the stop request stay compatible between versions, so a new `stop` can close an older app.
7. **Logs:** `server.log`, with a date on each line and no request lines, limited to 5 MB plus one old file. Crash messages go to `server.crash.log`. Only the user can read them, and `start` prints where the log is.
8. **`glowfin ask`:** it finds the app through `server.json`, and uses it only when the app's model settings match the project's. Otherwise it answers without the app, so a project's code never goes to a model the project didn't choose.
9. **Memory:** the app unloads its models after 15 idle minutes, and loads them again for the next question.
10. **Later:** `glowfin mcp` can use the app, so each coding agent doesn't load its own models. Also an `--open` flag for the browser.

## Consequences

- People get their terminal back, and Docker keeps using `glowfin serve`.
- An API key kept only in a project's `.env` isn't used by the background app. It has to be saved with `glowfin config set-key`.
- One background app per data folder. It used about 1.7 GB after three questions in a maintainer's test. After the models unload, the next question takes longer.
- If someone deletes `server.json` while the app runs, on Linux `stop` can't find it and `start` can open a second one. Windows refuses to delete it.
- On Windows, an IDE or CI runner that ends all its child processes also ends the app.

## Steps

1. Add the locked state file and the shutdown route.
2. Add `glowfin start` and `glowfin stop`, with the log files.
3. Make `serve` quiet, and make `glowfin ask` find the app through `server.json` and compare the model settings.
4. Unload the models after 15 idle minutes.
5. Test all of it on Linux, macOS and Windows, and update the docs.
