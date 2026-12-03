// The documents panel: the tenant's documents with their chunk counts, drag-and-drop upload and delete
// (admins only), a status pill per upload polled every 1.5 s, and a checkbox per document that
// restricts the chat's search to the checked documents.
import { apiFetch, apiJson } from "./api.js";
import { getCurrentUser } from "./auth.js";
import { $, formatBytes, formatDate, toast } from "./ui.js";

const POLL_MS = 1500; // job status
const LIST_POLL_MS = 4000; // the list, while a document someone else uploaded is still processing
const DONE_ROW_MS = 2500; // how long a finished (done or failed) upload stays in the uploads list
const MAX_SELECTED = 50; // ChatRequest.doc_ids holds at most 50 ids
const UPLOAD_TYPES = new Set(["pdf", "docx", "md", "markdown", "txt"]); // the ingestion parsers
const ACTIVE = new Set(["uploading", "queued", "parsing", "embedding", "indexing"]);

let documents = []; // the last list from GET /api/documents (newest first)
const selected = new Set(); // ids of the documents checked to restrict search
const jobs = new Map(); // key (job_id, or a temporary key while uploading) -> upload row state
let generation = 0; // bumped on logout: answers and timers from the previous session are dropped
let listTimer = null;
let uploadCount = 0;

const isAdmin = () => getCurrentUser()?.role === "admin";
const extensionOf = (name) => (name.includes(".") ? name.split(".").pop().toLowerCase() : "");

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function pill(status) {
  return el("span", `pill pill-${status}`, status);
}

// ---------- the document list ----------

/** Fetch the tenant's documents and show them; resolves to the list ([] on failure, with a toast). */
export async function loadDocuments() {
  const gen = generation;
  let docs;
  try {
    docs = await apiJson("/api/documents");
  } catch (err) {
    if (gen === generation && err.status !== 401) toast(`Couldn't load the documents: ${err.message}`, "error");
    return [];
  }
  if (gen !== generation) return []; // logged out meanwhile
  documents = docs;
  const searchable = new Set(docs.filter((d) => d.status === "ready").map((d) => d.id));
  for (const id of selected) if (!searchable.has(id)) selected.delete(id);
  renderDocuments(docs);
  scheduleListRefresh(docs);
  return docs;
}

// A document that is processing without an upload row here (uploaded in another tab, or before a
// reload) has no job id to poll, so poll the list until it settles.
function scheduleListRefresh(docs) {
  clearTimeout(listTimer);
  const tracked = new Set(
    [...jobs.values()].filter((job) => ACTIVE.has(job.status)).map((job) => job.document_id),
  );
  if (docs.some((d) => d.status === "processing" && !tracked.has(d.id))) {
    listTimer = setTimeout(loadDocuments, LIST_POLL_MS);
  }
}

/** Show the documents; ones being uploaded in this tab appear in the uploads list until they're done. */
export function renderDocuments(docs) {
  const list = $("#document-list");
  const uploading = new Set(
    [...jobs.values()].filter((job) => ACTIVE.has(job.status)).map((job) => job.document_id),
  );
  const shown = docs.filter((doc) => !uploading.has(doc.id));
  const admin = isAdmin();
  if (!shown.length) {
    const note = admin ? "No documents yet. Drop files above to add some." : "No documents yet.";
    list.replaceChildren(...(uploading.size ? [] : [el("li", "empty-note", note)]));
  } else {
    list.replaceChildren(...shown.map((doc) => documentItem(doc, admin)));
  }
  renderScope();
}

function documentItem(doc, admin) {
  const item = el("li", "item doc-item");
  item.dataset.id = doc.id;

  const box = el("input");
  box.type = "checkbox";
  box.checked = selected.has(doc.id);
  box.disabled = doc.status !== "ready";
  box.title = box.disabled ? "Not searchable yet" : "Search only the checked documents";
  box.setAttribute("aria-label", `Search ${doc.filename}`);
  box.addEventListener("change", () => toggleSelected(doc.id, box));

  const main = el("span", "item-main");
  const title = el("span", "item-title", doc.filename);
  const details = [doc.file_type.toUpperCase(), formatBytes(doc.size_bytes), `uploaded ${formatDate(doc.created_at)}`];
  title.title = `${doc.filename}\n${details.join(" · ")}`;
  const meta = el("span", "item-meta");
  if (doc.status === "failed") {
    meta.classList.add("error");
    meta.textContent = doc.error || "Indexing failed";
    meta.title = meta.textContent;
  } else {
    const parts = [`${doc.chunk_count} ${doc.chunk_count === 1 ? "chunk" : "chunks"}`];
    if (doc.pages) parts.push(`${doc.pages} ${doc.pages === 1 ? "page" : "pages"}`);
    parts.push(formatBytes(doc.size_bytes));
    meta.textContent = doc.status === "processing" ? "Being indexed…" : parts.join(" · ");
  }
  main.append(title, meta);
  item.append(box, main);
  if (doc.status !== "ready") item.append(pill(doc.status));

  if (admin) {
    const actions = el("span", "item-actions admin-only");
    const del = el("button", "icon-btn danger", "×");
    del.type = "button";
    del.title = "Delete";
    del.setAttribute("aria-label", `Delete ${doc.filename}`);
    del.disabled = doc.status === "processing";
    del.addEventListener("click", () => deleteDocument(doc.id));
    actions.append(del);
    item.append(actions);
  }
  return item;
}

function toggleSelected(id, box) {
  if (box.checked && selected.size >= MAX_SELECTED) {
    box.checked = false;
    toast(`You can restrict search to at most ${MAX_SELECTED} documents.`, "warning");
    return;
  }
  if (box.checked) selected.add(id);
  else selected.delete(id);
  renderScope();
}

// "2 checked · Clear" next to the panel title while search is restricted
function renderScope() {
  const scope = $("#doc-scope");
  if (!selected.size) {
    scope.replaceChildren();
    return;
  }
  const clear = el("button", "link-btn", "Clear");
  clear.type = "button";
  clear.title = "Search all documents again";
  clear.addEventListener("click", () => {
    selected.clear();
    renderDocuments(documents);
  });
  scope.replaceChildren(`${selected.size} checked · `, clear);
}

/** The checked document ids for ChatRequest.doc_ids, or null to search every document. */
export function selectedDocIds() {
  return selected.size ? [...selected] : null;
}

/** Delete a document (admins; asks first). Its chunks and the tenant's cached answers go with it. */
export async function deleteDocument(id) {
  const doc = documents.find((d) => d.id === id);
  const name = doc?.filename ?? "this document";
  if (!window.confirm(`Delete "${name}"? Its text is removed from search and cached answers are cleared.`)) {
    return false;
  }
  const gen = generation;
  try {
    await apiFetch(`/api/documents/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (gen === generation) toast(`Deleted ${name}.`, "success");
  } catch (err) {
    if (gen === generation) toast(err.status === 404 ? `${name} was already deleted.` : err.message, "error");
  }
  selected.delete(id);
  if (gen === generation) await loadDocuments();
  return true;
}

// ---------- uploads ----------

/**
 * Upload files (admins). Unsupported or empty files are skipped with a warning, because the server
 * rejects the whole batch if any file is invalid. Each accepted file gets a status pill.
 */
export async function uploadFiles(files) {
  if (!isAdmin()) return [];
  const all = Array.from(files ?? []);
  const skipped = all.filter((f) => !UPLOAD_TYPES.has(extensionOf(f.name)) || f.size === 0);
  const accepted = all.filter((f) => !skipped.includes(f));
  if (skipped.length) {
    const names = skipped.map((f) => f.name).join(", ");
    toast(`Skipped ${names}: only non-empty PDF, DOCX, Markdown and text files can be added.`, "warning");
  }
  if (!accepted.length) return [];

  const gen = generation;
  const pending = accepted.map((file) => {
    uploadCount += 1;
    const row = { key: `upload-${uploadCount}`, filename: file.name, status: "uploading", error: null };
    jobs.set(row.key, row);
    return row;
  });
  renderJobs();
  const form = new FormData();
  for (const file of accepted) form.append("files", file, file.name);
  let result;
  try {
    result = await apiJson("/api/documents", { method: "POST", body: form });
  } catch (err) {
    if (gen !== generation) return [];
    for (const row of pending) jobs.delete(row.key);
    renderJobs();
    if (err.status !== 401) toast(`Upload failed: ${err.message}`, "error");
    return [];
  } finally {
    for (const row of pending) jobs.delete(row.key);
  }
  if (gen !== generation) return [];
  for (const job of result.jobs) trackJob(job);
  return result.jobs;
}

/** Follow one ingestion job ({job_id, document_id, filename}): poll its status every 1.5 s until it ends. */
export function trackJob(job) {
  const existing = jobs.get(job.job_id);
  if (existing) return existing; // the same unfinished upload again: the server returned its job
  const row = {
    key: job.job_id,
    job_id: job.job_id,
    document_id: job.document_id,
    filename: job.filename,
    status: job.status ?? "queued",
    error: null,
    chunks: null,
    misses: 0,
    timer: null,
    gen: generation,
  };
  jobs.set(row.key, row);
  renderJobs();
  renderDocuments(documents); // a re-uploaded document moves to the uploads list while it's indexed
  row.timer = setTimeout(() => pollJob(row), POLL_MS);
  return row;
}

async function pollJob(row) {
  if (row.gen !== generation || !jobs.has(row.key)) return;
  try {
    const job = await apiJson(`/api/jobs/${encodeURIComponent(row.job_id)}`);
    row.status = job.status;
    row.error = job.error;
    row.chunks = job.total_chunks;
    row.misses = 0;
  } catch (err) {
    if (row.gen !== generation) return;
    if (err.status === 404) {
      row.status = "failed";
      row.error = "The document was deleted.";
    } else if (err.status === 401) {
      return; // the session ended; app.js has shown the login form
    } else if (++row.misses >= 20) {
      row.status = "failed";
      row.error = `Lost track of this upload: ${err.message}`;
    }
  }
  if (row.gen !== generation) return;
  renderJobs();
  if (ACTIVE.has(row.status)) {
    row.timer = setTimeout(() => pollJob(row), POLL_MS);
  } else {
    finishJob(row);
  }
}

// The row shows "done" or "failed" for a moment, then leaves; the document list keeps the result
// (its chunk count, or the error of a failed document).
function finishJob(row) {
  if (row.status === "done") {
    const chunks = row.chunks === null ? "" : ` (${row.chunks} ${row.chunks === 1 ? "chunk" : "chunks"})`;
    toast(`${row.filename} is ready${chunks}.`, "success");
  } else {
    toast(`${row.filename} couldn't be indexed${row.error ? `: ${row.error}` : "."}`, "error");
  }
  row.timer = setTimeout(() => {
    jobs.delete(row.key);
    renderJobs();
  }, DONE_ROW_MS);
  loadDocuments();
}

function renderJobs() {
  const rows = [...jobs.values()].map((row) => {
    const item = el("li", "item job-item");
    item.dataset.status = row.status;
    const main = el("span", "item-main");
    const title = el("span", "item-title", row.filename);
    title.title = row.filename;
    main.append(title);
    if (row.error) {
      const meta = el("span", "item-meta error", row.error);
      meta.title = row.error;
      main.append(meta);
    } else if (row.status === "done" && row.chunks !== null) {
      main.append(el("span", "item-meta", `${row.chunks} ${row.chunks === 1 ? "chunk" : "chunks"}`));
    }
    item.append(main, pill(row.status));
    return item;
  });
  $("#job-list").replaceChildren(...rows);
}

// ---------- setup ----------

function resetDocuments() {
  generation += 1;
  clearTimeout(listTimer);
  for (const row of jobs.values()) clearTimeout(row.timer);
  jobs.clear();
  selected.clear();
  documents = [];
  $("#doc-scope").replaceChildren();
}

const hasFiles = (event) => Array.from(event.dataTransfer?.types ?? []).includes("Files");

/** Attach the upload handlers (once, from app.js). */
export function bindDocuments() {
  const zone = $("#upload-zone");
  const input = $("#file-input");

  zone.addEventListener("click", () => input.click());
  zone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      input.click();
    }
  });
  input.addEventListener("change", () => {
    uploadFiles(input.files);
    input.value = ""; // choosing the same file again fires "change" again
  });

  let depth = 0; // dragenter/dragleave also fire for the zone's children
  zone.addEventListener("dragenter", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth += 1;
    zone.classList.add("dragover");
  });
  zone.addEventListener("dragover", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  });
  zone.addEventListener("dragleave", () => {
    depth = Math.max(0, depth - 1);
    if (!depth) zone.classList.remove("dragover");
  });
  zone.addEventListener("drop", (event) => {
    event.preventDefault();
    depth = 0;
    zone.classList.remove("dragover");
    uploadFiles(event.dataTransfer.files);
  });

  // a file dropped anywhere else must not make the browser open it and leave the app
  for (const type of ["dragover", "drop"]) {
    window.addEventListener(type, (event) => {
      if (hasFiles(event) && !zone.contains(event.target)) {
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "none";
      }
    });
  }

  window.addEventListener("auth:logout", resetDocuments);
}
