package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestProjectFolderPersistenceAndImport(t *testing.T) {
	state := t.TempDir()
	directory, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	p := projectFolder{ID: "folder_test", Path: directory, Agent: "expert", Name: filepath.Base(directory)}
	c, err := readProjects(state)
	if err != nil {
		t.Fatal(err)
	}
	c.Threads["thr_one"] = p
	c.Threads["thr_two"] = p
	if err = c.save(state, p); err != nil {
		t.Fatal(err)
	}
	c, err = readProjects(state)
	if err != nil || c.Threads["thr_one"] != p || c.Threads["thr_two"] != p || len(c.Recent) != 1 || !p.available() {
		t.Fatalf("invalid stored project %v %v", c, err)
	}
	if other, err := readProjects(t.TempDir()); err != nil || len(other.Threads) != 0 {
		t.Fatal("unexpected cross-account mapping")
	}
	root, err := os.OpenRoot(directory)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	file, err := saveForwardAttachment(root, directory, ".", "report.txt", []byte("report"))
	if err != nil || filepath.Dir(file.Path) != filepath.Join(directory, "inbound") {
		t.Fatalf("unexpected destination %v %v", file, err)
	}
	listing, _, _, err := browseThreadDirectory(filepath.Dir(directory), p.Name, "", false)
	if err != nil || listing.Root != directory || len(listing.Entries) != 1 || listing.Entries[0].Name != "inbound" {
		t.Fatalf("unexpected listing %v %v", listing, err)
	}
}
