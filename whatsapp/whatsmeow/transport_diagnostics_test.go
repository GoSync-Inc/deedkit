package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/coder/websocket"
	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/socket"
	"go.mau.fi/whatsmeow/store"
)

// spec: ANYM-937
func TestHolderSocketCloseEvidence(t *testing.T) {
	// Use the pinned library's actual read pump against loopback. No WhatsApp session.
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := websocket.Accept(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		_ = c.Close(websocket.StatusServiceRestart, "private close text")
	}))
	defer server.Close()
	p := &Provider{serveMode: true}
	p.Client = p.runtimeClient(&store.Device{})
	fs := socket.NewFrameSocket(p.Client.Log.Sub("Socket"), server.Client())
	fs.URL = "ws" + strings.TrimPrefix(server.URL, "http")
	fs.HTTPHeaders = nil
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := fs.Connect(ctx); err != nil {
		t.Fatal(err)
	}
	defer fs.Close(0)
	for fs.IsConnected() {
		if ctx.Err() != nil {
			t.Fatal("close not observed")
		}
		time.Sleep(time.Millisecond)
	}
	record := disconnectRecord(t, p, "provider")
	if record["socket_read"] != "close_frame" || record["ws_close"] != float64(1012) {
		t.Fatalf("missing close evidence in %v", record)
	}
}

func disconnectRecord(t *testing.T, p *Provider, reason string) map[string]any {
	t.Helper()
	h := &holder{prov: p, provGen: 7, provSince: time.Now(), now: time.Now}
	f, err := os.CreateTemp(t.TempDir(), "events")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	old := os.Stderr
	func() {
		os.Stderr = f
		defer func() { os.Stderr = old }()
		h.closeProvider(reason)
	}()
	raw, err := os.ReadFile(f.Name())
	if err != nil || strings.Contains(string(raw), "private") {
		t.Fatal("unexpected diagnostic output")
	}
	var record map[string]any
	if json.Unmarshal(raw, &record) != nil || record["event"] != "holder.provider_disconnected" || record["generation"] != float64(7) || record["reason"] != reason {
		t.Fatal("expected one disconnect record")
	}
	return record
}

// spec: ANYM-937
func TestHolderTransportEvidenceBoundaries(t *testing.T) {
	for _, tc := range []struct {
		err  error
		want string
	}{
		{syscall.ECONNRESET, "tcp_reset"}, {io.EOF, "eof"}, {io.ErrUnexpectedEOF, "unexpected_eof"},
		{context.DeadlineExceeded, "timeout"}, {context.Canceled, "canceled"}, {net.ErrClosed, "local_close"},
		{errors.New("private peer and payload"), "other"},
	} {
		p := &Provider{serveMode: true}
		p.Client = p.runtimeClient(&store.Device{})
		p.Client.Log.Sub("Socket").Errorf("Error reading from websocket: %v", fmt.Errorf("private wrapper: %w", tc.err))
		got := disconnectRecord(t, p, "provider")
		if got["socket_read"] != tc.want || got["ws_close"] != nil {
			t.Fatalf("%s: %v", tc.want, got)
		}
	}
	p := &Provider{serveMode: true}
	p.Client = p.runtimeClient(&store.Device{})
	p.Client.Log.Sub("Recv").Errorf("Error reading from websocket: %v", io.EOF)
	p.Client.Log.Sub("Socket").Errorf("private %v", io.EOF)
	p.Client.Log.Sub("Socket").Errorf("Error reading from websocket: %v", "private")
	p.Client.DangerousInternals().HandleStreamError(context.Background(), &waBinary.Node{Attrs: waBinary.Attrs{"code": "503"}})
	got := disconnectRecord(t, p, "provider")
	if got["socket_read"] != "unobserved" || got["stream_error"] != "503" || got["stream_age_ms"] == nil {
		t.Fatal(got)
	}
	fresh := &Provider{serveMode: true}
	fresh.Client = fresh.runtimeClient(&store.Device{})
	if got := disconnectRecord(t, fresh, "provider"); got["stream_error"] != nil || got["socket_read"] != "unobserved" {
		t.Fatal(got)
	}
	planned := &Provider{serveMode: true}
	planned.Client = planned.runtimeClient(&store.Device{})
	planned.Client.Log.Sub("Socket").Errorf("Error reading from websocket: %v", io.EOF)
	if got := disconnectRecord(t, planned, "policy_expired"); got["socket_read"] != nil {
		t.Fatal(got)
	}
	child := &Provider{}
	if child.runtimeClient(&store.Device{}) == nil || child.trace != nil {
		t.Fatal("child mode changed")
	}
}
