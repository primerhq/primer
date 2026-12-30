/* What a page loads with <script src="/a/_client/primer.js"></script> to talk to primer.
 *
 * The page runs in a frame without an origin and without a session. The document around it, called the shell, has both. This script
 * asks the shell for a MessagePort, and every request goes over that port.
 */
(function () {
"use strict";
if (Object.hasOwn(window, "primer")) return;      // loaded twice: a second port would close the first

// The port: asked for at once, so a page need not wait until all of it has loaded.
const port = new Promise((resolve) => {
  function take(event) {
    if (event.source !== window.parent || event.data !== "primer-port" || !event.ports[0]) return;
    window.removeEventListener("message", take);
    const p = event.ports[0];
    p.onmessage = answered;
    resolve(p);
  }
  window.addEventListener("message", take);
  window.parent.postMessage("primer-hello", "*");
});

// Requests that wait for their answer, by id.
const waiting = new Map();
let last = 0;

function answered(event) {
  const { id, type, data, message } = event.data;
  const entry = waiting.get(id);
  if (!entry) return;
  waiting.delete(id);
  if (type === "error") entry.reject(new Error(message));
  else entry.resolve(data);
}

function ask(type, data) {
  if (window.parent === window) return Promise.reject(new Error("This page is not open in primer."));
  const id = ++last;
  return new Promise((resolve, reject) => {
    waiting.set(id, { resolve, reject });
    port.then((p) => p.postMessage({ id, type, data })).catch(reject);
  });
}

window.primer = Object.freeze({
  // Who is looking, as { name }; the name is null for a visitor who is not signed in.
  viewer: () => ask("viewer"),
});

// Every address below this one is a file of this page.
const own = new URL("/a/_content/" + location.pathname.split("/")[3] + "/", location.href).href;

function follow(address) {
  const url = new URL(address, document.baseURI);
  if (url.href.startsWith(own)) location.href = url.href;
  else ask("open", url.href).catch(() => {});
}

// A browser saves a file only for a link of the same origin. This frame has none, so it would open the file in place of the page.
async function save(address, name) {
  const answer = await fetch(address);
  if (!answer.ok) throw new Error("The file could not be read.");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await answer.blob());
  link.download = name || decodeURIComponent(new URL(address).pathname.split("/").pop());
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

// The frame can go to the files of the page only, and can open no window, so the shell opens other sites, after asking.
// Listening on window, last in line: a page that handles a link itself has done so by now.
window.addEventListener("click", (event) => {
  if (event.defaultPrevented || event.button !== 0) return;
  // Also the links of a picture: an area of an image map, and a link in an SVG.
  const link = event.composedPath().find((node) => node.matches && node.matches("a[href], area[href]"));
  if (!link || !URL.canParse(link.getAttribute("href"), document.baseURI)) return;
  const url = new URL(link.getAttribute("href"), document.baseURI);
  if (url.protocol !== "http:" && url.protocol !== "https:" && url.protocol !== "mailto:") return;
  if (url.href.startsWith(own) && link.hasAttribute("download")) {
    event.preventDefault();
    save(url.href, link.getAttribute("download")).catch((error) => console.error(error));
    return;
  }
  if (url.href.startsWith(own) && ["", "_self"].includes(link.getAttribute("target") || "")) return;
  event.preventDefault();
  follow(url.href);
});

// In this frame it would fail without a word.
window.open = (address) => {
  if (address) follow(address);
  return null;
};
})();
