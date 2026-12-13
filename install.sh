#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
target=all
dry_run=false
while (($#)); do
    case "$1" in
        --target)
            if (($# < 2)); then printf '%s\n' 'Missing --target value' >&2; exit 2; fi
            target=$2; shift 2 ;;
        --dry-run) dry_run=true; shift ;;
        -h|--help)
            printf '%s\n' 'Usage: ./install.sh [--target claude|codex|omp|all] [--dry-run]'
            exit 0 ;;
        *) printf 'Unknown argument: %s\n' "$1" >&2; exit 2 ;;
    esac
done
case "$target" in
    claude|codex|omp) targets=("$target") ;;
    all) targets=(claude codex omp) ;;
    *) printf '%s\n' 'Target must be claude, codex, omp or all' >&2; exit 2 ;;
esac
# Preview every destination before writing anything. Do not print resolved home paths.
for assistant in "${targets[@]}"; do
    case "$assistant" in
        claude) relative='.claude/skills/oracle-lifeos' ;;
        codex) relative='.codex/skills/oracle-lifeos' ;;
        omp) relative='.omp/agent/skills/oracle-lifeos' ;;
    esac
    action=Install
    if [[ -e "$HOME/$relative" || -L "$HOME/$relative" ]]; then action=Overwrite; fi
    printf '%s: ~/%s/SKILL.md and bundled scripts, SQL and templates\n' "$action" "$relative"
done
printf '%s\n' 'Bundle includes handover_graph.py, memory_store.py, sql/03_memory_user.sql and pyproject.toml.'
printf '%s\n' 'Dependencies are not installed. From the installed bundle: python -m pip install ".[graph]" or ".[all]" (memory/all need Python 3.11+).'
if "$dry_run"; then printf '%s\n' 'Dry run: no files changed'; exit 0; fi
if [[ ! -t 0 ]]; then printf '%s\n' 'Interactive confirmation required; use --dry-run to preview' >&2; exit 2; fi
read -r -p 'Type install to approve these installations and overwrites: ' approval
[[ "$approval" == install ]] || { printf '%s\n' 'Cancelled'; exit 2; }
for assistant in "${targets[@]}"; do
    case "$assistant" in
        claude) destination="$HOME/.claude/skills/oracle-lifeos" ;;
        codex) destination="$HOME/.codex/skills/oracle-lifeos" ;;
        omp) destination="$HOME/.omp/agent/skills/oracle-lifeos" ;;
    esac
    # Refuse symlink destinations or parents rather than writing outside the preview.
    current="$destination"
    while [[ "$current" != "$HOME" && "$current" != / ]]; do
        [[ ! -L "$current" ]] || { printf '%s\n' 'Refusing a symlink installation path' >&2; exit 2; }
        current="$(dirname -- "$current")"
    done
    mkdir -p "$destination"
    [[ ! -L "$destination/SKILL.md" ]] || { printf '%s\n' 'Refusing a symlink skill file' >&2; exit 2; }
    cp "$root/oracle-lifeos/SKILL.md" "$destination/SKILL.md"
    [[ ! -L "$destination/pyproject.toml" ]] || { printf '%s\n' 'Refusing a symlink metadata file' >&2; exit 2; }
    cp "$root/pyproject.toml" "$destination/pyproject.toml"
    for directory in scripts sql templates; do
        mkdir -p "$destination/$directory"
        # Copy tracked starter source only, never caches, credentials or a vault.
        case "$directory" in
            scripts) pattern='*.py' ;;
            sql) pattern='*.sql' ;;
            templates) pattern='*.md' ;;
        esac
        for source in "$root/$directory"/$pattern; do
            [[ -f "$source" ]] || continue
            output="$destination/$directory/$(basename -- "$source")"
            [[ ! -L "$destination/$directory" && ! -L "$output" ]] || { printf '%s\n' 'Refusing a symlink output' >&2; exit 2; }
            cp "$source" "$output"
        done
    done
done
printf '%s\n' 'Installed. No database, container or vault was created.'
