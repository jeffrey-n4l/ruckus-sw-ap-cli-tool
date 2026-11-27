# Ruckus CLI Runner

GUI tool that runs CLI commands on **Ruckus ICX switches** or **SmartZone-managed APs**, many at once, through an SSH jumphost.

```
your Mac --SSH--> jumphost shell --types "ssh user@device"--> switch / AP CLI
```

## Download the app (no Python needed)

Get the latest build from the public downloads repo: **[jeffrey-n4l/ruckus-cli-runner → Releases](https://github.com/jeffrey-n4l/ruckus-cli-runner/releases/latest)**.

This repo (source code) is private. The public repo holds only a README and the app downloads.

- **macOS (Apple Silicon):** `Ruckus-CLI-Runner-macOS-AppleSilicon.zip`. Unzip it and drag **Ruckus CLI Runner.app** to Applications.
- **Windows:** `Ruckus-CLI-Runner-Windows.zip`. Unzip it and run **Ruckus CLI Runner.exe**. It's a single portable file, so no install is needed.

The apps aren't code-signed, so the first launch shows a warning:

- **macOS:** double-click the app, then open **System Settings → Privacy & Security** and click **Open Anyway**. Or run this once:
  ```bash
  xattr -dr com.apple.quarantine "/Applications/Ruckus CLI Runner.app"
  ```
- **Windows:** at the SmartScreen prompt, click **More info → Run anyway**.

## Run from source

```bash
python3 -m pip install -r requirements.txt
```
```bash
python3 ruckus_cli_runner.py
```

On a Mac you can also double-click `Ruckus CLI Runner.command`.

The GUI needs Tk. The python.org installer includes it. With Homebrew Python, run `brew install python-tk`.

## Using it

1. Choose **ICX switches** or **SmartZone APs**. You can change this at the top of the window later.
2. Enter the jumphost and device credentials. Passwords are never saved. Hosts, usernames, file paths and commands are remembered in `~/.ruckus_cli_runner.json`.
3. Pick a device list. This is a plain text file with one IP or hostname per line, and `#` starts a comment. See the `*_example.txt` files.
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

## Building the apps yourself

```bash
python3 -m pip install -r requirements.txt pyinstaller
```
```bash
python3 build.py
```

The output goes to `dist/`: a `.app` on macOS, or a single `.exe` on Windows. Build on each OS for that OS.

GitHub Actions (`.github/workflows/build.yml`) builds both apps whenever you push a tag like `v1.0.1`, and publishes them as a Release on the public repo `jeffrey-n4l/ruckus-cli-runner`:

```bash
git tag v1.0.1 && git push origin v1.0.1
```

To build without releasing, use **Actions → Build apps → Run workflow** and download the zips from that run's **Artifacts**.

Publishing needs the **`RELEASES_TOKEN`** secret in this repo. It's a fine-grained personal access token limited to the public repo, with **Contents: Read and write** permission. Builds run in this private repo, so they use your account's GitHub Actions minutes, and macOS minutes count 10×.

**Security note**: the default SSH options skip host-key checking from the jumphost to the devices. This avoids prompts when an AP or switch is replaced. Remove `StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null` if you want strict checking.
