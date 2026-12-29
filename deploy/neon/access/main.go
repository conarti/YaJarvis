// The gate has no TCP listener. nginx alone connects to its Unix socket.
package main

import (
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"strconv"
	"time"
)

func listen() (net.Listener, error) {
	// Tests use a fresh, private temporary directory. In production systemd
	// supplies the listening descriptor with ownership and mode already set.
	if path := os.Getenv("NEON_SOCKET"); path != "" {
		return net.Listen("unix", path)
	}
	if os.Getenv("LISTEN_PID") != strconv.Itoa(os.Getpid()) || os.Getenv("LISTEN_FDS") != "1" {
		return nil, errors.New("expected a single systemd socket")
	}
	f := os.NewFile(3, "systemd")
	if f == nil {
		return nil, errors.New("missing socket")
	}
	defer f.Close()
	l, err := net.FileListener(f)
	if err != nil {
		return nil, err
	}
	if _, ok := l.(*net.UnixListener); !ok {
		l.Close()
		return nil, errors.New("need a Unix socket")
	}
	return l, nil
}

func run() error {
	if len(os.Args) != 2 {
		return errors.New("use serve, invite, cancel-invite or status")
	}
	path := os.Getenv("NEON_STATE_DIR")
	if path == "" {
		path = "/var/lib/neon-gate"
	}
	d, err := openState(path)
	if err != nil {
		return err
	}
	switch os.Args[1] {
	case "status":
		return d.status()
	case "invite":
		value, err := d.invite(time.Now())
		if err != nil {
			return err
		}
		_, err = fmt.Println(value)
		return err
	case "cancel-invite":
		return d.withLock(func() error {
			err := os.Remove(d.file("invite.json"))
			if errors.Is(err, os.ErrNotExist) {
				return nil
			}
			return err
		})
	case "serve":
		listener, err := listen()
		if err != nil {
			return err
		}
		defer listener.Close()
		g, err := newGate(d)
		if err != nil {
			return err
		}
		s := http.Server{Handler: g, ReadHeaderTimeout: 3 * time.Second, ReadTimeout: 8 * time.Second,
			WriteTimeout: 10 * time.Second, IdleTimeout: 20 * time.Second, MaxHeaderBytes: 8192,
			ErrorLog: log.New(io.Discard, "", 0)}
		return s.Serve(listener)
	default:
		return errors.New("unknown command")
	}
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, "neon-gate:", err)
		os.Exit(1)
	}
}
