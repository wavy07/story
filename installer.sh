#!/usr/bin/env bash
# Installer ya Ubuntu/Debian. Endesha kama root.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Tumia: sudo bash installer.sh"; exit 1; }
REPO="https://github.com/wavy07/story.git"
PORT="${PORT:-8080}"
DIR=/opt/story

apt-get update -y
apt-get install -y git python3
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone "$REPO" "$DIR"; fi
chmod -R a+rX "$DIR"

if [ ! -f /etc/story.env ]; then
  read -rsp "Weka password ya admin (herufi 8+): " PASS </dev/tty; echo
  [ "${#PASS}" -ge 8 ] || { echo "Password ni fupi"; exit 1; }
  HASH=$(printf '%s\n' "$PASS" | python3 "$DIR/admin.py" hash)
  (umask 077; printf 'STORY_HASH=%s\nSTORY_PORT=%s\n' "$HASH" "$PORT" > /etc/story.env)
fi

# njia ya siri ya admin (haionekani kwa wateja); inaongezwa pia kwenye install za zamani
if ! grep -q '^STORY_ADMIN=' /etc/story.env; then
  printf 'STORY_ADMIN=a_%s\n' "$(python3 -c 'import secrets;print(secrets.token_hex(10))')" >> /etc/story.env
fi
chmod 600 /etc/story.env

cat > /etc/systemd/system/story.service <<UNIT
[Unit]
Description=Story website
After=network.target

[Service]
DynamicUser=yes
StateDirectory=story
Environment=STORY_DB=/var/lib/story/story.db
EnvironmentFile=/etc/story.env
ExecStart=/usr/bin/python3 $DIR/admin.py
Restart=always

[Install]
WantedBy=multi-user.target
UNIT

install -m 755 "$DIR/menu.sh" /usr/local/bin/story
cat > /etc/systemd/system/story-update.service <<UNIT
[Unit]
Description=Update story kutoka GitHub

[Service]
Type=oneshot
ExecStartPre=/bin/rm -f /var/lib/story/update.request
ExecStart=/usr/bin/git -C $DIR pull --ff-only
ExecStartPost=/usr/bin/install -m 755 $DIR/menu.sh /usr/local/bin/story
ExecStartPost=/bin/systemctl restart story
UNIT
cat > /etc/systemd/system/story-update.path <<UNIT
[Path]
PathExists=/var/lib/story/update.request

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable story
systemctl restart story
systemctl enable --now story-update.path
PORT=$(grep '^STORY_PORT=' /etc/story.env | cut -d= -f2)
ADMIN=$(grep '^STORY_ADMIN=' /etc/story.env | cut -d= -f2)
echo "Andika: sudo story  (menu ya usimamizi)"
echo "Tayari: http://$(hostname -I | awk '{print $1}'):$PORT"
echo "ADMIN (siri, usimpe mtu): http://$(hostname -I | awk '{print $1}'):$PORT/$ADMIN"
