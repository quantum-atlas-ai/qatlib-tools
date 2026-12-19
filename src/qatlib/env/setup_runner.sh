#!/usr/bin/env bash
# Provision isolated Linux runner lanes from QATLIB_LANES; register each runner instance separately.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  setup_runner.sh [init]
  setup_runner.sh known-hosts <RUNNER_HOME> [RUNNER_USER]
  setup_runner.sh register <lane> <instance> --url <URL>
      [--token TOKEN] [--labels LABELS] [--forge auto|github|gitea]
      [--jobs N] [--lean-threads N] [--memory-budget SIZE] [--heavy-jobs N]
      [--module-timeout SECONDS] [--stage-timeout SECONDS]
      [--cpu-quota PERCENT] [--memory-high SIZE] [--memory-max SIZE]

init uses QATLIB_HOST_MEMORY_HIGH (90%), QATLIB_HOST_MEMORY_MAX (95%) and
QATLIB_HOST_CPU_QUOTA (infinity) for the shared qatlas-ci.slice.
EOF
}

command=${1:-init}
case "$command" in init|known-hosts|register|--help|-h) ;; *) usage >&2; exit 1;; esac
if [ "$command" = "--help" ] || [ "$command" = "-h" ]; then usage; exit 0; fi

if [ "$command" != known-hosts ] && [ "$(id -u)" -ne 0 ]; then
  echo 'Run this script as root.' >&2
  exit 1
fi

# Copy explicitly set legacy inputs only when the canonical name is unset.
for setting in CI_ROOT SYSTEMD_DIR GITHUB_PROXY GITHUB_RUNNER_VERSION ACT_RUNNER_VERSION \
    CPU_WEIGHT CPU_QUOTA NICE IO_CLASS IO_PRIORITY RUNNER_MEM_HIGH RUNNER_MEM_MAX TASKS_MAX \
    LANES HOST_CPU_QUOTA HOST_MEMORY_HIGH HOST_MEMORY_MAX GITHUB_MIRROR DEFAULT_TOOLCHAIN NODE_VERSION
do
  current="QATLIB_${setting}"
  previous="QATLAS_${setting}"
  if [[ ! -v $current && -v $previous ]]; then
    printf -v "$current" '%s' "${!previous}"
  fi
done

base=${QATLIB_CI_ROOT:-/data/qatlas-ci}
systemd_dir=${QATLIB_SYSTEMD_DIR:-/etc/systemd/system}
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

valid_lane() { case "$1" in pub|dev|secondary) return 0;; *) return 1;; esac; }
valid_instance() { [[ "$1" =~ ^[A-Za-z0-9._-]+$ ]]; }

# Fixed keys from https://api.github.com/meta. Runtime setup never trusts an
# unauthenticated ssh-keyscan result for host identity.
GITHUB_ED25519_KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'
GITHUB_ECDSA_KEY='ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg='
GITHUB_RSA_KEY='ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk='

known_hosts_has_key() {
  local known_hosts=$1 host=$2 key=$3
  ssh-keygen -F "$host" -f "$known_hosts" 2>/dev/null | grep -F -- " $key" >/dev/null 2>&1
}

configure_github_known_hosts() {
  local account=$1 root=$2
  local ssh_dir="$root/.ssh" known_hosts="$root/.ssh/known_hosts"
  local group host key
  group=$(id -gn "$account")
  install -d -m 0700 -o "$account" -g "$group" "$ssh_dir"
  if [ ! -e "$known_hosts" ]; then
    : > "$known_hosts"
  fi
  chown "$account:$group" "$known_hosts"
  chmod 0600 "$known_hosts"
  for host in github.com '[ssh.github.com]:443'; do
    for key in "$GITHUB_ED25519_KEY" "$GITHUB_ECDSA_KEY" "$GITHUB_RSA_KEY"; do
      if ! known_hosts_has_key "$known_hosts" "$host" "$key"; then
        printf '%s %s\n' "$host" "$key" >> "$known_hosts"
      fi
    done
  done
  chown "$account:$group" "$known_hosts"
  chmod 0600 "$known_hosts"
}

host_packages=(build-essential ca-certificates curl git python3 python3-venv systemd tar zstd)
host_commands=(cc curl git install python3 runuser systemctl tar useradd zstd)

ensure_host_prerequisites() {
  local missing_packages=() package tool_name
  command -v apt-get >/dev/null 2>&1 || {
    echo 'Ubuntu/Debian host prerequisite check requires apt-get.' >&2
    return 1
  }
  command -v dpkg-query >/dev/null 2>&1 || {
    echo 'Ubuntu/Debian host prerequisite check requires dpkg-query.' >&2
    return 1
  }
  for package in "${host_packages[@]}"; do
    if [ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" != installed ]; then
      missing_packages+=("$package")
    fi
  done
  if [ "${#missing_packages[@]}" -gt 0 ]; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing_packages[@]}"
  fi
  for tool_name in "${host_commands[@]}"; do
    command -v "$tool_name" >/dev/null 2>&1 || {
      echo "Host prerequisite is unavailable after installation: $tool_name" >&2
      return 1
    }
  done
  if ! printf '%s\n' '#include <stdio.h>' '#include <stdlib.h>' '#include <stdint.h>' |
    cc -x c -fsyntax-only - >/dev/null 2>&1; then
    echo 'Host C standard headers are unavailable; install build-essential (required by Lake buildO).' >&2
    return 1
  fi
}

register_github() {
  local lane=$1 instance=$2 url=$3 token=$4 labels=$5
  local account="qatlas-ci-$lane" root="$base/$lane"
  local github_proxy=${QATLIB_GITHUB_PROXY:-}
  if [ -z "$github_proxy" ] && [ -f "$root/.gitconfig" ]; then
    github_proxy=$(runuser -u "$account" -- env HOME="$root" git config --global --get http.https://github.com.proxy 2>/dev/null || true)
  fi
  if [ -z "$token" ]; then
    [[ "$url" =~ github\.com/([^/]+)/([^/]+) ]] || { echo 'Cannot derive GitHub owner/repo from --url; pass --token.' >&2; exit 1; }
    local owner=${BASH_REMATCH[1]} repo=${BASH_REMATCH[2]}; repo=${repo%%/*}; repo=${repo%.git}
    local api_cmd="gh api -X POST repos/${owner}/${repo}/actions/runners/registration-token --jq .token"
    if command -v gh >/dev/null 2>&1; then
      if [ -n "${SUDO_USER:-}" ]; then
        token=$(runuser -u "$SUDO_USER" -- gh api -X POST "repos/${owner}/${repo}/actions/runners/registration-token" --jq .token 2>/dev/null) || true
      fi
      if [ -z "$token" ]; then token=$(gh api -X POST "repos/${owner}/${repo}/actions/runners/registration-token" --jq .token 2>/dev/null) || true; fi
    fi
    if [ -z "$token" ]; then
      echo "GitHub registration token unavailable. Authenticate gh or pass --token." >&2
      echo "Exact command: $api_cmd" >&2
      echo "Then rerun with --token <REGISTRATION_TOKEN>." >&2
      exit 1
    fi
  fi
  local version=${QATLIB_GITHUB_RUNNER_VERSION:-2.329.0}
  local runner_dir="$root/runners/$instance" archive="$root/tmp/actions-runner-linux-x64-${version}.tar.gz"
  install -d -m 0700 -o "$account" -g "$account" "$runner_dir"
  if [ ! -x "$runner_dir/config.sh" ]; then
    local download_url="https://github.com/actions/runner/releases/download/v${version}/actions-runner-linux-x64-${version}.tar.gz"
    if [ -n "$github_proxy" ]; then HTTPS_PROXY="$github_proxy" curl --fail --location "$download_url" -o "$archive"; else curl --fail --location "$download_url" -o "$archive"; fi
    tar -xzf "$archive" -C "$runner_dir"
    chown -R "$account:$account" "$runner_dir"
  fi
  runuser -u "$account" -- env RUNNER_URL="$url" RUNNER_TOKEN="$token" RUNNER_NAME="qatlas-${lane}-${instance}" RUNNER_LABELS="${labels:-self-hosted,linux,x64}" RUNNER_DIR="$runner_dir" bash -c 'cd "$RUNNER_DIR" && ./config.sh --unattended --url "$RUNNER_URL" --token "$RUNNER_TOKEN" --name "$RUNNER_NAME" --labels "$RUNNER_LABELS" --work _work --replace'
  printf '#!/usr/bin/env bash\nexec "$(dirname "$0")/run.sh" "$@"\n' > "$runner_dir/run"
  chmod 0755 "$runner_dir/run"
  systemctl daemon-reload
  systemctl enable --now "qatlas-${lane}-runner@${instance}.service"
}

register_gitea() {
  local lane=$1 instance=$2 url=$3 token=$4 labels=$5
  local account="qatlas-ci-$lane" root="$base/$lane"
  if [ -z "$token" ]; then
    echo 'Gitea requires --token. Get it from the Gitea Actions/Runners settings or gt, then pass --token <TOKEN>.' >&2
    exit 1
  fi
  local version=${QATLIB_ACT_RUNNER_VERSION:-0.2.11}
  local runner_dir="$root/runners/$instance" binary="$root/runners/$instance/act_runner"
  install -d -m 0700 -o "$account" -g "$account" "$runner_dir"
  if [ ! -x "$binary" ]; then
    local download_url="https://gitea.com/gitea/act_runner/releases/download/v${version}/act_runner-${version}-linux-amd64"
    curl --fail --location "$download_url" -o "$binary"
    chmod 0755 "$binary"
    chown "$account:$account" "$binary"
  fi
  local raw_labels="${labels:-ubuntu-latest:host,self-hosted:host}"
  local normalized_labels="" item
  IFS=',' read -ra _gitea_label_items <<< "$raw_labels"
  for item in "${_gitea_label_items[@]}"; do
    item="${item#"${item%%[![:space:]]*}"}"
    item="${item%"${item##*[![:space:]]}"}"
    [ -z "$item" ] && continue
    [[ "$item" == *:* ]] || item="${item}:host"
    normalized_labels="${normalized_labels:+${normalized_labels},}${item}"
  done
  runuser -u "$account" -- env RUNNER_URL="$url" RUNNER_TOKEN="$token" RUNNER_NAME="qatlas-${lane}-${instance}" RUNNER_LABELS="$normalized_labels" RUNNER_DIR="$runner_dir" bash -c 'cd "$RUNNER_DIR" && ./act_runner register --no-interactive --instance "$RUNNER_URL" --token "$RUNNER_TOKEN" --name "$RUNNER_NAME" --labels "$RUNNER_LABELS"'
  printf '#!/usr/bin/env bash\ncd "$(dirname "$0")"\nexec ./act_runner daemon "$@"\n' > "$runner_dir/run"
  chmod 0755 "$runner_dir/run"
  systemctl daemon-reload
  systemctl enable --now "qatlas-${lane}-runner@${instance}.service"
}

register() {
  local lane=${1:-} instance=${2:-} url='' token='' labels='' forge=auto option value
  local resource_args=()
  valid_lane "$lane" || { echo "Invalid lane: $lane" >&2; exit 1; }
  valid_instance "$instance" || { echo "Invalid instance: $instance" >&2; exit 1; }
  shift 2
  while [ "$#" -gt 0 ]; do
    option=$1; shift
    case "$option" in
      --url|--token|--labels|--forge)
        [ "$#" -gt 0 ] || { echo "$option needs a value" >&2; exit 1; }
        value=$1; shift
        case "$option" in --url) url=$value;; --token) token=$value;; --labels) labels=$value;; --forge) forge=$value;; esac
        ;;
      --jobs|--lean-threads|--memory-budget|--heavy-jobs|--module-timeout|--stage-timeout|--cpu-quota|--memory-high|--memory-max)
        [ "$#" -gt 0 ] || { echo "$option needs a value" >&2; exit 1; }
        resource_args+=("$option" "$1"); shift
        ;;
      --help|-h) usage; exit 0;;
      *) echo "Unknown register option: $option" >&2; exit 1;;
    esac
  done
  [ -n "$url" ] || { echo 'register requires --url' >&2; exit 1; }
  case "$forge" in
    auto) [[ "$url" == *github.com* ]] && forge=github || forge=gitea;;
    github|gitea) ;;
    *) echo 'Forge must be auto, github, or gitea.' >&2; exit 1;;
  esac
  [ -d "$base/$lane/runners" ] || { echo "Lane $lane is not provisioned; run setup_runner.sh init first." >&2; exit 1; }
  ensure_host_prerequisites
  configure_github_known_hosts "qatlas-ci-$lane" "$base/$lane"
  PYTHONPATH="$script_dir/../..${PYTHONPATH:+:$PYTHONPATH}" python3 -B -m qatlib.env.runner_config \
    --base "$base" --systemd-dir "$systemd_dir" --lane "$lane" --instance "$instance" "${resource_args[@]}"
  chown "qatlas-ci-$lane:qatlas-ci-$lane" "$base/$lane/runners/$instance/.env" "$base/$lane/runners/$instance/resources.toml"
  if [ "$forge" = github ]; then register_github "$lane" "$instance" "$url" "$token" "$labels"; else register_gitea "$lane" "$instance" "$url" "$token" "$labels"; fi
}

if [ "$command" = known-hosts ]; then
  known_hosts_root=${2:-}
  known_hosts_account=${3:-$(id -un)}
  [ -n "$known_hosts_root" ] || { echo 'known-hosts requires <RUNNER_HOME>.' >&2; exit 1; }
  configure_github_known_hosts "$known_hosts_account" "$known_hosts_root"
  exit 0
fi

if [ "$command" = "register" ]; then
  shift
  register "$@"
  exit 0
fi
ensure_host_prerequisites

base=${QATLIB_CI_ROOT:-/data/qatlas-ci}
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# Soft defaults keep several lanes responsive on one host; every budget is tunable.
cpu_weight=${QATLIB_CPU_WEIGHT:-200}
cpu_quota=${QATLIB_CPU_QUOTA:-infinity}
nice_level=${QATLIB_NICE:-10}
io_class=${QATLIB_IO_CLASS:-best-effort}
io_priority=${QATLIB_IO_PRIORITY:-7}
mem_high=${QATLIB_RUNNER_MEM_HIGH:-infinity}
mem_max=${QATLIB_RUNNER_MEM_MAX:-infinity}
tasks_max=${QATLIB_TASKS_MAX:-512}
install -d -m 0755 "$base" "$systemd_dir"

unit_resource_directives() {
  PYTHONPATH="$script_dir/../..${PYTHONPATH:+:$PYTHONPATH}" python3 -B -m qatlib.env.runner_config \
    --unit-resource-directives --cpu-quota "$1" --memory-high "$2" --memory-max "$3"
}

lane_list() {
  local raw=${QATLIB_LANES:-"pub dev secondary"} lane
  raw=${raw//,/ }
  for lane in $raw; do
    case "$lane" in pub|dev|secondary) printf '%s\n' "$lane";; *) echo "Invalid lane: $lane" >&2; exit 1;; esac
  done
}

if [ "$command" = "init" ]; then
host_resources=$(unit_resource_directives "${QATLIB_HOST_CPU_QUOTA:-infinity}" \
  "${QATLIB_HOST_MEMORY_HIGH:-90%}" "${QATLIB_HOST_MEMORY_MAX:-95%}")
lane_resources=$(unit_resource_directives "$cpu_quota" "$mem_high" "$mem_max")
cat > "$systemd_dir/qatlas-ci.slice" <<EOF
[Unit]
Description=Shared QAtlas CI host resource budget

[Slice]
CPUAccounting=true
MemoryAccounting=true
$host_resources
EOF
while read -r lane; do
  account="qatlas-ci-$lane"
  root="$base/$lane"
  if ! id "$account" >/dev/null 2>&1; then
    useradd --system --user-group --create-home --home-dir "$root" --shell /bin/bash "$account"
  fi
  install -d -m 0700 -o "$account" -g "$account" "$root"
  configure_github_known_hosts "$account" "$root"
  for directory in elan venv node lake-cache xdg-cache pkg-mirror runners tmp bin; do
    install -d -m 0700 -o "$account" -g "$account" "$root/$directory"
  done
  if [ ! -x "$root/venv/bin/pip" ]; then
    runuser -u "$account" -- python3 -m venv --clear "$root/venv"
  fi
  runuser -u "$account" -- "$root/venv/bin/python3" -m pip install --quiet 'jsonschema>=4.18,<5' hatchling
  # Complete pkg-mirror clones still accept Lake's --filter=tree:0 fetches;
  # the materialized package trees themselves must never be shallow or partial.
  runuser -u "$account" -- env HOME="$root" git config --global uploadpack.allowFilter true
  if [ -n "${QATLIB_GITHUB_PROXY:-}" ]; then
    runuser -u "$account" -- env HOME="$root" git config --global http.https://github.com.proxy "$QATLIB_GITHUB_PROXY"
    runuser -u "$account" -- env HOME="$root" git config --global http.https://raw.githubusercontent.com.proxy "$QATLIB_GITHUB_PROXY"
    if command -v nc >/dev/null 2>&1 && { [ "$lane" = pub ] || [ "$lane" = dev ]; }; then
      install -d -m 0700 -o "$account" -g "$account" "$root/.ssh"
      proxy=${QATLIB_GITHUB_PROXY#http://}; proxy=${proxy#https://}; proxy=${proxy%/}
      cat > "$root/.ssh/config" <<EOF
Host github.com
  HostName ssh.github.com
  Port 443
  User git
  ProxyCommand nc -X connect -x ${proxy} %h %p
EOF
      chown "$account:$account" "$root/.ssh/config"
      chmod 0600 "$root/.ssh/config"
    fi
  fi
  if [ -n "${QATLIB_GITHUB_MIRROR:-}" ]; then
    runuser -u "$account" -- env HOME="$root" git config --global "url.${QATLIB_GITHUB_MIRROR}.insteadOf" "https://github.com/"
  fi
  # Copy the single distribution first: the runner account may not be able to
  # traverse the maintainer's home. Maintenance uses the installed package CLI.
  package_source=$(mktemp -d "$root/tmp/qatlas-python-install.XXXXXX")
  install -d -m 0700 -o "$account" -g "$account" "$package_source"
  checkout=$(cd "$script_dir/../../.." && pwd)
  for file in pyproject.toml PYPI.md README.md README.en.md GLOSSARY.md GLOSSARY.en.md LICENSE NOTICE; do
    install -m 0600 -o "$account" -g "$account" "$checkout/$file" "$package_source/$file"
  done
  while IFS= read -r -d '' file; do
    relative=${file#"$checkout/"}
    install -d -m 0700 -o "$account" -g "$account" "$package_source/${relative%/*}"
    install -m 0600 -o "$account" -g "$account" "$file" "$package_source/$relative"
  done < <(find "$checkout/src" "$checkout/docs" "$checkout/skills" -type f \
              ! -name '*.pyc' ! -path '*/__pycache__/*' -print0)
  runuser -u "$account" -- "$root/venv/bin/python3" -m pip install --quiet \
    --no-deps --no-build-isolation "$package_source"
  if [ ! -x "$root/elan/bin/elan" ]; then
    installer="$root/tmp/elan-init.sh"
    github_proxy=${QATLIB_GITHUB_PROXY:-}
    if [ -z "$github_proxy" ] && [ -f "$root/.gitconfig" ]; then
      github_proxy=$(runuser -u "$account" -- env HOME="$root" git config --global --get http.https://raw.githubusercontent.com.proxy 2>/dev/null || true)
    fi
    if [ -n "$github_proxy" ]; then
      HTTPS_PROXY="$github_proxy" curl --fail --location --proto '=https' --tlsv1.2 \
        https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o "$installer"
    else
      curl --fail --location --proto '=https' --tlsv1.2 \
        https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o "$installer"
    fi
    chown "$account:$account" "$installer"
    runuser -u "$account" -- env ELAN_HOME="$root/elan" sh "$installer" -y --default-toolchain none --no-modify-path
  fi
  default_toolchain=${QATLIB_DEFAULT_TOOLCHAIN:-leanprover/lean4:v4.35.0}
  runuser -u "$account" -- env ELAN_HOME="$root/elan" "$root/elan/bin/elan" toolchain install "$default_toolchain"
  if ! PATH="$root/node/bin:/usr/local/bin:/usr/bin:/bin" command -v node >/dev/null 2>&1; then
    node_version=${QATLIB_NODE_VERSION:-22.14.0}
    node_arch=$(uname -m)
    case "$node_arch" in x86_64) node_arch=x64;; aarch64|arm64) node_arch=arm64;; esac
    node_archive="$root/tmp/node-v${node_version}-linux-${node_arch}.tar.xz"
    curl --fail --location --proto '=https' --tlsv1.2 \
      "https://nodejs.org/dist/v${node_version}/node-v${node_version}-linux-${node_arch}.tar.xz" -o "$node_archive"
    tar -xJf "$node_archive" --strip-components=1 -C "$root/node"
    chown -R "$account:$account" "$root/node"
  fi
  cat > "$root/runners/.env" <<EOF
HOME=$root
USER=$account
LOGNAME=$account
ELAN_HOME=$root/elan
LAKE_CACHE_DIR=$root/lake-cache
MATHLIB_CACHE_DIR=$root/xdg-cache/mathlib
XDG_CACHE_HOME=$root/xdg-cache
QATLIB_PKG_MIRROR=$root/pkg-mirror
TMPDIR=$root/tmp
TMP=$root/tmp
TEMP=$root/tmp
RUNNER_MANUALLY_TRAP_SIG=1
PATH=$root/venv/bin:$root/elan/bin:$root/node/bin:/usr/local/bin:/usr/bin:/bin
EOF
  chown "$account:$account" "$root/runners/.env"
  chmod 0600 "$root/runners/.env"
  cat > "$systemd_dir/qatlas-${lane}-runner@.service" <<EOF
[Unit]
Description=QAtlas ${lane} CI runner (%i)
After=network-online.target
Wants=network-online.target

[Service]
User=${account}
Group=${account}
WorkingDirectory=${root}/runners/%i
EnvironmentFile=${root}/runners/%i/.env
ExecStart=${root}/runners/%i/run
Slice=qatlas-ci.slice
CPUAccounting=true
CPUWeight=${cpu_weight}
$lane_resources
Nice=${nice_level}
IOSchedulingClass=${io_class}
IOSchedulingPriority=${io_priority}
TasksMax=${tasks_max}
Restart=always
RestartSec=10
KillSignal=SIGINT
TimeoutStopSec=30s
KillMode=control-group

[Install]
WantedBy=multi-user.target
EOF
done < <(lane_list)

systemctl daemon-reload
while read -r lane; do
  account="qatlas-ci-$lane"
  root="$base/$lane"
  cat > "$systemd_dir/qatlas-${lane}-maint.service" <<EOF
[Unit]
Description=QAtlas ${lane} package mirror maintenance
After=network-online.target

[Service]
Type=oneshot
User=qatlas-ci-${lane}
Group=qatlas-ci-${lane}
EnvironmentFile=${base}/${lane}/runners/.env
ExecStart=${base}/${lane}/venv/bin/python3 -B -m qatlib.env.workspace maintain-mirror --gc-cache
Slice=qatlas-ci.slice
CPUAccounting=true
CPUWeight=${cpu_weight}
$lane_resources
Nice=${nice_level}
IOSchedulingClass=${io_class}
IOSchedulingPriority=${io_priority}
TasksMax=${tasks_max}
EOF
  cat > "$systemd_dir/qatlas-${lane}-maint.timer" <<EOF
[Unit]
Description=Daily QAtlas ${lane} maintenance

[Timer]
OnCalendar=daily
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
EOF
  systemctl enable --now "qatlas-${lane}-maint.timer"
  runuser -u "$account" -- env HOME="$root" ELAN_HOME="$root/elan" QATLIB_DEFAULT_TOOLCHAIN="${QATLIB_DEFAULT_TOOLCHAIN:-leanprover/lean4:v4.35.0}" \
    "$root/venv/bin/python3" -B -m qatlib.env.workspace maintain-mirror --mirror "$root/pkg-mirror" ||
    echo "Warning: initial toolchain prewarm failed for lane $lane" >&2
done < <(lane_list)
echo "Lanes provisioned under $base. Register with: $0 register <lane> <instance> --url <URL>"
exit 0
fi
