/**
 * SearchConfig.test.tsx — search provider settings page.
 *
 * Covers the search-source hint introduced for #109:
 *   - no provider configured → anonymous Parallel is active
 *   - a provider configured → it is shown as the current search source
 */

import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { App } from "antd";

vi.mock("../../../api/modules/env", () => ({
  envsApi: {
    listEnvs: vi.fn(),
    batchSaveEnvs: vi.fn(),
    deleteEnv: vi.fn(),
  },
}));

import { envsApi } from "../../../api/modules/env";
import searchApi from "../../../api";
import SearchConfigPage from "./index";

const api = vi.mocked(envsApi, true);

function envResp(keys: string[]) {
  return keys.map((key, i) => ({ key, value: `v${i}` })) as never;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("<SearchConfigPage />", () => {
  it("shows the built-in search hint when no provider is configured", async () => {
    api.listEnvs.mockResolvedValue(envResp([]));

    render(<SearchConfigPage />);
    await waitFor(() => expect(api.listEnvs).toHaveBeenCalled());

    expect(
      await screen.findByText("当前搜索源：Parallel Search（无需 API Key）"),
    ).toBeInTheDocument();
  });

  it("shows the configured provider as the current search source", async () => {
    api.listEnvs.mockResolvedValue(envResp(["TAVILY_API_KEY"]));

    render(<SearchConfigPage />);
    await waitFor(() => expect(api.listEnvs).toHaveBeenCalled());

    expect(await screen.findByText("当前搜索源：Tavily")).toBeInTheDocument();
  });

  it("probes Parallel without a key and saves an empty key", async () => {
    api.listEnvs.mockResolvedValue(envResp(["PARALLEL_API_KEY"]));
    api.batchSaveEnvs.mockResolvedValue(envResp([]));
    const probe = vi.spyOn(searchApi, "testSearch").mockResolvedValue({
      success: true,
      provider_id: "parallel",
      response_time_ms: 1,
    });

    render(
      <App>
        <SearchConfigPage />
      </App>,
    );
    await screen.findByText("当前搜索源：Parallel Search");
    fireEvent.click(screen.getByRole("button", { name: "common.edit" }));
    const drawer = within(await screen.findByRole("dialog"));
    fireEvent.change(drawer.getByLabelText("PARALLEL_API_KEY"), {
      target: { value: "" },
    });
    fireEvent.click(
      drawer.getByRole("button", { name: "advancedSettings.search.probe" }),
    );
    await waitFor(() =>
      expect(probe).toHaveBeenCalledWith("parallel", { PARALLEL_API_KEY: "" }),
    );
    fireEvent.click(drawer.getByRole("button", { name: "common.save" }));
    await waitFor(() => expect(api.batchSaveEnvs).toHaveBeenCalledWith({}));
    probe.mockRestore();
  });
});
