# Source-only filesystem layout bridge. No side effects.
jarvis_site_path() {
  local p="$1" base="${JARVIS_BASE:-}" prefix relative
  [ -n "$base" ] || { printf '%s' "$p"; return; }
  case "$base" in /*) ;; *) printf '%s\n' 'JARVIS_BASE must be absolute' >&2; return 78;; esac
  case "$base/" in */../*) printf '%s\n' 'JARVIS_BASE traversal refused' >&2; return 78;; esac
  case "$p" in
    /var/lib/jarvis-watch*) prefix=/var/lib/jarvis-watch; relative=data-watch;;
    /var/lib/jarvisdev*) prefix=/var/lib/jarvisdev; relative=data-dev;;
    /var/lib/jarvis-browser*) prefix=/var/lib/jarvis-browser; relative=data-browser;;
    /var/lib/jarvis-egress*) prefix=/var/lib/jarvis-egress; relative=data-egress;;
    /var/lib/jarvis*) prefix=/var/lib/jarvis; relative=data;;
    /etc/jarvis-egress*) prefix=/etc/jarvis-egress; relative=etc/jarvis-egress;;
    /etc/jarvis*) prefix=/etc/jarvis; relative=etc/jarvis;;
    /opt/jarvis-dev*) prefix=/opt/jarvis-dev; relative=code-dev;;
    /opt/jarvis-cbc*) prefix=/opt/jarvis-cbc; relative=code-cbc;;
    /opt/jarvis*) prefix=/opt/jarvis; relative=code;;
    /srv/jarvis-k0-scratch.git*) prefix=/srv/jarvis-k0-scratch.git; relative=repos/jarvis-k0-scratch.git;;
    /srv/jarvis.git*) prefix=/srv/jarvis.git; relative=repos/jarvis.git;;
    /var/tmp*) prefix=/var/tmp; relative=run/tmp;;
    *) printf '%s' "$p"; return;;
  esac
  printf '%s/%s%s' "${base%/}" "$relative" "${p#"$prefix"}"
}
