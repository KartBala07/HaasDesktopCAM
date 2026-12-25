// Theme (dark by default, light optional): localStorage "haascam.theme", <html data-theme>,
// color-scheme metadata and the top-bar toggle. Applies colours through CSS tokens only.

const KEY = "haascam.theme";
const DARK = "dark";
const LIGHT = "light";
const SVG_NS = "http://www.w3.org/2000/svg";

const ICONS = {
  // next theme is light: draw a sun
  light: "M8 5.2a2.8 2.8 0 1 0 .01 0z M8 1v2 M8 13v2 M1 8h2 M13 8h2 M3.1 3.1l1.4 1.4 M11.5 11.5l1.4 1.4 M12.9 3.1l-1.4 1.4 M4.5 11.5l-1.4 1.4",
  // next theme is dark: draw a moon
  dark: "M13.4 10.1A5.7 5.7 0 0 1 5.9 2.6 5.5 5.5 0 1 0 13.4 10.1z",
};

function normalise(value) {
  return value === LIGHT || value === DARK ? value : DARK;
}

function readStored() {
  try {
    return normalise(localStorage.getItem(KEY));
  } catch {
    return DARK;
  }
}

function writeStored(theme) {
  try {
    localStorage.setItem(KEY, theme);
  } catch {
    // storage unavailable: the theme still applies for this page
  }
}

function apply(theme) {
  const root = document.documentElement;
  root.dataset.theme = theme;
  root.style.colorScheme = theme;
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.setAttribute("content", theme);
}

function makeIcon(next) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("class", "icon theme-icon");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", ICONS[next]);
  svg.append(path);
  return svg;
}

function paint(button, theme) {
  if (!button) return;
  const next = theme === DARK ? LIGHT : DARK;
  const label = next === LIGHT ? "Light mode" : "Dark mode";
  button.replaceChildren(makeIcon(next), document.createElement("span"));
  button.lastChild.textContent = label;
  button.setAttribute("aria-label", `Switch to ${next} mode`);
  button.title = `Switch to ${next} mode`;
}

export function initTheme(button) {
  let theme = readStored();
  apply(theme);
  paint(button, theme);

  function setTheme(next, { save = true, notify = true } = {}) {
    next = normalise(next);
    if (next === theme) {
      apply(theme);
      paint(button, theme);
      return;
    }
    theme = next;
    if (save) writeStored(theme);
    apply(theme);
    paint(button, theme);
    if (notify) document.dispatchEvent(new CustomEvent("haascam:theme", { detail: { theme } }));
  }

  button?.addEventListener("click", () => setTheme(theme === DARK ? LIGHT : DARK));

  window.addEventListener("storage", (e) => {
    if (e.key === KEY) setTheme(e.newValue, { save: false, notify: true });
  });

  return {
    get theme() { return theme; },
    set: (value) => setTheme(value),
  };
}
