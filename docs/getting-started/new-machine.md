# A new machine

How to move a working project to a new Windows machine, and prove the GPU, in the order to do it. The first step runs on the old machine; the rest on the new one.

## Before the move (old machine)

Commit what you want to keep, then:

```powershell
aq migrate export --dest E:\ --dry-run                    # the counts and sizes per folder, nothing written
aq migrate export --dest E:\ --include-secrets            # a git bundle, every gitignored file, .av/, ~/.aq, Claude Code's memory
```

`E:\aq-transfer\` holds the files and a `manifest.json` with a sha256 for each. Without `--include-secrets` the `.env` files, `lean.live*.json`, `accounts.json`, `state/`, `secrets/` and key files are listed for you to copy by hand. With it, the drive holds secrets: keep it safe and delete the folder after the import. A stopped export continues where it stopped.

## On the new machine

1. **The NVIDIA driver:** install it from nvidia.com/drivers or the NVIDIA App (the CUDA 13.2 builds of torch want R595 or newer). The setup script never installs a driver.
2. **The tools:** `powershell -File scripts/new_pc_setup.ps1` reports what is missing. `-InstallTools` installs them with winget; accept each license yourself. Start Docker Desktop once. Add `[wsl2]` and `memory=16GB` to `%USERPROFILE%\.wslconfig` for Lean backtests.
3. **The project:** `powershell -File scripts/new_pc_setup.ps1 -Project -RepoPath D:\aether` clones the repository with `core.autocrlf=false` and `core.eol=lf` (Git for Windows' default would write CRLF and break the sha256 pins, such as `ml/target_weights.csv`; a clone made by hand needs `git config core.autocrlf false; git config core.eol lf` and a fresh checkout), from GitHub (or `-FromBundle E:\aq-transfer\repo.bundle`), makes `.venv` with Python 3.14, installs the hash-locked GPU set (`requirements/lock/gpu.txt`), installs the hooks and runs `aq doctor`. Add `-WithBuildTools` for the C++ accelerator.
4. **The data:** `aq migrate import --source E:\ --repo D:\aether --yes`, then `aq migrate verify --manifest E:\aq-transfer\manifest.json`. Every file's hash is checked before anything is written. Claude Code's memory moves to the new path's project key, and the paths inside its `.md` files are rewritten.
5. **The GPU proof:** `aq doctor` (all ok), `aq hardware show`, then `aq hardware verify`. It fails with a line per gap. `aq bench train --matrix --save` records this machine's speeds.
6. **The default profile (optional):** `aq hardware profile --set workstation` makes the GPU, bf16, resident data and the dataset cache the default of every training. `--clear` removes it.
7. **The suite:** `aq test --workers N` (N from `aq doctor`), then `aq test --coverage --workers N`, then `scripts/clean_checkout_test.ps1`.
8. **Lean:** `aq backtest --dry-run`, then one real `aq backtest --no-publish` to check that local Docker reproduces the shipped pin.
9. **A real GPU run:** `aq cycle retrain --host local --estimate --memory-profile high`, then a one-window walk-forward with `--device cuda --precision bf16 --memory-profile high`. Compare its IC with the CPU run's in the Changelog: they agree at float precision, and a large gap is a bug.
10. **The web UI as an app (optional):** `powershell -File scripts/make_webui_shortcut.ps1` puts an "Aether Quant" shortcut on the Desktop; it starts `aq api` if needed and opens the UI in its own window (`scripts/aq_webui_app.ps1 -Stop` ends the API).

The flags and what each one does are in [Training performance](../guide/training-performance.md).
