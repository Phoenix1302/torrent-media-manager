#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")"
name=torrent-media-manager
base=${TMM_HOME:-/opt/$name}
backups=${TMM_BACKUPS:-/opt/backups/$name}
scope=()
target=multi-user.target
units=/etc/containers/systemd
if (( EUID != 0 )); then
  scope=(--user)
  target=default.target
  units=${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd
  backups=${TMM_BACKUPS:-$HOME/.local/state/$name/backups}
fi
unit=${TMM_UNITS:-$units}/$name.container
template=systemd/$name.container
version=$(awk -F'"' '/^APP_VERSION = / {print $2}' app/config.py)
image="localhost/${name}_${name}:v${version}"
command=${1:-install}

die() { echo "$*" >&2; exit 1; }
ctl() { systemctl "${scope[@]}" "$@"; }

check() {
  [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die 'Invalid APP_VERSION'
  grep -Fxq "Image=$image" "$template" || die 'Quadlet version mismatch'
  grep -Fq "image: $image" podman-compose.yml || die 'Compose version mismatch'
  bash -n deploy.sh
  echo "Version $version: OK"
}

ready() {
  case "$1" in
    1.0.*|1.1.*|1.2.0|1.2.1) return 0 ;;
  esac
  local response
  response=$(curl -fsS --max-time 10 http://127.0.0.1:8000/api/health/ready) || return 1
  python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("status")!="ok")' <<< "$response"
}

verify() {
  local expected=$1
  for attempt in {1..20}; do
    if ctl is-active --quiet "$name" && curl -fsS --max-time 3 http://127.0.0.1:8000/api/health |
      python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(d.get("status")!="ok" or d.get("version")!=sys.argv[1])' "$expected" && ready "$expected"; then
      echo "Running $expected"
      return 0
    fi
    sleep 1
  done
  journalctl "${scope[@]}" -u "$name" -n 25 --no-pager >&2 || true
  return 1
}

snapshot() {
  local dest=$1
  mkdir -m 700 "$dest"
  cp -a "$base/.env" "$base/data" "$dest/"
  if [[ -f $unit ]]; then
    cp -a "$unit" "$dest/unit"
    # Preserve the actual previous image even when rebuilding an existing tag.
    local old
    old=$(sed -n 's/^Image=//p' "$unit")
    podman tag "$old" "localhost/$name:backup-${dest##*/}"
    echo "$old" > "$dest/image"
    echo "${old##*:v}" > "$dest/version"
  fi
  touch "$dest/complete"
  echo "Backup: $dest"
}

restore() {
  local src=$1 recovery
  [[ -f $src/complete && -f $src/unit && -f $src/image && -f $src/version && -d $src/data && -f $src/.env ]] || die 'Incomplete backup'
  podman image exists "localhost/$name:backup-${src##*/}" || die 'Backup image missing'
  ctl stop "$name"
  recovery=$(mktemp -d "$base/.before-rollback.XXXXXXXX")
  echo "Pre-rollback data: $recovery"
  cp -a "$src/data" "$src/.env" "$recovery/"
  mv "$base/data" "$recovery/replaced-data"
  mv "$base/.env" "$recovery/replaced-env"
  mv "$recovery/data" "$recovery/.env" "$base/"
  cp -a "$src/unit" "$unit"
  podman tag "localhost/$name:backup-${src##*/}" "$(cat "$src/image")"
  ctl daemon-reload
  ctl start "$name"
  verify "$(cat "$src/version")"
}

setting() {
  local value
  value=$(awk -F= -v key="$1" '$1==key {v=$2} END {print v}' "$base/.env" | tr -d '\r" ')
  value=${value:-$2}
  [[ $value =~ ^[0-9]+$ ]] || die "Invalid $1"
  echo "$value"
}

case "$command" in
  check) check; exit ;;
  logs) exec journalctl "${scope[@]}" -u "$name" -f ;;
  status|stop|restart) ctl "$command" "$name"; exit ;;
  backup|rollback|install|update) ;;
  *) die 'Usage: bash deploy.sh install|update|backup|rollback [backup-directory]|check|status|restart|stop|logs' ;;
esac

mkdir -p "$base" "$backups"
exec 9>"$base/.deploy.lock"
flock -n 9 || die 'Deployment already running'
if [[ $command == install || $command == rollback ]]; then
  command -v findmnt >/dev/null || die 'findmnt missing'
  for dir in /mnt/dlc_data/torrents /mnt/main_data/Media; do
    [[ -d $dir && -r $dir && -x $dir ]] || die "Storage unavailable: $dir"
    mount=$(findmnt -rn -T "$dir" -o TARGET) || die "Cannot check mount: $dir"
    [[ $mount == "$dir" || $mount == "${dir%/*}" ]] || die "Storage not mounted: $dir"
    stat -f "$dir" >/dev/null || die "Storage offline: $dir"
  done
fi
if [[ $command == rollback ]]; then
  restore "${2:-$(cat "$backups/latest")}"
  exit
fi

if [[ $command == update ]]; then
  umask 022
  git diff --quiet HEAD -- || die 'Local tracked changes: inspect git diff HEAD first'
  [[ $(git branch --show-current) == main ]] || die 'Switch to main before update'
  git fetch origin main
  git merge-base --is-ancestor HEAD FETCH_HEAD || die 'Unexpected local commits'
  git merge --ff-only FETCH_HEAD
  [[ $(git rev-parse HEAD) == "$(git rev-parse FETCH_HEAD)" ]] || die 'Unexpected local commits'
  exec 9>&-
  exec bash ./deploy.sh install
fi

if [[ $command == install ]]; then
  check
  for tool in podman python3 curl systemctl; do command -v "$tool" >/dev/null || die "$tool missing"; done
  if [[ ! -f $base/.env ]]; then
    [[ -f .env ]] || die "Create $base/.env from .env.example and configure qBittorrent first"
    cp .env "$base/.env"
  fi
  uid=$(setting PUID "$(setting TARGET_UID 1000)")
  gid=$(setting PGID "$(setting TARGET_GID 1000)")
  group=$(setting SUPPLEMENTARY_GIDS "$(setting QBIT_GID 1003)")
  if (( EUID != 0 )); then
    [[ $uid == "$(id -u)" && $gid == "$(id -g)" ]] || die 'Set PUID/PGID to rootless account IDs'
    group=keep-groups
  fi
  mkdir -p "$(dirname "$unit")" "$base/data"
  candidate="localhost/$name:candidate-$$"
  podman build -t "$candidate" -f Containerfile .
  podman run --rm --network none "$candidate" python -c 'import main,sys; assert main.app.version==sys.argv[1]' "$version"
fi

active=0
if ctl is-active --quiet "$name"; then
  active=1
  ctl stop "$name"
fi
trap 'if (( active )); then ctl start "$name"; fi' EXIT
backup="$backups/$(date +%Y%m%d-%H%M%S)-$$"
snapshot "$backup"
if [[ -f $backup/unit ]]; then echo "$backup" > "$backups/latest"; fi
if [[ $command == backup ]]; then exit; fi

if (( EUID == 0 )); then
  chown "$uid:$gid" "$base/data"
  chmod 770 "$base/data"
fi
podman tag "$candidate" "$image" "localhost/$name:v$version"
sed -e "s|^Image=.*|Image=$image|" -e "s|^WantedBy=.*|WantedBy=$target|" \
    -e "s|/opt/$name|$base|g" -e "s|^User=.*|User=$uid:$gid|" \
    -e "s|^GroupAdd=.*|GroupAdd=$group|" "$template" > "$unit.new"
if (( EUID != 0 )); then sed -i '/^User=/a UserNS=keep-id' "$unit.new"; fi
chmod 644 "$unit.new"
mv "$unit.new" "$unit"
trap - EXIT
if ! ctl daemon-reload || ! ctl start "$name" || ! verify "$version"; then
  if [[ -f $backup/unit ]]; then restore "$backup"; else ctl stop "$name"; fi
  die 'Deployment failed'
fi
