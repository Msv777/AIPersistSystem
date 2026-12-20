# Third-Party Notices

This repository is licensed under the **Apache License 2.0** (see [`LICENSE`](LICENSE)).

To keep licensing clean and modular, this public repository **does not vendor or redistribute third-party source code**. Instead, optional upstream collectors and libraries are fetched directly from their official repositories or package registries via [`setup_upstreams.ps1`](setup_upstreams.ps1) and `01_collector/requirements-*.txt`.

| Component | Target Path (Local Only) | Upstream Repository | Verified Commit / Version | License | Notes |
| --- | --- | --- | --- | --- | --- |
| `codex-session-export` | `01_collector/CodexSessionExport` | https://github.com/MeXenon/codex-session-export | `98200a7df23682807b0caea0f9bf8a4147961873` | Apache-2.0 | Used by `01_collector/scripts/export_codex.py` |
| `cursor-chronicle` | `01_collector/Cursor` | https://github.com/mikhailsal/cursor-chronicle | `66f8f17f4241796a65003507837a5af43ca4fe75` | **GNU AGPL-3.0** | Optional; fetched only when `-IncludeCursor` is explicitly passed to `setup_upstreams.ps1` |
| `claude-agent-sdk` | `temp/tools/claude-python` | https://github.com/anthropics/claude-agent-sdk-python | `0.2.170` | MIT | Installed via `01_collector/requirements-claude.txt` |
| `zstandard` | `temp/tools/python` | https://github.com/indygreg/python-zstandard | `0.25.0` | BSD-3-Clause | Installed via `01_collector/requirements-codex.txt` |

Each third-party component remains governed exclusively by its own license. Please review the applicable license terms (especially GNU AGPL-3.0 for `cursor-chronicle`) before enabling or redistributing any optional upstream collector.
