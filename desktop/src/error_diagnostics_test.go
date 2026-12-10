package main

import (
	"context"
	"encoding/json"
	stderrors "errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"mosswork.desktop/internal/companyruntime"

	"github.com/pkg/errors"
)

func TestRuntimeTaskReceiptMatchesLiveError(t *testing.T) {
	result, err := translateRuntimeTaskErrors(json.RawMessage(`{
		"capabilities": ["local_approvals"],
		"active_tasks": [{
			"error_code": "company_model_timeout",
			"request_id": "server-1",
			"error_stage": "model.provider.idle"
		}, {"status": "completed"}]
	}`))
	if err != nil {
		t.Fatal(err)
	}
	var status struct {
		Capabilities []string            `json:"capabilities"`
		ActiveTasks  []map[string]string `json:"active_tasks"`
	}
	if err := json.Unmarshal(result, &status); err != nil {
		t.Fatal(err)
	}
	live := applyRuntimeErrorTranslation(companyruntime.Message{ErrorCode: "company_model_timeout"})
	task := status.ActiveTasks[0]
	if task["error"] != live.Error || task["error_code"] != live.ErrorCode ||
		task["request_id"] != "server-1" || task["error_stage"] != "model.provider.idle" ||
		status.ActiveTasks[1]["error"] != "" || len(status.Capabilities) != 1 {
		t.Fatalf("unexpected task status: %+v", status)
	}
}

func preparationFailure() error {
	return errors.Wrap(context.DeadlineExceeded, "runtime initialization failed")
}

func TestPreparationErrorsPreserveStackAndDeadlineCause(t *testing.T) {
	for _, err := range []error{
		errors.WithStack(&runtimePreparationError{cause: preparationFailure()}),
		errors.WithStack(&devicePreparationError{error: preparationFailure()}),
	} {
		if !stderrors.Is(err, context.DeadlineExceeded) {
			t.Fatal("preparation wrapper lost the deadline cause")
		}
		if strings.Contains(fmt.Sprintf("%v", err), "preparationFailure") {
			t.Fatal("normal error output exposed a private stack")
		}
		if !strings.Contains(formatDesktopError(err), "preparationFailure") {
			t.Fatal("private diagnostics lost the preparation origin stack")
		}
	}
}

func TestRuntimeCodesPreservePrivateTimeoutCause(t *testing.T) {
	for _, code := range []string{"task_result_unknown", "approval_result_unknown"} {
		err := errors.WithStack(&runtimeCodeError{code: code, cause: preparationFailure()})
		if err.Error() != code || fmt.Sprintf("%v", err) != code {
			t.Fatal("runtime mapping changed the public error code")
		}
		if !stderrors.Is(err, context.DeadlineExceeded) {
			t.Fatal("runtime mapping lost the timeout cause")
		}
		text := formatDesktopError(err)
		if !strings.Contains(text, "preparationFailure") || !strings.Contains(text, "context deadline exceeded") {
			t.Fatalf("runtime mapping lost the private timeout stack: %s", text)
		}
		got, _, retryable, _ := runtimeErrorMetadata(err)
		if got != code || retryable {
			t.Fatal("uncertain runtime result became retryable")
		}
	}
	remote := &companyruntime.RPCError{Reply: companyruntime.Message{
		ErrorCode: "device_rejected_before_task", RequestID: "remote-1", Stage: "task_acquire",
	}}
	err := errors.WithStack(&devicePreparationError{&runtimeCodeError{code: "device_session_expired", cause: remote}})
	code, stage, retryable, _ := runtimeErrorMetadata(err)
	var rpc *companyruntime.RPCError
	if code != "device_session_expired" || stage != "device_preparing" || !retryable || !stderrors.As(err, &rpc) {
		t.Fatal("device preparation mapping lost its behavior or remote diagnostic")
	}
}

func TestRuntimeLogUsesOnlyOperationContext(t *testing.T) {
	root := t.TempDir()
	t.Setenv("MOSSWORK_HOME", root)
	runtimeDiagnostic("task_execute", "request_failed", companyruntime.Message{
		RequestID: "ui-prompt", ThreadID: "thread-one", TaskID: "task-one",
	}, errors.New("original failure"))
	runtimeDiagnostic("runtime_exit", "disconnected", companyruntime.Message{})
	raw, err := os.ReadFile(filepath.Join(root, "company-runtime", "diagnostics", "runtime.log"))
	if err != nil {
		t.Fatal(err)
	}
	log := string(raw)
	for _, pattern := range []string{"request_id=ui-prompt", "thread_id=thread-one", "task_id=task-one", "original failure"} {
		if !strings.Contains(log, pattern) {
			t.Fatalf("log missing %q: %s", pattern, log)
		}
	}
	if strings.Count(log, "request_id=") != 1 {
		t.Fatalf("log assigned an ID to a process-wide failure: %s", log)
	}
}
