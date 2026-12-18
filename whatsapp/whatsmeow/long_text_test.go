package main

import (
	"context"
	"strings"
	"testing"
)

// spec: ANYM-1014
func TestPersonalTextLimit(t *testing.T) {
	req := textFixture()
	req.Text = strings.Repeat("😀", 32768)
	if _, err := sendText(context.Background(), req, sendFake(t)); err != nil {
		t.Fatal(err)
	}
	req.Text += "x"
	_, err := sendText(context.Background(), req, sendFake(t))
	requireError(t, err, "send_target_invalid")
}
