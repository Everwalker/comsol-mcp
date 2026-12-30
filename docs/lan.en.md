# COMSOL MCP v0.4.0 installation and first run

[中文指南](lan.md) · [Client examples](../examples/lan/) · [v0.4.0 downloads](https://github.com/Everwalker/comsol-mcp/releases/tag/v0.4.0) · [Tested scope](v0.4.0-validation.md)

| Setup | Install | Client entry point |
| --- | --- | --- |
| Windows x64 only | Windows bundle | Unified local `win64` or `win2027`. Skip SSH. |
| Apple Silicon Mac and Windows x64 | Windows first, then Mac | Unified on Mac with local `mac64` and Windows targets over SSH. Windows clients stay local. |
| Apple Silicon Mac only | Mac bundle | Standalone `comsol-mcp` for local 6.4. Skip SSH and unified routing. |

Install 64-bit CPython 3.12 on each host. Install licensed COMSOL with Multiphysics Server on each compute host. Check license terms for remote use. Use a full JDK 11 for 6.4 and JDK 21 for 2027, including `java` and `javac`. Native mode also needs Windows 2027 Desktop and its official MCP support.

## Verify before extracting

Download the matching offline ZIP for each host and a trusted `SHA256SUMS.txt` from the same release. Run the applicable command in the download directory. Compare the full digest against the exact filename. Stop on a missing entry, mismatch or command failure.

```powershell
Get-FileHash .\comsol-mcp-v0.4.0-win-amd64-offline.zip -Algorithm SHA256
```

```sh
shasum -a 256 comsol-mcp-v0.4.0-macos-arm64-offline.zip
```

## Windows installation

Run PowerShell as the intended Windows user, also the SSH user for a paired setup. Use a fresh extraction directory and a nonexistent install root under a private parent. Use a short drive path with only letters, digits, underscores and hyphens in each component.

```powershell
py -3.12 -V
Expand-Archive .\comsol-mcp-v0.4.0-win-amd64-offline.zip -DestinationPath .\cm40-bundle
Set-Location .\cm40-bundle
$root = "$env:LOCALAPPDATA\cm40"
$j11 = "$env:USERPROFILE\jdk11"
$c64 = "$env:ProgramFiles\COMSOL\COMSOL64\Multiphysics"
$c27 = "$env:ProgramFiles\COMSOL\COMSOLv2027\Multiphysics"
```

Adjust the paths for installed versions. Each COMSOL root must contain `readme.txt`, `apiplugins` and `bin\win64\comsolmphserver.exe`. Check for renamed installations such as `Multiphysics_copy1`. For 2027 the installer checks `java\win64\jre` by default. Append `-Jdk2027 "C:\Tools\jdk21"` with your actual path if needed.

Run **one** [installer](../examples/lan/install.ps1) command.

**6.4 only**

```powershell
.\examples\lan\install.ps1 -Root $root -Comsol63 "" -Comsol64 $c64 -Jdk $j11
```

**2027 only**

```powershell
.\examples\lan\install.ps1 -Root $root -Comsol63 "" -Comsol64 "" -Comsol2027 $c27
```

**Both versions**

```powershell
.\examples\lan\install.ps1 -Root $root -Comsol63 "" -Comsol64 $c64 -Jdk $j11 -Comsol2027 $c27
```

Check `installations` and `jdks` in `$root\lan.json`. Keep each version's project and runtime directories separate. Confirm version 0.4.0.

```powershell
& "$root\venv\Scripts\python.exe" -m pip show comsol-mcp
```

If permissions or locks fail, check ownership and active clients, workers and services. Preserve locks and failed directories. Resolve conflicts before retrying in a fresh root.

## Mac installation

Use a fresh location on a local filesystem enforcing ownership. Keep project and private runtime directories separate. Run in one terminal.

```sh
base="$HOME/.local/share/comsol-mcp/v0.4.0"
mkdir -p -m 700 "$base/projects" "$base/runtime"
unzip -q comsol-mcp-v0.4.0-macos-arm64-offline.zip -d "$base/bundle"
python3.12 -m venv "$base/.venv"
"$base/.venv/bin/python" -m pip install --no-index --only-binary=:all: --require-hashes --find-links "$base/bundle/wheelhouse" -r "$base/bundle/locks/requirements.lock"
"$base/.venv/bin/python" -m pip check
"$base/.venv/bin/python" -m pip show comsol-mcp
```

Expect no broken requirements and version 0.4.0.

### SSH for paired hosts only

Enable Windows OpenSSH Server for an authorized key-based account. On Mac, replace the placeholders in this `~/.ssh/config` entry. Verify the Windows host key independently and provision the verified key in `known_hosts` before testing.

```sshconfig
Host comsol-win
    HostName windows.example.org
    User Demo
    BatchMode yes
    StrictHostKeyChecking yes
    ForwardAgent no
    ClearAllForwardings yes
```

Run `ssh comsol-win whoami` as the Mac client user. Expect the installation account without prompts or shell banners. Resolve key or account errors before continuing. Keep COMSOL and control ports private. No reverse login is needed.

## Connect one stdio server named comsol

Back up the client configuration. Merge only the relevant entry, disable duplicate `comsol_lan` registrations and preserve unrelated servers. Replace every Demo path separately on each host. Keep credentials out of client examples.

**Windows client**. Merge the [Codex template](../examples/lan/windows/codex.toml) into `%USERPROFILE%\.codex\config.toml` or use the [Hermes template](../examples/lan/windows/hermes.json).

```toml
[mcp_servers.comsol]
startup_timeout_sec = 90
tool_timeout_sec = 360
command = "C:\\Users\\Demo\\AppData\\Local\\cm40\\venv\\Scripts\\python.exe"
args = ["-I", "-B", "-X", "utf8", "-m", "comsol_mcp.unified", "--actor", "codex"]
```

For Hermes, put the same command and argument list under `mcp_servers.comsol` in the active profile's `config.yaml`, change the actor to `hermes` and use `connect_timeout` 90 and `timeout` 360. The virtual environment identifies the Windows root.

**Paired Mac** — merge [Codex TOML](../examples/lan/codex.toml), [Hermes profile settings](../examples/lan/hermes.json) under `mcp_servers`, or the `mcpServers` entry for [Claude Desktop](../examples/lan/claude.json) or [Antigravity](../examples/lan/antigravity.json). Set the absolute Python path, SSH alias and absolute Windows root. Keep actor `mac`.

Unified defaults to `win2027`. For 6.4 only, append `"--default", "win64"` to the argument list, or `"--default", "mac64"` for local Mac work on a paired setup. Unavailable targets do not trigger failover.

**Mac only**. Use the [standalone Codex template](../examples/codex_config.macos.toml). For other clients use the Mac template with command `/Users/Demo/.local/share/comsol-mcp/v0.4.0/.venv/bin/comsol-mcp` and `args = []` in TOML or `"args": []` in JSON. Remove all unified arguments. Set `COMSOL_MCP_HOST_CONTROL` to `"1"` in the standalone environment for owned server control.

If the Mac only forwards requests to Windows you may omit COMSOL_ROOT and COMSOL_JAVA_HOME. Keep a local project root for file transfers. For computation on the Mac, set `COMSOL_ROOT` to the 6.4 directory containing `readme.txt`, `COMSOL_JAVA_HOME` to the JDK 11 home, and `COMSOL_PROJECT_ROOT` and `COMSOL_SERVER_MCP_HOME` to the absolute projects and runtime paths created above.

## First checks

Restart the client and list tools under `comsol`. Try one prompt below. These checks can start control services without changing a model.

> On unified comsol, call compute_overview with {"targets":["win64"]} and server_info with {"compute_target":"win64"}. Report target, version and availability. Do not create, open or solve a model.

Replace both occurrences with an installed target as needed. Check each separately. Treat unavailable job counts as unknown.

> On standalone Mac comsol, call server_info with {}. Report the code identity and connection state. Do not start a simulation or modify files.

## Managed work and recovery

Use managed tools for 6.4, persistent jobs and unattended work. Desktop can stay closed. On unified calls put `compute_target` at the top level, outside `arguments`, `execution` and `model_ref`. Specify it after reconnecting and always for cancellation, disconnect and shutdown. Standalone calls omit it.

> On win64, use operation_describe to check runtime.discover, project.create, session.start and session.connect. Discover the 6.4 installation and report its build. Propose a fresh scratch project and dedicated session. Wait for approval before creating either.

Use `operation_call` with the described schemas. Verify the returned runtime, session, endpoint and engine version. Keep the model reference and revision. Record the target, project, session and idempotency key before submitting work, then save the job ID. After a timeout or disconnect, check the original target using `job.status`, `job.reconcile` and `session.recover` as applicable. Never replay an uncertain write or solve. Confirm terminal status after cancellation.

Save and verify a copy before disconnecting with `session.disconnect` and `retire_worker=true`. Use `session.stop` only for your own idle dedicated instance with valid `authorization_ref`. Verify process exit and listener removal. Leave shared servers running.

## Native Windows 2027 Desktop

Reserve a dedicated Desktop for one client at a time. Mac templates share actor `mac`. SSH launch may be invisible on the logged-in desktop. Native and managed sessions have separate in-memory models. Exchange saved copies and avoid concurrent writes.

> Start my dedicated win2027 Desktop using native_session with {"action":"start"}. If READY, keep the instance_id, check status and read native_get_agent_instructions. Stop here and leave Desktop running. Do not run Java or discard work.

Allow time for cold startup. If busy or `NOT_READY`, verify ownership before retrying. Never take over another session. Use the returned 32-character lowercase hexadecimal ID for every subsequent native call, including `native_session` with `{"action":"status","instance_id":"<id>"}`. Use `native_java_shell` with `code` and inspect `native_get_solver_log`. Interrupt requests require independent confirmation.

Closing the client detaches and retains Desktop. Reconnect with start and compare the original ID before continuing. To end the session, save separately, verify the file and confirm ownership and no pending commands. Only if unsaved changes may be lost, call `native_session` with `{"action":"stop","instance_id":"<id>","discard":true}`. Verify the same ID and `STOPPED`.

## Copy project files

Only paired Mac exposes `project_transfer`. One endpoint must be `mac64`. Use nonempty regular files, matching extensions, forward-slash project-relative paths, existing parent directories and a fresh destination. Avoid hidden paths, credentials and configuration files. Supported extensions include MPH, CSV, TXT, PNG, JPG, JPEG, DAT and JSON.

```json
{"source":"mac64","destination":"win2027","source_path":"demo/input.mph","destination_path":"demo/input-copy.mph","allow_upgrade":true}
```

Use this example only after approving a 6.4 to 2027 upgrade. Transfer copies bytes. Compare size and SHA-256, register the copy with `artifact.register`, then load and save separately on the destination. Keep the original. Both 6.4 nodes can exchange MPH files. Returning 2027 MPH to 6.4 is blocked. Return CSV or images instead.

## Upgrade, roll back or uninstall

Pause submissions, reconcile jobs, save models and shut down owned sessions and services before switching. Confirm shutdown independently of SSH. Back up client entries, configuration, projects and runtime records.

- **Upgrade** into fresh directories. Switch command, arguments and environment together. Repeat first checks and test project copies.
- **Roll back** after safely stopping the new deployment. Preserve new data and logs, restore old entries and directories, reload and check versions and projects.
- **Uninstall** by removing the added client entry and reloading. Remove only verified unused application environments and extracted bundles. Preserve projects, runtime records and shared locks. If ownership is unclear, leave files in place.

Release checks covered selected software workflows and synthetic examples. Validate engineering results independently.
