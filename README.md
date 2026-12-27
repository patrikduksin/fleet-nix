# fleet-nix

The NixOS base every one of my machines imports, and one MCP for all of them:
a hosted agent (the Grok connector at grok.com) signs in to the hub's T3 Code
and through it starts, messages and stops threads on every machine.

Each machine keeps its own repo for what is specific to it (hardware, project
tooling) and imports `fleet.nixosModules.default`.

## What every machine gets

- **Base** (`modules/base.nix`): user `patrikduksin` (my name on every machine) with my SSH keys (also root),
  passwordless sudo, SSH by key only, Tailscale kept up, mosh, flakes, weekly GC.
  **Tailscale SSH** is on: every fleet machine (`tag:t3-fleet`, or `tag:fleet`
  for one without T3 Code) SSHes into every other with no keys, as the tailnet
  policy's `ssh` rules allow; OpenSSH with the keys stays as the fallback.
  **Nothing is public**: SSH and every service answer on the tailnet only (no
  ping, no mDNS); the one open port is Tailscale's own WireGuard (UDP 41641).
  `fleet.publicSsh = true` opens SSH on 22 for a machine that needs it. With
  SSH tailnet-only, a machine whose Tailscale is down is reached through the
  provider's rescue console.
- **T3 Code** (`modules/t3.nix`): nightly, as a user service, on tailnet HTTPS
  at `https://<host>.<tailnet>:8443`, with linked environments on.
- **Updates** (`modules/updates.nix`): every input (nixpkgs, this repo,
  agents-nix: T3 Code, Claude Code, Codex) is updated and switched to every 2
  hours. Updates are workload-aware by default (`fleet-update-apply` runs every
  15 minutes): a new T3 Code build is picked up via a quick `t3code.service`
  restart once no runs, workflows, private desktops, phones or shutdown inhibitors are
  active, and the machine only reboots when the kernel, initrd or kernel modules
  actually changed and the host is idle.
  Logs: `journalctl -u fleet-update-switch`, `journalctl -u fleet-update-reboot`, `journalctl -u fleet-update-apply`.
- **Tools** (`modules/tools.nix`): shared agent CLI baseline (`git`, `gh`, `rg`,
  `fd`, `jq`, `tmux`, `btop`, `pnpm`, `sqlite3`, `bc`, `hyperfine`, `just`,
  `delta`, `lazygit`, `tokei`, `cloc`, `yt-dlp`, `perf`, `xdotool`, etc.).
- **Agent desktops** give each session a temporary screen with DRI3 GPU render
  node support when available, automatic `DISPLAY` inheritance, Codex MCP
  auto-approval, and cleanup of shell-launched GUI processes on close. See [Using private desktops](#using-private-desktops).
- **Agent phones** are enabled by default on x86-64 Linux. The
  [phone module](packages/phone/README.md) registers `fleet_phone` with Codex
  and Claude Code and adds instructions for the available platforms.
  Android uses apksim with local Docker and grants the fleet user privileged
  Docker access. iOS uses x86Sim with nix-ld and graphics support. Devices
  start on demand. Set `fleet.phone.enable = false;` to opt out.
- **Recovery and power** (`modules/recovery.nix`): hardware watchdog,
  `panic`/`panic_on_oops` reboot, performance CPU governor, masked sleep targets,
  local network recovery, a disk reserve and `fleet-doctor`.

## Using private desktops

In a fresh Codex or Claude Code session, ask the agent to call `fleet_desktop`'s
`screen_info`, open the app with `open_url` and take a screenshot. The first
desktop call starts a 1440×900 Xvnc server with Openbox and a private D-Bus
session. Shell-only work costs no desktop memory. Each session has a separate
pointer, keyboard, X cookie and Chromium profile. Other apps can still share
profile data. **All agents share one Unix account, files and network.** A
private desktop prevents input collisions. Treat every agent as trusted.

After `screen_info`, new agent Bash commands pick up the matching `DISPLAY`,
`XAUTHORITY` and `FLEET_SPACE_ID`. For example, an X11 check can now run from
the project's dev shell without copying a display number. Compare the output
of the first command with `screen_info` before using the screen.

```sh
printf '%s %s\n' "$FLEET_SPACE_ID" "$DISPLAY"
fleet-space run "$FLEET_SPACE_ID" xterm
```

Use the ID from `screen_info` directly if those values are missing or differ.
Already running shells keep their environment. New commands stop picking up
the screen after `close_screen`. For a headless subprocess, use
`env -u DISPLAY FLEET_HEADLESS=1 bash -c '…'`. The hook preserves explicit
displays such as SSH forwarding and `xvfb-run` and clears the shared `:0`.

The normal agent shell has passwordless sudo. Use `sudo -n` for authorized
admin work so a command cannot wait for a password. Inheriting X11 leaves
that shell's privileges and resource limits unchanged. Launch GUI apps via
`fleet-space run` or `open_url` to use the desktop's private bus, memory
limit and `NoNewPrivileges`, which blocks sudo in those apps and terminals.

From a terminal on the existing desktop, including XFCE over Moonlight, run

```sh
fleet-space list
fleet-space view ID
fleet-space view ID --control
```

The first viewer is read-only. Use the second to type or click, for example
to sign in. To view remotely, run the SSH tunnel printed by `fleet-space list`
on your client, then open `vnc://127.0.0.1:5901`. Change the local port for
a second viewer. Use a trusted client and close the tunnel afterwards. Anyone
with access to that client's forwarded port can control the screen. On the host
VNC only listens on a mode 0600 Unix socket inside a mode 0700 runtime directory.
There is no VNC password, public listener or additional Tailscale Serve route.

For a manual session, run `fleet-space hold` and leave it open. In another shell,
run `fleet-space run ID xterm` or `fleet-space run ID ./my-app` in the project
directory. The launcher passes arguments directly and prints the PID. It uses
the desktop service's environment. Invoke a dev shell explicitly if needed.
Read app logs with `journalctl --user -u fleet-space-ID.service`.

Use `close_screen` in the agent or press Enter in `hold`. Closing the owning
MCP connection also ends its services. Each service runs its apps in one memory
cgroup. systemd removes the runtime directory, including the Chromium profile,
when the service stops. A long-lived MCP client can retain its screen between
turns. Close it explicitly when done.

## Using private phones

Start a fresh agent session and ask it to open a local APK or an iOS build,
test the app and record the result. Both platforms provide screen capture,
an accessibility tree, touch input and video recording. Phones work even
with the desktop disabled. No phone starts during discovery.

- Android pulls the pinned apksim image on the first open. APKs with native
  code need x86_64 libraries.
- On a host authorized to run the iOS software, prepare the runtime once
  with `fleet-phone prepare ios`. The runtime and clean template stay local.
- Run `fleet-phone doctor` to check readiness. `fleet-phone list` shows
  sessions. Use `fleet-phone view ID` to watch or add `--control` for input.

See the [setup, runtime requirements and tool guide](packages/phone/README.md).

## Agent configuration

`/etc/fleet/AGENTS.md` is the shared guide. Codex loads it as system defaults
in `/etc/codex/config.toml`, and Claude Code reads `/etc/claude-code/CLAUDE.md`.
Local settings can take precedence. Both CLIs get a stdio server named
`fleet_desktop` at `/run/current-system/sw/bin/fleet-desktop-mcp`. The user unit
`fleet-claude-mcp` adds it through Claude's CLI only if the name is free.
The same registration mechanism provides `fleet_phone` at
`/run/current-system/sw/bin/fleet-phone-mcp` when phones are enabled.
It leaves other servers, user instructions and approval settings alone.
For T3 clients with a separate MCP registry, add that same command as an
environment stdio server. Existing sessions may need a new thread to discover it.

The hook at `/etc/fleet/agent-shell.sh` reads a session marker in the screen's
owner-only runtime directory. It only attaches to a single matching live screen.
Codex sets `BASH_ENV` and disables shell snapshots to avoid restoring an old
display. Claude Code uses `BASH_ENV` and a `SessionStart` hook from
`/etc/claude-code/managed-settings.d/fleet-display.json`. T3 clients that
provide the same `T3CODE_THREAD_ID` to the server and a non-interactive Bash
login shell can also use the hook. On attachment, that shell passes the hook
to nested Bash commands unless the caller has set its own `BASH_ENV`.
Clients without a matching identity can use
`fleet-space run ID`. Set `fleet.desktop.shellIntegration = false;` to keep
manual launching and the desktop MCP while disabling the shell settings.

### Recovery and diagnostics

Run `fleet-doctor` as the fleet user for a read-only local check. Add `--fleet`
to check tagged T3 peers through SSH, or `--json` for machine-readable results.
A failure exits 1. Offline peers, peers with only T3 installed and missing
watchdog hardware produce warnings. SSH uses known host keys and never pairs
or restarts machines. Use `fleet-t3` for CLI operations against the running
server between updates. It selects the server's binary while a newer nightly
is waiting for the next reboot.

- **sudo** runs `sudo -n -k -- id -u` with absolute NixOS paths and checks for
  UID 0. This ignores cached credentials for just that command. A failure in a
  normal shell is an error. Inside a private session the expected restriction
  produces a warning and the probe is skipped.
- **Codex CLI defaults** and **Claude CLI defaults** report the local settings
  for installed clients. The checks read the system and user Codex config,
  Claude user settings and the system `managed-settings.json`. They honor
  `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. Following
  [T3OS](https://github.com/pingdotgg/t3os/blob/645097dae013c8c38349aa93dfb32b1096b6169b/bin/t3os-doctor#L436-L449),
  the checks warn unless Codex explicitly selects `danger-full-access` with
  `never` and Claude selects `bypassPermissions`. Unset defaults can produce
  warnings even when a T3 thread has full access. Profiles, project settings,
  managed policies and session flags can change actual behavior. These warnings
  are advisory. The doctor never changes permissions or approval settings.
- systemd requests a 30-second runtime watchdog and a two-minute reboot
  watchdog. The kernel restarts ten seconds after a panic. Verify the driver
  with `cat /sys/class/watchdog/watchdog0/{identity,state,timeout}`.
- `fleet-network-watchdog.timer` runs every two minutes. After three consecutive
  failures it can restart a wedged, active tailscaled or reconfigure the last
  default interface if all default routes disappeared and networkd still
  manages that link with carrier. It retries a continuous fault at most once
  per 30 minutes. It respects stopped and login-required states and never reboots.
  See `journalctl -u fleet-network-watchdog`.
- `fleet-t3-reserve` allocates 4 GiB in an unnamed file on the T3 data
  filesystem. Every five seconds it checks free space. Below 2 GiB it closes
  the file, returning the blocks to **all** writers. It rearms at 8 GiB
  free. This buys time to clean up. Sustained writes can exhaust the space
  again. No partition changes, data migration or automatic file deletion
  occur. Keep separate backups. Check `journalctl --user -u fleet-t3-reserve`.

### Host overrides

All features below default to enabled. A host can override just the options it
needs in its own NixOS configuration.

```nix
fleet = {
  desktop = {
    enable = true;
    agentSpaces = true;
    desktopMcp = true;
    shellIntegration = true;
    maxSpaces = 40;
    memoryPerSpace = "6G";
    swapPerSpace = "1G";
  };
  phone = {
    enable = true; # x86_64-linux
    mcp = true;
    android = { enable = true; maxSessions = 4; };
    ios = { enable = true; maxSessions = 2; };
  };
  watchdog = { hardware = true; network = true; };
  power = { performanceGovernor = true; disableSleep = true; };
  tools = { enable = true; };
  updates = { workloadAware = true; applyAt = [ "*:00/15:00" ]; };
  storage = { protectT3 = true; reserveMiB = 4096; releaseBelowMiB = 2048; };
  agentInstructions = { enable = true; extra = ""; };
};
```

Disabling `phone.enable` removes phone support and the defaults it supplies.
Set `phone.android.enable` or `phone.ios.enable` to false for one platform,
or `phone.mcp = false;` to keep only the phone CLI. Check for any custom
definition before removing a CLI-created `fleet_phone` entry in Claude Code.

Disabling either `desktop.enable` or `desktop.agentSpaces` removes the desktop
package and system registration. If you disable MCP or roll back, remove the
CLI-created user entry with `claude mcp remove --scope user fleet_desktop` and
remove any separate T3 environment registration. Check for any custom
definition first. Rebuild and start new agent sessions to pick up changes.

Run `nix flake check` on x86-64 Linux with KVM for the unit tests and the
NixOS VM integration test. The VM exercises default phone discovery without
runtime downloads, both agent CLIs, passwordless and
password-required sudo, per-thread display inheritance, nested shells,
two managed desktops with elevation blocked,
viewer access, browser isolation, hard client termination, disk pressure,
watchdog activation and intentional Tailscale stops.

The private desktop design and MCP interface draw on
[T3OS](https://github.com/pingdotgg/t3os/tree/b3b7d76ab70ebf507cc415c776f00014d41d9bab).
See the [upstream MIT notice](packages/desktop/LICENSE.t3os).

## One MCP for the fleet

- The hub (`fleet.hub = true`) is the one machine a hosted agent signs in to.
  Its connector URL is the tailnet one, `https://<hub>.<tailnet>:8443/mcp`, for
  agents that can join the tailnet (the Grok connector can); nothing is public.
  It stays the same across reinstalls as long as the hub keeps its name.
- For an agent that can't reach the tailnet, `fleet.funnel = true` also serves
  the MCP publicly through Tailscale Funnel at
  `https://<hub>.<tailnet>:10000/mcp`. Funnel passes only `/mcp`, OAuth discovery
  (`/.well-known`), `/oauth/mcp`, the sign-in page (`/connect-agent`, its
  `/assets` and icons) and `/api/auth/session` (which tells a stranger "not
  signed in"); everything else is 404 there. The rest of T3 Code, the app
  included, is on the tailnet at `:8443`.
- Approving the connector: its sign-in page opens on the hub and asks for a
  code. Make one on the hub with `t3 auth pairing create --ttl 5m` and pick
  **Full access**. A sign-in lasts 30 days.
- Membership is the Tailscale tag `tag:t3-fleet`. The hub's `t3-fleet-link`
  timer (3 minutes after boot, then every 6 hours) links every tagged machine
  with full access, renews links a week before their 30 days run out, and
  unlinks machines that lose the tag. Run it now on the hub:
  `systemctl --user start t3-fleet-link`; logs: `journalctl --user -u t3-fleet-link`;
  links: `fleet-t3 environment list`.
- It mints each machine's pairing code over SSH with the hub's key, which is in
  `fleet.sshKeys`; if the hub is reinstalled, put its new key there.
- The tailnet policy names the tag's owner (`tagOwners`: admins); with
  `fleet.funnel` it must also allow Funnel for the tag (`nodeAttrs`).

## Add a machine

1. Install NixOS, then `nix flake init -t github:patrikduksin/fleet-nix` in
   `/etc/nixos`; set the hostname (twice: `flake.nix` and `configuration.nix`)
   and keep the generated `hardware-configuration.nix`.
2. `nixos-rebuild switch --flake /etc/nixos#<name>`.
3. `sudo tailscale up --hostname <name> --advertise-tags=tag:t3-fleet` and open
   the login link.

Within 6 hours the hub links it; `systemctl --user start t3-fleet-link` on the
hub does it now. Nothing to change on the hub.

## A new hub

Set `fleet.hub = true` on it, put its SSH key into `fleet.sshKeys`, and give
the connector its URL. Unset it on the old hub.
