import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";

async function openFifo(user: ReturnType<typeof userEvent.setup>) {
  const select = screen.getByTestId("sample-select");
  await user.selectOptions(select, within(select).getByRole("option", { name: /FIFO mutant, real Verilator run/ }));
  await screen.findByTestId("run-title");
}

describe("how to read a report (phase 4)", () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it("is shown with the first report and stays dismissed", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<App />);
    expect(screen.queryByTestId("howto")).not.toBeInTheDocument(); // no report yet
    await openFifo(user);
    const strip = screen.getByTestId("howto");
    expect(strip).toHaveTextContent("Ranked suspects");
    expect(strip).toHaveTextContent("evidence, not proof");
    expect(strip).toHaveTextContent("Mutant: a design with an injected bug");
    await user.click(screen.getByTestId("howto-dismiss"));
    expect(screen.queryByTestId("howto")).not.toBeInTheDocument();
    unmount();
    render(<App />); // a later visit
    await openFifo(user);
    expect(screen.queryByTestId("howto")).not.toBeInTheDocument();
  });

  it("works when browser storage is blocked", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
    const user = userEvent.setup();
    render(<App />);
    await openFifo(user);
    await user.click(screen.getByTestId("howto-dismiss"));
    expect(screen.queryByTestId("howto")).not.toBeInTheDocument(); // dismissed for this session
  });
});

describe("hosted page: run it yourself", () => {
  it("lists three copyable commands", async () => {
    const user = userEvent.setup();
    render(<App hosted />);
    const box = screen.getByTestId("run-yourself");
    const commands = within(box).getAllByRole("listitem");
    expect(commands).toHaveLength(3);
    expect(commands[0]).toHaveTextContent("git clone https://github.com/akashmishra042006-lgtm/WaveRoot.git");
    expect(commands[2]).toHaveTextContent("uv run waveroot serve --dev");
    await user.click(within(commands[2]!).getByRole("button", { name: "Copy command" }));
    expect(await navigator.clipboard.readText()).toBe("uv run waveroot serve --dev");
  });
});
