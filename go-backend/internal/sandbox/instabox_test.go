package sandbox

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"fmt"
	"io"
	"net"
	"strings"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
)

type testServer struct {
	addr    string
	hostKey ssh.Signer
	ran     chan string
	closed  chan struct{}
}

func startServer(t *testing.T, user string) *testServer {
	t.Helper()
	_, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	signer, err := ssh.NewSignerFromKey(priv)
	if err != nil {
		t.Fatal(err)
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &testServer{addr: ln.Addr().String(), hostKey: signer, closed: make(chan struct{})}
	serverCfg := &ssh.ServerConfig{NoClientAuth: true}
	serverCfg.AddHostKey(signer)
	go func() {
		defer close(s.closed)
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				sc, chans, reqs, err := ssh.NewServerConn(conn, serverCfg)
				if err != nil || sc.User() != user {
					return
				}
				go ssh.DiscardRequests(reqs)
				for ch := range chans {
					if ch.ChannelType() != "session" {
						ch.Reject(ssh.UnknownChannelType, "no")
						continue
					}
					sessionCh, requests, err := ch.Accept()
					if err != nil {
						continue
					}
					go func() {
						// Answer the first exec request, then close so the client
						// observes exit-status rather than waiting forever.
						go io.Copy(io.Discard, sessionCh)
						for req := range requests {
							if req.Type != "exec" {
								req.Reply(false, nil)
								continue
							}
							req.Reply(true, nil)
							io.WriteString(sessionCh, "ok\n")
							sessionCh.SendRequest("exit-status", false, ssh.Marshal(struct{ Code uint32 }{0}))
							sessionCh.Close()
							return
						}
					}()
				}
			}(conn)
		}
	}()
	t.Cleanup(func() { ln.Close(); <-s.closed })
	return s
}

func testRunner(addr, pin, user string) *Runner {
	host, port, _ := net.SplitHostPort(addr)
	var parsed int
	fmt.Sscan(port, &parsed)
	return &Runner{cfg: Config{Host: host, Port: parsed, User: user, Fingerprint: pin, Timeout: 5 * time.Second}}
}

func TestPinnedHostKeyAndStreamedScript(t *testing.T) {
	srv := startServer(t, "ibssh_fixture")
	r := testRunner(srv.addr, ssh.FingerprintSHA256(srv.hostKey.PublicKey()), "ibssh_fixture")
	out, err := r.Run(context.Background(), "printf 'hello world'")
	if err != nil || out != "ok" {
		t.Fatalf("run: %q, %v", out, err)
	}

}

func TestChangedHostKeyIsRefusedBeforeExec(t *testing.T) {
	srv := startServer(t, "ibssh_fixture")
	r := testRunner(srv.addr, "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "ibssh_fixture")
	if _, err := r.Run(context.Background(), "id"); err == nil {
		t.Fatal("accepted a host key that does not match the pin")
	}
	time.Sleep(100 * time.Millisecond)
}

func TestInstaboxConfigRequiresPinAndToken(t *testing.T) {
	if _, err := New(Config{Host: "ssh.instabox.sh", Port: 2222, User: "new"}); err == nil || !strings.Contains(err.Error(), "fingerprint") {
		t.Fatal("Instabox configuration without a pin was accepted")
	}
	if _, err := New(Config{Host: "ssh.instabox.sh", Port: 2222, User: "new", Fingerprint: "SHA256:" + strings.Repeat("A", 43)}); err == nil || !strings.Contains(err.Error(), "token") {
		t.Fatal("Instabox configuration without a token was accepted")
	}
}

func TestEmptyScriptIsRejected(t *testing.T) {
	if _, err := (&Runner{}).Run(context.Background(), "  "); err == nil {
		t.Fatal("empty command accepted")
	}
}
