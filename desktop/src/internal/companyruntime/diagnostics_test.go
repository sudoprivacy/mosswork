package companyruntime

import (
	stderrors "errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/pkg/errors"
)

func TestStderrStackPersistsWithSplitCredentialsRedacted(t *testing.T) {
	root := t.TempDir()
	d := newRuntimeDiagnostics([]string{"MOSSWORK_HOME=" + root})
	_, _ = d.Write([]byte("Traceback (most recent call last):\n  File worker.py, line 3\nRuntimeError: api_key=sec"))
	_, _ = d.Write([]byte("ret-sentinel\n"))
	d.flush()
	data, err := os.ReadFile(filepath.Join(root, "logs", "runtime-stderr.log"))
	if err != nil {
		t.Fatal(err)
	}
	text := string(data)
	if !strings.Contains(text, "Traceback") || !strings.Contains(text, "worker.py") || strings.Contains(text, "secret-sentinel") {
		t.Fatalf("invalid diagnostics: %s", text)
	}
}

func workerFailure() error {
	return errors.WithStack(&RPCError{Reply: Message{ErrorCode: "local_runtime_error", RequestID: "worker-1"}})
}

func TestRPCErrorStackPreservesPublicCodeAndOriginalType(t *testing.T) {
	err := workerFailure()
	if err.Error() != "local_runtime_error" {
		t.Fatal("stack wrapper changed the displayed error code")
	}
	var rpc *RPCError
	if !stderrors.As(err, &rpc) || rpc.Reply.RequestID != "worker-1" {
		t.Fatal("stack wrapper lost RPC metadata")
	}
	text := DiagnosticError(err)
	if !strings.Contains(text, "workerFailure") || !strings.Contains(text, "diagnostics_test.go:") {
		t.Fatalf("RPC origin stack missing: %s", text)
	}
}
