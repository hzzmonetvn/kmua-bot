// Package sandbox runs owner-approved commands on the configured remote host.
package sandbox

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"golang.org/x/crypto/ssh"
)

const maxOutput = 12000
const vmCeiling = 10 * time.Minute

var tokenPattern = regexp.MustCompile(`^ibssh_[A-Za-z0-9_-]+$`)
var fingerprintPattern = regexp.MustCompile(`^SHA256:[A-Za-z0-9+/]{43}$`)

type Config struct {
	Host        string
	Port        int
	User        string
	Token       string
	KeyPath     string
	Fingerprint string
	Timeout     time.Duration
}

type Runner struct {
	cfg Config
	mu  sync.Mutex
}

func New(cfg Config) (*Runner, error) {
	if cfg.Host == "" || cfg.Port <= 0 || cfg.Port > 65535 {
		return nil, errors.New("sandbox host/port is not configured")
	}
	if cfg.Host == "ssh.instabox.sh" {
		missing := make([]string, 0, 2)
		if !fingerprintPattern.MatchString(cfg.Fingerprint) {
			missing = append(missing, "a pinned SHA256 host fingerprint")
		}
		if !tokenPattern.MatchString(cfg.Token) && !tokenPattern.MatchString(cfg.User) {
			missing = append(missing, "an SSH token as the username")
		}
		if len(missing) > 0 {
			return nil, fmt.Errorf("Instabox needs %s", strings.Join(missing, " and "))
		}
	}
	return &Runner{cfg: cfg}, nil
}

func (r *Runner) username() string {
	if r.cfg.Host == "ssh.instabox.sh" {
		if tokenPattern.MatchString(r.cfg.User) {
			return r.cfg.User
		}
		return r.cfg.Token
	}
	return r.cfg.User
}

func (r *Runner) auth() ([]ssh.AuthMethod, error) {
	if r.cfg.KeyPath == "" {
		// Instabox authenticates the token in the username via the mandatory
		// "none" exchange, so no key is ever sent.
		return nil, nil
	}
	data, err := os.ReadFile(r.cfg.KeyPath)
	if err != nil {
		return nil, errors.New("could not read the configured SSH key")
	}
	signer, err := ssh.ParsePrivateKey(data)
	if err != nil {
		return nil, errors.New("the configured SSH key is not usable")
	}
	return []ssh.AuthMethod{ssh.PublicKeys(signer)}, nil
}

func (r *Runner) hostKey(_ string, _ net.Addr, key ssh.PublicKey) error {
	if !fingerprintPattern.MatchString(r.cfg.Fingerprint) {
		return errors.New("no pinned host fingerprint")
	}
	if ssh.FingerprintSHA256(key) != r.cfg.Fingerprint {
		return errors.New("sandbox host key does not match the pinned fingerprint")
	}
	return nil
}

func (r *Runner) dial(ctx context.Context) (*ssh.Client, error) {
	auth, err := r.auth()
	if err != nil {
		return nil, err
	}
	addr := net.JoinHostPort(r.cfg.Host, fmt.Sprint(r.cfg.Port))
	conn, err := (&net.Dialer{Timeout: 20 * time.Second}).DialContext(ctx, "tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("connect to sandbox: %w", err)
	}
	cfg := &ssh.ClientConfig{User: r.username(), Auth: auth, HostKeyCallback: r.hostKey, Timeout: 20 * time.Second}
	cc, chans, reqs, err := ssh.NewClientConn(conn, addr, cfg)
	if err != nil {
		conn.Close()
		return nil, fmt.Errorf("sandbox handshake failed")
	}
	return ssh.NewClient(cc, chans, reqs), nil
}

// Run executes one non-interactive script. Calls are serialised because the
// backend permits at most one VM per network. Output is bounded.
func (r *Runner) Run(ctx context.Context, script string) (string, error) {
	if strings.TrimSpace(script) == "" {
		return "", errors.New("command is empty")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	client, err := r.dial(ctx)
	if err != nil {
		return "", err
	}
	defer client.Close()
	session, err := client.NewSession()
	if err != nil {
		return "", errors.New("could not open a sandbox session")
	}
	// Closing the session unblocks its output-copy goroutines when a run is
	// cancelled; wait for them before reading the shared buffer.
	var drained sync.WaitGroup
	drained.Add(2)
	defer drained.Wait()
	defer session.Close()

	limit := r.cfg.Timeout
	if limit <= 0 || limit > vmCeiling {
		limit = vmCeiling
	}
	runCtx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()

	var out safeBuffer
	out.readers = &drained
	session.Stdin = strings.NewReader(script + "\n")
	session.Stdout, session.Stderr = &out, &out
	done := make(chan error, 1)
	go func() { done <- session.Run("sh -s") }()

	select {
	case <-runCtx.Done():
		_ = session.Signal(ssh.SIGTERM)
		return "", errors.New("sandbox command timed out and was stopped")
	case err := <-done:
		if err != nil {
			var exit *ssh.ExitError
			if errors.As(err, &exit) {
				return trim(out.String()), fmt.Errorf("sandbox command exited with status %d", exit.ExitStatus())
			}
			if errors.Is(err, io.EOF) {
				return trim(out.String()), nil
			}
			return trim(out.String()), errors.New("sandbox command failed to run")
		}
		return trim(out.String()), nil
	}
}

// safeBuffer collects streamed stdout/stderr from two copy goroutines.
type safeBuffer struct {
	mu      sync.Mutex
	buf     bytes.Buffer
	readers *sync.WaitGroup
}

func (b *safeBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *safeBuffer) ReadFrom(r io.Reader) (int64, error) {
	defer b.readers.Done()
	n, err := io.Copy(writerFunc(func(p []byte) (int, error) { return b.Write(p) }), r)
	return n, err
}

func (b *safeBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

type writerFunc func([]byte) (int, error)

func (w writerFunc) Write(p []byte) (int, error) { return w(p) }

func trim(s string) string {
	s = strings.TrimRight(s, "\n")
	if len(s) <= maxOutput {
		return s
	}
	return s[:maxOutput] + "\n…(truncated)"
}
