import { createContext, useContext, useMemo } from "react";

/** Dark is the default; light is the header toggle's alternative. */
export type Theme = "dark" | "light";
export const THEME_KEY = "waveroot.theme";

/** Browser storage may be unavailable (private windows, blocked site data). */
export function loadTheme(): Theme {
  try { return window.localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark"; } catch { return "dark"; }
}
export function saveTheme(theme: Theme): void {
  try { window.localStorage.setItem(THEME_KEY, theme); } catch { /* the choice lasts this visit only */ }
}
/** The stylesheet's light tokens apply under ``<html data-theme="light">``.
 * Transitions are off while the theme changes: otherwise a button's text
 * switches at once while its background fades, briefly showing the new text
 * colour on the old background (white on cyan, 1.7:1). */
export function applyTheme(theme: Theme): void {
  const root = document.documentElement;
  root.dataset.themeSwitching = "";
  root.dataset.theme = theme;
  void root.offsetHeight; // apply the new colours now, with transitions off
  const done = () => { delete root.dataset.themeSwitching; };
  if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(done);
  else done();
}

export const ThemeContext = createContext<Theme>("dark");

/** Resolved values of CSS colour tokens for canvas and SVG attributes, which
 * cannot use ``var()``; recomputed whenever the theme changes. */
export function useTokens<const K extends string>(names: readonly K[]): Record<K, string> {
  const theme = useContext(ThemeContext);
  const key = names.join(",");
  return useMemo(() => {
    const style = getComputedStyle(document.documentElement);
    return Object.fromEntries(names.map((n) => [n, style.getPropertyValue(`--${n}`).trim()])) as Record<K, string>;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [theme, key]);
}
