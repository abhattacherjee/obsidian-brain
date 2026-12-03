#!/usr/bin/env bash
set -euo pipefail

label=com.obsidian-brain.factory-digest
plist_dir="$HOME/Library/LaunchAgents"
log_dir="$HOME/Library/Logs/obsidian-brain"
launchctl=${LAUNCHCTL:-launchctl}
python_path=
allow_worktree=false
dry_run=false
uninstall=false

usage() {
    echo "Usage: ${0##*/} [--dry-run] [--uninstall] [--plist-dir DIR] [--python PATH] [--allow-worktree]"
}

while (($#)); do
    case "$1" in
        --allow-worktree) allow_worktree=true ;;
        --dry-run) dry_run=true ;;
        --uninstall) uninstall=true ;;
        --python|--plist-dir)
            if [[ -z ${2:-} ]]; then usage >&2; exit 2; fi
            case "$1" in
                --python) python_path=$2 ;;
                --plist-dir) plist_dir=$2 ;;
            esac
            shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done

unset CDPATH
root=$(cd "$(dirname "$0")/.." && pwd -P)
plist="$plist_dir/$label.plist"

git_directory() {
    local path
    path=$(git -C "$root" rev-parse "$1" 2>/dev/null) || return 1
    [[ $path == /* ]] || path="$root/$path"
    (cd "$path" && pwd -P)
}

if ! "$allow_worktree" && git_dir=$(git_directory --git-dir) &&
    common_dir=$(git_directory --git-common-dir) && [[ $git_dir != "$common_dir" ]]; then
    echo "ERROR: run from the main checkout, not a worktree ($root)" >&2
    exit 1
fi

if "$uninstall"; then
    if "$dry_run"; then
        echo "DRY RUN: would remove $plist and boot out $label"
        exit 0
    fi
    "$launchctl" bootout "gui/$(id -u)/$label" || true
    rm -f -- "$plist"
    echo "OK: removed $label"
    exit 0
fi

if [[ -z $python_path ]]; then
    python_path=$(command -v python3) || { echo "ERROR: python3 not found" >&2; exit 2; }
    [[ $python_path == /* ]] || python_path="$(pwd -P)/$python_path"
fi
if [[ $python_path != /* ]]; then
    echo "ERROR: --python must be an absolute path" >&2
    exit 2
fi
if [[ ! -f $python_path || ! -x $python_path ]]; then
    echo "ERROR: Python interpreter is not executable: $python_path" >&2
    exit 2
fi

xml_string() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

render_plist() {
    local log_path
    log_path=$(xml_string "$log_dir/factory-digest.log")
    printf '<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>%s</string>
    <key>ProgramArguments</key>
    <array><string>%s</string><string>%s</string><string>write</string></array>
    <key>StartCalendarInterval</key>
    <array>
        <dict><key>Hour</key><integer>7</integer><key>Minute</key><integer>10</integer></dict>
        <dict><key>Hour</key><integer>18</integer><key>Minute</key><integer>10</integer></dict>
    </array>
    <key>EnvironmentVariables</key>
    <dict><key>HOME</key><string>%s</string><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
    <key>ProcessType</key><string>Background</string>
    <key>StandardOutPath</key><string>%s</string>
    <key>StandardErrorPath</key><string>%s</string>
</dict>
</plist>
' "$label" "$(xml_string "$python_path")" "$(xml_string "$root/hooks/factory_digest.py")" \
        "$(xml_string "$HOME")" "$log_path" "$log_path"
}

if "$dry_run"; then
    render_plist
    exit 0
fi

mkdir -p -- "$plist_dir" "$log_dir"
temp_plist=$(mktemp "$plist_dir/.$label.XXXXXX")
trap 'rm -f -- "$temp_plist"' EXIT
render_plist > "$temp_plist"
mv -f -- "$temp_plist" "$plist"
trap - EXIT

domain="gui/$(id -u)"
"$launchctl" bootout "$domain/$label" || true
if ! "$launchctl" bootstrap "$domain" "$plist"; then
    echo "ERROR: launchctl bootstrap failed for $plist" >&2
    exit 1
fi
echo "OK: installed $plist"
