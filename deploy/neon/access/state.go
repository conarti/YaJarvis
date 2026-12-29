package main

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"github.com/go-webauthn/webauthn/webauthn"
)

const (
	inviteLife = 10 * time.Minute
	maxKeys    = 5
)

var denied = errors.New("access refused")

func randomBytes() []byte {
	b := make([]byte, 32)
	rand.Read(b)
	return b
}
func token() string { return base64.RawURLEncoding.EncodeToString(randomBytes()) }

type owner struct {
	ID         []byte
	Keys       []webauthn.Credential
	Registered int64
	LastLogin  int64
	Logins     uint64
}

func (u *owner) WebAuthnID() []byte                         { return u.ID }
func (u *owner) WebAuthnName() string                       { return "Миди" }
func (u *owner) WebAuthnDisplayName() string                { return "Миди · владелец" }
func (u *owner) WebAuthnCredentials() []webauthn.Credential { return u.Keys }
func (u *owner) index(id []byte) int {
	for i := range u.Keys {
		if bytes.Equal(u.Keys[i].ID, id) {
			return i
		}
	}
	return -1
}
func (u *owner) lookup(id, handle []byte) (webauthn.User, error) {
	if !bytes.Equal(u.ID, handle) || u.index(id) < 0 {
		return nil, denied
	}
	return u, nil
}

type stateDir string

func openState(path string) (stateDir, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return "", err
	}
	if !filepath.IsAbs(path) || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return "", errors.New("state requires a private absolute directory")
	}
	return stateDir(path), nil
}
func (d stateDir) file(name string) string { return filepath.Join(string(d), name) }
func (d stateDir) write(name string, data any) error {
	f, err := os.CreateTemp(string(d), ".new-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	err = json.NewEncoder(f).Encode(data)
	if err == nil {
		err = f.Sync()
	}
	if e := f.Close(); err == nil {
		err = e
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), d.file(name))
}
func (d stateDir) loadOwner() (owner, error) {
	var u owner
	raw, err := os.ReadFile(d.file("owner.json"))
	if err != nil {
		return u, err
	}
	if json.Unmarshal(raw, &u) != nil || len(u.ID) != 32 || len(u.Keys) > maxKeys {
		return owner{}, errors.New("invalid owner state")
	}
	for i := range u.Keys {
		key := &u.Keys[i]
		if len(key.PublicKey) == 0 || len(key.ID) == 0 || u.index(key.ID) != i {
			return owner{}, errors.New("invalid key state")
		}
	}
	return u, nil
}

// Only the local administrator can issue an invitation. The browser gets the
// random secret once. Only the digest reaches persistent storage.
type invitation struct {
	Digest [sha256.Size]byte
	Until  int64
}

func (d stateDir) withLock(action func() error) error {
	f, err := os.Open(string(d))
	if err != nil {
		return err
	}
	defer f.Close()
	if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	return action()
}
func (d stateDir) invite(now time.Time) (string, error) {
	value := token()
	inv := invitation{sha256.Sum256([]byte(value)), now.Add(inviteLife).Unix()}
	err := d.withLock(func() error {
		u, err := d.loadOwner()
		if err != nil {
			return err
		}
		if len(u.Keys) >= maxKeys {
			return errors.New("registration limit reached")
		}
		return d.write("invite.json", inv)
	})
	if err != nil {
		return "", err
	}
	return value, nil
}
func (d stateDir) valid(hash [sha256.Size]byte, now time.Time) bool {
	var inv invitation
	b, err := os.ReadFile(d.file("invite.json"))
	return err == nil && json.Unmarshal(b, &inv) == nil && inv.Until > now.Unix() &&
		inv.Until <= now.Add(inviteLife).Unix() && subtle.ConstantTimeCompare(inv.Digest[:], hash[:]) == 1
}
func (d stateDir) register(hash [sha256.Size]byte, u *owner, now time.Time) error {
	return d.withLock(func() error {
		// Lock also serializes the CLI replacing an outstanding invitation.
		if !d.valid(hash, now) {
			return denied
		}
		if err := os.Remove(d.file("invite.json")); err != nil {
			return err
		}
		return d.write("owner.json", u)
	})
}

func (d stateDir) status() error {
	u, err := d.loadOwner()
	if err != nil {
		return err
	}
	fmt.Printf("registered=%d last_registration=%d logins=%d last_login=%d\n", len(u.Keys), u.Registered, u.Logins, u.LastLogin)
	return nil
}
