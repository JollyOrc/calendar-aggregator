#!/bin/sh
# Starts as root only to hand /data to an ordinary user, then runs the app as that
# user with no privileges. The virtual screen, VNC and the browser are started by
# the app itself, only while a sign-in is open.
set -e
umask 077
if [ "$(id -u)" = 0 ]; then
  # Run as the owner of the data folder (on a NAS: the account that created it),
  # so the NAS's own permissions keep working. A root-owned folder (e.g. created
  # by Docker) is handed to user 1000 instead.
  uid=$(stat -c %u /data) gid=$(stat -c %g /data)
  if [ "$uid" = 0 ]; then
    uid=1000 gid=1000
  fi
  # files written by earlier versions (as root) become the app user's
  find /data -xdev ! -uid "$uid" -exec chown "$uid:$gid" {} + 2>/dev/null \
    || echo "warning: could not hand every file in /data to user $uid" >&2
  exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --inh-caps=-all \
       --no-new-privs python -m aggregator
fi
exec python -m aggregator
