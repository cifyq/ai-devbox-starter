# Running without Docker Compose

Run these Bash commands from the repository root with Docker and BuildKit.
Choose a container name and a home volume for each installation. The defaults
below reuse the original standalone home. The credentials file is optional.

The helper uses `DEVBOX_HOSTNAME` from the shell or `.env` when set to a
nonempty value. Otherwise it uses the project name, which defaults to the
normalized checkout directory name. If your usual Compose launch selects a
project name with `-p` or resolves a hostname through a `.env` expression,
export the resolved hostname as `DEVBOX_HOSTNAME` before running the commands.
For a checkout with a legacy `.devbox/identity.yaml`, the helper saves the old
hostname in `.env` before the build or launch if `.env` has no
`DEVBOX_HOSTNAME` entry.

```bash
devbox_name=ai-devbox
home_volume=ai_devbox_home

(
  set -e
  devbox_hostname=$(./scripts/init-devbox.sh)
  credentials_args=()
  if [[ -f .devbox/credentials.env ]]; then
    credentials_args=(--env-file .devbox/credentials.env)
  fi

  DOCKER_BUILDKIT=1 docker build -t "$devbox_name:local" .
  docker volume create "$home_volume"

  docker run -dit \
    --name "$devbox_name" \
    --hostname "$devbox_hostname" \
    --privileged \
    --security-opt apparmor=unconfined \
    --security-opt seccomp=unconfined \
    "${credentials_args[@]}" \
    --tmpfs /run/devbox:mode=1777 \
    -p 127.0.0.1:3000:3000 \
    -p 127.0.0.1:3001:3001 \
    -p 127.0.0.1:5173:5173 \
    -v "${PWD}/workspace:/workspace" \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$home_volume:/root" \
    "$devbox_name:local"
  docker exec "$devbox_name" timeout 120 sh -c '
    marker=/run/devbox/ready
    until test -d "$marker" && test ! -L "$marker" && /usr/bin/test -O "$marker"; do sleep 1; done'
)
```

The image contains the tools at startup. Use
`DOCKER_BUILDKIT=1 docker build --pull --no-cache -t "$devbox_name:local" .` to
refresh them, then recreate the container with the same hostname, workspace
and home volume. For credentials from an older installation, follow the
authentication migration steps in the [README](README.md#authentication).

The Docker socket grants the container control over the host Docker daemon. Remove that mount if it is not needed.
