package main

import (
	"testing"
	"time"

	"github.com/wailsapp/wails/v3/pkg/application"
)

func TestSecondInstanceRestoresExistingWindow(t *testing.T) {
	for _, state := range []string{"visible", "tray", "minimised"} {
		t.Run(state, func(t *testing.T) {
			main := &fakeWindow{shown: state == "visible", hidden: state == "tray", minimised: state == "minimised"}
			settings := &fakeWindow{shown: true}
			ready := make(chan struct{})
			close(ready)
			options := desktopSingleInstanceOptions(ready, func() {
				restoreMainAfterDockClick(main, settings)
			})
			for range 3 {
				options.OnSecondInstanceLaunch(application.SecondInstanceData{})
			}
			if !main.shown || !main.focused || main.minimised || main.showCount != 3 {
				t.Fatalf("repeated launches did not restore the existing main window: %+v", main)
			}
			if !settings.hidden || settings.showCount != 0 {
				t.Fatalf("repeated launches must hide the settings overlay: %+v", settings)
			}
		})
	}
}

func TestSecondInstanceWaitsForWindowStartup(t *testing.T) {
	ready := make(chan struct{})
	restored := make(chan struct{}, 1)
	done := make(chan struct{})
	options := desktopSingleInstanceOptions(ready, func() { restored <- struct{}{} })
	go func() {
		options.OnSecondInstanceLaunch(application.SecondInstanceData{})
		close(done)
	}()
	select {
	case <-restored:
		t.Fatal("second launch tried to restore a window before startup")
	case <-time.After(50 * time.Millisecond):
	}
	close(ready)
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("second launch was lost during startup")
	}
	select {
	case <-restored:
	default:
		t.Fatal("second launch did not restore the window after startup")
	}
}
