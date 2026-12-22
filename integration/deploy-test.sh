#!/usr/bin/env bash
# Run inside the disposable integration container. Never use real service commands.
set -euo pipefail
root=$(mktemp -d)
export TMM_HOME="$root/repo" TMM_BACKUPS="$root/backups" TMM_UNITS="$root/units"
export PATH="$root/bin:$PATH"
mkdir -p "$root/bin" "$TMM_HOME/data" "$TMM_UNITS"
cp -a deploy.sh .env.example systemd podman-compose.yml app .gitignore "$TMM_HOME/"
cd "$TMM_HOME"
mkdir -p "$root/media" "$root/downloads"
sed -i "s@/mnt/dlc_data/torrents /mnt/main_data/Media@$root/downloads $root/media@" deploy.sh
touch data/.gitkeep
echo 'original db' > data/test.db
echo "PUID=$(id -u)" > .env
echo "PGID=$(id -g)" >> .env
unit=$TMM_UNITS/torrent-media-manager.container
sed 's/:v1.3.2/:v1.2.1/' systemd/torrent-media-manager.container > "$unit"
cat > "$root/bin/findmnt" <<'EOF'
#!/usr/bin/env bash
if [[ ${OFFLINE:-} ]]; then echo /; else echo "$3"; fi
EOF
cat > "$root/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$TMM_HOME/service.log"
EOF
cp "$root/bin/systemctl" "$root/bin/podman"
cat > "$root/bin/curl" <<'EOF'
#!/usr/bin/env bash
version=$(sed -n 's/^Image=.*:v//p' "$TMM_UNITS/torrent-media-manager.container")
if [[ ${BAD_HEALTH:-} == "$version" ]]; then version=broken; fi
if [[ $* == *health/ready* && ${NOT_READY:-} == "$version" ]]; then exit 22; fi
echo "{\"status\":\"ok\",\"version\":\"$version\"}"
EOF
chmod +x "$root/bin/"*
ln -s /bin/true "$root/bin/sleep"
ln -s /bin/true "$root/bin/journalctl"
git init -qb main
git add deploy.sh data/.gitkeep
git -c user.name=integration -c user.email=test@localhost commit -qm initial
git clone -q --bare . "$root/remote.git"
git remote add origin "$root/remote.git"
git clone -q "$root/remote.git" "$root/next"
git -C "$root/next" -c user.name=integration -c user.email=test@localhost commit --allow-empty -qm upgrade
git -C "$root/next" push -q origin main
mv "$root/media" "$root/offline"
if bash deploy.sh install; then exit 1; fi
test ! -e service.log
mv "$root/offline" "$root/media"
if OFFLINE=1 bash deploy.sh install; then exit 1; fi
test ! -e service.log
if BAD_HEALTH=1.3.2 bash deploy.sh install; then exit 1; fi
if NOT_READY=1.3.2 bash deploy.sh install; then exit 1; fi
grep -q ':v1.2.1' "$unit"
grep -q 'original db' data/test.db
bash deploy.sh update
test "$(git rev-parse HEAD)" = "$(git -C "$root/next" rev-parse HEAD)"
grep -q ':v1.3.2' "$unit"
echo 'changed' > data/test.db
echo TEST=changed >> .env
bash deploy.sh rollback
grep -q ':v1.2.1' "$unit"
grep -q 'original db' data/test.db
if grep -q changed .env; then exit 1; fi
bash deploy.sh install
bash deploy.sh install
bash deploy.sh backup
git diff --exit-code HEAD --
echo '# local' >> deploy.sh
if bash deploy.sh update; then exit 1; fi
grep -q '# local' deploy.sh
echo 'Update, rollback, reinstall, local change guard OK'
