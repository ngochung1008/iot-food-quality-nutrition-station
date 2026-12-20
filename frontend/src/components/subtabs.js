export function initSubtabs(rootEl, defaultKey, onSwitch) {
  const btns = Array.from(rootEl.querySelectorAll(".subtab-btn[data-subtab]"));
  const panels = Array.from(rootEl.querySelectorAll(".subtab-panel[data-subtab]"));
  if (!btns.length || !panels.length) return () => {};

  const activate = (key) => {
    const valid = panels.some((p) => p.dataset.subtab === key) ? key : panels[0].dataset.subtab;
    btns.forEach((b) => {
      const on = b.dataset.subtab === valid;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    panels.forEach((p) => {
      p.classList.toggle("is-hidden", p.dataset.subtab !== valid);
    });
    onSwitch?.(valid);
    return valid;
  };

  btns.forEach((b) => {
    b.addEventListener("click", () => activate(b.dataset.subtab));
  });
  activate(defaultKey || panels[0].dataset.subtab);
  return activate;
}
