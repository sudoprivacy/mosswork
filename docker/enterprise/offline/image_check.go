// image-check verifies a local image before any code from that image can run.
// Build with the standard library only; offline hosts need just Docker and Bash.
package main

import (
	"archive/tar"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
)

var digest = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

type platform struct {
	OS           string
	Architecture string
}

func (p platform) supported() bool { return p.OS == "linux" && p.Architecture == "amd64" }

type entry struct {
	Config   string
	RepoTags []string
	Layers   []string
}

// Both Docker archive layouts have manifest.json. Config is the original
// content-addressed JSON, not the .Config fragment returned by inspect.
func archiveDigest(r io.Reader, ref string) (string, error) {
	tr := tar.NewReader(r)
	var entries []entry
	seen := map[string]bool{}
	configs := map[string]string{}
	for {
		h, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return "", err
		}
		if !h.FileInfo().Mode().IsRegular() {
			continue
		}
		name := strings.TrimPrefix(h.Name, "./")
		if seen[name] {
			return "", fmt.Errorf("duplicate archive entry %q", name)
		}
		seen[name] = true
		// Docker may write the config before manifest.json. Skip large blobs.
		if h.Size > 16<<20 || (name != "manifest.json" && !strings.HasSuffix(name, ".json") && !strings.HasPrefix(name, "blobs/sha256/")) {
			continue
		}
		data, err := io.ReadAll(tr)
		if err != nil {
			return "", err
		}
		if name == "manifest.json" {
			if err := json.Unmarshal(data, &entries); err != nil {
				return "", err
			}
			continue
		}
		var p platform
		if json.Unmarshal(data, &p) != nil || !p.supported() {
			continue
		}
		hex := fmt.Sprintf("%x", sha256.Sum256(data))
		if name == hex+".json" || name == "blobs/sha256/"+hex {
			configs[name] = "sha256:" + hex
		}
	}
	// Consume the CLI's trailing tar padding before waiting for docker save.
	if _, err := io.Copy(io.Discard, r); err != nil {
		return "", err
	}
	var result string
	for _, e := range entries {
		for _, tag := range e.RepoTags {
			if strings.TrimPrefix(tag, "docker.io/") != strings.TrimPrefix(ref, "docker.io/") {
				continue
			}
			if result != "" {
				return "", fmt.Errorf("ambiguous saved tag %s", ref)
			}
			result = configs[strings.TrimPrefix(e.Config, "./")]
			if result == "" {
				return "", fmt.Errorf("missing or invalid linux/amd64 config for %s", ref)
			}
			for _, layer := range e.Layers {
				if !seen[strings.TrimPrefix(layer, "./")] {
					return "", fmt.Errorf("missing layer %s", layer)
				}
			}
		}
	}
	if result == "" {
		return "", fmt.Errorf("missing saved tag %s", ref)
	}
	return result, nil
}

func inspect(ref string, optional bool) (string, error) {
	raw, err := exec.Command("docker", "image", "inspect", ref).Output()
	if err != nil {
		var failure *exec.ExitError
		if errors.As(err, &failure) {
			msg := strings.TrimSpace(string(failure.Stderr))
			if optional && (msg == "Error response from daemon: No such image: "+ref || msg == "Error: No such image: "+ref) {
				return "", nil
			}
			return "", fmt.Errorf("cannot inspect %s: %s", ref, msg)
		}
		return "", err
	}
	var rows []struct {
		ID string
		platform
	}
	if json.Unmarshal(raw, &rows) != nil || len(rows) != 1 || !digest.MatchString(rows[0].ID) || !rows[0].supported() {
		return "", fmt.Errorf("expected one linux/amd64 image with a full ID for %s", ref)
	}
	return rows[0].ID, nil
}

func savedConfig(ref string) (string, error) {
	cmd := exec.Command("docker", "image", "save", "--platform=linux/amd64", ref)
	cmd.Stderr = os.Stderr
	stream, err := cmd.StdoutPipe()
	if err != nil {
		return "", err
	}
	if err = cmd.Start(); err != nil {
		return "", err
	}
	config, err := archiveDigest(stream, ref)
	stream.Close()
	exit := cmd.Wait()
	if err != nil {
		return "", err
	}
	return config, exit
}

func verify(ref, expected, cache string, optional bool) (string, error) {
	id, err := inspect(ref, optional)
	if err != nil || id == "" || id == expected {
		return id, err
	}
	// A content-addressed index/manifest ID cannot acquire a different config.
	// Cache only under the operator-owned installation directory.
	receipt := filepath.Join(cache, "linux-amd64-"+id[7:]+"-"+expected[7:])
	if cache != "" {
		if data, err := os.ReadFile(receipt); err == nil && string(data) == ref {
			return id, nil
		}
	}
	actual, err := savedConfig(ref)
	if err != nil {
		return "", fmt.Errorf("config unavailable for %s (ID %s, expected %s): %w", ref, id, expected, err)
	}
	if actual != expected {
		return "", fmt.Errorf("image tag collision %s (ID %s, config %s, expected %s)", ref, id, actual, expected)
	}
	after, err := inspect(ref, false)
	if err != nil {
		return "", err
	}
	if id != after {
		return "", fmt.Errorf("image tag changed during verification: %s", ref)
	}
	if cache != "" && os.MkdirAll(cache, 0700) == nil {
		_ = os.WriteFile(receipt, []byte(ref), 0600)
	}
	return id, nil
}

func lookup(path, role string) (string, string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return "", "", err
	}
	ref, expected := "", ""
	for _, line := range strings.Split(string(data), "\n") {
		row := strings.Fields(line)
		if len(row) == 0 || row[0] != role {
			continue
		}
		if ref != "" || len(row) != 3 || strings.HasPrefix(row[1], "-") || !digest.MatchString(row[2]) {
			return "", "", fmt.Errorf("invalid or duplicate %s image", role)
		}
		ref, expected = row[1], row[2]
	}
	if ref == "" {
		return "", "", fmt.Errorf("missing %s image", role)
	}
	return ref, expected, nil
}

func run() (string, error) {
	optional := flag.Bool("optional", false, "allow a missing local tag")
	cache := flag.String("cache", "", "private verification receipt directory")
	running := flag.String("running", "", "actual image ID of a running container")
	archive := flag.String("archive", "", "print config digest for this tag from a docker save stream")
	flag.Parse()
	if *archive != "" {
		return archiveDigest(os.Stdin, *archive)
	}
	if flag.NArg() != 2 {
		return "", errors.New("usage: image-check [options] images.tsv ROLE")
	}
	ref, expected, err := lookup(flag.Arg(0), flag.Arg(1))
	if err != nil {
		return "", err
	}
	id, err := verify(ref, expected, *cache, *optional)
	if err != nil {
		return "", fmt.Errorf("%s: %w", flag.Arg(1), err)
	}
	if *running != "" && *running != id && *running != expected {
		return "", fmt.Errorf("container image %s does not match %s (ID %s, config %s)", *running, ref, id, expected)
	}
	return id, nil
}

func main() {
	id, err := run()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if id != "" {
		fmt.Println(id)
	}
}
