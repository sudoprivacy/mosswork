package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"

	"github.com/pkg/errors"
)

type projectFolder struct {
	ID      string `json:"id"`
	Name    string `json:"name"`
	Path    string `json:"path"`
	Agent   string `json:"agent_id,omitempty"`
	Missing bool   `json:"missing,omitempty"`
}

type projectCatalog struct {
	Recent  []projectFolder          `json:"recent"`
	Threads map[string]projectFolder `json:"threads"`
}

// Caller holds companyMu for catalog updates. Only the native picker supplies paths.
func readProjects(state string) (projectCatalog, error) {
	c := projectCatalog{Threads: map[string]projectFolder{}}
	data, err := os.ReadFile(filepath.Join(state, "projects.json"))
	if os.IsNotExist(err) {
		return c, nil
	}
	if err != nil || json.Unmarshal(data, &c) != nil || c.Threads == nil {
		return c, errors.New("project_binding_required")
	}
	return c, nil
}

func (c projectCatalog) save(state string, p projectFolder) error {
	c.Recent = slices.DeleteFunc(c.Recent, func(item projectFolder) bool { return item.Path == p.Path || item.ID == p.ID })
	p.Agent = ""
	c.Recent = append([]projectFolder{p}, c.Recent[:min(7, len(c.Recent))]...)
	data, err := json.Marshal(c)
	if err != nil {
		return err
	}
	if err = os.MkdirAll(state, 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(state, ".projects-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(data)
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(f.Name(), filepath.Join(state, "projects.json"))
}

func (p projectFolder) available() bool {
	actual, err := filepath.EvalSymlinks(p.Path)
	if err != nil || actual != p.Path {
		return false
	}
	info, err := os.Stat(actual)
	return err == nil && info.IsDir()
}

func insideFolder(root, path string) bool {
	rel, err := filepath.Rel(root, path)
	return err == nil && filepath.IsLocal(rel)
}

func (a *App) projectStateLocked() (string, error) {
	if a.company == nil || a.workspaceGrant == nil || a.workspacePath == "" {
		return "", errors.New("workspace_authorization_required")
	}
	identity, _, err := a.company.RuntimeIdentity()
	if err != nil {
		return "", err
	}
	return companyStateDir(a.companyURL, identity.OwnerUserID), nil
}

func (a *App) projectAction(nonce, base string, raw json.RawMessage) (any, error) {
	var input struct {
		Choose bool   `json:"choose"`
		Thread string `json:"thread_id"`
		Agent  string `json:"agent_id"`
	}
	if json.Unmarshal(raw, &input) != nil {
		return nil, errors.New("project_binding_required")
	}
	a.companyMu.Lock()
	state, err := a.projectStateLocked()
	epoch := a.runtimeEpoch
	a.companyMu.Unlock()
	if err != nil {
		return nil, err
	}
	path := ""
	if input.Choose {
		if !a.workspaceBusy.CompareAndSwap(false, true) {
			return nil, errors.New("busy")
		}
		defer a.workspaceBusy.Store(false)
		title := "授权此会话使用已有目录 · 终端使用当前系统用户权限"
		if a.store.get().Locale == LocaleEN {
			title = "Authorize this folder for the conversation · Terminal uses your OS permissions"
		}
		path, err = a.app.Dialog.OpenFile().SetTitle(title).CanChooseFiles(false).CanChooseDirectories(true).ResolvesAliases(true).AttachToWindow(a.window).PromptForSingleSelection()
		if err != nil {
			return nil, errors.New("project_unavailable")
		}
		if path == "" {
			return nil, nil
		}
		path, err = filepath.EvalSymlinks(path)
		home := mossworkHome()
		if resolved, e := filepath.EvalSymlinks(home); e == nil {
			home = resolved
		}
		if err != nil || !filepath.IsAbs(path) || filepath.Dir(path) == path || insideFolder(path, home) || insideFolder(filepath.Join(home, "company-runtime"), path) {
			return nil, errors.New("runtime_data_must_be_outside_project")
		}
	}
	a.companyMu.Lock()
	defer a.companyMu.Unlock()
	current, err := a.projectStateLocked()
	if err != nil || current != state || a.workspaceNonce != nonce || a.companyURL != base || epoch != a.runtimeEpoch {
		return nil, errors.New("runtime_scope_changed")
	}
	c, err := readProjects(state)
	if err != nil {
		return nil, err
	}
	p, ok := c.Threads[input.Thread]
	if input.Thread != "" && (!ok || p.Agent != input.Agent) {
		return nil, nil
	}
	if !input.Choose {
		if input.Thread != "" {
			p.Missing = !p.available()
			return p, nil
		}
		for i, item := range c.Recent {
			c.Recent[i].Missing = !item.available()
		}
		return c.Recent, nil
	}
	if input.Thread != "" {
		if p.available() {
			return nil, errors.New("project_binding_required")
		}
	} else {
		var id [16]byte
		if _, err = rand.Read(id[:]); err != nil {
			return nil, err
		}
		p.ID = "folder_" + hex.EncodeToString(id[:])
	}
	p.Path, p.Name = path, filepath.Base(path)
	if !p.available() {
		return nil, errors.New("project_unavailable")
	}
	if input.Thread != "" {
		c.Threads[input.Thread] = p
	}
	if err = c.save(state, p); err != nil {
		return nil, err
	}
	return p, nil
}

func (a *App) projectForThreadLocked(thread string) (projectFolder, error) {
	if a.company == nil {
		return projectFolder{}, nil
	}
	state, err := a.projectStateLocked()
	if err != nil {
		return projectFolder{}, err
	}
	c, err := readProjects(state)
	if err != nil {
		return projectFolder{}, err
	}
	p := c.Threads[thread]
	if p.ID != "" && !p.available() {
		return p, errors.New("project_unavailable")
	}
	return p, nil
}

// A history receipt must still pass the regular file and digest checks.
func (a *App) artifactRootLocked(path string) string {
	if insideFolder(a.workspacePath, path) {
		return a.workspacePath
	}
	state, err := a.projectStateLocked()
	if err == nil {
		c, err := readProjects(state)
		if err == nil {
			for _, p := range c.Threads {
				if insideFolder(p.Path, path) && p.available() {
					return p.Path
				}
			}
		}
	}
	return a.workspacePath
}
