package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/pkg/errors"
)

var companyCreateThreadTimeout = 30 * time.Second

func (a *App) companyCreateThread(nonce, base string, params json.RawMessage) (any, error) {
	var input struct {
		AgentID   string `json:"agent_id"`
		RequestID string `json:"request_id"`
		ProjectID string `json:"project_id"`
	}
	if err := json.Unmarshal(params, &input); err != nil || strings.TrimSpace(input.AgentID) == "" {
		return nil, errors.New("invalid_create_thread_request")
	}

	ctx, cancel := context.WithTimeout(context.Background(), companyCreateThreadTimeout)
	defer cancel()
	payload := map[string]any{
		"agent_id":       input.AgentID,
		"execution_mode": "local",
	}
	a.companyMu.Lock()
	if a.workspaceNonce != nonce || a.companyURL != base {
		a.companyMu.Unlock()
		return nil, errors.New("runtime_scope_changed")
	}
	client := a.company
	var selected projectFolder
	var state string
	if input.ProjectID != "" {
		var err error
		state, err = a.projectStateLocked()
		if err != nil {
			a.companyMu.Unlock()
			return nil, err
		}
		c, err := readProjects(state)
		if err != nil {
			a.companyMu.Unlock()
			return nil, err
		}
		for _, p := range c.Recent {
			if p.ID == input.ProjectID {
				selected = p
				break
			}
		}
		if selected.ID == "" || !selected.available() {
			a.companyMu.Unlock()
			return nil, errors.New("project_unavailable")
		}
		payload["project_id"] = selected.ID
	}
	a.companyMu.Unlock()
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	path := "/api/company-runtime/threads"
	if input.RequestID != "" {
		path += "?request_id=" + url.QueryEscape(input.RequestID)
	}
	status, response, err := client.CompanyPost(
		ctx,
		base,
		path,
		body,
		input.RequestID,
	)
	if err != nil {
		switch err.Error() {
		case "device_session_expired", "device_disconnected", "device_unpaired", "device_reconnecting_timeout":
			return nil, errors.WithStack(&devicePreparationError{err})
		}
		if input.RequestID != "" {
			return nil, errors.New("thread_create_unconfirmed")
		}
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(ctx.Err(), context.DeadlineExceeded) {
			return nil, errors.New("公司服务器响应超时，请重试")
		}
		return nil, errors.New("公司连接不可用，请重新连接")
	}
	if status < 200 || status >= 300 {
		if input.RequestID != "" && (status >= 500 || status == http.StatusRequestTimeout) {
			return nil, errors.New("thread_create_unconfirmed")
		}
		reason := companyThreadErrorReason(status, response)
		if status == http.StatusUnauthorized && reason == "device_session_expired" {
			return nil, errors.WithStack(&devicePreparationError{errors.New(reason)})
		}
		return nil, errors.New(reason)
	}
	var result map[string]any
	if err := json.Unmarshal(response, &result); err != nil {
		if input.RequestID != "" {
			return nil, errors.New("thread_create_unconfirmed")
		}
		return nil, errors.Wrapf(err, "company_runtime_invalid_response")
	}
	if selected.ID != "" {
		thread, _ := result["thread_id"].(string)
		if !forwardMediaID.MatchString(thread) || result["project_id"] != selected.ID {
			return nil, errors.New("project_binding_required")
		}
		a.companyMu.Lock()
		defer a.companyMu.Unlock()
		current, err := a.projectStateLocked()
		if err != nil || state != current || a.workspaceNonce != nonce || a.companyURL != base {
			return nil, errors.New("runtime_scope_changed")
		}
		c, err := readProjects(state)
		if err != nil {
			return nil, err
		}
		selected.Agent = input.AgentID
		if old, ok := c.Threads[thread]; ok && old != selected {
			return nil, errors.New("project_binding_required")
		}
		c.Threads[thread] = selected
		if err = c.save(state, selected); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func companyThreadErrorReason(status int, response []byte) string {
	var envelope struct {
		Error struct {
			Code    string         `json:"code"`
			Details map[string]any `json:"details"`
		} `json:"error"`
	}
	if json.Unmarshal(response, &envelope) == nil {
		if reason, ok := envelope.Error.Details["reason"].(string); ok && reason != "" {
			return reason
		}
		if envelope.Error.Code != "" {
			return envelope.Error.Code
		}
	}
	return fmt.Sprintf("company_runtime_http_%d", status)
}
