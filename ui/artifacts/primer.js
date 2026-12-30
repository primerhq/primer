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

// What went wrong is in `code`: "not-allowed" (the viewer said no, or no page may do it), "missing-item" (not in what this page asks for;
// `missing` says what), "signed-out", "gone" (the page was changed or taken back) or "unreachable".
class PrimerError extends Error {
  constructor(message, code = "failed", missing = []) {
    super(message);
    this.name = "PrimerError";
    this.code = code;
    this.missing = missing;
  }
}

// Requests that wait for their answer, by id: { resolve, reject, part }.
const waiting = new Map();
let last = 0;

function answered(event) {
  const { id, type, data, message, code, missing } = event.data;
  const entry = waiting.get(id);
  if (!entry) return;
  if (type === "part") {
    entry.part(data);
    return;
  }
  waiting.delete(id);
  if (type === "error") entry.reject(new PrimerError(message, code, missing));
  else entry.resolve(data);
}

// Answers what gives up on the request.
function send(type, data, entry, moved = []) {
  if (window.parent === window) {
    entry.reject(new PrimerError("This page is not open in primer."));
    return () => {};
  }
  const id = ++last;
  waiting.set(id, entry);
  port.then((p) => p.postMessage({ id, type, data }, moved)).catch(entry.reject);
  return () => {
    if (waiting.delete(id)) port.then((p) => p.postMessage({ id, type: "abort" }));
  };
}

const ask = (type, data) => new Promise((resolve, reject) => send(type, data, { resolve, reject }));

// `fetch` for primer's API, as the viewer: await primer.fetch("/v1/agents"). The viewer is asked on the first call.
async function call(input, init) {
  const request = new Request(input instanceof Request ? input : new URL(input, location.href), init);
  const { method, signal, url } = request;
  const body = method === "GET" || method === "HEAD" ? undefined : await request.arrayBuffer();
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    let answer;      // the body of the answer, once its status is here
    const fail = (error) => (answer ? answer.error(error) : reject(error));
    const giveUp = send("fetch", { path: url, method, headers: [...request.headers], body }, {
      part(piece) {
        if (answer) {
          answer.enqueue(piece);
          return;
        }
        const stream = new ReadableStream({
          start: (controller) => { answer = controller; },
          cancel: () => giveUp(),
        });
        resolve(new Response([204, 205, 304].includes(piece.status) ? null : stream, piece));
      },
      resolve: () => answer.close(),
      reject: fail,
    }, body ? [body] : []);
    signal.addEventListener("abort", () => {
      giveUp();
      fail(signal.reason);
    }, { once: true });
  });
}

window.primer = Object.freeze({
  // Who is looking, as { name }; the name is null for a visitor who is not signed in.
  viewer: () => ask("viewer"),
  fetch: call,
  // Ask the viewer again after a no, for example from a button of the page. Works on a click only.
  allow: () => ask("allow"),
  PrimerError,
});

// Every address below this one is a file of this page.
const own = new URL("/a/_content/" + location.pathname.split("/")[3] + "/", location.href).href;

function follow(address) {
  const url = new URL(address, document.baseURI);
  if (url.href.startsWith(own)) location.href = url.href;
  else ask("open", url.href).catch(() => {});
}

function fileName(address) {
  const name = new URL(address).pathname.split("/").pop();
  try {
    return decodeURIComponent(name);
  } catch {
    return name;      // a "%" that stands for itself
  }
}

// A browser saves a file only for a link of the same origin. This frame has none, so it would open the file in place of the page.
async function save(address, name) {
  const answer = await fetch(address);
  if (!answer.ok) throw new Error("The file could not be read.");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await answer.blob());
  link.download = name || fileName(address);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

// The frame can go to the files of the page only, and can open no window, so the shell opens other sites, after asking.
// Listening on window, last in line: a page that handles a link itself has done so by now.
window.addEventListener("click", (event) => {
  if (event.defaultPrevented || event.button !== 0) return;
  // Also the links of a picture: an area of an image map, and a link in an SVG, which older ones write as xlink:href.
  const link = event.composedPath().find((node) => node instanceof Element && node.matches("a[*|href], area[href]"));
  const address = link && (link.getAttribute("href") ?? link.getAttributeNS("http://www.w3.org/1999/xlink", "href"));
  if (!link || !URL.canParse(address, document.baseURI)) return;
  const url = new URL(address, document.baseURI);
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
