"use strict";

const byId = id => document.getElementById(id);
const query = document.querySelector("#query input");
const form = byId("preferences");
const fields = [...form.querySelectorAll("input")];
const save = byId("save");
const settings = byId("settings-dialog");
const journal = byId("entries-dialog");
const day = new Intl.DateTimeFormat("ko-KR", {month:"long", day:"numeric", weekday:"short"});
const minute = new Intl.DateTimeFormat("ko-KR", {timeStyle:"short", hourCycle:"h23"});
const entries = count => Number.isFinite(count) ? `${count.toLocaleString()}건` : "–";
const journalDate = new Intl.DateTimeFormat("en-US", {month: "short", day: "2-digit"});
const clock = new Intl.DateTimeFormat("en-GB", {timeStyle: "medium"});
const stamp = new Intl.DateTimeFormat("ko-KR", {
  month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const duration = ms => Number.isFinite(ms) ? `${(ms / 1000).toFixed(1)}초` : "–";
const topics = new Map();
let oldest = false;
let lastContent, lastQueue, refreshTimer, through;
let hasMore = false;
let loading = false;
let requestNumber = 0;
let saved;
let defaults;
let saving = false;

async function requestJSON(url, options = {}, timeout = 6500) {
  const response = await fetch(url, {...options, signal: AbortSignal.timeout(timeout)});
  if (!response.ok) throw new Error();
  return response.json();
}

function connection(label, state) {
  const node = byId("connection");
  node.dataset.state = state;
  node.textContent = label;
  byId("alert").hidden = state !== "error";
  byId("alert").textContent = state === "error" ? label : "";
}

function monitor(data, queued, previous) {
  const work = data.processing;
  const topic = work.topic_id ? `요약 #${work.topic_id}` : "로그 분류";
  const reason = {
    timeout: "응답 시간 초과",
    unavailable: "모델 서버 연결 실패",
    invalid_response: "모델 응답 형식 오류",
  }[data.error] || data.error;
  if (data.error) {
    connection(work.retry_in != null ? `${topic} · ${reason}` : reason, "error");
  } else connection("연결됨", "ready");

  renderHostMetrics(data.host_metrics);
  byId("model").textContent = displayModelName(data.model);
  byId("embedding-model").textContent = displayModelName(data.embedding_model);
  if (!settings.open && !saving && saved === previous) {
    defaults = data.defaults;
    setSettings(data.settings);
  }

  let task = "대기 중";
  if (work.retry_in != null) task = `${work.retry_in}초 후 재시도`;
  else if (work.retrying === "split") task = `${topic} · 시간 초과로 분할 재시도 중`;
  else if (work.retrying) task = `${topic} 재시도 중`;
  else if (work.topic_id) task = `요약 중 #${work.topic_id}`;
  else if (work.batch_entries) task = `처리 중 · ${entries(work.batch_entries)}`;
  byId("work").textContent = task;
  byId("pending").textContent = entries(work.total_remaining);
  byId("collection-queue").textContent = entries(work.collection_remaining);
  byId("assignment-queue").textContent = entries(work.assignment_remaining);
  byId("queue").textContent = `토픽 ${queued.length}개 · 로그 ${entries(work.summary_remaining)}`;
}

function append(parent, tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  parent.append(element);
  return element;
}

for (const button of document.querySelectorAll(".close")) {
  button.onclick = () => button.closest("dialog").close();
}

function setSettings(values) {
  saved = values;
  byId("current-score").textContent = String(values.min_score);
  byId("current-merge-score").textContent = String(values.merge_score);
  byId("settings").disabled = false;
}

function notifyUser(message) {
  byId("feedback").textContent = message;
  byId("feedback").hidden = !message;
}

function matches(values) {
  return fields.every(input => input.valueAsNumber === values[input.name]);
}

function updateControls() {
  save.disabled = saving || matches(saved);
  byId("reset").disabled = saving || matches(defaults);
  const merge = byId("merge_score");
  notifyUser(merge.validity.valid && merge.valueAsNumber < saved.merge_score
    ? "병합한 토픽은 다시 분리할 수 없습니다." : "");
}

function loadDraft(values) {
  for (const input of fields) input.value = values[input.name];
  updateControls();
}

byId("settings").onclick = () => {
  loadDraft(saved);
  form.querySelector(".layout").scrollTop = 0;
  settings.showModal();
};
byId("close").onclick = () => settings.close();
byId("reset").onclick = () => loadDraft(defaults);
settings.onclick = event => {
  if (event.target === settings && !saving) settings.close();
};
settings.oncancel = event => {
  if (saving) event.preventDefault();
};
form.oninput = updateControls;
form.addEventListener("focusin", event => {
  if (event.target.type === "number") event.target.select();
});
form.onkeydown = event => {
  if (!event.isComposing && event.target.type === "number" && event.key === "Enter") {
    event.preventDefault();
    event.target.blur();
  }
};
form.onsubmit = async event => {
  event.preventDefault();
  if (saving || save.disabled) return;
  const invalid = fields.find(input => !input.validity.valid);
  if (invalid) {
    invalid.focus();
    const range = invalid.min + " ~ " + invalid.max;
    notifyUser(range + (invalid.step === "any" ? " 사이로 입력하세요." : " 사이의 정수를 입력하세요."));
    return;
  }
  const data = Object.fromEntries(fields.map(input => [input.name, input.valueAsNumber]));
  saving = true;
  for (const input of fields) input.readOnly = true;
  byId("close").disabled = byId("reset").disabled = save.disabled = true;
  notifyUser("저장 중…");
  try {
    const result = await requestJSON("/api/recall/settings", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(data),
    }, 8000);
    setSettings(result);
    settings.close();
  } catch {
    notifyUser("저장 결과를 확인할 수 없습니다.");
  } finally {
    saving = false;
    for (const input of fields) input.readOnly = false;
    byId("close").disabled = false;
    save.disabled = matches(saved);
    byId("reset").disabled = matches(defaults);
  }
};

async function entryPage(path, before) {
  const url = before ? `${path}?before=${before}` : path;
  const page = await requestJSON(url);
  const lines = page.entries.reverse().map(entry => {
    const at = new Date(entry.timestamp / 1000);
    return `${journalDate.format(at)} ${clock.format(at)} ${entry.source}: ${entry.message || "(빈 메시지)"}`;
  });
  return {lines, before: page.before};
}

async function copyLogs(text, active) {
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      if (!active()) return;
    }
  }
  // The Clipboard API is unavailable over plain HTTP on the local network.
  const field = document.createElement("textarea");
  field.value = text;
  field.readOnly = true;
  journal.append(field);
  try {
    field.select();
    if (!document.execCommand("copy")) throw new Error();
  } finally {
    field.remove();
    byId("entries-content").focus({preventScroll: true});
  }
}

journal.onclick = event => {
  if (event.target !== journal) return;
  const box = journal.getBoundingClientRect();
  if (event.clientX < box.left || event.clientX > box.right ||
      event.clientY < box.top || event.clientY > box.bottom) journal.close();
};

function showEntries(path, title) {
  journal.setAttribute("aria-label", title);
  const content = byId("entries-content");
  const status = byId("entries-status");
  const more = byId("entries-more");
  const copy = byId("entries-copy");
  const error = byId("copy-error");
  const records = document.createElement("ol");
  const active = () => journal.open && records.isConnected;
  content.replaceChildren(status, records);
  const resize = new ResizeObserver(() => {
    journal.classList.toggle("fits", content.scrollHeight <= content.clientHeight);
  });
  for (const element of [content, status, records]) resize.observe(element);
  journal.addEventListener("close", () => resize.disconnect(), {once: true});
  copy.classList.remove("copied");
  more.hidden = true;
  error.textContent = "";
  let before, feedbackTimer;
  async function load() {
    if (document.activeElement === more) content.focus({preventScroll: true});
    copy.disabled = more.disabled = true;
    status.textContent = "원본을 불러오는 중…";
    try {
      const page = await entryPage(path, before);
      if (!active()) return;
      const lines = document.createDocumentFragment();
      for (const line of page.lines) append(lines, "li", line);
      const newest = lines.lastElementChild;
      records.prepend(lines);
      before = page.before;
      status.textContent = records.childElementCount ? "" : "보관된 원본이 없습니다.";
      more.classList.remove("retry");
      more.title = "이전 기록 더 보기";
      more.hidden = !before;
      newest?.scrollIntoView({block: "end"});
    } catch {
      if (!active()) return;
      status.textContent = "원본을 불러오지 못했습니다.";
      more.classList.add("retry");
      more.title = "다시 시도";
      more.hidden = false;
      status.scrollIntoView({block: "start"});
    } finally {
      if (active()) {
        more.setAttribute("aria-label", more.title);
        more.disabled = false;
        copy.disabled = !records.childElementCount;
      }
    }
  }
  copy.onclick = async () => {
    clearTimeout(feedbackTimer);
    copy.classList.remove("copied");
    copy.disabled = more.disabled = true;
    error.textContent = "";
    try {
      const chunks = [Array.from(records.children, item => item.textContent).join("\n")];
      let cursor = before;
      while (cursor) {
        const page = await entryPage(path, cursor);
        if (!active()) return;
        chunks.push(page.lines.join("\n"));
        cursor = page.before;
      }
      await copyLogs(chunks.reverse().join("\n"), active);
      if (active()) copy.classList.add("copied");
    } catch {
      if (active()) error.textContent = "로그를 복사하지 못했습니다.";
    } finally {
      if (active()) {
        copy.disabled = more.disabled = false;
        feedbackTimer = setTimeout(() => {
          if (!active()) return;
          copy.classList.remove("copied");
          error.textContent = "";
        }, 1500);
      }
    }
  };
  more.onclick = load;
  journal.showModal();
  load();
}

function rawButton(button, scope, id, count, title) {
  button.type = "button";
  button.classList.add("raw");
  button.textContent = entries(count);
  button.setAttribute("aria-haspopup", "dialog");
  button.setAttribute("aria-label", `${title} ${entries(count)} 보기`);
  button.title = "저널 원본 보기";
  button.onclick = () => showEntries(`/api/${scope}/${id}/entries`, title);
}

function row(topic, open) {
  const item = byId("row").content.firstElementChild.cloneNode(true);
  item.dataset.id = topic.id;
  item.open = open;
  const at = new Date(topic.updated / 1000);
  const time = item.querySelector("time");
  time.dateTime = at.toISOString();
  time.textContent = minute.format(at);
  const title = `토픽 #${topic.id} · 저널 원본`;
  rawButton(item.querySelector(".logs"), "topics", topic.id, topic.count, title);
  const text = item.querySelector(".text");
  if (topic.pending) append(text, "span", `대기 ${entries(topic.pending_entries)}`).className = "pending";
  text.append(topic.summary || "첫 요약 대기 중");

  const extra = item.querySelector(".extra");
  const last = topic.last_compacted_at;
  const recent = last ? `최근 요약 ${new Date(last * 1000).toLocaleString("ko-KR")}` : "요약 이력 없음";
  const meta = append(extra, "p", `#${topic.id} · `);
  const source = append(meta, "button", "");
  rawButton(source, "topics", topic.id, topic.count, title);
  source.prepend("저널 원본 ");
  meta.append(` · 요약 ${topic.compactions}회 · ${recent}`);
  if (topic.related.length) {
    append(extra, "h3", "유사 토픽");
    for (const match of topic.related) {
      append(extra, "p", `#${match.id} · ${match.score.toFixed(4)}　${match.summary || ""}`);
    }
  }
  for (const entry of topic.history) {
    const heading = append(extra, "h3", `${stamp.format(entry.at * 1000)} · `);
    const source = append(heading, "button", "");
    rawButton(source, "compactions", entry.id, entry.input_count, `요약 #${entry.id} · 저널 원본`);
    source.prepend("원본 ");
    heading.append(` · ${duration(entry.duration_ms)}`);
    append(extra, "p", entry.summary);
  }
  return item;
}

function renderQueue(queued) {
  const queue = byId("consolidation-queue");
  queue.replaceChildren();
  for (const topic of queued) {
    const button = append(queue, "button", `#${topic.id} · 대기 ${entries(topic.pending_entries)} · ${topic.summary || "첫 요약 대기 중"}`);
    button.onclick = async () => {
      if (query.value || !topics.has(topic.id)) {
        query.value = "";
        byId("clear").hidden = true;
        await resetFeed(topic.day);
      }
      const item = byId("feed").querySelector(`details[data-id="${topic.id}"]`);
      if (!item) return;
      item.open = true;
      item.querySelector("summary").focus();
    };
  }
  queue.hidden = !queue.childElementCount;
}

function render(visible, more) {
  const open = new Set(Array.from(document.querySelectorAll("details[open]"), item => item.dataset.id));
  const focus = document.activeElement.closest("details")?.dataset.id;
  const groups = new Map();
  let focused;
  for (const topic of visible) {
    const date = new Date(topic.updated / 1000);
    const label = date.getFullYear() === new Date().getFullYear()
      ? day.format(date) : `${date.getFullYear()}년 ${day.format(date)}`;
    if (!groups.has(label)) {
      const group = document.createElement("div");
      group.className = "group";
      if (more || groups.size) append(group, "h2", label);
      groups.set(label, group);
    }
    const item = row(topic, open.has(String(topic.id)));
    groups.get(label).append(item);
    if (item.dataset.id === focus) focused = item;
  }
  if (more) {
    byId("feed").append(...groups.values());
    return;
  }
  const label = groups.keys().next().value || "";
  const weekday = label.indexOf("(");
  byId("day").textContent = weekday < 0 ? label : label.slice(0, weekday);
  if (weekday >= 0) append(byId("day"), "span", label.slice(weekday));
  byId("feed").replaceChildren(...groups.values());
  focused?.querySelector("summary").focus({preventScroll: true});
  byId("status").hidden = visible.length > 0;
  byId("status").textContent = query.value.trim() ? "검색 결과가 없습니다." : "수집된 로그가 없습니다.";
}

function resetFeed(end = null) {
  through = end;
  hasMore = false;
  return refresh();
}

function loadIfNeeded() {
  if (loading || !hasMore) return;
  const bottom = byId("feed").getBoundingClientRect().bottom;
  if (bottom <= innerHeight + (scrollY > 0 ? 24 : 1)) refresh(true);
}

async function refresh(more = false) {
  clearTimeout(refreshTimer);
  const request = ++requestNumber;
  loading = true;
  const params = new URLSearchParams({tz: day.resolvedOptions().timeZone});
  if (oldest) params.set("order", "oldest");
  if (query.value.trim()) params.set("q", query.value.trim());
  if (through) params.set(more ? "after" : "through", through);
  try {
    const previous = saved;
    const data = await requestJSON(`/api/topics?${params}`);
    if (request !== requestNumber) return;
    monitor(data, data.pending_topics, previous);
    byId("total").textContent = `토픽 ${data.total_topics}개 · 로그 ${data.total_entries.toLocaleString()}건`;
    const queue = JSON.stringify(data.pending_topics);
    if (queue !== lastQueue) {
      renderQueue(data.pending_topics);
      lastQueue = queue;
    }
    through = data.through || through;
    hasMore = data.has_more;
    if (!more) topics.clear();
    const page = data.topics.filter(topic => !topics.has(topic.id));
    for (const topic of page) {
      topic.history = [];
      topics.set(topic.id, topic);
    }
    for (const topic of page) {
      for (const match of topic.related) {
        match.summary = data.related_summaries[match.id] ?? topics.get(match.id)?.summary;
      }
    }
    for (const entry of data.compactions) topics.get(entry.topic_id)?.history.push(entry);
    const content = JSON.stringify([query.value.trim(), ...topics.values()]);
    if (content !== lastContent) {
      render(page, more);
      lastContent = content;
    }
    requestAnimationFrame(loadIfNeeded);
  } catch {
    if (request !== requestNumber) return;
    for (const value of document.querySelectorAll("dd, .vitals b")) value.textContent = "–";
    connection("연결 끊김", "error");
  } finally {
    if (request === requestNumber) {
      loading = false;
      refreshTimer = setTimeout(refresh, 3000);
    }
  }
}

window.addEventListener("scroll", loadIfNeeded);
window.addEventListener("resize", loadIfNeeded);
new ResizeObserver(loadIfNeeded).observe(document.body);

byId("monitor").onclick = () => {
  const metrics = byId("metrics");
  metrics.hidden = !metrics.hidden;
  byId("monitor").setAttribute("aria-expanded", String(!metrics.hidden));
};
const sort = byId("sort");
const latestTitle = sort.title;
sort.onclick = () => {
  oldest = !oldest;
  sort.title = oldest ? "오래된순 · 최신순으로 변경" : latestTitle;
  sort.setAttribute("aria-label", sort.title);
  sort.classList.toggle("reverse", oldest);
  resetFeed();
};
function updateSearch() {
  byId("clear").hidden = !query.value;
  resetFeed();
}
function clearSearch() {
  query.value = "";
  updateSearch();
}
byId("clear").onclick = () => {
  clearSearch();
  query.focus();
};
byId("query").onsubmit = event => {
  event.preventDefault();
  updateSearch();
  if (query.value.trim()) query.blur();
  else query.focus();
};
query.oninput = updateSearch;
query.onkeydown = event => {
  if (event.key === "Escape" && !event.isComposing) clearSearch();
};
refresh();
