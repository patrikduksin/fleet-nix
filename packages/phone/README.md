# Agent phones

Enabled by default on x86_64 Linux. Each `open_android` starts one [apksim 0.107.0](https://github.com/aglose/apksim/releases/tag/v0.107.0) container.
Each `open_ios` leases an iPhone from a local [x86Sim 0.21.0](https://github.com/x86sim/x86sim/releases/tag/v0.21.0) pool.
Neither depends on a desktop session. Discovery, listing and starting an MCP server allocate no phones.

## Host configuration

On a standard fleet host the following values are already set. Override the
limits you need or set `fleet.phone.enable = false;` to disable both backends.
The native CLIs get the phone instructions and tool registration on activation.
Start a fresh session to pick them up.

```nix
{
  fleet.phone = {
    enable = true;
    ios = {
      enable = true;
      maxSessions = 2;
      memoryTotal = "16G";
    };
    android = {
      enable = true;
      maxSessions = 4;
    };
  };
}
```

Android defaults to the local Docker daemon and adds the fleet user to the
privileged `docker` group. A running user manager may need a fresh login or
reboot after group changes. Explicitly disabling Docker, using rootless
Docker or using Podman's Docker compatibility disables Android by default.
Set `fleet.phone.android.enable = false;` to omit the Android defaults.

iOS enables graphics, the `render` group for the fleet user and nix-ld so the
launcher can share x86Sim's GPU helper across phones without a separate
AppImage mount namespace per call. Explicitly disabling nix-ld omits iOS.
Set `fleet.phone.ios.enable = false;` to omit the iOS defaults.
The iOS backend needs unprivileged user
namespaces, a working systemd user manager, disk space and a Vulkan device or
software renderer. Use an account with lingering enabled for long-running work.

The system build installs the launchers. Runtime data stays local to the
host. Run these commands as the fleet user for the platforms you need.
Check your authorization for the iOS runtime before downloading it.

```sh
fleet-phone prepare android
fleet-phone prepare ios
fleet-phone doctor
```

Android preparation pulls a digest-pinned image. A first lease also pulls it
if missing. It runs one APK with its own writable app data. For native code
include x86_64 libraries. Pure Java or Kotlin APKs also work. Compatibility
depends on the APIs and native libraries used by the app. There is no AVD,
Play Store, adb server or shared Android login.

iOS preparation downloads the configured simulator runtime via x86Sim, builds
its translation cache, boots a clean template once and creates offline clones.
This can take several minutes. The defaults are iPhone 17 Pro, iOS 27.2,
build 24B8117. On fleet-hub the installed runtime alone used about 27 GiB.
Allow extra space for downloads, the translation cache and pool members. Apple software is subject to [Apple's license terms](https://developer.apple.com/support/terms/).
Check your rights to run it on the target hardware before preparing iOS.
The Nix store contains the pinned launcher. The runtime, template and cache
live under `~/.local/share/fleet-phone/ios` and `~/.cache/fleet-phone/ios`.
Use a dedicated fleet user on a machine that also runs other x86Sim workloads.
The `x86sim.slice` cap covers that Unix user's other x86Sim devices too.

`fleet-phone warm 2` boots the first two pool members in advance. A free,
booted phone is frozen to save CPU and retains memory. `fleet-phone park`
stops the idle iOS pool while retaining its template and clones. x86Sim
refuses to stop a busy pool. Never delete or replace a template during use.

## Agent workflow

The module adds the `fleet_phone` stdio server to the native Codex and
Claude Code configurations. The command is
`/run/current-system/sw/bin/fleet-phone-mcp`. External clients with a separate
MCP registry can launch the same command. Set a tool timeout of 540 seconds
for cold starts. Disable registration with `fleet.phone.mcp = false`. When
rolling back, remove a CLI-created Claude entry with
`claude mcp remove --scope user fleet_phone` after checking its command.

1. Call `open_android` with an absolute APK path as `app`, or `open_ios`
   with an optional local IPA or .app path. For iOS, call `launch` with
   the app's bundle ID next.
2. Use `devices` to see the current thread's leases. With one lease the
   `device` argument is optional. With several, specify an ID, or use
   `ios` or `android` if that platform identifies exactly one lease.
3. Inspect `snapshot` for element labels and `screenshot` for a PNG.
   Use `select` with a visible label or an iOS accessibility reference.
   `tap` and `swipe` take portrait screenshot pixels. iOS accessibility
   coordinates use points and may have a different scale.
4. Use `record` with `action` set to `start`, interact, then `stop`.
   Both return a local MP4 path under `~/Videos/fleet-phone`. Screen
   recording is silent and stops automatically after about five minutes.
5. Call `close` to discard the device. `reset` gives the same lease a
   fresh phone. It reinstalls the APK on Android and removes the app on iOS.

Each connection keeps a per-thread map using the same provider identity as
the desktop MCP. Anonymous clients are scoped to one stdio connection. A new
session does not attach to an existing phone just because it has the same
working directory. When the MCP process exits or a lease goes idle for
`fleet.phone.idleSeconds` (default 1800), its systemd user unit removes
the container or returns the iPhone for erasure. iOS clones reboot after
erasure and count against the session limit until clean. A marker on the
clone prevents reuse after an interrupted erase. A failed check sends the
clone back for erasure and returns an error to the caller. Active sessions
defer workload-aware restarts and reboots.

## Shell and human control

```sh
fleet-phone hold android /absolute/path/to/demo.apk
# From another terminal
fleet-phone list
fleet-phone snapshot ID
fleet-phone screenshot ID --out screen.png
fleet-phone record ID start
fleet-phone tap ID 400 600
fleet-phone record ID stop
fleet-phone view ID
```

`hold ios /path/to/app.ipa` works similarly. Use `fleet-phone launch ID
org.example.app`. End a manual lease with Enter or EOF in the first shell.
An agent shell whose identity matches the MCP can use `ios` or `android`
in place of ID when unambiguous. Run `fleet-phone --help` for all commands.

The viewer prints a private loopback link and an SSH forwarding command.
Open that link locally, using the tunnel for a remote machine. Keep the
link out of transcripts. Viewing is read-only by default. With `--control`,
connecting the viewer locks out agent reads and input until the human clicks
**Hand back** or the viewer stops sending its heartbeat. Stop a recording
before taking control. Only use trusted apps and test accounts. The operator
and agents share the Unix account, files, local network and Docker access.
Someone with shell access to this account can inspect or control its phones.

## Verification

`nix flake check` runs offline unit tests, host profile checks and a VM
test of default discovery in Codex and Claude Code. For live checks on a prepared host,
provide a trusted test APK and/or IPA. This exercise creates and erases real
sessions, tests viewer authorization, records short videos and verifies
cleanup after killing each backend's MCP client and worker. The iOS reset
and cleanup tests can take several minutes.

```sh
python3 tests/phone_smoke.py --apk /path/to/demo.apk
python3 tests/phone_smoke.py --ipa /path/to/demo.ipa --bundle org.example.app
```

Use `fleet-doctor`, `fleet-phone doctor`, `fleet-phone list --json` and
`journalctl --user -u fleet-phone-ID.service` when diagnosing failures.
