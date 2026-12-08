package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"

	"github.com/pkg/errors"
	"github.com/wailsapp/wails/v3/pkg/application"
	"github.com/wailsapp/wails/v3/pkg/events"
)

type ErrorLogLocation struct {
	ID     string `json:"id"`
	Kind   string `json:"kind"`
	Path   string `json:"path"`
	Exists bool   `json:"exists"`
}

func errorLogLocations() ([]ErrorLogLocation, error) {
	home, err := filepath.Abs(mossworkHome())
	if err != nil {
		return nil, errors.WithStack(err)
	}
	locations := []ErrorLogLocation{
		{ID: "desktop", Kind: "desktop", Path: filepath.Join(home, "company-runtime", "diagnostics")},
		{ID: "local", Kind: "local", Path: filepath.Join(home, "logs")},
	}
	accounts := filepath.Join(home, "company-runtime", "accounts")
	entries, err := os.ReadDir(accounts)
	if err != nil && !os.IsNotExist(err) {
		return nil, errors.Wrap(err, "list runtime log locations")
	}
	for _, entry := range entries {
		if entry.IsDir() {
			locations = append(locations, ErrorLogLocation{
				ID: "runtime:" + entry.Name(), Kind: "runtime", Path: filepath.Join(accounts, entry.Name(), "logs"),
			})
		}
	}
	for i := range locations {
		info, err := os.Stat(locations[i].Path)
		if err != nil && !os.IsNotExist(err) {
			return nil, errors.Wrap(err, "check log location")
		}
		locations[i].Exists = err == nil && info.IsDir()
	}
	return locations, nil
}

// Only the dedicated local log window can inspect paths or open log folders.
func (a *App) requireErrorLogWindow(ctx context.Context) error {
	a.errorLogsMu.Lock()
	defer a.errorLogsMu.Unlock()
	caller, ok := ctx.Value(application.WindowKey).(application.Window)
	if !ok || caller == nil || a.errorLogsWindow == nil || caller.ID() != a.errorLogsWindow.ID() {
		return errors.New("error logs require the native log window")
	}
	return nil
}

func (a *App) GetErrorLogLocations(ctx context.Context) ([]ErrorLogLocation, error) {
	if err := a.requireErrorLogWindow(ctx); err != nil {
		return nil, err
	}
	return errorLogLocations()
}

func (a *App) ShowErrorLogs(ctx context.Context) error {
	a.updateMu.Lock()
	caller, ok := ctx.Value(application.WindowKey).(application.Window)
	allowed := ok && caller != nil && a.updateWindow != nil && caller.ID() == a.updateWindow.ID()
	a.updateMu.Unlock()
	if !allowed || a.app == nil {
		return errors.New("error logs must be opened from the native About window")
	}
	a.errorLogsMu.Lock()
	defer a.errorLogsMu.Unlock()
	title := "Error logs"
	if a.store.get().Locale == LocaleZH {
		title = "错误日志"
	}
	if a.errorLogsWindow == nil {
		a.errorLogsWindow = a.app.Window.NewWithOptions(application.WebviewWindowOptions{
			Name: "desktop-error-logs", Title: title,
			Width: 640, Height: 580, URL: "/error-logs.html",
			BackgroundColour: desktopBackgroundColour(a.app.Env.IsDarkMode()),
		})
		a.errorLogsWindow.RegisterHook(events.Common.WindowClosing, func(event *application.WindowEvent) {
			event.Cancel()
			a.errorLogsWindow.Hide()
		})
	}
	a.errorLogsWindow.SetTitle(title)
	a.errorLogsWindow.Show()
	a.errorLogsWindow.Focus()
	a.app.Event.Emit("desktop:error-logs:refresh")
	return nil
}

func (a *App) OpenErrorLogFolder(ctx context.Context, id string) error {
	locations, err := a.GetErrorLogLocations(ctx)
	if err != nil {
		return err
	}
	// Resolve an ID from the current list, never a caller-supplied filesystem path.
	for _, location := range locations {
		if location.ID != id || !location.Exists {
			continue
		}
		var command *exec.Cmd
		switch runtime.GOOS {
		case "windows":
			command = exec.Command("explorer.exe", location.Path)
		case "darwin":
			command = exec.Command("/usr/bin/open", location.Path)
		default:
			command = exec.Command("xdg-open", location.Path)
		}
		if err := command.Start(); err != nil {
			return errors.Wrap(err, "open error log folder")
		}
		return errors.WithStack(command.Process.Release())
	}
	return errors.New("error log folder is unavailable")
}
