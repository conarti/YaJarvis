#!/bin/sh
# Synthetic HTTP fixture, executed by BusyBox nc in the isolated test container.
read -r _method path _protocol
length=0
cookie=
authorization=
origin=
content_type=
logout=
host=
forwarded=
xjarvis=
while IFS= read -r line; do
    line=$(printf '%s' "$line" | tr -d '\r')
    [ -n "$line" ] || break
    case "$line" in
        Content-Length:*) length=${line#*: };;
        Cookie:*) cookie=${line#*: };;
        Authorization:*) authorization=${line#*: };;
        Origin:*) origin=${line#*: };;
        Content-Type:*) content_type=${line#*: };;
        X-Neon-Logout:*) logout=${line#*: };;
        Host:*) host=${line#*: };;
        X-Forwarded-For:*) forwarded=${line#*: };;
        X-Jarvis:*) xjarvis=${line#*: };;
    esac
done
case "$path" in
    /events)
        printf 'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\ndata: first\n\n'
        sleep 2
        printf 'data: second\n\n';;
    /protected)
        if [ "$authorization" = 'Bearer fixture-only' ]; then
            printf 'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nauthorized'
        else
            printf 'HTTP/1.1 401 Unauthorized\r\nConnection: close\r\n\r\npanel login required'
        fi;;
    /cookie)
        printf 'HTTP/1.1 200 OK\r\nSet-Cookie: fixture=session; Path=/\r\nConnection: close\r\n\r\n%s' "$cookie";;
    /api/logout)
        head -c "$length" >/dev/null
        printf 'HTTP/1.1 200 OK\r\nSet-Cookie: jarvis_session=; Path=/; Max-Age=0\r\nX-Fixture: preserved\r\nConnection: close\r\n\r\nfixture';;
    /precondition)
        printf 'HTTP/1.1 428 Precondition Required\r\nConnection: close\r\n\r\npanel setup required';;
    /headers|/_access/headers)
        head -c "$length" >/dev/null
        printf 'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n%s|%s|%s|%s|%s|%s|%s|%s|%s' "$path" "$cookie" "$authorization" "$origin" "$content_type" "$logout" "$host" "$forwarded" "$xjarvis";;
    /upload|/_access/upload)
        count=$(head -c "$length" | wc -c | tr -d ' ')
        printf 'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n%s' "$count";;
    *) printf 'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nfixture';;
esac
