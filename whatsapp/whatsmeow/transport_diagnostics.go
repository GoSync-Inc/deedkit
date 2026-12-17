package main

import (
	"context"
	"errors"
	"io"
	"net"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/coder/websocket"
	waLog "go.mau.fi/whatsmeow/util/log"
)

// One per holder connection. The library's printf arguments can include nodes,
// addresses and close text. Never format them, retain them or forward them.
// The pinned socket logs a typed error before dispatching Disconnected.
// Unrecognized formats leave socket_read unobserved, including after upgrades.
type transportTrace struct {
	waLog.Logger
	mu              sync.Mutex
	read            string
	closeCode       int
	stream          string
	streamAt        time.Time
	keepAliveMisses atomic.Int64
}

func (t *transportTrace) Sub(name string) waLog.Logger {
	if name == "Socket" {
		return socketTrace{waLog.Noop, t}
	}
	return waLog.Noop
}

type socketTrace struct {
	waLog.Logger
	trace *transportTrace
}

func (s socketTrace) Errorf(format string, args ...any) {
	if format != "Error reading from websocket: %v" || len(args) != 1 {
		return
	}
	err, ok := args[0].(error)
	if !ok {
		return
	}
	kind, code := classifyRead(err)
	t := s.trace
	t.mu.Lock()
	defer t.mu.Unlock()
	t.read, t.closeCode = kind, code
}

func classifyRead(err error) (string, int) {
	if code := websocket.CloseStatus(err); code >= 1000 && code < 5000 {
		return "close_frame", int(code)
	}
	var timeout net.Error
	switch {
	case errors.Is(err, syscall.ECONNRESET):
		return "tcp_reset", 0
	case errors.Is(err, io.ErrUnexpectedEOF):
		return "unexpected_eof", 0
	case errors.Is(err, io.EOF):
		return "eof", 0
	case errors.Is(err, context.Canceled):
		return "canceled", 0
	case errors.Is(err, net.ErrClosed):
		return "local_close", 0
	case errors.As(err, &timeout) && timeout.Timeout():
		return "timeout", 0
	default:
		return "other", 0
	}
}

// whatsmeow handles 503 internally without emitting events.StreamError.
func (t *transportTrace) Warnf(format string, _ ...any) {
	if format == "Got 503 stream error, assuming automatic reconnect will handle it" {
		t.noteStream("503")
	}
}

func (t *transportTrace) Errorf(format string, _ ...any) {
	if format == "Unknown stream error: %s" {
		t.noteStream("other")
	}
}

func (t *transportTrace) noteStream(kind string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.stream, t.streamAt = kind, time.Now()
}

func (t *transportTrace) addFields(fields map[string]any) {
	t.mu.Lock()
	defer t.mu.Unlock()
	fields["keepalive_misses"] = t.keepAliveMisses.Load()
	fields["socket_read"] = "unobserved"
	if t.read != "" {
		fields["socket_read"] = t.read
	}
	if t.closeCode != 0 {
		fields["ws_close"] = t.closeCode
	}
	if t.stream != "" {
		fields["stream_error"] = t.stream
		fields["stream_age_ms"] = time.Since(t.streamAt).Milliseconds()
	}
}
