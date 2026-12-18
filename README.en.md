# AutoDL Sentinel

[简体中文](README.md) · English

AutoDL Sentinel is a local tool for GPU availability monitoring, instance creation, and cloning in the standard AutoDL marketplace. Choose the models you can use, an image, a GPU count per host, and an optional hourly budget. The app checks availability at your interval and stops after creating one pay-as-you-go instance.

For example, select RTX 4090 and RTX 5090 and request two GPUs. Either model can match if one host has two free cards of that model, supports the selected image, and meets your price limit. Hosts are checked in marketplace order. The order in which you select the models does not assign a preference.

## Features

- Continuous marketplace monitoring filtered by model, image, GPUs per host, hourly host limit, and minimum expandable data disk; when a host matches, one pay-as-you-go instance is created automatically. Existing instances can be cloned instead (same region, optional data-disk copy, CPU model and per-GPU core filters).
- Order recovery: a unique instance name is saved before submission, so a restarted service reconciles by name instead of ordering twice.
- Optional browser extension: a signed-in AutoDL tab serves as a read-only data source.
- Training workbench: connect to an AutoDL instance automatically to watch training progress and estimated finish times, manage files, and sync results back locally (see below; the training workbench UI is Chinese-only).
- The rental dashboard supports 中文 / English; a local alert sound plays from the backend when an instance is created, so the dashboard tab need not stay open.

## Run on Windows

1. Install Python 3.11 or later. The launcher validates `python` and `py`, then checks common Python, Miniconda, and Anaconda installation paths, skipping the Microsoft Store placeholder. Add other installation locations to `PATH`.
2. Download or clone the repository and double-click `start.bat` in its root directory. On first launch, the script creates a virtual environment, installs dependencies, and prepares the browser environment. `open.bat` is an alternative: it opens the dashboard directly when the service is already running, and starts it first otherwise.
3. The [local dashboard](http://127.0.0.1:8765/) opens in your browser. Keep the startup window running and the computer awake.

## Run on macOS

1. Install Python 3.11 or later. The launcher checks `python3`, `python`, and common Homebrew, Python.org and Conda installation paths.
2. Download or clone the project, open Terminal in the project directory, and run:

   ```bash
   bash start.command
   ```

   The script creates `.venv`, installs dependencies and Playwright Chromium, then opens the [local dashboard](http://127.0.0.1:8765/). The first launch needs internet access to download dependencies and the browser.
3. To launch by double-clicking in Finder, first run `chmod +x start.command` in the project directory, then double-click `start.command`. Keep Terminal running and your Mac awake.

macOS uses Playwright's downloaded Chromium for the dedicated login window; Edge is not required. For the extension connection, use a browser that supports Chromium extensions. Virtual environments cannot be copied between operating systems: move any Windows `.venv` elsewhere before running the Mac launcher. macOS startup support has not been tested on a Mac.

The dashboard and extension connection page both offer a 中文 / English selector and remember their language separately. AutoDL-provided model and image names keep their original text.

## Choose a browser connection

| Use case | How to connect | Available actions |
| --- | --- | --- |
| Rent automatically | Click **打开 AutoDL 登录** and sign in using the dedicated browser window. Keep it open. | Read the market, preview prices, and create one instance |
| Use an existing browser login | Connect the signed-in AutoDL tab through the bundled extension | Read models, images, stock, and quotes |

**Connect through the browser extension:** In a browser that supports Chromium extensions, open the extension manager, enable Developer mode, choose **Load unpacked**, and select the repository's `extension` folder. Return to the signed-in `www.autodl.com` tab and click **AutoDL Sentinel 本地连接** in the extension menu. When the connection page shows **已连接**, click **读取选项** in the dashboard to query the market. Keep both the AutoDL tab and the extension connection page open while using this connection.

## Preview and rent

1. Click **读取选项** to load model choices. Select one or more models and one base or private image. At least one selected model must support that image. The matcher also checks the individual host's architecture and driver compatibility.
2. The defaults are one GPU per host and 30 seconds between checks. Enter a number of seconds from 0.1 upward to change the interval. The optional hourly ceiling and minimum expandable data disk can be left empty. The ceiling applies to the undiscounted one-hour quote for the requested GPU count, so a host that meets it only after a member discount may be skipped. When no host matches, the task keeps polling at the configured interval until it succeeds or you stop it manually.
3. Click **检查匹配** for a read-only preview of the matched GPU model, host, and hourly quote. **Clicking 开始抢卡 in dedicated-browser mode authorizes creation of a paid instance.** Open **我的实例** in AutoDL to use it, and shut it down when finished.
4. The first check runs immediately. Each subsequent wait starts after the preceding check finishes. Use **保存重试间隔** during a task to change the interval. Saving during a countdown restarts that countdown. Saving during a check applies to the next wait. Closing the dashboard tab leaves the local service running.

## Clone an instance while waiting

Clone matching is restricted to the source instance's region; cross-region clone orders are not submitted. Switch **Creation mode** to **Clone an existing instance**, load the source instances, and choose the target GPU models. When a host matches, the app uses AutoDL's clone order endpoint and copies the source system disk. Enable **Copy the data disk too** to copy the data disk after the system disk. Clone matching also checks the target host's available expandable data-disk space against the source disk size; hosts that are too small are skipped. Optional target CPU model and per-GPU core filters are applied together; for example, 5090 can use `Xeon(R) Platinum 8470Q` + `25` or `Xeon(R) Gold 6459C` + `16`. AutoDL recommends powering off the source instance first. Clone submission is available only in dedicated-browser mode; the extension connection remains read-only.

## Training workbench

The sidebar's 训练工作台 has three pages (Chinese-only UI), sharing the local service and the AutoDL login with the rental dashboard:

- **训练任务**: the instance list comes from the signed-in AutoDL session and includes `ssh_command` and `root_password`, so one click on 「连接并查看训练」 connects without typing credentials. It shows GPU / disk / memory, the task table (status, progress, loss, val hit@2, estimated finish), and per-run details (curves, test metrics, file downloads). If a reopened instance changes its host fingerprint, confirm the prompt after a failed connection to update it and retry.
- **文件**: browse, upload, download (single files or directories as tar.gz), create / rename / delete (disabled by default; enable the switch first).
- **结果回传**: incremental sync of the cloud `runs/` directory back to the configured local directory, excluding `last.pt` and temporary files by default.

**Shut the instance down manually when training finishes**: the task table shows the number of background processes. When every run is 已完成 and no processes remain, stop the instance from the AutoDL console (stopping halts billing; release there too). While the final re-evaluation (`eval_net`) runs, tasks show 复测中; shutting down then would lose the per-column prediction files.

About estimated finish times: the first epoch's heartbeat has no validation timing yet, so the estimate is shown as a lower bound ("至少…"). Later epochs use a median of recent epochs, so one unusually slow epoch does not inflate the estimate.

### Using the workbench with other training projects

The workbench is not tied to a specific project: the cloud project root, runs subdirectory, local sync directory, and similar paths live in a project profile at `.local/train/profile.json` (kept in the `AUTODLGRAB_DATA` data directory, ignored by Git). The currently active profile is shown at the top of the training page. To onboard another project, copy `docs/train.profile.example.json`, adjust the fields, and restart the service:

| Field | Meaning | Default |
| --- | --- | --- |
| `name` | Project name shown at the top of the training page | `default` |
| `project_root` | Cloud project root (a value carried by the instance row takes precedence) | `/root/autodl-tmp` |
| `runs_subdir` | Runs directory relative to the project root | `runs` |
| `local_runs_dir` | Local sync target; supports `~` and repo-relative paths | `runs/` in the repository |
| `cloud_venv_python` | Python inside the project's cloud virtualenv; relative paths resolve against `project_root` | empty = the login shell's `python3` |
| `local_splits_dir` | Local splits directory used to estimate test-phase duration | empty = no estimate |

The workbench reads training state through a set of generic run-directory conventions: training processes carry `scripts.` and `--run <name>` in their command line, and each run directory contains `status.json` (heartbeat), `config.resolved.yaml`, `train_log.csv` (with `epoch`, `train_loss`, `seconds` columns), and `eval/metrics.json`. A training program that writes the same layout gets the full feature set (task states, estimated finish times, sync verification); with only the path fields changed, connection, files, and sync work out of the box.

**Decoupled from the training project**: this repository depends only on Python, its packages, and the AutoDL login, and does not reference any specific training project's source or paths. Apart from the profile, `.local/` holds no project-specific state, so the folder can be copied elsewhere and run as-is. Prefer absolute paths for the profile's local sync directory (for example `D:/projects/my_project/runs`), so moving the console or switching projects does not relocate the sync target.

## Interruptions and order recovery

- Only one task runs at a time. If stock disappears during submission, the task waits and retries. If authentication expires or verification is required, complete it in the dedicated browser and click **继续任务**.
- Before submitting, the app saves a unique `grab-…` instance name in SQLite. If a response is lost or the service restarts during submission, it checks the instance list for that name. While the order is under review, it does not submit another order.
- Use **再次核对** to check again. Choose **手动核对** only after verifying in AutoDL that no instance was created. Stopping the task does not shut down or release a rented instance.
- The browser profile and task database live in `.local/`, which Git ignores. The server binds to loopback. AutoDL's web marketplace interfaces can change independently of this project.

## Development and tests

The backend uses FastAPI, Playwright, and SQLite. The dashboard uses vanilla JavaScript. Marketplace integration lives in `market.py`; task state and retry scheduling live in `engine.py`; the training workbench lives in `train/`. See [CHANGELOG.md](CHANGELOG.md) for the change history. After running the startup script, run the test suite from the repository root:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
node --test tests/test_i18n.js
```

The suite uses a simulated market to test alternative models, single-host GPU counts, image and price constraints, interval changes, cancellation, uncertain order recovery, the stages of the finish-time estimates, and the extension's read-only boundary.

On macOS, run Python tests with `.venv/bin/python -m unittest discover -s tests -v`. The bilingual test command is the same and requires Node.js to be installed separately.

## License

Released under the [MIT License](LICENSE). Use, modification, redistribution, and commercial use are permitted. Include the copyright and license notices when distributing copies or substantial portions.

## Reference

This project references [AutoDLGrab](https://github.com/CassianW86/AutoDLGrab) and extends it with instance cloning, data-disk copying, CPU filters, same-region matching, and a local dashboard.
