import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ClientDownloads from "./ClientDownloads";

vi.mock("../../api/modules/root", () => ({
  rootApi: { getClientDownloads: async () => ({ version: "1.0" }) },
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en" } }),
}));

const prefix = "login.clientDownloads.";
const challenge = {
  challenge_id: "first",
  captcha: { provider: "image" },
  image: "data:image/png;base64,AA==",
};
const asJson = (value: unknown) => new Response(JSON.stringify(value));

afterEach(() => vi.restoreAllMocks());

describe("installer verification", () => {
  it("requests a challenge only after choosing a platform, then downloads a verified installer", async () => {
    const fetch = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(asJson(challenge))
      .mockResolvedValueOnce(
        asJson({
          url: "/api/auth/client-downloads/windows?version=1.0&ticket=T",
        }),
      );
    let downloadedPath = "";
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      downloadedPath = this.pathname + this.search;
    });
    render(<ClientDownloads />);
    const platform = await screen.findByRole("button", { name: /Windows/ });
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(platform);
    const input = await screen.findByRole("textbox", {
      name: prefix + "enterCode",
    });
    const submit = screen.getByRole("button", {
      name: prefix + "verifyDownload",
    });
    expect(submit).toBeDisabled();
    expect(fetch).toHaveBeenCalledWith(
      "/api/auth/client-downloads/challenge",
      expect.objectContaining({
        body: JSON.stringify({ platform: "windows", version: "1.0" }),
      }),
    );
    fireEvent.change(input, { target: { value: "AB32" } });
    fireEvent.click(submit);
    await waitFor(() =>
      expect(downloadedPath).toBe(
        "/api/auth/client-downloads/windows?version=1.0&ticket=T",
      ),
    );
    expect(fetch).toHaveBeenLastCalledWith(
      "/api/auth/client-downloads/verify",
      expect.objectContaining({
        body: JSON.stringify({ challenge_id: "first", captcha_token: "AB32" }),
      }),
    );
  });

  it("discards a rejected answer and respects Retry-After when refreshing", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(asJson(challenge))
      .mockResolvedValueOnce(new Response(null, { status: 403 }))
      .mockResolvedValueOnce(
        new Response(null, { status: 429, headers: { "Retry-After": "30" } }),
      );
    const download = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    render(<ClientDownloads />);
    fireEvent.click(await screen.findByRole("button", { name: /macOS/ }));
    fireEvent.change(await screen.findByRole("textbox"), {
      target: { value: "wrong" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: prefix + "verifyDownload" }),
    );
    expect(
      await screen.findByText(prefix + "verificationFailed"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    const refresh = screen.getByRole("button", {
      name: prefix + "refreshChallenge",
    });
    fireEvent.click(refresh);
    expect(
      await screen.findByText(prefix + "retrySeconds"),
    ).toBeInTheDocument();
    expect(refresh).toBeDisabled();
    expect(download).not.toHaveBeenCalled();
  });
});
