# Alfredo on Linux

Alfredo runs on any Linux desktop or server where uv can install Python 3.11 to 3.13.
Two OS services matter: a place to keep the master key, and a way to show approval dialogs.

## Install

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh   # or your package manager
git clone https://github.com/ChuOkupai/alfredo.git
cd alfredo
uv sync
uv run alfredo init
uv run alfredo doctor
```

## Master key: Secret Service

Alfredo stores its SQLCipher master key with the Python `keyring` library. On Linux this means
the **Secret Service** API, provided by GNOME Keyring or KWallet. Most desktop sessions start
one automatically.

If `alfredo init` or `alfredo doctor` reports "No usable OS credential store", either start a
Secret Service (for example install `gnome-keyring` and log in again), or use a key file.

The key is read in this order:

1. `ALFREDO_DB_KEY`: the key itself in the environment (tests and last resort only, Alfredo
   prints a warning)
2. `ALFREDO_KEY_FILE`: path to a file holding the key
3. The OS credential store

Only the credential store ever receives a newly created key. `ALFREDO_KEY_FILE` and
`ALFREDO_DB_KEY` never create one.

### Headless host with `ALFREDO_KEY_FILE`

On a server without a Secret Service, create the key yourself (64 hex characters), keep the
file private, and point Alfredo at it:

```sh
mkdir -p ~/.config/alfredo
( umask 077 && openssl rand -hex 32 > ~/.config/alfredo/master.key )
export ALFREDO_KEY_FILE=~/.config/alfredo/master.key   # add it to your shell profile
uv run alfredo init --no-interactive --embeddings none
```

- The file must be `0600`: Alfredo refuses a key file readable by group or others.
- `setup-agent` forwards the `ALFREDO_KEY_FILE` path (never the key) to client configs, so
  agents started later find it.
- Back the file up offline. Losing it means losing the database and every backup.

Moving from a key file to a Secret Service later:

```sh
unset ALFREDO_KEY_FILE
uv run alfredo key import < ~/.config/alfredo/master.key
```

## Approval dialogs: zenity or kdialog

When an agent asks for `sensitive` or `secret` data, Alfredo shows a native Approve/Deny dialog
with `zenity` (GNOME and most desktops) or `kdialog` (KDE). Install one:

```sh
sudo apt install zenity      # Debian, Ubuntu
sudo dnf install zenity      # Fedora
sudo pacman -S zenity        # Arch
```

- A dialog needs a graphical session (`DISPLAY` or `WAYLAND_DISPLAY`).
- Without a dialog tool or a display, every `sensitive` or `secret` request is **denied**.
  `public` and `private` memories keep working. If no dialog can ever be shown on that
  machine, connect the agent with a profile that does not reach sensitive data (for example
  `--profile work`, or a custom `[profiles.<name>]` with `max_sensitivity = "private"`).
- The approve button shows how long the approval is cached ("Approve (5 min)"). For
  `secret` data it reads "Approve once": those approvals are never cached.
- A dialog left open counts as a denial after 60 seconds.

`alfredo doctor` reports which dialog backend it found.

## Backups

Linux has no default synced folder. Point `backup --cloud` at one:

```sh
export ALFREDO_BACKUP_DIR=~/Nextcloud/AlfredoBackups
uv run alfredo backup --cloud
uv run alfredo backup --cloud-dir ~/Sync/AlfredoBackups   # one-off
```

Snapshots stay encrypted with the same master key.

## Clients

- Claude Desktop has no official Linux build: `setup-agent --agent claude-desktop` prints the
  JSON snippet instead of writing a file.
- LM Studio (`~/.lmstudio/mcp.json`) and AnythingLLM
  (`~/.config/anythingllm-desktop/storage/plugins/anythingllm_mcp_servers.json`) are merged
  automatically when their folders exist.

See [clients.md](clients.md).

## Permissions

Alfredo creates its folders `0700` and its files `0600`. `alfredo doctor` fails when the data
folder is readable by other users.
