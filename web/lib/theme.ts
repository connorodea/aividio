/** Runs before paint (inline in <head>) so the first frame already has the right theme. */
export const THEME_SCRIPT = `(function(){try{var p=localStorage.getItem("vs-theme");var d=p==="dark"||(p!=="light"&&window.matchMedia("(prefers-color-scheme: dark)").matches);if(d)document.documentElement.classList.add("dark")}catch(e){}})()`;
