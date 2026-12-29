#!/bin/sh
# Synthetic HTTP fixture, executed by BusyBox nc in the isolated test container.
read -r _method path _protocol
length=0
cookie=
authorization=
while IFS= read -r line; do
    line=$(printf '%s' "$line" | tr -d '\r')
    [ -n "$line" ] || break
    case "$line" in
        Content-Length:*) length=${line#*: };;
        Cookie:*) cookie=${line#*: };;
        Authorization:*) authorization=${line#*: };;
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
    /upload)
        count=$(head -c "$length" | wc -c | tr -d ' ')
        printf 'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n%s' "$count";;
    *) printf 'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nfixture';;
esac
