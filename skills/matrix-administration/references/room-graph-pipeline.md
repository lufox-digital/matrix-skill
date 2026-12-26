<!-- SPDX-License-Identifier: CC-BY-SA-4.0 -->
<!-- SPDX-FileCopyrightText: Lufox Digital GmbH -->

# Room graph pipeline

`synapse-graph.py` produces a Graphviz `.dot` file (and optionally an `.svg` via the system `dot` binary) showing every non-replaced room and its parent-space relationships. Edges go from a child room to its parent space; node colours and the gradient on space nodes encode the rating.

## Local one-shot

```bash
PY=$(env -u VIRTUAL_ENV -u CONDA_PREFIX uv python find --system --directory "${CLAUDE_SKILL_DIR}" ">=3.11") && env -u VIRTUAL_ENV -u CONDA_PREFIX uv run --python "$PY" "${CLAUDE_SKILL_DIR}/scripts/synapse-fetch-rooms.py"
PY=$(env -u VIRTUAL_ENV -u CONDA_PREFIX uv python find --system --directory "${CLAUDE_SKILL_DIR}" ">=3.11") && env -u VIRTUAL_ENV -u CONDA_PREFIX uv run --python "$PY" "${CLAUDE_SKILL_DIR}/scripts/synapse-graph.py" --space '!home:server'
xdg-open rooms.svg
```

`dot` must be installed (`apt install graphviz`, `brew install graphviz`, …). Pass `--no-svg` to emit only the `.dot` source.

## Periodic dashboard (Docker)

A common deployment is a static-file container that re-runs the snapshot+render at build time and serves the resulting SVG behind a reverse proxy. The Dockerfile below is a generic version of the upstream pipeline — drop in your own homeserver URL and reverse-proxy labels.

```dockerfile
# syntax=docker/dockerfile:1
# Builder: produce rooms.{en,de}.svg from a live snapshot
FROM python:3.13-slim AS builder
WORKDIR /app
RUN apt-get update \
 && apt-get install -y --no-install-recommends graphviz \
 && rm -rf /var/lib/apt/lists/*
# uv starts the scripts on Python 3.11 or later (here the image's 3.13)
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /bin/uv

COPY skills/matrix-administration/scripts ./scripts

# config.json holds no token, because a file that a build step writes stays in the build cache
RUN mkdir -p /root/.config/matrix && \
    cat <<EOF > /root/.config/matrix/config.json
{
  "homeserver": "${MATRIX_HOMESERVER:-https://matrix.example.com}"
}
EOF

# the admin token is a build secret that only this step can read
RUN --mount=type=secret,id=matrix_token,env=MATRIX_ADMIN_TOKEN,required=true \
    test -n "$MATRIX_ADMIN_TOKEN" && PY=$(env -u VIRTUAL_ENV -u CONDA_PREFIX uv python find --system --directory "/app" ">=3.11") && env -u VIRTUAL_ENV -u CONDA_PREFIX uv run --python "$PY" scripts/synapse-fetch-rooms.py
RUN PY=$(env -u VIRTUAL_ENV -u CONDA_PREFIX uv python find --system --directory "/app" ">=3.11") && export LANGUAGE=en && env -u VIRTUAL_ENV -u CONDA_PREFIX uv run --python "$PY" scripts/synapse-graph.py && mv rooms.svg rooms.en.svg
RUN PY=$(env -u VIRTUAL_ENV -u CONDA_PREFIX uv python find --system --directory "/app" ">=3.11") && export LANGUAGE=de && env -u VIRTUAL_ENV -u CONDA_PREFIX uv run --python "$PY" scripts/synapse-graph.py && mv rooms.svg rooms.de.svg

# Runtime: any tiny static-file server
FROM ghcr.io/thedevminertv/gostatic:1.5.2
CMD ["-cache","4h","-log-requests","-compress-level=2","-spa","-index","rooms.en.svg"]
COPY --from=builder /app/rooms.*.svg /static/
```

Build with:

```bash
# <secret store command> prints the admin token, for example `vault kv get -field=token <path>`
(MATRIX_ADMIN_TOKEN="$(<secret store command>)" && export MATRIX_ADMIN_TOKEN &&
  docker build --secret id=matrix_token,env=MATRIX_ADMIN_TOKEN -t matrix-graph .)
```

Never write the token itself into a command or into a file under `/tmp`: the command stays in the shell history or the session transcript, and other users can read the file.

For a scheduled rebuild (cron, a CI pipeline on a timer, a Kubernetes CronJob …), run the build command above with `--no-cache`, including the secret store command, and then restart the container. A build without the secret stops with `secret matrix_token: not found`. In a compose file, declare the secret with `environment: MATRIX_ADMIN_TOKEN` under `secrets` and list it under `build.secrets`. Never write the token into the crontab or the compose file.

## Reading the output

- **Green** node — all checks SUCCESS.
- **Orange** node — at least one WARNING, no FAIL.
- **Red** node — at least one FAIL.
- **Spaces** get a green→blue gradient when healthy, otherwise a flat orange/red.
- **Edges** are labelled `space child` and point from a room to the space that contains it.
- **Node tooltip** (visible in browsers / vector editors that honour SVG `title` attributes) lists every individual rating message.
- **Replaced** rooms (those that were upgraded and tombstoned) are dropped from the graph entirely.
