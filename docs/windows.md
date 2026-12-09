# Alfredo on Windows 10/11

All commands run in **PowerShell**. Alfredo needs a 64-bit (x64) Python: `sqlite-vec` has no
native Windows ARM64 wheel yet (see [Windows on ARM](#windows-on-arm)).

## 1. Install Git and uv

```powershell
winget install --id Git.Git -e
winget install --id astral-sh.uv -e
```

Without winget:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Open a new PowerShell window afterwards so `uv` is on your `PATH`.

## 2. Clone and install

```powershell
git clone https://github.com/ChuOkupai/alfredo.git $HOME\code\alfredo
cd $HOME\code\alfredo
uv sync
```

uv downloads a matching Python. No compiler and no SQLCipher install are needed: `sqlcipher3`
and `sqlite-vec` ship prebuilt `win_amd64` wheels.

## 3. Pick an embeddings provider (optional)

Semantic search needs an embedding model. Two local options, both free:

- **LM Studio**: install it from <https://lmstudio.ai> (or `winget install --id ElementLabs.LMStudio -e`),
  download an embedding model such as Google EmbeddingGemma (search `embeddinggemma`), load it
  and start the local server on port `1234` (Developer tab, or `lms server start`).
  Check it with `Invoke-RestMethod http://127.0.0.1:1234/v1/models`.
- **Ollama**: install it from <https://ollama.com>, then `ollama pull embeddinggemma`.

You can also choose `none` during `init`: keyword search keeps working, and you can add a
provider later. See [embeddings.md](embeddings.md).

## 4. Initialize

```powershell
uv run alfredo init
uv run alfredo doctor
```

This creates `%USERPROFILE%\.alfredo\alfredo.db` and stores a random 256-bit master key in the
**Windows Credential Manager** (generic credential `alfredo.second-brain`). Back it up right
away, without it the database and every backup are unreadable:

```powershell
uv run alfredo key export --out $HOME\alfredo-master-key.txt
```

Move that file to a password manager or offline storage.

## 5. Connect your apps

```powershell
uv run alfredo setup-agent --agent claude-desktop
uv run alfredo setup-agent --agent lmstudio
uv run alfredo setup-agent --agent claude
```

Claude Desktop's config lives in `%APPDATA%\Claude\claude_desktop_config.json`. See
[clients.md](clients.md) for every client.

If you edit a JSON config by hand, use forward slashes or escaped backslashes in paths, for
example `"C:/Users/you/code/alfredo"`.

## 6. Optional

```powershell
uv run alfredo ui                 # Alfredo Studio at http://127.0.0.1:8777/?token=...
uv run alfredo backup --cloud     # encrypted copy to %OneDrive%\AlfredoBackups
```

`backup --cloud` uses `%OneDrive%`, `%OneDriveConsumer%` or `%OneDriveCommercial%`, else
`~\OneDrive`. Set `ALFREDO_BACKUP_DIR` to use another synced folder.

## Notes

- **Approval dialogs**: when an agent asks for `sensitive` or `secret` data, a native Windows
  message box asks you to approve. Yes approves for 5 minutes ("Approve (5 min)"), or for
  this single request with `secret` data ("Approve once"). It counts as a denial after 60
  seconds.
- **File permissions**: `chmod` has no effect on Windows. Alfredo relies on the default ACL of
  `%USERPROFILE%` (you, SYSTEM and Administrators) plus SQLCipher encryption at rest.
- **Console encoding**: Alfredo forces UTF-8 output, so piping `alfredo status` into an agent
  does not fail on symbols.

## Windows on ARM

Install an x64 Python and use it (it runs under emulation):

```powershell
uv python install cpython-3.12-windows-x86_64-none
uv sync --python cpython-3.12-windows-x86_64-none
```
