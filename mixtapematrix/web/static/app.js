// The Mixtape Matrix builder. State lives in `app`; render() draws it, and every
// edit goes through commit(), which redraws and asks the server for a preview.
// The server owns validation and matching, so none of those rules live here.

const TAGS = ["artist", "album", "genre", "album_artist"];
const NAMES = { artist: "Artist", album: "Album", genre: "Genre", album_artist: "Album artist", folder: "Folder" };
const VIEWS = {
  artist: { title: "Artists", levels: ["artist", "album"] },
  album_artist: { title: "Album artists", levels: ["album_artist", "album"] },
  album: { title: "Albums", levels: ["album"] },
  genre: { title: "Genres", levels: ["genre", "artist", "album"] },
  folder: { title: "Folders", levels: [] },
};
const ROW_LIMIT = 300;

// ---------------------------------------------------------------- model

const emptyRule = () => ({ artist: [], album: [], genre: [], album_artist: [], folder: "", include: null, exclude: null });
const emptyMatrix = () => ({ source_path: "", destination_path: "", exclude_paths: [], mp3_files: [] });
const blankDraft = () => ({ matrix: [emptyMatrix()], ttl: "1d", commands: [] });
const asList = (value) => (value == null ? [] : Array.isArray(value) ? [...value] : [value]);

function ruleFromConfig(raw) {
  const rule = emptyRule();
  for (const tag of TAGS) rule[tag] = asList(raw[tag]);
  rule.folder = raw.folder ?? "";
  if (raw.include) rule.include = ruleFromConfig(raw.include);
  if (raw.exclude) rule.exclude = ruleFromConfig(raw.exclude);
  return rule;
}

function ruleToConfig(rule) {
  const out = {};
  for (const tag of TAGS) {
    if (rule[tag].length) out[tag] = rule[tag].length === 1 ? rule[tag][0] : rule[tag];
  }
  if (rule.folder) out.folder = rule.folder;
  for (const key of ["include", "exclude"]) {
    const nested = rule[key] && ruleToConfig(rule[key]);
    if (nested && Object.keys(nested).length) out[key] = nested;
  }
  return out;
}

const draftFromConfig = (config) => ({
  matrix: config.matrix.map((m) => ({
    source_path: m.source_path,
    destination_path: m.destination_path,
    exclude_paths: [...(m.exclude_paths ?? [])],
    mp3_files: m.mp3_files.map(ruleFromConfig),
  })),
  ttl: config.cache?.ttl ?? null,
  commands: [...(config.transform?.commands ?? [])],
});

/** The draft as matrix.yaml data. Unfilled fields are left out so they report as missing. */
function toConfig(draft) {
  const config = {
    matrix: draft.matrix.map((m) => ({
      ...(m.source_path && { source_path: m.source_path }),
      ...(m.exclude_paths.length && { exclude_paths: m.exclude_paths }),
      ...(m.destination_path && { destination_path: m.destination_path }),
      mp3_files: m.mp3_files.map(ruleToConfig),
    })),
  };
  if (draft.commands.length) config.transform = { commands: draft.commands };
  if (draft.ttl !== null) config.cache = { ttl: draft.ttl };
  return config;
}

const app = {
  draft: blankDraft(),
  path: "",
  revision: null,
  saved: "",
  active: 0,
  view: "artist",
  search: "",
  expanded: new Set(),
  libraries: new Map(), // source_path -> {tracks, root} | {loading} | {error}
  preview: null,
  loadError: null,
  showYaml: false,
  showAdvanced: false,
};

const matrix = () => app.draft.matrix[app.active];
const currentLibrary = () => app.libraries.get(matrix().source_path);
const dirty = () => JSON.stringify(toConfig(app.draft)) !== app.saved;

// ---------------------------------------------------------------- server

const token = new URLSearchParams(location.hash.slice(1)).get("token");
if (token) {
  sessionStorage.setItem("mixtape-token", token);
  history.replaceState(null, "", location.pathname);
}

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, {
      method: body ? "POST" : "GET",
      headers: { "X-Mixtape-Token": sessionStorage.getItem("mixtape-token") ?? "", "Content-Type": "application/json" },
      body: body && JSON.stringify(body),
    });
  } catch {
    throw new Error("The builder server is not running. Start it again with: mixtape --web");
  }
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.message), data, { status: response.status });
  return data;
}

async function loadLibrary(source, refresh = false) {
  if (!source || (!refresh && app.libraries.has(source))) return;
  app.libraries.set(source, { loading: true, done: 0, total: 0 });
  render();
  const poll = setInterval(async () => {
    const entry = app.libraries.get(source);
    if (!entry?.loading) return;
    try {
      Object.assign(entry, await api("/api/progress"));
      renderLibrary();
    } catch { /* the library request reports the failure */ }
  }, 500);
  try {
    const cache = app.draft.ttl === null ? null : { ttl: app.draft.ttl };
    const library = await api("/api/library", { source_path: source, config_path: app.path, cache, refresh });
    app.libraries.set(source, library);
  } catch (error) {
    app.libraries.set(source, { error: error.message });
  } finally {
    clearInterval(poll);
  }
  schedulePreview();
  render();
}

let previewTimer;
let previewSequence = 0;
function schedulePreview() {
  clearTimeout(previewTimer);
  const sequence = ++previewSequence;
  previewTimer = setTimeout(async () => {
    const draft = toConfig(app.draft);
    try {
      const preview = await api("/api/preview", { config_path: app.path, draft });
      if (sequence !== previewSequence) return; // a newer edit is on its way
      app.preview = preview;
    } catch (error) {
      toast(error.message);
    }
    render();
  }, 200);
}

function commit() {
  // Counts from before the edit would point at the wrong rules, so drop them.
  for (const report of app.preview?.matrices ?? []) report.rules = [];
  render();
  schedulePreview();
}

// ---------------------------------------------------------------- DOM

const HANDLERS = ["onclick", "onchange", "oninput", "onkeydown", "ondragstart", "ondragover", "ondragleave", "ondrop"];

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === false || value == null) continue;
    if (HANDLERS.includes(key)) el[key] = value;
    else if (key === "value") el.__value = String(value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat(Infinity).filter((c) => c != null && c !== false));
  if (el.__value !== undefined) el.value = el.__value;
  return el;
}

/** Update `old` in place to look like `next`, so focus, typing and clicks survive a redraw. */
function morph(old, next) {
  if (old.nodeName !== next.nodeName) return old.replaceWith(next);
  if (old.nodeType === Node.TEXT_NODE) {
    if (old.data !== next.data) old.data = next.data;
    return;
  }
  for (const { name } of [...old.attributes]) if (!next.hasAttribute(name)) old.removeAttribute(name);
  for (const { name, value } of next.attributes) if (old.getAttribute(name) !== value) old.setAttribute(name, value);
  for (const key of HANDLERS) old[key] = next[key];
  const before = [...old.childNodes];
  const after = [...next.childNodes];
  after.forEach((child, i) => (before[i] ? morph(before[i], child) : old.append(child)));
  before.slice(after.length).forEach((child) => child.remove());
  // A value is rewritten only when the model changed, never over what is being typed.
  if (next.__value !== old.__value) old.value = next.__value ?? "";
  old.__value = next.__value;
  if (old.type === "checkbox") old.checked = next.hasAttribute("checked");
}

function draw(id, ...children) {
  const target = document.getElementById(id);
  const next = target.cloneNode(false);
  next.append(...children.flat(Infinity).filter(Boolean));
  morph(target, next);
}

let toastTimer;
function toast(message) {
  const el = document.getElementById("toast");
  el.textContent = message;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.textContent = ""), 6000);
}

const help = (text) => h("button", { type: "button", class: "help", "aria-label": text }, "?", h("span", {}, text));

// ---------------------------------------------------------------- library

const trackTag = (track, tag) => track[1 + TAGS.indexOf(tag)];

const treeCache = new WeakMap();
/** Group a library for one view. O(tracks x depth), built once per library and view. */
function buildTree(library, view) {
  let views = treeCache.get(library);
  if (!views) treeCache.set(library, (views = {}));
  if (views[view]) return views[view];
  const root = { children: new Map(), tracks: [] };
  const child = (parent, key, make) => {
    if (!parent.children.has(key)) parent.children.set(key, make());
    return parent.children.get(key);
  };
  const separator = library.root.includes("\\") ? "\\" : "/";
  library.tracks.forEach((track, index) => {
    let node = root;
    const parts = track[0].split(separator);
    if (view === "folder") {
      parts.slice(0, -1).forEach((part, depth) => {
        const parent = node;
        node = child(parent, part, () => ({
          label: part,
          field: "folder",
          value: [library.root, ...parts.slice(0, depth + 1)].join(separator),
          children: new Map(),
          tracks: [],
          id: `${parent.id ?? view}/${part}`,
        }));
        node.tracks.push(index);
      });
    } else {
      for (const field of VIEWS[view].levels) {
        const value = trackTag(track, field);
        if (value == null && (field === "genre" || field === "album_artist") && node === root) return;
        const parent = node;
        // Names differing only by case share a node, as matching ignores case.
        const key = value == null ? "" : value.toLowerCase();
        node = child(parent, key, () => ({
          label: value ?? `(unknown ${NAMES[field].toLowerCase()})`,
          field,
          value,
          path: [...(parent.path ?? []), [field, value]],
          children: new Map(),
          tracks: [],
          id: `${parent.id ?? view}/${key}`,
        }));
        node.tracks.push(index);
      }
    }
    node.songs ??= [];
    node.songs.push({ label: parts.at(-1), tracks: [index] });
  });
  return (views[view] = root);
}

/** The rule a library node stands for: its own value, narrowed from the top level down. */
function ruleFor(node) {
  if (node.field === "folder") return { ...emptyRule(), folder: node.value };
  if (node.value == null) return null;
  let rule = null;
  for (const [field, value] of node.path.filter(([, v]) => v != null).reverse()) {
    rule = { ...emptyRule(), [field]: [value], include: rule };
  }
  return rule;
}

const lower = (rule) => JSON.stringify(ruleToConfig(rule)).toLowerCase();
const isSimple = (rule, tag) => !rule.include && !rule.exclude && !rule.folder && TAGS.every((t) => t === tag || !rule[t].length);
const singleTag = (rule) => (!rule.include && !rule.folder ? TAGS.find((t) => rule[t].length) : null);

function isAdded(rule) {
  const tag = singleTag(rule);
  const value = tag && rule[tag][0].toLowerCase();
  return matrix().mp3_files.some((r) =>
    tag ? isSimple(r, tag) && r[tag].some((v) => v.toLowerCase() === value) : lower(r) === lower(rule),
  );
}

function toggleRule(rule) {
  const rules = matrix().mp3_files;
  const tag = singleTag(rule);
  if (isAdded(rule)) {
    if (tag) {
      const value = rule[tag][0].toLowerCase();
      for (const r of rules) if (isSimple(r, tag)) r[tag] = r[tag].filter((v) => v.toLowerCase() !== value);
      matrix().mp3_files = rules.filter((r) => Object.keys(ruleToConfig(r)).length);
    } else {
      matrix().mp3_files = rules.filter((r) => lower(r) !== lower(rule));
    }
  } else {
    // Values of the same tag collect in one rule, which reads better than many.
    const existing = tag && rules.find((r) => r[tag].length && isSimple(r, tag));
    if (existing) existing[tag].push(rule[tag][0]);
    else rules.push(structuredClone(rule));
  }
  commit();
}

function toggleExclude(path) {
  const m = matrix();
  m.exclude_paths = m.exclude_paths.includes(path) ? m.exclude_paths.filter((p) => p !== path) : [...m.exclude_paths, path];
  commit();
}

let dragged = null;

const sorted = (nodes) => [...(nodes?.values() ?? [])].sort((a, b) => a.label.localeCompare(b.label));

/** Whether a node, or anything beneath it, contains the search text. */
const found = (node, needle) =>
  node.label.toLowerCase().includes(needle) ||
  [...(node.children?.values() ?? []), ...(node.songs ?? [])].some((child) => found(child, needle));

function renderNode(node, matched, excluded, needle) {
  // While searching, open the way down to each hit; a hit itself behaves normally.
  const searching = Boolean(needle) && !node.label.toLowerCase().includes(needle);
  const visible = (list) => (searching ? list.filter((child) => found(child, needle)) : list).slice(0, ROW_LIMIT);
  const below = searching ? needle : "";
  const hits = node.tracks.reduce((n, i) => n + matched.has(i), 0);
  const skipped = node.tracks.every((i) => excluded.has(i));
  const state = skipped ? "excluded" : hits === 0 ? "none" : hits === node.tracks.length ? "all" : "partial";
  const leaf = !node.children;
  const open = !leaf && (searching || app.expanded.has(node.id));
  const rule = leaf ? null : ruleFor(node);
  const added = rule && isAdded(rule);
  const excludedHere = node.field === "folder" && matrix().exclude_paths.includes(node.value);
  const toggle = () => {
    app.expanded.has(node.id) ? app.expanded.delete(node.id) : app.expanded.add(node.id);
    renderLibrary();
  };
  return h("div", {},
    h("div", {
      class: `node ${state}`,
      draggable: rule ? "true" : false,
      ondragstart: rule ? (event) => {
        dragged = { node, rule };
        event.dataTransfer.setData("text/plain", node.label);
      } : null,
    },
    leaf
      ? h("span", { class: "caret" }, "♪")
      : h("button", { class: "caret", "aria-expanded": String(open), "aria-label": `Expand ${node.label}`, onclick: toggle }, open ? "▾" : "▸"),
    h("span", { class: "dot" }),
    h("span", { class: "label", title: node.label }, node.label),
    !leaf && h("span", { class: "count", title: "matched / total tracks" }, hits ? `${hits}/${node.tracks.length}` : String(node.tracks.length)),
    rule && h("span", { class: `actions${added || excludedHere ? " on" : ""}` },
      h("button", {
        class: `small${added ? " primary" : ""}`,
        title: added ? "Remove from the mixtape" : "Add to the mixtape",
        onclick: () => toggleRule(rule),
      }, added ? "✓" : "+"),
      node.field === "folder" && h("button", {
        class: `small${excludedHere ? " primary" : ""}`,
        title: excludedHere ? "Stop excluding this folder" : "Never copy from this folder",
        onclick: () => toggleExclude(node.value),
      }, "⊘"),
    )),
    open && h("div", { class: "children" },
      visible(sorted(node.children)).map((c) => renderNode(c, matched, excluded, below)),
      visible(node.songs ?? []).map((s) => renderNode(s, matched, excluded, below)),
    ),
  );
}

function renderLibrary() {
  const library = currentLibrary();
  const source = matrix().source_path;
  const head = h("div", { class: "lib-head" },
    h("div", { class: "row" },
      h("h2", {}, "Music library"),
      library?.tracks && h("span", { class: "muted" }, `${library.tracks.length} tracks`),
      h("span", { class: "spacer" }),
      h("button", {
        class: "small",
        disabled: !library || library.loading,
        title: "Read the folder again to pick up new or retagged files",
        onclick: () => loadLibrary(source, true),
      }, "↻ Rescan"),
    ),
    h("input", {
      type: "search",
      placeholder: "Search the library…",
      "aria-label": "Search the library",
      value: app.search,
      disabled: !library?.tracks,
      oninput: (event) => {
        app.search = event.target.value;
        renderLibrary();
      },
    }),
    h("div", { class: "segmented" }, Object.entries(VIEWS).map(([key, view]) =>
      h("button", {
        "aria-pressed": String(app.view === key),
        disabled: !library?.tracks,
        onclick: () => {
          app.view = key;
          renderLibrary();
        },
      }, view.title))),
  );

  let body;
  if (!source) {
    body = h("div", { class: "tree locked-lib" },
      h("div", { class: "empty" }, h("div", { class: "big" }, "🎧"), "Your music appears here once you choose a source folder."),
      Array.from({ length: 8 }, () => h("div", { class: "skeleton" })));
  } else if (!library || library.loading) {
    body = h("div", { class: "tree" }, h("div", { class: "empty" },
      h("p", {}, library?.total ? `Reading tags: ${library.done} of ${library.total}` : "Looking for music…"),
      h("progress", library?.total ? { max: library.total, value: library.done } : {})));
  } else if (library.error) {
    body = h("div", { class: "tree" }, h("div", { class: "empty" }, library.error));
  } else {
    const report = app.preview?.matrices[app.active];
    const matched = new Set(report?.matched);
    const excluded = new Set(report?.excluded);
    const tree = buildTree(library, app.view);
    const needle = app.search.trim().toLowerCase();
    let nodes = sorted(tree.children);
    let songs = tree.songs ?? [];
    if (needle) {
      nodes = nodes.filter((n) => found(n, needle));
      songs = songs.filter((s) => found(s, needle));
    }
    body = h("div", { class: "tree" },
      nodes.slice(0, ROW_LIMIT).map((n) => renderNode(n, matched, excluded, needle)),
      songs.slice(0, ROW_LIMIT).map((s) => renderNode(s, matched, excluded, needle)),
      nodes.length > ROW_LIMIT && h("div", { class: "empty" }, `${nodes.length - ROW_LIMIT} more. Search to narrow the list.`),
      !nodes.length && !songs.length && h("div", { class: "empty" },
        needle ? "Nothing matches your search." : "No tagged MP3 files to show in this view."));
  }
  draw("library", head, body);
}

// ---------------------------------------------------------------- builder

function dropTarget(onDrop) {
  return {
    ondragover: (event) => {
      if (!dragged) return;
      event.preventDefault();
      event.stopPropagation();
      event.currentTarget.classList.add("drop-over");
    },
    ondragleave: (event) => event.currentTarget.classList.remove("drop-over"),
    ondrop: (event) => {
      event.preventDefault();
      event.stopPropagation();
      event.currentTarget.classList.remove("drop-over");
      if (dragged) onDrop(dragged);
      dragged = null;
    },
  };
}

function addValue(block, field, value) {
  if (!value) return;
  if (field === "folder") block.folder = value;
  else if (!block[field].includes(value)) block[field].push(value);
  commit();
}

function suggestions(field) {
  const library = currentLibrary();
  if (!library?.tracks || field === "folder") return [];
  return [...new Set(library.tracks.map((t) => trackTag(t, field)).filter(Boolean))].sort((a, b) => a.localeCompare(b));
}

function conditionEditor(block, key) {
  const list = `values-${key}`;
  const field = (event) => event.target.closest(".condition").querySelector("select").value;
  const submit = (event) => {
    const input = event.target.closest(".condition").querySelector("input");
    const value = input.value.trim();
    const chosen = field(event);
    input.value = "";
    addValue(block, chosen, value);
  };
  return h("div", { class: "condition" },
    h("select", {
      "aria-label": "What to match",
      onchange: async (event) => {
        const select = event.target;
        const row = select.closest(".condition");
        if (select.value === "folder") {
          select.value = "artist";
          const folder = await pickPath("folder", currentLibrary().root);
          if (folder) addValue(block, "folder", folder);
          return;
        }
        row.querySelector("datalist").replaceChildren(...suggestions(select.value).map((v) => h("option", { value: v })));
      },
    }, Object.entries(NAMES).map(([value, name]) => h("option", { value }, value === "folder" ? "Folder…" : name))),
    h("input", {
      type: "text",
      list,
      placeholder: "Type or pick a value, then Enter",
      "aria-label": "Value to match",
      oninput: (event) => {
        const options = event.target.nextSibling;
        if (!options.childElementCount) options.replaceChildren(...suggestions(field(event)).map((v) => h("option", { value: v })));
      },
      onkeydown: (event) => event.key === "Enter" && submit(event),
    }),
    h("datalist", { id: list }),
    h("button", { class: "small", onclick: submit }, "Add"),
  );
}

function renderBlock(block, kind, key, remove) {
  const titles = { match: "Copy tracks matching any of", include: "…only if they also match any of", exclude: "…but not if they match any of" };
  const chips = [
    ...TAGS.flatMap((tag) => block[tag].map((value) => ({ tag, value, drop: () => (block[tag] = block[tag].filter((v) => v !== value)) }))),
    ...(block.folder ? [{ tag: "folder", value: block.folder, drop: () => (block.folder = "") }] : []),
  ];
  return h("div", { class: `block ${kind}`, ...dropTarget(({ node }) => addValue(block, node.field, node.value)) },
    h("div", { class: "row" },
      h("span", { class: "block-title" }, titles[kind]),
      h("span", { class: "spacer" }),
      remove && h("button", { class: "ghost small", onclick: remove }, "Remove")),
    h("div", { class: "chips" },
      chips.map(({ tag, value, drop }) => h("span", { class: "chip" },
        h("b", {}, NAMES[tag]), value,
        h("button", { "aria-label": `Remove ${value}`, onclick: () => { drop(); commit(); } }, "×"))),
      !chips.length && h("span", { class: "muted" }, "Drag something here, or add it below.")),
    conditionEditor(block, key),
    ["include", "exclude"].map((nested) => block[nested]
      ? renderBlock(block[nested], nested, `${key}-${nested}`, () => { block[nested] = null; commit(); })
      : null),
    h("div", { class: "row" },
      !block.include && h("button", { class: "ghost small", onclick: () => { block.include = emptyRule(); commit(); } }, "+ Only if also…"),
      !block.exclude && h("button", { class: "ghost small", onclick: () => { block.exclude = emptyRule(); commit(); } }, "+ But not…")),
  );
}

function card(step, title, tip, { locked, complete }, ...body) {
  return h("section", { class: `card${complete ? " complete" : ""}`, inert: locked },
    h("div", { class: "card-head" }, h("span", { class: "step" }, complete ? "✓" : step), h("h2", {}, title), help(tip)),
    body);
}

function setPath(field, value) {
  matrix()[field] = value.trim();
  commit();
  if (field === "source_path") loadLibrary(matrix().source_path);
}

function pathField(field, placeholder) {
  return h("div", { class: "row" },
    h("input", {
      type: "text",
      value: matrix()[field],
      title: matrix()[field],
      placeholder,
      "aria-label": placeholder,
      onchange: (event) => setPath(field, event.target.value),
    }),
    h("button", {
      class: matrix()[field] ? "" : "primary",
      onclick: async () => {
        const chosen = await pickPath("folder", matrix()[field]);
        if (chosen) setPath(field, chosen);
      },
    }, "Choose…"));
}

function currentTip(ready) {
  const m = matrix();
  if (!m.source_path) return "Start by choosing the folder where your music lives. Nothing in it is ever changed.";
  if (!ready) return "Reading your library. This happens once; after that it is cached.";
  if (!m.destination_path) return "Now choose where the mixtape should be copied to.";
  if (!m.mp3_files.length) return "Press + next to anything on the left, or drag it into the rules. Matched music lights up green.";
  return "A track is copied when any rule matches it. Use “Only if also” to narrow a rule, and “But not” to carve out exceptions.";
}

function describeProblem({ loc, message }) {
  const names = { source_path: "Source folder", destination_path: "Destination", mp3_files: "Rules", exclude_paths: "Exclusions", cache: "Tag cache", transform: "Commands" };
  const parts = [];
  if (loc[0] === "matrix" && typeof loc[1] === "number") parts.push(`Mixtape ${loc[1] + 1}`);
  const field = loc.find((part) => names[part]);
  if (field) parts.push(names[field]);
  const text = message === "Field required" ? "is required" : message;
  return parts.length ? `${parts.join(" · ")}: ${text}` : text;
}

function renderBuilder() {
  const m = matrix();
  const library = currentLibrary();
  const ready = Boolean(library?.tracks);
  const report = app.preview?.matrices[app.active];
  const total = library?.tracks?.length ?? 0;
  const matched = report?.matched.length ?? 0;

  const tabs = h("div", { class: "tabs" },
    app.draft.matrix.map((item, i) => h("button", {
      "aria-pressed": String(i === app.active),
      onclick: () => {
        app.active = i;
        render();
        loadLibrary(matrix().source_path);
      },
    }, item.destination_path.split(/[\\/]/).filter(Boolean).at(-1) ?? `Mixtape ${i + 1}`)),
    h("button", {
      class: "ghost",
      onclick: () => {
        app.draft.matrix.push({ ...emptyMatrix(), source_path: m.source_path });
        app.active = app.draft.matrix.length - 1;
        commit();
      },
    }, "+ Add mixtape"),
    app.draft.matrix.length > 1 && h("button", {
      class: "ghost",
      onclick: async () => {
        if (!(await confirmDialog("Remove this mixtape from the file?", "Remove"))) return;
        app.draft.matrix.splice(app.active, 1);
        app.active = 0;
        commit();
        loadLibrary(matrix().source_path);
      },
    }, "Remove this one"));

  const rules = m.mp3_files.map((rule, i) => {
    const info = report?.rules[i];
    return h("div", { class: "rule" },
      h("div", { class: "row" },
        h("strong", {}, `Rule ${i + 1}`),
        info && !info.error && h("span", { class: `pill ${info.count ? "good" : "warn"}` }, `${info.count} track${info.count === 1 ? "" : "s"}`),
        h("span", { class: "spacer" }),
        h("button", { class: "ghost small", onclick: () => { m.mp3_files.splice(i, 1); commit(); } }, "Delete rule")),
      info?.error && h("div", { class: "error" }, info.error),
      renderBlock(rule, "match", `${app.active}-${i}`));
  });

  const advanced = h("section", { class: "card" },
    h("div", { class: "card-head" },
      h("button", { class: "ghost", "aria-expanded": String(app.showAdvanced), onclick: () => { app.showAdvanced = !app.showAdvanced; render(); } },
        `${app.showAdvanced ? "▾" : "▸"} Advanced settings`),
      h("span", { class: "muted" }, "apply to every mixtape in this file")),
    app.showAdvanced && [
      h("label", { class: "toggle" },
        h("input", {
          type: "checkbox",
          checked: app.draft.ttl !== null,
          onclick: (event) => { app.draft.ttl = event.target.checked ? "1d" : null; commit(); },
        }),
        "Cache tags between runs",
        help("The builder and the mixtape command share this cache, so the library is not read again until it expires.")),
      app.draft.ttl !== null && h("div", { class: "row" },
        h("span", {}, "Keep for"),
        h("input", { type: "text", value: app.draft.ttl, "aria-label": "Cache lifetime", onchange: (event) => { app.draft.ttl = event.target.value.trim(); commit(); } }),
        h("span", { class: "muted" }, "e.g. 30m, 2d, 1w, 1mo")),
      h("div", { class: "row" }, h("span", {}, "Shell commands to run after copying, one per line"),
        help("These run in your shell with your permissions on every `mixtape run`. Leave empty unless you need them.")),
      h("textarea", {
        rows: 3,
        value: app.draft.commands.join("\n"),
        "aria-label": "Shell commands",
        onchange: (event) => { app.draft.commands = event.target.value.split("\n").map((c) => c.trim()).filter(Boolean); commit(); },
      }),
    ]);

  const problems = app.preview?.errors ?? [];
  draw("builder", h("div", { class: "inner" },
    app.loadError && h("div", { class: "banner" }, app.loadError),
    h("div", { class: "tip" }, "💡 ", currentTip(ready)),
    tabs,
    card(1, "Source folder", "The music to pick from. It is only ever read.", { complete: ready },
      pathField("source_path", "Folder containing your music"),
      library?.error && h("div", { class: "error" }, library.error)),
    card(2, "Destination folder", "Matched files are copied here, keeping their folder layout. It cannot be inside a source folder.",
      { locked: !m.source_path, complete: Boolean(m.destination_path) },
      pathField("destination_path", "Folder to copy the mixtape into")),
    card(3, "Rules", "Each rule picks some tracks. A track is copied if any rule picks it. Matching ignores case.",
      { locked: !ready, complete: matched > 0 },
      rules,
      h("div", { class: "dropzone", ...dropTarget(({ rule }) => !isAdded(rule) && toggleRule(rule)) },
        "Drag artists, albums, genres or folders here",
        h("div", {}, h("button", { class: "small", onclick: () => { m.mp3_files.push(emptyRule()); commit(); } }, "+ Add an empty rule")))),
    card(4, "Never copy (optional)", "Folders or files left out of every rule. A path may end in ** to match by prefix.",
      { locked: !ready, complete: m.exclude_paths.length > 0 },
      h("div", { class: "chips" }, m.exclude_paths.map((path) => h("span", { class: "chip" }, path,
        h("button", { "aria-label": `Stop excluding ${path}`, onclick: () => toggleExclude(path) }, "×")))),
      report?.error && h("div", { class: "error" }, report.error),
      h("div", { class: "row" },
        h("input", {
          type: "text",
          placeholder: "Type a path or pattern, then Enter",
          "aria-label": "Path to exclude",
          onkeydown: (event) => {
            const value = event.target.value.trim();
            if (event.key !== "Enter" || !value) return;
            event.target.value = "";
            if (!m.exclude_paths.includes(value)) toggleExclude(value);
          },
        }),
        h("button", {
          onclick: async () => {
            const chosen = await pickPath("folder", library.root);
            if (chosen && !m.exclude_paths.includes(chosen)) toggleExclude(chosen);
          },
        }, "Choose folder…"))),
    advanced,
    h("section", { class: "card summary" },
      h("div", {}, h("strong", {}, String(matched)), ` of ${total} tracks will be copied`),
      h("progress", { max: total || 1, value: matched }),
      app.preview?.warnings.map((w) => h("div", { class: "banner warn" }, w)),
      problems.length > 0 && h("ul", { class: "problems" }, problems.map((p) => h("li", {}, describeProblem(p))))),
  ));
}

// ---------------------------------------------------------------- chrome

function renderTopbar() {
  const problems = app.preview?.errors.length;
  draw("topbar",
    h("span", { class: "brand" }, "📼 Mixtape Matrix"),
    h("span", { class: "file", title: app.path }, app.path.split(/[\\/]/).at(-1), dirty() ? " • unsaved" : ""),
    app.preview && h("span", { class: `pill ${problems ? "bad" : "good"}` }, problems ? `${problems} to fix` : "Ready to save"),
    h("span", { class: "spacer" }),
    h("button", { onclick: newFile }, "New"),
    h("button", { onclick: openFile }, "Open…"),
    h("button", { onclick: () => { app.showYaml = !app.showYaml; render(); }, "aria-pressed": String(app.showYaml) }, "YAML"),
    h("button", { onclick: saveAs, disabled: !app.preview || problems > 0 }, "Save as…"),
    h("button", { class: "primary", onclick: () => save(), disabled: !app.preview || problems > 0, title: "⌘S / Ctrl+S" }, "Save"));
}

function renderYaml() {
  document.getElementById("yaml").hidden = !app.showYaml;
  const text = app.preview?.yaml ?? "";
  draw("yaml",
    h("div", { class: "row" }, h("h2", {}, "matrix.yaml preview"), h("span", { class: "spacer" }),
      h("button", { class: "small", onclick: () => navigator.clipboard.writeText(text).then(() => toast("Copied")) }, "Copy"),
      h("button", { class: "small", onclick: () => { app.showYaml = false; render(); } }, "Close")),
    h("pre", {}, h("code", {}, text)));
}

function render() {
  renderTopbar();
  renderLibrary();
  renderBuilder();
  renderYaml();
}

// ---------------------------------------------------------------- dialogs

function openDialog(content) {
  const dialog = document.getElementById("dialog");
  return new Promise((resolve) => {
    dialog.returnValue = "";
    const done = (value) => {
      dialog.onclose = null;
      dialog.close();
      resolve(value);
    };
    dialog.onclose = () => resolve(null); // Escape
    dialog.replaceChildren(content(done));
    dialog.showModal();
  });
}

function confirmDialog(message, action) {
  return openDialog((done) => h("form", { method: "dialog" },
    h("p", {}, message),
    h("div", { class: "buttons" },
      h("button", { type: "button", onclick: () => done(false) }, "Cancel"),
      h("button", { type: "button", class: "primary", onclick: () => done(true) }, action))));
}

/** A server-side file picker: browsers do not reveal absolute paths. mode: folder | open | save */
function pickPath(mode, start) {
  return openDialog((done) => {
    const title = { folder: "Choose a folder", open: "Open a matrix file", save: "Save matrix file as" }[mode];
    const where = h("code", { class: "path" });
    const listing = h("div", { class: "listing" });
    const name = h("input", { type: "text", value: app.path.split(/[\\/]/).at(-1) || "matrix.yaml", "aria-label": "Name" });
    let current = null;
    const join = (child) => {
      const separator = current.path.includes("\\") ? "\\" : "/";
      return current.path.replace(/[\\/]$/, "") + separator + child;
    };
    const go = async (path) => {
      try {
        current = await api(`/api/browse?path=${encodeURIComponent(path ?? "")}`);
      } catch (error) {
        return toast(error.message);
      }
      where.textContent = current.path;
      listing.replaceChildren(
        ...current.directories.map((d) => h("button", { type: "button", onclick: () => go(join(d)) }, `📁 ${d}`)),
        ...(mode === "folder" ? [] : current.files).map((f) => h("button", {
          type: "button",
          onclick: () => (mode === "open" ? done(join(f)) : (name.value = f)),
        }, `📄 ${f}`)));
    };
    const newName = h("input", { type: "text", placeholder: "New folder name", "aria-label": "New folder name" });
    const makeFolder = async () => {
      if (!newName.value.trim()) return;
      try {
        const made = await api("/api/mkdir", { path: join(newName.value.trim()) });
        newName.value = "";
        go(made.path);
      } catch (error) {
        toast(error.message);
      }
    };
    go(start || app.path.replace(/[\\/][^\\/]*$/, ""));
    return h("form", { method: "dialog", onkeydown: (event) => event.key === "Enter" && event.target.tagName === "INPUT" && event.preventDefault() },
      h("h2", {}, title),
      h("div", { class: "row" },
        h("button", { type: "button", class: "small", onclick: () => go(current.parent) }, "↑ Up"),
        h("button", { type: "button", class: "small", onclick: () => go(current.home) }, "⌂ Home"),
        where),
      listing,
      mode === "folder" && h("div", { class: "row" }, newName, h("button", { type: "button", onclick: makeFolder }, "Create folder")),
      mode === "save" && h("div", { class: "row" }, name),
      h("div", { class: "buttons" },
        h("button", { type: "button", onclick: () => done(null) }, "Cancel"),
        mode === "folder" && h("button", { type: "button", class: "primary", onclick: () => done(current.path) }, "Use this folder"),
        mode === "save" && h("button", { type: "button", class: "primary", onclick: () => done(join(name.value.trim())) }, "Save")));
  });
}

// ---------------------------------------------------------------- files

function show(file) {
  app.draft = file.draft ? draftFromConfig(file.draft) : blankDraft();
  app.path = file.path;
  app.revision = file.revision;
  app.saved = JSON.stringify(toConfig(app.draft));
  app.active = 0;
  app.preview = null;
  app.libraries.clear();
  commit();
  loadLibrary(matrix().source_path);
}

const discardOk = async () => !dirty() || (await confirmDialog("Discard your unsaved changes?", "Discard"));

async function newFile() {
  if (!(await discardOk())) return;
  app.loadError = null;
  // No revision: saving over an existing file asks first.
  show({ path: app.path, draft: null, revision: null });
}

async function openFile() {
  if (!(await discardOk())) return;
  const path = await pickPath("open");
  if (!path) return;
  try {
    const file = await api(`/api/load?path=${encodeURIComponent(path)}`);
    app.loadError = null;
    show(file);
  } catch (error) {
    toast([error.message, ...(error.errors ?? []).map(describeProblem)].join(". "));
  }
}

async function saveAs() {
  const path = await pickPath("save");
  if (path) await save(path);
}

async function save(path = app.path, overwrite = false) {
  const config = toConfig(app.draft);
  try {
    const revision = path === app.path ? app.revision : null;
    const result = await api("/api/save", { path, draft: config, revision, overwrite });
    app.path = result.path;
    app.revision = result.revision;
    app.saved = JSON.stringify(config);
    app.loadError = null;
    render();
    const backup = result.backup ? ` Your comments are kept in ${result.backup}.` : "";
    toast(`Saved. Run it with: mixtape run --config "${result.path}".${backup}`);
  } catch (error) {
    if (error.conflict) {
      if (await confirmDialog(`${path} already exists or changed on disk. Replace it?`, "Replace")) await save(path, true);
      return;
    }
    toast([error.message, ...(error.errors ?? []).map(describeProblem)].join(". "));
  }
}

document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key === "s") {
    event.preventDefault();
    document.activeElement?.blur(); // commit a field being typed in
    if (app.preview && !app.preview.errors.length) save();
    else toast("Fix the problems listed at the bottom before saving.");
  }
});
document.addEventListener("dragend", () => (dragged = null));
window.addEventListener("beforeunload", (event) => dirty() && event.preventDefault());

try {
  const state = await api("/api/state");
  if (state.error) {
    const details = (state.error.errors ?? []).map(describeProblem).join(". ");
    app.loadError = `${state.error.message}. ${details} Starting a blank matrix; the file is untouched unless you save over it.`;
  }
  show(state);
} catch (error) {
  app.loadError = error.message;
  render();
}
