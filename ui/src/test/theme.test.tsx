import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { THEME_KEY, applyTheme, loadTheme } from "../theme";

afterEach(() => {
  window.localStorage.clear();
  vi.restoreAllMocks();
  delete document.documentElement.dataset.theme;
});

describe("colour theme", () => {
  it("is dark by default and toggles to light, remembering the choice", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<App />);
    const toggle = screen.getByTestId("theme-toggle");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(toggle).toHaveAttribute("aria-pressed", "false");

    await user.click(toggle);
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(window.localStorage.getItem(THEME_KEY)).toBe("light");

    unmount();
    render(<App />); // a returning visit starts in the chosen theme
    expect(document.documentElement.dataset.theme).toBe("light");
    await user.click(screen.getByTestId("theme-toggle"));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(window.localStorage.getItem(THEME_KEY)).toBe("dark");
  });

  it("works when browser storage is unavailable", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
    expect(loadTheme()).toBe("dark");
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByTestId("theme-toggle"));
    expect(document.documentElement.dataset.theme).toBe("light"); // for this visit only
  });

  it("turns transitions off only for the frame the theme changes in", async () => {
    applyTheme("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(document.documentElement.dataset.themeSwitching).toBe("");  // no fade between themes
    await new Promise((resolve) => window.requestAnimationFrame(() => resolve(null)));
    expect(document.documentElement.dataset.themeSwitching).toBeUndefined();  // hover fades work again
  });
});
