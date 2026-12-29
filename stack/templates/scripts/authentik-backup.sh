#!/bin/sh
# Nightly dump of Authentik's database at 03:20, the last 7 days are kept. The dumps hold secrets.
#   now:     docker compose exec authentik-backup sh /backup-loop.sh once
#   restore: docker compose exec -T authentik-postgres pg_restore -U authentik -d <empty database> < <file>
set -u
umask 077

backup() {
	f=/backups/authentik-$(date +%Y%m%d-%H%M%S).dump
	if pg_dump -Fc -f "$f.tmp" && pg_restore -l "$f.tmp" >/dev/null; then
		mv "$f.tmp" "$f"
		find /backups -name 'authentik-*.dump' -mtime +6 -delete
		echo "backup ok: $f"
	else
		rm -f "$f.tmp"
		echo "backup FAILED" >&2
		return 1
	fi
}

if [ "${1:-}" = once ]; then
	backup
	exit
fi
while :; do
	[ "$(date +%H%M)" = 0320 ] && backup
	sleep 60
done
