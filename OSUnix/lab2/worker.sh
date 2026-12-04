#!/bin/sh
set -C

DATA_DIR=${DATA_DIR:-/data}
CURRENT_FILE=""
STOP=0

mkdir -p -- "$DATA_DIR" || exit 1
cd -- "$DATA_DIR" || exit 1

if [ -r /proc/sys/kernel/random/uuid ]; then
    CONTAINER_ID=$(cat /proc/sys/kernel/random/uuid)
else
    CONTAINER_ID=$(dd if=/dev/urandom bs=16 count=1 2>/dev/null | od -A n -t x1 | tr -d ' \n')
fi

[ -n "$CONTAINER_ID" ] || exit 1

exec 9>>.lock || exit 1

handle_stop() {
    STOP=1
}

cleanup() {
    trap - 0 HUP INT QUIT TERM
    flock -u 9 2>/dev/null || :
    if [ -n "$CURRENT_FILE" ]; then
        rm -f -- "./$CURRENT_FILE"
        CURRENT_FILE=""
    fi
}

trap cleanup 0
trap handle_stop HUP INT QUIT TERM

SEQ=0
while [ "$STOP" -eq 0 ]; do
    SEQ=$((SEQ + 1))

    flock -x 9 || exit 1
    i=1
    while :; do
        case $i in
            ?)  name="00$i" ;;
            ??) name="0$i" ;;
            *)  name="$i" ;;
        esac
        if [ ! -e "$name" ]; then
            if printf '%s %d\n' "$CONTAINER_ID" "$SEQ" > "$name"; then
                CURRENT_FILE=$name
                break
            fi
            [ -e "$name" ] || { flock -u 9; exit 1; }
        fi
        i=$((i + 1))
    done
    flock -u 9

    [ "$STOP" -eq 0 ] || break
    sleep 1

    rm -f -- "./$CURRENT_FILE"
    CURRENT_FILE=""

    [ "$STOP" -eq 0 ] || break
    sleep 1
done