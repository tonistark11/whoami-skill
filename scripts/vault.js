// Executed in Obsidian after the Python CLI binds the validated input.
const vault = app.vault;
const ledgerPath = "Whoami/Договорённости.md";
const begin = "<!-- WHOAMI:BEGIN v1 -->\n";
const end = "\n<!-- WHOAMI:END v1 -->";
const metadataLine = /^<!-- WHOAMI:DATA (.+) -->\r?$/m;
const snapshotPathPattern = /^Whoami\/(\d{4}-\d{2}-\d{2})\/(\d{2})-(\d{2})\.md$/;

function requireTargetVault() {
  const normalize = path => path.normalize("NFC").replace(/\/+$/, "");
  const active = vault.adapter.getBasePath?.();
  if (!active || normalize(active) !== normalize(input.vault)) {
    throw new Error("The running Obsidian vault does not match the configured path.");
  }
}

function snapshotPath(asOf) {
  return `Whoami/${asOf.slice(0, 10)}/${asOf.slice(11, 16).replace(":", "-")}.md`;
}

function readManaged(text, path) {
  const start = text.indexOf(begin);
  const finish = text.indexOf(end);
  if (start < 0 && finish < 0) return null;
  if (start < 0 || finish <= start || text.indexOf(begin, start + begin.length) >= 0 ||
      text.indexOf(end, finish + end.length) >= 0) {
    throw new Error(`Invalid Whoami markers in ${path}.`);
  }
  const content = text.slice(start + begin.length, finish);
  const match = metadataLine.exec(content);
  if (!match) throw new Error(`Missing Whoami metadata in ${path}.`);
  return {start, finish, content, data: JSON.parse(match[1])};
}

function section(content, data) {
  const json = JSON.stringify(data).replace(/-/g, "\\u002d");
  return begin + content + `\n\n<!-- WHOAMI:DATA ${json} -->` + end;
}

async function ensureFolder(path) {
  const existing = vault.getAbstractFileByPath(path);
  if (!existing) {
    await vault.createFolder(path);
  } else if (!Array.isArray(existing.children)) {
    throw new Error(`A file already occupies ${path}.`);
  }
}

async function loadNote(path) {
  const file = vault.getAbstractFileByPath(path);
  if (!file) return null;
  if (Array.isArray(file.children)) throw new Error(`A folder already occupies ${path}.`);
  const text = await vault.read(file);
  return {file, text, block: readManaged(text, path)};
}

async function upsert(path, managed, known) {
  if (known === null) {
    await vault.create(path, managed + "\n");
  } else {
    const replace = text => {
      const current = readManaged(text, path);
      if (!current) throw new Error(`Refusing to overwrite an unmanaged note at ${path}.`);
      return text.slice(0, current.start) + managed + text.slice(current.finish + end.length);
    };
    if (known.text !== replace(known.text)) {
      await vault.process(known.file, replace);
    }
  }
  const saved = await loadNote(path);
  if (!saved?.text.includes(managed)) throw new Error(`Readback did not match ${path}.`);
  return saved;
}

function mergeEvents(existing, incoming) {
  const events = new Map();
  for (const event of [...existing, ...incoming]) {
    events.set(`${event.id} ${event.observed_at}`, event);
  }
  return [...events.values()];
}

function effectiveEvents(snapshots, at) {
  const current = new Map();
  for (const {block} of snapshots) {
    for (const event of block.data.commitments) {
      if (event.observed_at > at) continue;
      const previous = current.get(event.id);
      if (!previous || previous.observed_at <= event.observed_at) current.set(event.id, event);
    }
  }
  return [...current.values()].sort((left, right) => left.id.localeCompare(right.id));
}

async function readSnapshots(cutoff, inclusive) {
  const found = [];
  const root = vault.getFolderByPath("Whoami");
  for (const folder of root?.children ?? []) {
    if (!Array.isArray(folder.children) || !/^\d{4}-\d{2}-\d{2}$/.test(folder.name)) continue;
    for (const file of folder.children) {
      const candidate = file.path.match(snapshotPathPattern);
      if (!candidate) continue;
      const [, day, hour, minute] = candidate;
      const captured = `${day}T${hour}:${minute}:00.000000+03:00`;
      if (captured < cutoff || (inclusive && captured === cutoff)) found.push({file, captured});
    }
  }
  found.sort((left, right) => left.captured.localeCompare(right.captured));
  const snapshots = [];
  for (const {file, captured} of found) {
    const text = await vault.read(file);
    const block = readManaged(text, file.path);
    if (!block) continue;
    if (snapshotPath(block.data.as_of) !== file.path || !Array.isArray(block.data.commitments)) {
      throw new Error(`Invalid Whoami snapshot metadata in ${file.path}.`);
    }
    snapshots.push({file, block, captured});
  }
  return snapshots;
}

function cell(value) {
  return String(value ?? "—").replace(/\|/g, "\\|").replace(/[\r\n]+/g, " ");
}

function ledgerMarkdown(events) {
  const statuses = {open: "Открыто", done: "Выполнено", cancelled: "Отменено"};
  const rows = events.map(event => [
    statuses[event.status], event.actor, event.recipient, event.action, event.due,
    `[Источник](<${event.source.replace(/>/g, "%3E")}>)`, event.evidence
  ].map(cell).join(" | "));
  return [
    "# Договорённости Whoami",
    "",
    "| Статус | Кто | Кому | Что | Срок | Источник | Подтверждение |",
    "| --- | --- | --- | --- | --- | --- | --- |",
    ...rows.map(row => `| ${row} |`)
  ].join("\n");
}

function summarizeSnapshot(snapshot) {
  if (!snapshot) return null;
  return {
    as_of: snapshot.block.data.as_of,
    path: snapshot.file.path,
    markdown: snapshot.block.content.replace(metadataLine, "").trim(),
  };
}

function cutoffKey(asOf) {
  return asOf.length === 22 ? asOf.slice(0, 16) + ":00.000000+03:00" : asOf;
}

async function readContext() {
  const exact = input.command === "inspect";
  const cutoff = cutoffKey(input.as_of);
  const snapshots = await readSnapshots(cutoff, exact);
  const previous = snapshots[snapshots.length - 1];
  const ledger = await loadNote(ledgerPath);
  const response = {
    status: "ok",
    vault: input.vault,
    as_of: input.as_of,
    previous_brief: exact ? null : summarizeSnapshot(previous),
    open_commitments: effectiveEvents(snapshots, cutoff).filter(item => item.status === "open"),
    ledger_path: ledger?.block ? ledgerPath : null,
  };
  if (exact) {
    response.snapshot = previous?.captured === cutoff ? summarizeSnapshot(previous) : null;
  }
  return response;
}

async function record() {
  const path = snapshotPath(input.as_of);
  const existing = await loadNote(path);
  const ledger = await loadNote(ledgerPath);
  for (const note of [existing, ledger]) {
    if (note && !note.block) throw new Error(`Refusing to overwrite an unmanaged note at ${note.file.path}.`);
  }
  const commitments = mergeEvents(existing?.block.data.commitments ?? [], input.commitments);
  let brief = input.brief;
  if (input.coverage) brief += "\n\n### Охват источников\n\n" + input.coverage;

  await ensureFolder("Whoami");
  await ensureFolder(path.slice(0, path.lastIndexOf("/")));
  const saved = await upsert(path, section(brief, {as_of: input.as_of, commitments}), existing);

  const snapshots = await readSnapshots("9999-12-31T23:59:59.999999+03:00", true);
  const allCurrent = effectiveEvents(snapshots, "9999-12-31T23:59:59.999999+03:00");
  const openCount = allCurrent.filter(event => event.status === "open").length;
  await upsert(ledgerPath, section(ledgerMarkdown(allCurrent), {open_count: openCount}), ledger);
  return {
    status: "ok",
    vault: input.vault,
    as_of: saved.block.data.as_of,
    path,
    ledger_path: ledgerPath,
    snapshot_verified: true,
    ledger_verified: true,
    open_count: openCount,
  };
}

requireTargetVault();
const whoamiResult = input.command === "record" ? await record() : await readContext();
console.log("__WHOAMI_RESULT__:" + JSON.stringify(whoamiResult));
