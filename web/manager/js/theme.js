// Runs before the first paint (classic script), so a light page never flashes dark.
(() => {
  const read = (key) => {
    try {
      return JSON.parse(localStorage.getItem(`lmp.1.${key}`));
    } catch {
      return null;
    }
  };
  const root = document.documentElement;
  root.dataset.theme = read("theme") === "light" ? "light" : "dark";
  root.lang = read("lang") === "en" ? "en" : "zh-Hant-TW";
})();
