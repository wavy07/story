#!/usr/bin/env bash
# Menu ya usimamizi: andika "sudo story"
[ "$(id -u)" -eq 0 ] || exec sudo "$0" "$@"
DIR=/opt/story; ENVF=/etc/story.env; DB=/var/lib/story/story.db
port() { grep '^STORY_PORT=' $ENVF | cut -d= -f2; }
setenv() {  # setenv KEY VALUE: badilisha au ongeza kwenye $ENVF
  if grep -q "^$1=" $ENVF; then sed -i "s|^$1=.*|$1=$2|" $ENVF; else echo "$1=$2" >> $ENVF; fi
}

while true; do
  clear
  echo "====================================="
  echo "        STORY MANAGEMENT PANEL"
  echo "====================================="
  echo " Hali: $(systemctl is-active story)    Port: $(port)"
  echo "-------------------------------------"
  echo " 1) Orodha ya hadithi    6) Anzisha upya"
  echo " 2) Futa hadithi         7) Logs"
  echo " 3) Badilisha password   8) Backup"
  echo " 4) Badilisha port       9) Update"
  echo " 5) Weka domain + SSL   10) Uninstall"
  echo " 0) Toka               11) FUTA KILA KITU"
  echo "12) Anwani ya admin (onyesha / badilisha)"
  echo "13) Admin: username + password"
  echo "14) Malipo (payment API): webhook + keys"
  echo "15) Backup + Telegram (story.tar.gz)"
  read -rp "Chagua: " c || exit 0
  case "$c" in
    1) python3 -c 'import sqlite3,sys
for r in sqlite3.connect(sys.argv[1]).execute("SELECT id,title FROM stories ORDER BY id"): print(r[0], r[1])' "$DB" ;;
    2) read -rp "ID ya kufuta: " id; read -rp "Una uhakika? (y/n): " y
       [[ $id =~ ^[0-9]+$ ]] || { echo "ID si namba"; y=n; }
       [ "$y" = y ] && python3 -c 'import sqlite3,sys
c=sqlite3.connect(sys.argv[1]); n=c.execute("DELETE FROM stories WHERE id=?",(sys.argv[2],)).rowcount; c.commit(); print("Zilizofutwa:",n)' "$DB" "$id" ;;
    3) IFS= read -rsp "Password mpya (8+): " p; echo
       if [ "${#p}" -ge 8 ]; then
         h=$(printf '%s\n' "$p" | python3 $DIR/admin.py hash)
         setenv STORY_HASH "$h"; systemctl restart story; echo "Imebadilishwa"
       else echo "Ni fupi"; fi ;;
    4) read -rp "Port mpya (1024-65535): " p
       if [[ $p =~ ^[0-9]+$ ]] && [ "$p" -ge 1024 ] && [ "$p" -le 65535 ] && ! ss -Htln "( sport = :$p )" | grep -q .; then
         setenv STORY_PORT "$p"; systemctl restart story
         echo "Sawa. Kama una domain, iondoe (mux remove) kisha iweke tena."
       else echo "Port haifai au inatumika"; fi ;;
    5) if command -v mux >/dev/null; then read -rp "Domain: " d; mux add "$d" "$(port)"; else echo "Install multiplexer kwanza"; fi ;;
    6) systemctl restart story && echo "Sawa" ;;
    7) journalctl -u story -n 30 --no-pager ;;
    8) st() { ( set -a; . "$ENVF"; set +a; python3 "$DIR/admin.py" "$@" ); }
       o=$(st backup) && { echo "$o"; l=$(echo "$o" | sed -n 's/^LATEST=//p'); [ -f "$l" ] && cp -f "$l" /root/story.tar.gz && chmod 600 /root/story.tar.gz && echo "Nakala: /root/story.tar.gz (kila kitu: hadithi, wateja, malipo, mipangilio, audio)"; } || echo "Backup imeshindikana" ;;
    9) git -C $DIR pull --ff-only && exec bash $DIR/installer.sh ;;
    10) read -rp "Andika FUTA kuthibitisha: " y
        if [ "$y" = FUTA ]; then
          systemctl disable --now story story-update.path
          rm -f /etc/systemd/system/story-update.*
          systemctl disable story 2>/dev/null; rm -rf /etc/systemd/system/story.service $ENVF $DIR /usr/local/bin/story
          systemctl daemon-reload; echo "Imeondolewa (hadithi zimebaki /var/lib/story)"; exit 0
        fi ;;
    11) echo "Website, hadithi, password na backups zote zitafutwa kabisa."
        read -rp "Andika FUTA KILA KITU: " y
        if [ "$y" = "FUTA KILA KITU" ]; then
          systemctl disable --now story story-update.path
          rm -rf /etc/systemd/system/story.service /etc/systemd/system/story-update.* $ENVF $DIR \
            /var/lib/story /var/lib/private/story /root/story-*.db /root/story-*-audio.tar.gz /usr/local/bin/story
          systemctl daemon-reload; echo "Kila kitu kimefutwa"; exit 0
        fi ;;
    12) a=$(grep '^STORY_ADMIN=' $ENVF | cut -d= -f2)
        d=$(command -v mux >/dev/null && ls /etc/nginx/sites-enabled 2>/dev/null | grep -v default | head -1)
        h=${d:+https://$d}; h=${h:-http://$(hostname -I | awk '{print $1}'):$(port)}
        echo "Admin: $h/$a"
        read -rp "Tengeneza anwani mpya (y/n)? " y
        if [ "$y" = y ]; then
          n=a_$(python3 -c 'import secrets;print(secrets.token_hex(10))')
          setenv STORY_ADMIN "$n"
          systemctl restart story; echo "Mpya: $h/$n"
        fi ;;
    13) u=$(grep '^STORY_USER=' $ENVF | cut -d= -f2); echo "Username ya sasa: ${u:-admin}"
        read -rp "Username mpya (herufi/namba/_.- , 3-32; Enter = acha): " nu
        if [ -n "$nu" ] && ! [[ $nu =~ ^[A-Za-z0-9_.-]{3,32}$ ]]; then echo "Username haifai"; nu=; bad=1; fi
        IFS= read -rsp "Password mpya (8+, Enter = acha): " np; echo
        if [ -n "$np" ] && [ "${#np}" -lt 8 ]; then echo "Password ni fupi"; np=; bad=1; fi
        if [ -z "$bad" ] && { [ -n "$nu" ] || [ -n "$np" ]; }; then
          [ -n "$nu" ] && setenv STORY_USER "$nu"
          [ -n "$np" ] && setenv STORY_HASH "$(printf '%s\n' "$np" | python3 $DIR/admin.py hash)"
          systemctl restart story; echo "Imebadilishwa. Ingia upya kwenye admin."
        else echo "Hakuna kilichobadilishwa"; fi
        unset bad nu np ;;
    14) sp() { python3 -c 'import sqlite3,sys
c=sqlite3.connect(sys.argv[1]); r=c.execute("SELECT v FROM settings WHERE k=?",(sys.argv[2],)).fetchone(); print(r[0] if r else "")' "$DB" "$1"; }
        put() { python3 -c 'import sqlite3,sys
c=sqlite3.connect(sys.argv[1]); c.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",(sys.argv[2],sys.argv[3])); c.commit()' "$DB" "$1" "$2"; }
        d=$(command -v mux >/dev/null && ls /etc/nginx/sites-enabled 2>/dev/null | grep -v default | head -1)
        h=${d:+https://$d}; h=${h:-http://$(hostname -I | awk '{print $1}'):$(port)}
        echo "Provider URL : $(sp pay_api_url)"; echo "API key      : $(sp pay_api_key)"
        echo "Secret key   : $([ -n "$(sp pay_api_secret)" ] && echo imewekwa || echo HAIJAWEKWA)"
        echo "Webhook sign : $([ -n "$(sp pay_secret)" ] && echo imewekwa || echo HAIJAWEKWA)"
        echo "EasyPay LIVE : $([ "$(sp pay_live)" = 1 ] && echo ON || echo OFF)"
        echo "Webhook URL  : $h/api/webhook/$(sp webhook_secret)   (iweke kwenye dashboard ya provider)"
        echo "(Vifurushi vya VIP na bei vinawekwa kwenye admin -> Malipo)"
        read -rp "Badilisha mipangilio? (y/n): " y
        if [ "$y" = y ]; then
          read -rp "Provider URL (Enter = acha): " v; [ -n "$v" ] && put pay_api_url "$v"
          read -rp "API key (Enter = acha): " v; [ -n "$v" ] && put pay_api_key "$v"
          IFS= read -rsp "Secret key (Enter = acha): " v; echo; [ -n "$v" ] && put pay_api_secret "$v"
          IFS= read -rsp "Webhook signing secret (Enter = acha): " v; echo; [ -n "$v" ] && put pay_secret "$v"
          read -rp "EasyPay LIVE? (1 = ON, 0 = OFF, Enter = acha): " v; [[ $v =~ ^[01]$ ]] && put pay_live "$v"
          echo "Imehifadhiwa (haihitaji restart)."
        fi
        unset v y ;;
    15) st() { ( set -a; . "$ENVF"; set +a; python3 "$DIR/admin.py" "$@" ); }
        while true; do
          echo "--- BACKUP + TELEGRAM ---"; st tg show
          echo " 1) Backup sasa            5) Telegram: zima"
          echo " 2) Orodha ya backups      6) Telegram: jaribu"
          echo " 3) Rejesha (restore)      7) Telegram: onyesha"
          echo " 4) Telegram: weka         0) Rudi"
          echo " (Wakati wa backup + muda wa kuhifadhi unawekwa kwenye admin -> Backup)"
          read -rp "Chagua: " b || break
          case "$b" in
            1) o=$(st backup) && { echo "$o"; l=$(echo "$o" | sed -n 's/^LATEST=//p'); [ -f "$l" ] && cp -f "$l" /root/story.tar.gz && chmod 600 /root/story.tar.gz && echo "Nakala: /root/story.tar.gz"; } || echo "Backup imeshindikana" ;;
            2) st backups ;;
            3) st backups; read -rp "Jina la faili au njia kamili (mfano /root/story.tar.gz): " f
               if [ -n "$f" ]; then echo "Hii inabadilisha KILA KITU (hadithi, wateja, malipo, audio). Backup ya sasa inafanywa kwanza."
                 read -rp "Andika RESTORE kuthibitisha: " y
                 if [ "$y" = RESTORE ]; then systemctl stop story; st restore "$f"; systemctl start story; fi
               fi ;;
            4) read -rp "Bot token (kutoka @BotFather): " t; read -rp "Chat ID (namba; group inaanza na -100): " ci
               read -rp "Source (Enter = story): " so; [ -n "$t" ] && [ -n "$ci" ] && st tg set "$t" "$ci" "${so:-story}" ;;
            5) st tg off ;;
            6) st tg test ;;
            7) st tg show ;;
            0) break ;;
          esac
          read -rp "Bonyeza Enter..." _; clear
        done; unset b o l f y t ci so ;;
    0) exit 0 ;;
  esac
  read -rp "Bonyeza Enter..." _
done
