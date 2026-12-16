import { render, waitFor } from "@testing-library/react";
import { expect, it } from "vitest";
import Markdown from "./index";

it.each([
  [String.raw`f$\frac{1}{2}$g`, String.raw`\frac{1}{2}`, false],
  ["$$\nE=mc^2\n$$", "E=mc^2", true],
  [String.raw`\(x_i^*\)`, "x_i^*", false],
  ["\\[\nE=mc^2\n\\]", "E=mc^2", true],
])("renders formula source %s", async (content, formula, display) => {
  const { container } = render(<Markdown content={content} />);

  await waitFor(() => {
    const math = container.querySelector(".katex");
    expect(math?.querySelector("annotation")).toHaveTextContent(formula);
    expect(Boolean(math?.closest(".katex-display"))).toBe(display);
  });
});

it("preserves code and escaped delimiters next to formulas", async () => {
  const code = String.raw`\(x_i^*\)`;
  const content = [
    String.raw`\(y^2\)`,
    "`" + code + "`",
    "```tex\n" + code + "\n```",
    String.raw`\\(z^2\\)`,
  ].join("\n\n");
  const { container } = render(<Markdown content={content} />);

  await waitFor(() => {
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector(".katex annotation")).toHaveTextContent(
      "y^2",
    );
  });
  expect(container.querySelector("p code")).toHaveTextContent(code);
  expect(container.querySelector("pre code")).toHaveTextContent(code);
  expect(container).toHaveTextContent(String.raw`\(z^2\)`);
});

it("keeps standalone equals and plus signs inside display math", async () => {
  const formula = [String.raw`\text{总和}`, "=", "x", "+", "y"].join("\n");
  const content = "Example\n\n\\[\n" + formula + "\n\\]\n\nNext paragraph";
  const { container } = render(<Markdown content={content} />);

  await waitFor(() => {
    expect(
      container.querySelector(".katex-display annotation")?.textContent,
    ).toBe(formula);
  });
  expect(container.querySelector("h1")).toBeNull();
  expect(container.querySelector("ul")).toBeNull();
  expect(container.querySelector("p:last-child")).toHaveTextContent(
    "Next paragraph",
  );
});

it("keeps Markdown lists after an unclosed display delimiter", async () => {
  const { container } = render(
    <Markdown content={"\\(x^2\\)\n\n\\[\n\n- 列表项"} />,
  );

  await waitFor(() => {
    expect(container.querySelector(".katex annotation")).toHaveTextContent(
      "x^2",
    );
    expect(container.querySelector("li")).toHaveTextContent("列表项");
  });
});

it("renders a streamed formula as soon as its delimiters are complete", async () => {
  const { container, rerender } = render(
    <Markdown content={String.raw`\(x^2`} isStreaming />,
  );
  expect(container.querySelector(".katex")).toBeNull();

  rerender(<Markdown content={String.raw`\(x^2\)`} isStreaming />);
  await waitFor(() => {
    expect(container.querySelector(".katex annotation")).toHaveTextContent(
      "x^2",
    );
  });
});
