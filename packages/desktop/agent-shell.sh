# shellcheck shell=bash
# Sourced for each agent command. Only use Bash builtins. The MCP publishes
# data, never shell code, inside the lifetime of a single private screen.
_fleet_bind_agent_display() {
    local provider=${FLEET_AGENT:-} session runtime=${XDG_RUNTIME_DIR:-/run/user/$UID}
    local dir owner display home='' previous=${FLEET_SPACE_ID:-}

    # An inner CLI can inherit the outer agent's IDs. Prefer the CLI which
    # installed this hook. T3-only providers can supply the T3 thread ID.
    if [[ -z $provider ]]; then
        if [[ -n ${CLAUDE_CODE_SESSION_ID:-} ]]; then provider=claude
        elif [[ -n ${CODEX_THREAD_ID:-} ]]; then provider=codex
        elif [[ -n ${T3CODE_THREAD_ID:-} ]]; then provider=t3
        else return 0
        fi
    fi
    case $provider in
        codex) session=${CODEX_THREAD_ID:-} ;;
        claude) session=${CLAUDE_CODE_SESSION_ID:-} ;;
        t3) session=${T3CODE_THREAD_ID:-} ;;
        *) return 0 ;;
    esac

    # A nested session must not use a parent's screen, even after its
    # display number has been recycled. Preserve an intentional override
    # (SSH forwarding, xvfb-run, or env -u DISPLAY).
    if [[ $previous =~ ^[0-9a-f]{12}$ ]]; then
        dir=$runtime/fleet-space-$previous
        if [[ ${DISPLAY:-} == "${FLEET_SPACE_DISPLAY:-}" && -n ${DISPLAY:-} ]]; then
            unset DISPLAY
        elif [[ -z ${DISPLAY:-} ]]; then
            export FLEET_HEADLESS=1
        fi
        if [[ ${XAUTHORITY:-} == "$dir/Xauthority" ]]; then unset XAUTHORITY; fi
        if [[ ${CHROME_USER_DATA_DIR:-} == "$dir/chromium" ]]; then unset CHROME_USER_DATA_DIR; fi
        unset FLEET_SPACE_ID FLEET_SPACE_DISPLAY
    fi
    case ${DISPLAY:-} in
        :0|:0.0) unset DISPLAY XAUTHORITY ;; # don't drive the human desktop
        "") ;;
        *) return 0 ;;
    esac
    [[ -n $session && ${FLEET_HEADLESS:-} != 1 ]] || return 0

    [[ $runtime == /* && -d $runtime && -O $runtime && ! -L $runtime ]] || return 0
    for dir in "$runtime"/fleet-space-????????????; do
        [[ ${dir##*/} =~ ^fleet-space-[0-9a-f]{12}$ && -d $dir && -O $dir && ! -L $dir &&
           -f $dir/agent && -O $dir/agent && ! -L $dir/agent ]] || continue
        IFS= read -r owner 2>/dev/null < "$dir/agent" || continue
        [[ $owner == "$provider:$session" ]] || continue
        [[ -z $home ]] || return 0  # ambiguous, don't pick a screen
        home=$dir
    done
    [[ -n $home && -S $home/launch && -O $home/launch && ! -L $home/launch &&
       -f $home/Xauthority && -O $home/Xauthority && ! -L $home/Xauthority &&
       -f $home/display && -O $home/display && ! -L $home/display ]] || return 0
    IFS= read -r display 2>/dev/null < "$home/display" || return 0
    [[ $display =~ ^:1[0-9]{2}$ && -S /tmp/.X11-unix/X${display#:} ]] || return 0

    export DISPLAY="$display" XAUTHORITY="$home/Xauthority"
    export FLEET_SPACE_ID="${home##*/fleet-space-}" FLEET_SPACE_DISPLAY="$display"
    export CHROME_USER_DATA_DIR="${CHROME_USER_DATA_DIR:-$home/chromium}"
    # When /etc/profile attached a T3 login shell, its non-login children
    # also need to recheck the binding. Respect an existing startup file.
    if [[ ! -v BASH_ENV ]]; then export BASH_ENV="${BASH_SOURCE[0]}"; fi
    unset WAYLAND_DISPLAY SESSION_MANAGER XDG_ACTIVATION_TOKEN DESKTOP_STARTUP_ID
}
_fleet_bind_agent_display
unset -f _fleet_bind_agent_display
