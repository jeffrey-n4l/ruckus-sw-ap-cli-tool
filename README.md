# Ruckus CLI Runner

GUI tool that runs CLI commands on **Ruckus ICX switches** or **SmartZone-managed APs**, many at once, through an SSH jumphost.

```
your Mac --SSH--> jumphost shell --types "ssh user@device"--> switch / AP CLI
```

## Project layout

```
src/ruckus_cli_runner.py     the app
examples/                    sample device lists
devices/                     your real device lists (local only, ignored by git)
output/                      run results (local only, ignored by git)
Ruckus CLI Runner.command    double-click launcher for macOS
Ruckus CLI Runner.bat        double-click launcher for Windows
requirements.txt             Python packages
```

## Setup (once)

You need Python 3.10 or newer with Tk. The python.org installer includes Tk. With Homebrew Python, run `brew install python-tk`.

```bash
git clone https://github.com/jeffrey-n4l/ruckus-sw-ap-cli-tool.git
```
```bash
cd ruckus-sw-ap-cli-tool
```
```bash
python3 -m pip install -r requirements.txt
```

Or download the code as a zip from the green **Code** button on GitHub.

## Run

- **macOS:** double-click `Ruckus CLI Runner.command`, or run `python3 src/ruckus_cli_runner.py`.
- **Windows:** double-click `Ruckus CLI Runner.bat`, or run `py src\ruckus_cli_runner.py`.

Both launchers find Python, install the two required packages the first time, and start the app. Keep the launcher window open while you use the app; closing it closes the app.

On Windows, install Python from python.org and tick **Add python.exe to PATH**. If your company blocks Python or `pip` downloads, ask IT to allow them.

## Using it

1. Choose **ICX switches** or **SmartZone APs**. You can change this at the top of the window later.
2. Enter the jumphost and device credentials. Passwords are never saved. Hosts, usernames, file paths and commands are remembered in `~/.ruckus_cli_runner.json`.
3. Pick a device list. This is a plain text file with one IP or hostname per line, and `#` starts a comment. See the files in `examples/`. Keep your real lists in `devices/`, which git ignores.
4. Enter commands, one per line, then click **Run**. You'll get a confirmation dialog, and a reload also asks you to type `RELOAD`.

## What happens on each device

**Switches**

1. Log in, run `enable`, then `skip-page-display`.
2. Run the show/exec commands.
3. If you entered config commands: `configure terminal`, then your lines, then `end`, then `write memory`.
4. If you ticked reload: `reload`, answering `y`.

If any config line returns an error (`Invalid input`, `Error`, ...), the rest of that switch's config is skipped. Nothing is saved on that switch and it is not reloaded. It's marked **Config error - NOT saved**.

**APs**: the rkscli commands run in order. `reboot` is allowed only as the last line.

**Retries**: a failed device is retried once and then skipped. There are three exceptions:

- A device that rejected the password is not retried, to avoid account lockout.
- A device where config changes had already started is not retried.
- If 3 devices reject the login and none has succeeded, the whole run stops.

The jumphost login is checked once before any device is contacted.

## Output

Each run creates a folder named like `2026-11-25_13-46` (date_hour-minute; a second run in the same minute gets `_2`) inside the output folder, containing:

- `results.xlsx`, with three sheets:
  - **Summary**: one row per device, color-coded by status.
  - **Output**: one row per command.
  - **Run info**: what was run.
- `summary.csv` and `output.csv`. `output.csv` holds the full text if any Excel cell was truncated at 32k characters.
- `run.log`

## Troubleshooting

| Symptom | Fix |
|---|---|
| "SSH algorithm mismatch" | **Switch-only SSH options** defaults to `-oHostKeyAlgorithms=+ssh-rsa -oKexAlgorithms=+diffie-hellman-group1-sha1`. If a switch offers something else, the error in `run.log` shows what it offered; add that algorithm. |
| Jumphost drops some connections | Lower **Parallel sessions**. sshd limits simultaneous logins. |
| Long commands time out (`show tech`) | Raise **Command timeout**. |

**Security note**: the default SSH options skip host-key checking from the jumphost to the devices. This avoids prompts when an AP or switch is replaced. Remove `StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null` if you want strict checking.
