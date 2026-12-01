package linuxd

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// Unattended operation (D3, handoff_linux.md 6.6): a server that must stay online signs in again by
// itself when its session expires, and optionally connects its last line when the daemon starts.
// For that the daemon keeps the e-mail address and the password, but only after the user asked for
// it explicitly (`asterlink login --remember`) and only once the server accepted them. They live in
// one root-only file under /var/lib/asterlink/unattended/ (directory 0700, file 0600), sealed with
// systemd-creds where the system has it (bound to this machine's host key), otherwise stored as is
// in that file. Nothing here ever reaches the journal, a front end or the command line.

// Remembered is what the unattended file holds.
type Remembered struct {
	// OwnerUID is the user who asked to remember: the automatic session is resident and theirs (D5).
	OwnerUID    uint32 `json:"owner_uid"`
	Email       string `json:"email"`
	Password    string `json:"password"`
	AutoConnect bool   `json:"autoconnect"`
	// LastNode is the line of the last successful connect of the remembered account.
	LastNode string `json:"last_node"`
}

// Sealer protects the file's content at rest. Kind is written in the file's header, so a file is
// always opened with the mechanism that wrote it.
type Sealer interface {
	Kind() string
	Seal(plain []byte) ([]byte, error)
	Open(sealed []byte) ([]byte, error)
}

// FileSealer stores the content as is; the protection is the root-only directory and file mode.
// It is used where systemd-creds is missing (systemd older than 250: Ubuntu 22.04, RHEL 8).
type FileSealer struct{}

func (FileSealer) Kind() string                      { return ProtectionFile }
func (FileSealer) Seal(plain []byte) ([]byte, error) { return plain, nil }
func (FileSealer) Open(data []byte) ([]byte, error)  { return data, nil }

// Protection kinds (status and the file header).
const (
	ProtectionFile         = "file"
	ProtectionSystemdCreds = "systemd-creds"
)

// ErrUnattendedDamaged: the file exists but cannot be opened or read (a changed host key, a torn
// write, an unknown format). Nothing is guessed: automatic sign-in stays off until the user
// remembers again or forgets.
var ErrUnattendedDamaged = errors.New("unattended file is damaged")

const unattendedMagic = "asterlink-unattended 1 "

// Unattended is the store. Its methods are safe for concurrent use.
type Unattended struct {
	Dir string
	// Sealer protects new files; Sealers opens existing ones by kind (FileSealer is always known).
	Sealer  Sealer
	Sealers map[string]Sealer

	mu      sync.Mutex
	loaded  bool
	current *Remembered
	damaged bool
}

func (u *Unattended) path() string { return filepath.Join(u.Dir, "state") }

func (u *Unattended) sealer() Sealer {
	if u.Sealer == nil {
		return FileSealer{}
	}
	return u.Sealer
}

// Load returns the remembered account, nil when none; ErrUnattendedDamaged when the file is unusable.
func (u *Unattended) Load() (*Remembered, error) {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.loadLocked()
}

func (u *Unattended) loadLocked() (*Remembered, error) {
	if u.loaded {
		if u.damaged {
			return nil, ErrUnattendedDamaged
		}
		if u.current == nil {
			return nil, nil
		}
		copied := *u.current
		return &copied, nil
	}
	data, err := os.ReadFile(u.path())
	if errors.Is(err, os.ErrNotExist) {
		u.loaded, u.current, u.damaged = true, nil, false
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	r, err := u.decode(data)
	u.loaded = true
	if err != nil {
		u.current, u.damaged = nil, true
		return nil, ErrUnattendedDamaged
	}
	u.current, u.damaged = r, false
	copied := *r
	return &copied, nil
}

func (u *Unattended) decode(data []byte) (*Remembered, error) {
	header, body, ok := bytes.Cut(data, []byte("\n"))
	if !ok || !strings.HasPrefix(string(header), unattendedMagic) {
		return nil, errors.New("no header")
	}
	kind := strings.TrimPrefix(string(header), unattendedMagic)
	var opener Sealer
	if kind == ProtectionFile {
		opener = FileSealer{}
	} else if s, found := u.Sealers[kind]; found {
		opener = s
	} else if u.Sealer != nil && u.Sealer.Kind() == kind {
		opener = u.Sealer
	}
	if opener == nil {
		return nil, fmt.Errorf("no opener for %q", kind)
	}
	plain, err := opener.Open(body)
	if err != nil {
		return nil, err
	}
	var r Remembered
	decoder := json.NewDecoder(bytes.NewReader(plain))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&r); err != nil || r.Email == "" || r.Password == "" {
		return nil, errors.New("bad content")
	}
	return &r, nil
}

// Save replaces the file (written atomically, 0600 in a 0700 directory).
func (u *Unattended) Save(r Remembered) error {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.saveLocked(r)
}

func (u *Unattended) saveLocked(r Remembered) error {
	plain, err := json.Marshal(r)
	if err != nil {
		return err
	}
	s := u.sealer()
	sealed, err := s.Seal(plain)
	if err != nil {
		return fmt.Errorf("seal: %w", err)
	}
	if err := os.MkdirAll(u.Dir, 0o700); err != nil {
		return err
	}
	if err := os.Chmod(u.Dir, 0o700); err != nil {
		return err
	}
	data := append([]byte(unattendedMagic+s.Kind()+"\n"), sealed...)
	if err := writeAtomic(u.path(), data, 0o600); err != nil {
		return err
	}
	copied := r
	u.loaded, u.current, u.damaged = true, &copied, false
	return nil
}

// Update changes the remembered account in place; ok is false when there is none.
func (u *Unattended) Update(change func(*Remembered)) (ok bool, err error) {
	u.mu.Lock()
	defer u.mu.Unlock()
	r, err := u.loadLocked()
	if err != nil || r == nil {
		return false, err
	}
	before := *r
	change(r)
	if *r == before {
		return true, nil
	}
	return true, u.saveLocked(*r)
}

// Clear forgets everything (logout, `asterlink login` without --remember, a refused password).
func (u *Unattended) Clear() error {
	u.mu.Lock()
	defer u.mu.Unlock()
	err := os.Remove(u.path())
	if errors.Is(err, os.ErrNotExist) {
		err = nil
	}
	if err == nil {
		u.loaded, u.current, u.damaged = true, nil, false
	}
	return err
}

// UnattendedView is what status shows about D3. Neither the address nor the password.
type UnattendedView struct {
	Remembered  bool   `json:"remembered"`
	AutoConnect bool   `json:"autoconnect"`
	HasLastNode bool   `json:"has_last_node"`
	Damaged     bool   `json:"damaged"`
	Protection  string `json:"protection"`
	// LastError is the stable code of the last automatic sign-in or connect that did not succeed.
	LastError string `json:"last_error"`
	// AutoLogins counts the automatic sign-ins since the daemon started.
	AutoLogins int `json:"auto_logins"`
}

func (u *Unattended) view() UnattendedView {
	r, err := u.Load()
	out := UnattendedView{Protection: u.sealer().Kind(), Damaged: errors.Is(err, ErrUnattendedDamaged)}
	if r != nil {
		out.Remembered, out.AutoConnect, out.HasLastNode = true, r.AutoConnect, r.LastNode != ""
	}
	return out
}
