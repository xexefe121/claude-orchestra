#!/usr/bin/env bash
# Install only the Codex-led skill. Keep backups outside skill discovery.
set -euo pipefail
case "${1:-}" in
    ''|--uninstall) ;;
    *) echo "Usage: bash install-codex.sh [--uninstall]" >&2; exit 1 ;;
esac
if (( $# > 1 )); then echo "Unexpected arguments" >&2; exit 1; fi
root="${CODEX_HOME:-$HOME/.codex}"
src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/codex/skills/orchestra"
dest="$root/skills/orchestra"
link="$HOME/.agents/skills/orchestra"
if [[ "${1:-}" != --uninstall && ( -e "$link" || -L "$link" ) ]]; then
    if [[ ! -L "$link" || "$(readlink "$link")" != "$dest" ]]; then
        echo "Existing skill at $link left untouched. Resolve this name conflict first." >&2
        exit 1
    fi
fi
backup=''
stage=''
cleanup() {
    if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
    if [[ -n "$backup" && ! -e "$dest" && ! -L "$dest" && "${1:-}" != --uninstall ]]; then
        mv -- "$backup" "$dest"
    fi
}
trap 'cleanup "${1:-}"' EXIT
if [[ "${1:-}" != --uninstall ]]; then
    for file in SKILL.md agents/openai.yaml references/desktop.md scripts/{desktop-state,neon-run}.py; do
        [[ -f "$src/$file" ]] || { echo "Missing $file" >&2; exit 1; }
    done
    mkdir -p -- "$root/skills" "$HOME/.agents/skills"
    stage="$(mktemp -d "$root/.orchestra-install.XXXXXXXX")"
    cp -R -- "$src" "$stage/orchestra"
fi
if [[ -e "$dest" || -L "$dest" ]]; then
    mkdir -p -- "$root/backups"
    backup="$(mktemp -d "$root/backups/orchestra.XXXXXXXX")/orchestra"
    mv -- "$dest" "$backup"
    printf 'Backup saved to %s\n' "$backup"
fi
if [[ "${1:-}" != --uninstall ]]; then
    mv -- "$stage/orchestra" "$dest"
    if [[ ! -L "$link" ]]; then ln -s -- "$dest" "$link"; fi
    printf 'Installed %s\nSelect Orchestra in Codex Desktop or use $orchestra in Codex CLI.\n' "$dest"
elif [[ -L "$link" && "$(readlink "$link")" == "$dest" ]]; then
    unlink "$link"
fi
