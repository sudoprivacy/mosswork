package main

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/wailsapp/wails/v3/pkg/application"
	"github.com/wailsapp/wails/v3/pkg/events"
)

// Run the native lock and IPC in separate processes without creating WebViews
// or starting a company runtime. Each duplicate must exit and notify the owner.
func TestWindowsSingleInstanceIPC(t *testing.T) {
	if role := os.Getenv("MOSSWORK_TEST_INSTANCE_ROLE"); role != "" {
		ready := make(chan struct{})
		var app *application.App
		launches := 0
		options := desktopSingleInstanceOptions(ready, func() {
			launches++
			fmt.Println("instance-restored")
			if launches == 3 {
				app.Quit()
			}
		})
		options.UniqueID = os.Getenv("MOSSWORK_TEST_INSTANCE_ID")
		app = application.New(application.Options{
			Name: "mosswork single instance test", SingleInstance: options,
			Windows: application.WindowsOptions{DisableQuitOnLastWindowClosed: true},
		})
		if role == "second" {
			t.Fatal("second process reached application startup")
		}
		if role == "restart" {
			fmt.Println("instance-reacquired")
			return
		}
		app.Event.OnApplicationEvent(events.Common.ApplicationStarted, func(_ *application.ApplicationEvent) {
			close(ready)
			fmt.Println("instance-ready")
		})
		if err := app.Run(); err != nil {
			t.Fatal(err)
		}
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	id := fmt.Sprintf("com.sudoprivacy.mosswork.test.%d.%d", os.Getpid(), time.Now().UnixNano())
	command := func(role string) *exec.Cmd {
		cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestWindowsSingleInstanceIPC$")
		cmd.Env = append(os.Environ(), "MOSSWORK_TEST_INSTANCE_ROLE="+role, "MOSSWORK_TEST_INSTANCE_ID="+id)
		return cmd
	}
	first := command("first")
	var stderr bytes.Buffer
	first.Stderr = &stderr
	stdout, err := first.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = first.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = first.Process.Kill() }()
	signals := make(chan string, 4)
	go func() {
		defer close(signals)
		scanner := bufio.NewScanner(stdout)
		for scanner.Scan() {
			if line := scanner.Text(); strings.HasPrefix(line, "instance-") {
				signals <- line
			}
		}
	}()
	waitFor := func(expected string) {
		t.Helper()
		select {
		case got := <-signals:
			if got != expected {
				t.Fatalf("native instance signal = %q, want %q", got, expected)
			}
		case <-ctx.Done():
			t.Fatalf("timed out waiting for %s", expected)
		}
	}
	waitFor("instance-ready")
	for range 3 {
		if output, err := command("second").CombinedOutput(); err != nil {
			t.Fatalf("duplicate process failed: %v\n%s", err, output)
		}
		waitFor("instance-restored")
	}
	if err = first.Wait(); err != nil {
		t.Fatalf("first process failed: %v\n%s", err, stderr.String())
	}
	if output, err := command("restart").CombinedOutput(); err != nil || !strings.Contains(string(output), "instance-reacquired") {
		t.Fatalf("client could not restart after the owner exited: %v\n%s", err, output)
	}
}
