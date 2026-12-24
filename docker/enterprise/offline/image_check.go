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

func receiptPath(cache, id, expected string) string {
	return filepath.Join(cache, "linux-amd64-"+id[7:]+"-"+expected[7:])
}

func recordReceipt(cache, id, expected, ref string) error {
	if cache == "" {
		return nil
	}
	if err := os.MkdirAll(cache, 0700); err != nil {
		return fmt.Errorf("cannot create receipt cache %s: %w", cache, err)
	}
	if err := os.WriteFile(receiptPath(cache, id, expected), []byte(ref), 0600); err != nil {
		return fmt.Errorf("cannot record verification receipt for %s: %w", ref, err)
	}
	return nil
}

// verify resolves the local image ID for ref. In fast mode it only inspects
// and checks a cached receipt: it never exports the image to recompute its
// config digest, so status and repeated checks stay cheap.
func verify(ref, expected, cache string, optional, fast bool) (string, error) {
	id, err := inspect(ref, optional)
	if err != nil || id == "" || id == expected {
		return id, err
	}
	// A content-addressed index/manifest ID cannot acquire a different config.
	// Cache only under the operator-owned installation directory.
	if cache != "" {
		if data, err := os.ReadFile(receiptPath(cache, id, expected)); err == nil && string(data) == ref {
			return id, nil
		}
	}
	if fast {
		return "", fmt.Errorf("%s is not verified yet (run the installer or upgrade once)", ref)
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
	if err := recordReceipt(cache, id, expected, ref); err != nil {
		return "", err
	}
	return id, nil
}

// verifyArchive records a receipt from the very archive docker load just
// consumed, avoiding a second full export of the image.
func verifyArchive(stream io.Reader, ref, expected, cache string) (string, error) {
	before, err := inspect(ref, false)
	if err != nil {
		return "", err
	}
	actual, err := archiveDigest(stream, ref)
	if err != nil {
		return "", err
	}
	if actual != expected {
		return "", fmt.Errorf("archive config %s does not match expected %s for %s", actual, expected, ref)
	}
	after, err := inspect(ref, false)
	if err != nil {
		return "", err
	}
	if before != after {
		return "", fmt.Errorf("image tag changed during verification: %s", ref)
	}
	if err := recordReceipt(cache, after, expected, ref); err != nil {
		return "", err
	}
	return after, nil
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

// Match lifecycle_package.py's ordered_roles without running the app image.
func installedRoles(record, settings string) (string, error) {
	data, err := os.ReadFile(record)
	if err != nil {
		return "", err
	}
	var roles []string
	if json.Unmarshal(data, &roles) != nil || len(roles) == 0 {
		return "", errors.New("invalid installed.json: expected a nonempty role list")
	}
	name := regexp.MustCompile(`^[a-z][a-z0-9-]{0,47}$`)
	installed := make(map[string]bool)
	for _, role := range roles {
		if !name.MatchString(role) || installed[role] {
			return "", errors.New("invalid or duplicate role in installed.json")
		}
		installed[role] = true
	}

	env, err := os.ReadFile(settings)
	if err != nil {
		return "", err
	}
	var workers []map[string]any
	for _, line := range strings.Split(string(env), "\n") {
		if value, ok := strings.CutPrefix(line, "WORKERS="); ok {
			value = strings.Trim(strings.TrimSpace(value), "'")
			if json.Unmarshal([]byte(value), &workers) != nil {
				return "", errors.New("invalid WORKERS in site settings")
			}
			break
		}
	}
	if workers == nil {
		return "", errors.New("missing WORKERS list in site settings")
	}
	order := []string{"pg", "communication", "control", "web", "edge"}
	reserved := map[string]bool{"im-migrate": true, "initialize": true}
	for _, role := range order {
		reserved[role] = true
	}
	for _, worker := range workers {
		id, ok := worker["id"].(string)
		if !ok || !name.MatchString(id) || reserved[id] {
			return "", errors.New("invalid, reserved or duplicate worker ID in WORKERS")
		}
		reserved[id] = true
		order = append(order, id)
	}
	var result []string
	for _, role := range order {
		if installed[role] {
			result = append(result, role)
		}
	}
	if len(result) != len(roles) {
		return "", errors.New("installed.json refers to an unknown role or missing worker")
	}
	return strings.Join(result, "\n"), nil
}

func run() (string, error) {
	roles := flag.Bool("installed-roles", false, "print installed roles in site order without Docker")
	optional := flag.Bool("optional", false, "allow a missing local tag")
	fast := flag.Bool("fast", false, "only inspect and check the receipt cache; never export the image")
	cache := flag.String("cache", "", "private verification receipt directory")
	running := flag.String("running", "", "actual image ID of a running container")
	archive := flag.String("archive", "", "print config digest for this tag from a docker save stream")
	verifyArchivePath := flag.String("verify-archive", "", "record a receipt from this docker save stream ('-' for stdin)")
	flag.Parse()
	if *roles {
		if flag.NArg() != 2 {
			return "", errors.New("usage: image-check --installed-roles installed.json SITE_ENV")
		}
		return installedRoles(flag.Arg(0), flag.Arg(1))
	}
	if *archive != "" {
		return archiveDigest(os.Stdin, *archive)
	}
	if *verifyArchivePath != "" {
		if flag.NArg() != 2 {
			return "", errors.New("usage: image-check --verify-archive - images.tsv ROLE")
		}
		ref, expected, err := lookup(flag.Arg(0), flag.Arg(1))
		if err != nil {
			return "", err
		}
		var stream io.Reader = os.Stdin
		if *verifyArchivePath != "-" {
			file, err := os.Open(*verifyArchivePath)
			if err != nil {
				return "", err
			}
			defer file.Close()
			stream = file
		}
		id, err := verifyArchive(stream, ref, expected, *cache)
		if err != nil {
			return "", fmt.Errorf("%s: %w", flag.Arg(1), err)
		}
		return id, nil
	}
	if flag.NArg() != 2 {
		return "", errors.New("usage: image-check [options] images.tsv ROLE")
	}
	ref, expected, err := lookup(flag.Arg(0), flag.Arg(1))
	if err != nil {
		return "", err
	}
	id, err := verify(ref, expected, *cache, *optional, *fast)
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
