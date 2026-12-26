#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Lufox Digital GmbH
#
# An agent copies the commands of the skills. A command stays in the session
# transcript, so no documented command may hold a password or token, not even
# as a placeholder: the value comes from a secret store or from a prompt.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 2

fail=0
none() { # none <name> <pattern> <path>... — no line of the paths matches
    local name="$1" pattern="$2" hits rc
    shift 2
    hits="$(git grep -nE "$pattern" -- "$@")"
    rc=$?
    case "$rc" in
        0) fail=1; echo "FAIL $name:"; cut -c1-200 <<< "$hits" ;;
        1) echo "ok   $name" ;;
        *) fail=1; echo "FAIL $name: git grep did not run" ;;
    esac
}

none "a variable for a secret is filled by a command, never by a value" \
    'MATRIX_(PASSWORD|ADMIN_TOKEN|RECOVERY_KEY|RECOVERY_PASSPHRASE)=("[^$"]|"\$[^(]|'"'"'|[A-Za-z0-9])' \
    'skills/*.md' 'commands/*.md' README.md AGENTS.md
none "no command prints a token into a file" \
    '(echo|printf) .*(syt_|token|password).*>' 'skills/*.md' 'commands/*.md' README.md AGENTS.md
none "no example writes the admin token into a file" \
    '"admin_token": *"' 'skills/*.md'
none "no command prints the configuration file, which can hold a token" \
    '(cat|less|head|tail|jq \.) +[^ <>|]*matrix/config\.json( *2>/dev/null)? *(&&|;|$)' 'skills/*.md' 'commands/*.md' README.md AGENTS.md

exit "$fail"
