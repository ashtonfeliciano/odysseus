// Folds the backend's trailing "External operation ..." notes in assistant replies into one
// quiet <details> line (job O, 2026-12-10). Only the run of notes at the END of a reply is
// folded, so ordinary prose is never hidden; a failed or unknown outcome says so in the label.
const PHRASE = String.raw`External operation \S+ (?:reported (?:success|failure)|has an unknown outcome);`; // exact backend wording (src/agent_evidence.py)
const NOTE = new RegExp(PHRASE, "g");
const BAD = /reported failure|unknown outcome/;
const PROSE = /^(P|UL|OL|H[1-6]|BLOCKQUOTE|TABLE|PRE|HR)$/;

const START = new RegExp(`^${PHRASE}`);
const isNote = (el) => el?.tagName === "P" && START.test(el.textContent.trim());

function label(notes) {
  const text = notes.map((p) => p.textContent).join(" ");
  const n = (text.match(NOTE) || []).length || notes.length;
  const noun = `${n} tool ${n === 1 ? "result" : "results"}`;
  return BAD.test(text) ? `${noun}: check the notes` : `${noun} not independently verified`;
}

function fold(body) {
  let details = body.querySelector(":scope > details.reply-notes");
  const trailing = [];
  for (let el = body.lastElementChild; el && el !== details && isNote(el); el = el.previousElementSibling) {
    trailing.unshift(el);
  }
  if (!details && !trailing.length) return;
  if (!details) {
    details = document.createElement("details");
    details.className = "reply-notes";
    details.appendChild(document.createElement("summary"));
  }
  if (trailing.length) trailing[0].before(details);
  else if (details !== body.lastElementChild && PROSE.test(body.lastElementChild.tagName)) {
    body.appendChild(details); // keep the fold last, but never chase an element the app adds
  }
  for (const el of trailing) details.appendChild(el);
  const text = label([...details.children].filter((el) => el.tagName === "P"));
  // Write only on change: each write is a mutation that wakes the observer again.
  if (details.firstElementChild.textContent !== text) details.firstElementChild.textContent = text;
}

const pending = new Set();
let timer = 0;

function flush() {
  timer = 0;
  for (const body of pending) if (body.isConnected) fold(body);
  pending.clear();
}

new MutationObserver((records) => {
  for (const r of records) {
    const node = r.target.nodeType === 1 ? r.target : r.target.parentElement;
    const body = node?.closest?.(".msg-ai .body");
    if (body) pending.add(body);
    for (const added of r.addedNodes) {
      if (added.nodeType !== 1) continue;
      if (added.matches(".msg-ai .body")) pending.add(added);
      added.querySelectorAll(".msg-ai .body").forEach((b) => pending.add(b));
    }
  }
  // setTimeout, not requestAnimationFrame: rAF is paused in hidden tabs.
  if (pending.size && !timer) timer = setTimeout(flush, 80);
}).observe(document.body, { childList: true, subtree: true, characterData: true });

document.querySelectorAll(".msg-ai .body").forEach(fold);
