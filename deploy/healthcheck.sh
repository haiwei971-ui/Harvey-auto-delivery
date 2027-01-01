#!/bin/bash
# Runs as the application user. Only Bash builtins, no proxy, DNS or child process.
set -eu
export LC_ALL=C
fail() { printf 'healthz: %s\n' "$1" >&2; exit 1; }
SECONDS=0
receive() {
    local left=$((6 - SECONDS))
    ((left > 0)) && IFS= read -r -t "$left" -u 3 "$@" || fail 'incomplete or timed out'
}
exec 3<>/dev/tcp/127.0.0.1/8000
printf 'GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:8000\r\nConnection: close\r\n\r\n' >&3
receive -n 256 status
[[ $status == $'HTTP/1.1 200 OK\r' ]] || fail 'unexpected HTTP status'
size=
for ((i=0; i<32; i++)); do
    receive -n 1024 header
    [[ $header == *$'\r' ]] || fail 'bad header'
    [[ $header == $'\r' ]] && break
    case ${header,,} in
        content-length:*)
            [[ -z $size && $header =~ ^[^:]+:\ ([1-9][0-9]{0,2})$'\r'$ ]] || fail 'bad length'
            size=${BASH_REMATCH[1]} ;;
        transfer-encoding:*) fail 'unexpected encoding' ;;
    esac
done
[[ $header == $'\r' && -n $size ]] && ((size <= 256)) || fail 'bad framing'
receive -N "$size" body
# Strict contract for the three FastAPI endpoints. A 200 alone is insufficient.
prefix='{"ok":true,"version":"0.2.2","build":"0.2.2-beta.5"'
case $body in
    "$prefix"'}'|"$prefix"',"service":"portal"}'|"$prefix"',"service":"ops"}') exit 0 ;;
    *) fail 'unexpected response' ;;
esac
