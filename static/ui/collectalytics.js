import { api } from './api.js';
import { bindDialog } from './dialog.js';

// Collectalytics: statistics for one collection the account owns or follows, a creator
// check for "what have I added from them lately", a Civitai-ready stats snippet, and the
// review queue of a collection the account owns, where an item can be accepted with a
// thanks comment, and, for an owned collection, who added its items.
// The server hands over every accepted item; the counting is done here so days follow
// the reader's own time zone.
// The last opened collection and the day/week choice, kept across restarts.
const STATE_KEY = 'civitaiCollectalytics';
const SNIPPET_KEY = 'civitaiCollectalyticsSnippet';
// The thanks comment, by collection id, kept only where it differs from the default.
// The comment for a creator's own submission, which thanks nobody, is under "<id>:creator".
const COMMENT_KEY = 'civitaiCollectalyticsComment';
const TOP_CREATORS = 20;
const RECENT = 15;
const CREATOR_THUMBS = 36;
const DAY_MS = 86400000;
const SVG = 'http://www.w3.org/2000/svg';
const DEFAULT_LINES = '{creators} unique creators 🎶\n{items} {noun} collected\n{followers} followers';

const $ = id => document.getElementById(id);

function readJSON(storage, key) {
  try { return JSON.parse(storage.getItem(key) || 'null') || {}; } catch (_) { return {}; }
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function svg(tag, attributes = {}, text) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

const number = value => Number(value || 0).toLocaleString();

function dayKey(date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

function startOfDay(date) { return new Date(date.getFullYear(), date.getMonth(), date.getDate()); }

function startOfWeek(date) {
  const day = startOfDay(date);
  day.setDate(day.getDate() - (day.getDay() + 6) % 7);
  return day;
}

function formatDay(date, withYear = false) {
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', ...(withYear ? { year: 'numeric' } : {}) });
}

function formatStamp(date) {
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

const relative = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });
function ago(date, now = Date.now()) {
  const seconds = (date.getTime() - now) / 1000;
  for (const [unit, size] of [['year', 31536000], ['month', 2592000], ['week', 604800], ['day', 86400], ['hour', 3600], ['minute', 60]]) {
    if (Math.abs(seconds) >= size) return relative.format(Math.round(seconds / size), unit);
  }
  return 'just now';
}

// The gap between two additions, in words: "12 days", "3 hours".
function span(ms) {
  const hours = ms / 3600000;
  if (hours < 1) return 'under an hour';
  if (hours < 48) return `${Math.round(hours)} hour${Math.round(hours) === 1 ? '' : 's'}`;
  const days = Math.round(hours / 24);
  return `${days} days`;
}

function escapeHTML(value) {
  return String(value).replace(/[&<>"']/g, character => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[character]);
}

// The collection's name is its brand, so it is linked exactly as written:
// "Music Focus 🎸" becomes "The [Music Focus 🎸] collection".
export function collectionTitle(name) {
  const clean = String(name || '').trim() || 'Untitled';
  return /\bcollection\b/i.test(clean) ? `The [${clean}]` : `The [${clean}] collection`;
}

// "2h 48m 20s": every unit from the largest one present down to seconds.
export function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600), minutes = Math.floor(total % 3600 / 60), rest = total % 60;
  if (hours) return `${hours}h ${minutes}m ${rest}s`;
  return minutes ? `${minutes}m ${rest}s` : `${rest}s`;
}

// The summed length of the videos, and how many have no length on Civitai.
export function videoLength(items) {
  const videos = items.filter(item => item.mediaType === 'video');
  const timed = videos.filter(item => Number(item.duration) > 0);
  return { videos: videos.length, missing: videos.length - timed.length,
    seconds: timed.reduce((sum, item) => sum + Number(item.duration), 0) };
}

// What a collection is "of", for "177 videos collected".
export function itemNoun(items) {
  const kinds = new Set(items.map(item => item.kind === 'image' ? item.mediaType : item.kind));
  const plural = items.length !== 1;
  const word = kinds.size !== 1 ? 'item' : ({ video: 'video', image: 'image', audio: 'track', model: 'model', post: 'post', article: 'article' })[[...kinds][0]] || 'item';
  return plural ? `${word}s` : word;
}

// The analysis of one collection's items, everything the panels draw from.
export function analyse(items) {
  const dated = [];
  const creators = new Map();
  for (const item of items) {
    const added = item.addedAt ? new Date(item.addedAt) : null;
    const entry = { ...item, added: added && !Number.isNaN(added.getTime()) ? added : null };
    const key = entry.creatorId != null ? `id:${entry.creatorId}` : `name:${(entry.creator || '').toLowerCase()}`;
    entry.creatorKey = key;
    if (!creators.has(key)) creators.set(key, { key, name: entry.creator || 'Unknown creator', profileUrl: entry.profileUrl, items: [] });
    creators.get(key).items.push(entry);
    if (entry.added) dated.push(entry);
  }
  dated.sort((a, b) => b.added - a.added || b.collectionItemId - a.collectionItemId);
  const byAdded = (a, b) => (b.added?.getTime() ?? -Infinity) - (a.added?.getTime() ?? -Infinity) || b.collectionItemId - a.collectionItemId;
  for (const creator of creators.values()) {
    creator.items.sort(byAdded);
    creator.last = creator.items.find(item => item.added)?.added || null;
  }
  // Each item's previous addition from the same creator, for the "Recently added" list.
  const previous = new Map();
  for (const creator of creators.values()) {
    const datedItems = creator.items.filter(item => item.added);
    datedItems.forEach((item, index) => previous.set(item.collectionItemId, datedItems[index + 1] || null));
  }
  const ranked = [...creators.values()].sort((a, b) => b.items.length - a.items.length || a.name.localeCompare(b.name));
  return { items, dated, creators, ranked, previous, first: dated.at(-1)?.added || null, last: dated[0]?.added || null };
}

// Additions per day or per week, with every empty bucket in between.
// With ``categoryOf``, each bucket also counts its items by category, for a stacked chart.
export function buckets(dated, unit, categoryOf = null) {
  if (!dated.length) return [];
  const start = unit === 'week' ? startOfWeek : startOfDay;
  const counts = new Map();
  const parts = new Map();
  for (const item of dated) {
    const key = dayKey(start(item.added));
    counts.set(key, (counts.get(key) || 0) + 1);
    if (categoryOf) {
      const bucket = parts.get(key) || {};
      const category = categoryOf(item);
      bucket[category] = (bucket[category] || 0) + 1;
      parts.set(key, bucket);
    }
  }
  const result = [];
  const end = start(dated[0].added);
  for (let cursor = start(dated.at(-1).added); cursor <= end;) {
    const key = dayKey(cursor);
    result.push({ key, date: new Date(cursor), count: counts.get(key) || 0, ...(categoryOf ? { parts: parts.get(key) || {} } : {}) });
    cursor = new Date(cursor.getFullYear(), cursor.getMonth(), cursor.getDate() + (unit === 'week' ? 7 : 1));
  }
  return result;
}

// Who added what, from the server's lookup. Civitai shows no one which items were reviewed,
// so items are grouped by who added them, never called accepted submissions. One palette
// throughout: "owner" (blue, also every item not looked up yet), "collaborator" (today's
// list), another account's "recommended" pick of someone else's artwork, a "self"
// submission of their own, "unknown" when Civitai named nobody, and "unchecked".
export const CATEGORIES = ['owner', 'collaborator', 'recommended', 'self', 'unknown', 'unchecked'];

export function itemCategory(item, row) {
  if (!row) return 'unchecked';
  if (row.source !== 'other') return row.source;
  return item.creatorId != null && item.creatorId === row.adderId ? 'self' : 'recommended';
}

// Civitai's rejection reasons, as a reviewer sees them; Other and Automated come only from
// its automated review.
export const REJECTION_REASONS = {
  OffTopic: 'Off topic', WrongFormat: 'Wrong format', Duplicate: 'Duplicate', Quality: 'Quality',
  RulesViolation: 'Rules violation', Other: 'Other (automated)', Automated: 'Automated review', none: 'No reason given',
};

export function attribution(items, answer, rejected = []) {
  const counts = Object.fromEntries(CATEGORIES.map(category => [category, 0]));
  const looked = new Map((answer?.adders || []).map(row => [row.collectionItemId, row]));
  const people = new Map((answer?.people || []).map(person => [person.id, person]));
  const categories = new Map();
  const others = new Map();
  for (const item of items) {
    const row = looked.get(item.collectionItemId);
    const category = itemCategory(item, row);
    counts[category] += 1;
    categories.set(item.collectionItemId, category);
    if (category !== 'recommended' && category !== 'self') continue;
    if (!others.has(row.adderId)) {
      others.set(row.adderId, other(row.adderId));
    }
    const entry = others.get(row.adderId);
    entry.count += 1;
    entry[category] += 1;
    entry.items.push({ ...item, category });
  }
  function other(id) {
    const person = people.get(id) || {};
    return { id, name: person.name || `User ${id}`, profileUrl: person.profileUrl || null,
      count: 0, self: 0, recommended: 0, rejected: 0, items: [], rejectedItems: [] };
  }
  // Rejected submissions, by submitter where Civitai named one. Nothing is left out: the
  // owner's and collaborators' own are counted and reported apart from other accounts'.
  const reasons = new Map();
  const rejections = { total: rejected.length, fromOthers: 0, adderUnknown: 0, fromInside: 0 };
  for (const item of rejected) {
    const reason = item.rejectionReason && REJECTION_REASONS[item.rejectionReason] ? item.rejectionReason : 'none';
    reasons.set(reason, (reasons.get(reason) || 0) + 1);
    const row = looked.get(item.collectionItemId);
    if (!row || row.adderId == null) { rejections.adderUnknown += 1; continue; }
    if (row.source !== 'other') { rejections.fromInside += 1; continue; }
    if (!others.has(row.adderId)) others.set(row.adderId, other(row.adderId));
    others.get(row.adderId).rejected += 1;
    others.get(row.adderId).rejectedItems.push(item);
    rejections.fromOthers += 1;
  }
  rejections.reasons = [...reasons].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  const ranked = [...others.values()].sort((a, b) => b.count + b.rejected - a.count - a.rejected
    || b.count - a.count || a.name.localeCompare(b.name));
  return { counts, total: items.length, categories, ranked, unique: ranked.length, rejections };
}

// The snippet as Civitai-safe HTML and as plain text. Only tags that survive the
// article editor, model descriptions and post descriptions are produced: a heading
// (or a bold line), one paragraph with line breaks, <strong> and a plain link.
export function snippet({ title, lines, heading }, values, url) {
  // Typed text is escaped piece by piece; only the placeholders gain markup.
  const fill = (text, html) => text.split(/(\{\w+\})/).map(part => {
    const name = part.match(/^\{(\w+)\}$/)?.[1];
    if (!name || !(name in values)) return html ? escapeHTML(part) : part;
    const value = String(values[name]);
    if (!html) return value;
    return name === 'noun' ? escapeHTML(value) : `<strong>${escapeHTML(value)}</strong>`;
  }).join('');
  const titleHTML = (() => {
    const match = title.match(/^(.*?)\[(.+?)\](.*)$/s);
    if (!match) return escapeHTML(fill(title, false));
    const [, before, link, after] = match;
    return `${escapeHTML(fill(before, false))}<a href="${escapeHTML(url)}">${escapeHTML(fill(link, false))}</a>${escapeHTML(fill(after, false))}`;
  })();
  const titleText = fill(title.replace(/\[(.+?)\]/s, '$1'), false);
  const body = lines.split('\n').map(line => line.trim()).filter(Boolean);
  const head = heading === 'p' ? `<p><strong>${titleHTML}</strong></p>` : `<${heading}>${titleHTML}</${heading}>`;
  const html = body.length ? `${head}<p>${body.map(line => fill(line, true)).join('<br>')}</p>` : head;
  const text = [titleText, ...body.map(line => fill(line, false))].join('\n');
  return { html, text };
}

export function mountCollectalytics() {
  const saved = readJSON(localStorage, STATE_KEY);
  const state = {
    collections: null, selected: saved.collectionId ?? null, report: null, analysis: null,
    bucket: saved.bucket === 'week' ? 'week' : 'day', allCreators: false, creatorKey: null,
    day: null, loading: 0, listing: null, active: false, account: undefined, review: null,
    adders: null, allSubmitters: false, addersLoading: null, categories: null, daysScrolled: false,
    // Bumped when the account changes, so answers for the previous one are dropped.
    epoch: 0, stale: false,
  };
  const section = $('collectalytics');
  if (!section) return { setActive() {} };

  function save() {
    localStorage.setItem(STATE_KEY, JSON.stringify({ collectionId: state.selected, bucket: state.bucket }));
  }

  function message(text, error = false) {
    $('caMessage').textContent = text;
    $('caMessage').classList.toggle('error', error);
  }

  function loadCollections(refresh = false) {
    if (state.listing?.epoch === state.epoch) return state.listing.promise;
    const listing = { epoch: state.epoch };
    listing.promise = readCollections(refresh, listing.epoch).finally(() => {
      if (state.listing === listing) state.listing = null;
    });
    state.listing = listing;
    return listing.promise;
  }

  async function readCollections(refresh, epoch) {
    message('Reading your collections from Civitai…');
    try {
      const { collections } = await api(`/api/collectalytics/collections${refresh ? '?refresh=1' : ''}`);
      if (epoch !== state.epoch) return;
      state.collections = collections;
      renderPicker();
      if (!collections.length) { message('No collections found that you own or follow.'); return; }
      if (state.creatorTarget && !collections.some(item => item.id === state.selected)) {
        state.creatorTarget = null;
        message('Own or follow Music Focus on Civitai to view its creator statistics.', true);
        $('caBody').classList.add('hidden');
        return;
      }
      const keep = collections.find(item => item.id === state.selected);
      await open(state.reviewTarget ?? keep?.id ?? collections[0].id, false);
    } catch (error) {
      if (epoch !== state.epoch) return;
      state.collections = null;
      message(error.message, true);
      $('caBody').classList.add('hidden');
    }
  }

  function renderPicker() {
    const select = $('caCollection');
    select.replaceChildren();
    const groups = [['Owned', state.collections.filter(item => item.owned)],
      ['Followed', state.collections.filter(item => !item.owned)]];
    for (const [label, items] of groups) {
      if (!items.length) continue;
      const group = element('optgroup');
      group.label = label;
      for (const item of items) {
        const option = element('option', '', item.ownerName ? `${item.name} — ${item.ownerName}` : item.name);
        option.value = String(item.id);
        group.append(option);
      }
      select.append(group);
    }
    select.disabled = !state.collections.length;
    if (state.selected != null) select.value = String(state.selected);
  }

  async function open(id, refresh) {
    const token = ++state.loading;
    const reviewRequested = state.reviewTarget === id;
    state.reviewTarget = null;
    if (reviewRequested && !state.collections.some(item => item.id === id && item.owned)) {
      $('caBody').classList.add('hidden');
      $('caRefresh').disabled = false;
      message('Music Focus is unavailable for review on this account.', true);
      return;
    }
    if (state.creatorTarget?.collectionId !== id) state.creatorTarget = null;
    state.selected = id;
    state.submitterId = null;
    state.daysScrolled = false;
    state.categories = null;
    state.creatorKey = null;
    state.day = null;
    save();
    $('caCollection').value = String(id);
    $('caRefresh').disabled = true;
    // The editor belongs to the report on screen; it waits until the new one arrives.
    setSnippetEnabled(false);
    const name = state.collections?.find(item => item.id === id)?.name || 'the collection';
    message(`Reading ${name} from Civitai… a large collection takes a few seconds.`);
    try {
      const report = await api(`/api/collectalytics/collection?id=${id}${refresh ? '&refresh=1' : ''}`, { timeoutMs: 180000 });
      if (token !== state.loading) return;
      state.report = report;
      state.analysis = analyse(report.items);
      const fetched = new Date(report.fetchedAt);
      message(`${number(report.items.length)} accepted items read ${Number.isNaN(fetched.getTime()) ? '' : `at ${fetched.toLocaleTimeString(undefined, { timeStyle: 'short' })}`}.` +
        (report.truncated ? ' This collection is larger than the app reads at once, so only the most recently added items are counted.' : ''));
      render();
      loadReview(token, report.collection, refresh || reviewRequested);
      loadInsights(token, report.collection, refresh);
    } catch (error) {
      if (token !== state.loading) return;
      message(error.message, true);
      $('caBody').classList.add('hidden');
    } finally {
      if (token === state.loading) $('caRefresh').disabled = false;
    }
  }

  // -- who added the items ---------------------------------------------------------

  const CATEGORY_LABELS = {
    owner: 'Added by you', collaborator: 'Collaborators', recommended: 'Others’ picks of someone else’s work',
    self: 'Self-submitted by the artist', unknown: 'Adder not reported', unchecked: 'Not checked yet',
  };
  // Blue is the collection's owner: you, or them by name in a collection you follow.
  function categoryLabel(category) {
    const answer = state.adders;
    if (category !== 'owner' || !answer || answer.owned) return CATEGORY_LABELS[category];
    return `Added by ${answer.ownerName || 'the owner'}`;
  }
  // Stacked from the baseline up. Items not looked up yet stay in the default blue.
  const STACK = ['owner', 'collaborator', 'recommended', 'self', 'unknown'];
  const stackOf = category => (category === 'unchecked' ? 'owner' : category);

  // Rejected submissions first, where Civitai lists them, so their submitters are looked up
  // with everything else. A refusal or failure only leaves rejections out.
  async function loadInsights(token, collection, refresh) {
    state.rejections = null;
    state.adders = null;
    $('caAddersPanel').classList.remove('hidden');
    showAddersLoading();
    try {
      const answer = await api(`/api/collectalytics/rejections?id=${collection.id}${refresh ? '&refresh=1' : ''}`, { timeoutMs: 120000 });
      if (token === state.loading) state.rejections = answer;
    } catch (_) {
      // Rejections are extra; the rest of the panel does without them.
    }
    if (token === state.loading) loadAdders(token, collection, refresh);
  }

  // Looked up for every collection, owned or followed, after the statistics. Civitai only
  // answers where the account may add or manage; elsewhere the server says unavailable.
  // The server answers one small batch per call and spaces its lookups out; this asks
  // batch after batch up to a round, drawing as it goes, and stops when another
  // collection is opened.
  async function loadAdders(token, collection, refresh, more = false) {
    $('caAddersPanel').classList.remove('hidden');
    if (!more) { state.adders = null; state.categories = null; state.allSubmitters = false; }
    const loading = { token, checked: state.adders?.checked ?? 0, target: null };
    state.addersLoading = loading;
    const current = () => token === state.loading && state.addersLoading === loading;
    showAddersLoading();
    try {
      let answer = await api(`/api/collectalytics/adders?id=${collection.id}${refresh ? '&refresh=1' : ''}${more ? '&more=1' : ''}`, { timeoutMs: 120000 });
      loading.target = (more ? loading.checked : 0) + answer.round;
      while (current()) {
        const progressed = answer.checked > loading.checked;
        loading.checked = answer.checked;
        state.adders = answer;
        renderAdders();
        if (answer.complete || answer.error || !answer.available || !progressed || answer.checked >= loading.target) break;
        answer = await api(`/api/collectalytics/adders?id=${collection.id}&more=1`, { timeoutMs: 120000 });
      }
    } catch (error) {
      if (current()) addersNote(error.message, true);
    } finally {
      if (current()) { state.addersLoading = null; if (state.adders) renderAdders(); else showAddersLoading(false); }
    }
  }

  // Before the first batch: a placeholder bar. While more are read: progress in the note.
  function showAddersLoading(active = true) {
    $('caAddersPanel').classList.toggle('loading', active && !state.adders);
    $('caAddersPanel').setAttribute('aria-busy', String(active));
    $('caAddersMore').disabled = active;
    if (state.adders) {
      if (active) { $('caAddersMore').classList.add('hidden'); addersNote('Checking more items on Civitai…'); }
      return;
    }
    $('caSubmitters').replaceChildren();
    $('caAddersParts').classList.add('hidden');
    $('caAddersCaveat').textContent = '';
    if (!active) return;
    $('caAddersShare').replaceChildren(element('div', 'ca-share-bar ca-share-placeholder'));
    addersNote('Reading who added each item from Civitai, a batch at a time…');
  }

  function addersNote(text, error = false) {
    $('caAddersNote').textContent = text;
    $('caAddersNote').classList.toggle('error', error);
  }

  function renderAdders() {
    const answer = state.adders;
    const summary = attribution(state.report.items, answer, state.rejections?.available ? state.rejections.items : []);
    const { counts, total } = summary;
    const pct = value => `${(value / (total || 1) * 100).toFixed(1)}%`;
    const remaining = answer.images - answer.checked;
    const loading = state.addersLoading;
    const busy = !!loading && !answer.error;
    $('caAddersPanel').classList.remove('loading');
    $('caAddersPanel').setAttribute('aria-busy', String(busy));
    $('caAddersParts').classList.remove('hidden');
    const progress = $('caAddersProgress');
    progress.classList.toggle('hidden', !busy || !loading.target);
    if (busy && loading.target) {
      const done = Math.min(1, answer.checked / Math.min(loading.target, answer.images || 1));
      progress.firstElementChild.style.width = `${(done * 100).toFixed(1)}%`;
    }
    if (!answer.available) {
      // Civitai names nobody to this account: say so once, and leave the charts as they are.
      progress.classList.add('hidden');
      $('caAddersMore').classList.add('hidden');
      $('caAddersParts').classList.add('hidden');
      $('caAddersShare').replaceChildren();
      $('caAddersCaveat').textContent = '';
      addersNote('Civitai doesn’t tell your account who added this collection’s items. It only does for the owner, collaborators, and followers of collections that take submissions.');
      state.categories = null;
      renderDays();
      return;
    }
    const rejectedProgress = answer.rejectedImages ? ` Submitters of ${number(answer.rejectedChecked)} of ${number(answer.rejectedImages)} rejected items checked.` : '';
    addersNote((busy ? `Checking who added each item… ${number(answer.checked)} of ${number(total)} so far, newest added first.`
      : `${number(answer.checked)} of ${number(total)} items checked, newest added first.`) + rejectedProgress +
      (total - answer.images ? ` ${number(total - answer.images)} ${total - answer.images === 1 ? 'is not an image and is' : 'are not images and are'} not looked up.` : '') +
      (answer.error ? ` ${answer.error}` : ''), !!answer.error);
    const more = $('caAddersMore');
    more.classList.toggle('hidden', !remaining || busy);
    more.disabled = busy;
    more.textContent = `Check ${number(Math.min(answer.round, remaining))} more`;

    // The whole collection as one bar: every item in exactly one part, unknowns included.
    const bar = element('div', 'ca-share-bar');
    bar.setAttribute('role', 'img');
    bar.setAttribute('aria-label', CATEGORIES.map(category => `${categoryLabel(category)}: ${counts[category]}`).join(', '));
    const legend = element('ul', 'ca-share-legend');
    for (const category of CATEGORIES) {
      const count = counts[category];
      if (!count) continue;
      const part = element('span', `ca-share-part ca-cat-${category}`);
      part.style.flexGrow = String(count);
      part.title = `${categoryLabel(category)}: ${number(count)} (${pct(count)})`;
      bar.append(part);
      const entry = element('li');
      entry.dataset.category = category;
      entry.append(element('span', `ca-swatch ca-cat-${category}`), element('span', 'ca-share-name', categoryLabel(category)),
        element('strong', '', number(count)), element('span', 'ca-share-pct', pct(count)));
      legend.append(entry);
    }
    $('caAddersShare').replaceChildren(bar, legend);
    state.rejectionsLine = rejectionsLine(summary, answer);
    renderSubmitters(summary);
    $('caAddersCaveat').textContent = caveat(answer);
    // The day chart above fills in by category as batches arrive.
    state.categories = summary.categories;
    renderDays();
  }

  // Civitai shows no one which items were reviewed, so this says what "other accounts"
  // can and cannot mean, in one line under the heading.
  function caveat(answer) {
    return answer.write === 'Review'
      ? 'Items from other accounts are probably accepted submissions. Civitai doesn’t show which items were reviewed, so this isn’t confirmed.'
      : 'This collection doesn’t take submissions for review now, so items from other accounts may have been added directly.';
  }

  // Only where Civitai lists rejections: how many, how many of the submissions from other
  // accounts were accepted, and the reasons given.
  function showsRejections() {
    return !!state.rejections?.available && state.rejections.items.length > 0;
  }

  // One line under the ranking, where Civitai lists rejections: the overall acceptance rate,
  // and the rejections the per-account listing cannot show. Reasons are on each item.
  function rejectionsLine(summary, answer) {
    if (!state.rejections?.available) return '';
    const { rejections, counts } = summary;
    if (!rejections.total) return ' No rejected submissions.';
    const accepted = counts.recommended + counts.self;
    const decided = accepted + rejections.fromOthers + rejections.adderUnknown;
    return ` ${number(rejections.total)} rejected${state.rejections.truncated ? ' (the newest 1,000 read)' : ''}; ` +
      `${(accepted / (decided || 1) * 100).toFixed(1)}% of submissions from other accounts were accepted${answer.complete ? '' : ' so far'}.` +
      (rejections.fromInside ? ` ${number(rejections.fromInside)} rejected ${rejections.fromInside === 1 ? 'was' : 'were'} added by ${answer.owned ? 'you' : 'the owner'} or a collaborator.` : '') +
      (rejections.adderUnknown ? ` ${number(rejections.adderUnknown)} rejected ha${rejections.adderUnknown === 1 ? 's' : 've'} no known submitter.` : '') +
      ' Deleted rejections aren’t counted.';
  }

  // One account's items: what was accepted, marked as their own artwork or someone else's,
  // and what was rejected with the reason. Newest added first; links to their profile.
  function renderSubmitter(entry, withRejected) {
    const box = $('caSubmitter');
    box.classList.toggle('hidden', !entry);
    if (!entry) { box.replaceChildren(); return; }
    const head = element('div', 'ca-creator-head');
    head.append(entry.profileUrl ? profileLink(`${entry.name} ↗`, entry.profileUrl) : element('strong', '', entry.name));
    const decided = entry.count + entry.rejected;
    head.append(element('span', '', `${number(entry.count)} accepted` +
      (withRejected ? ` · ${number(entry.rejected)} rejected · ${(entry.count / (decided || 1) * 100).toFixed(0)}% accepted` : '')));
    const parts = [head];
    const newest = list => [...list].map(item => {
      const added = item.addedAt ? new Date(item.addedAt) : null;
      return { ...item, added: added && !Number.isNaN(added.getTime()) ? added : null };
    }).sort((a, b) => (b.added?.getTime() ?? -Infinity) - (a.added?.getTime() ?? -Infinity));
    const section = (title, items, decorate) => {
      parts.push(element('h5', 'ca-submitter-section', `${title} · ${number(items.length)}`));
      const grid = element('div', 'ca-thumbs');
      grid.append(...newest(items).slice(0, CREATOR_THUMBS).map(decorate));
      parts.push(grid);
      if (items.length > CREATOR_THUMBS) parts.push(element('p', 'ca-empty', `And ${number(items.length - CREATOR_THUMBS)} older.`));
    };
    section('Accepted', entry.items, item => {
      const link = thumb(item, true);
      link.classList.add('ca-thumb-marked');
      const mark = element('span', `ca-thumb-mark ca-cat-${item.category}`);
      mark.title = item.category === 'self' ? 'Their own artwork' : 'Someone else’s artwork';
      link.append(mark);
      return link;
    });
    if (withRejected) {
      section('Rejected', entry.rejectedItems, item => {
        // Not in the collection, so it opens on Civitai rather than in the app.
        const link = thumb(item, false, true);
        link.classList.add('ca-thumb-rejected');
        link.append(element('span', 'ca-thumb-caption', REJECTION_REASONS[item.rejectionReason] || REJECTION_REASONS.none));
        return link;
      });
    }
    box.replaceChildren(...parts);
  }

  // Other accounts as a small table: name, a bar split into their own artwork and others',
  // then each count beside its colour. Column headers stand in for a legend.
  function renderSubmitters(summary) {
    const { ranked } = summary;
    // The account listed beside the table: the one chosen, or the top one.
    if (!ranked.some(entry => entry.id === state.submitterId)) state.submitterId = ranked[0]?.id ?? null;
    const shown = state.allSubmitters ? ranked : ranked.slice(0, TOP_CREATORS);
    const withRejected = showsRejections();
    const columns = withRejected ? ['self', 'recommended', 'rejected'] : ['self', 'recommended'];
    $('caSubmitters').classList.toggle('with-rejected', withRejected);
    const max = Math.max(1, ...ranked.map(entry => entry.count + (withRejected ? entry.rejected : 0)));
    const top = ranked[0];
    const fromOthers = summary.counts.recommended + summary.counts.self;
    $('caSubmittersNote').textContent = (top
      ? `${number(summary.unique)} account${summary.unique === 1 ? '' : 's'}. ${top.name} added ${(top.count / (fromOthers || 1) * 100).toFixed(1)}% of the items from other accounts.`
      : 'No items from other accounts among those checked.') + (state.rejectionsLine || '');
    const head = element('div', 'ca-bar-row ca-submitter-row ca-submitter-head');
    head.setAttribute('aria-hidden', 'true');
    const headValues = element('span', 'ca-split-value');
    headValues.append(element('span', 'ca-split-part', 'Theirs'), element('span', 'ca-split-part', 'Others’'));
    if (withRejected) headValues.append(element('span', 'ca-split-part', 'Rejected'));
    head.append(element('span', 'ca-bar-name', 'Account'), element('span', ''), headValues);
    const rows = shown.map(entry => {
      // Choosing a row lists that account's items beside the table.
      const row = element('button', `ca-bar-row ca-submitter-row${entry.id === state.submitterId ? ' selected' : ''}`);
      row.type = 'button';
      row.dataset.adderId = String(entry.id);
      row.setAttribute('aria-pressed', String(entry.id === state.submitterId));
      row.addEventListener('click', () => { state.submitterId = entry.id; renderSubmitters(summary); });
      const rate = entry.count + entry.rejected ? ` · ${(entry.count / (entry.count + entry.rejected) * 100).toFixed(0)}% accepted` : '';
      row.title = `${entry.name}: ${number(entry.count)} added · ${number(entry.self)} their own artwork · ${number(entry.recommended)} someone else’s` +
        (withRejected ? ` · ${number(entry.rejected)} rejected${rate}` : '');
      const track = element('span', 'ca-bar-track ca-split-track');
      track.style.width = `${(entry.count + (withRejected ? entry.rejected : 0)) / max * 100}%`;
      const value = element('span', 'ca-bar-value ca-split-value');
      for (const category of columns) {
        const count = entry[category];
        const part = element('span', 'ca-split-part');
        part.dataset.category = category;
        if (count) {
          const fill = element('span', `ca-bar-fill ca-cat-${category}`);
          fill.style.flexGrow = String(count);
          track.append(fill);
          part.append(element('span', `ca-swatch ca-cat-${category}`), document.createTextNode(number(count)));
        }
        value.append(part);
      }
      const frame = element('span', 'ca-split-frame');
      frame.append(track);
      row.append(element('span', 'ca-bar-name', entry.name), frame, value);
      return row;
    });
    $('caSubmitters').replaceChildren(...(rows.length ? [head, ...rows] : []));
    renderSubmitter(ranked.find(entry => entry.id === state.submitterId), withRejected);
    const button = $('caAllSubmitters');
    button.classList.toggle('hidden', ranked.length <= TOP_CREATORS);
    button.textContent = state.allSubmitters ? `Show top ${TOP_CREATORS}` : `Show all ${number(ranked.length)}`;
  }

  // -- review queue ----------------------------------------------------------------

  // Only an owned collection has a queue to show. It is read after the statistics, so a
  // slow queue never holds them up, and dropped if another collection was opened since.
  async function loadReview(token, collection, refresh) {
    state.review = null;
    const panel = $('caReviewPanel');
    panel.classList.toggle('hidden', !collection.owned);
    $('caReview').replaceChildren();
    $('caReviewWrite').classList.add('hidden');
    if (!collection.owned) return;
    $('caReviewOpen').href = `${collection.url}/review`;
    reviewNote('Reading the review queue from Civitai…');
    try {
      const queue = await api(`/api/collectalytics/review?id=${collection.id}${refresh ? '&refresh=1' : ''}`, { timeoutMs: 120000 });
      if (token !== state.loading) return;
      state.review = { ...queue, token, items: queue.items.map(item => {
        const added = item.addedAt ? new Date(item.addedAt) : null;
        return { ...item, added: added && !Number.isNaN(added.getTime()) ? added : null };
      }).sort((a, b) => (a.added?.getTime() ?? Infinity) - (b.added?.getTime() ?? Infinity) || a.collectionItemId - b.collectionItemId) };
      renderReview();
    } catch (error) {
      if (token !== state.loading) return;
      reviewNote(error.message, true);
    }
  }

  function reviewNote(text, error = false) {
    $('caReviewNote').textContent = text;
    $('caReviewNote').classList.toggle('error', error);
  }

  function noteCount() {
    const { review } = state;
    const waiting = review.items.filter(item => !item.done).length;
    reviewNote(waiting
      ? `${number(waiting)} item${waiting === 1 ? '' : 's'} waiting, oldest first.${review.truncated ? ' Only the first 1,000 are listed.' : ''}`
      : review.acceptsSubmissions ? 'Nothing is waiting for review.'
        : 'Nothing is waiting for review. This collection does not take submissions for review.');
  }

  function renderReview() {
    const { review } = state;
    noteCount();
    $('caReviewWrite').classList.toggle('hidden', review.canAccept || !review.items.length);
    $('caReview').replaceChildren(...review.items.map(reviewRow));
  }

  function profileLink(name, url, className = '') {
    const node = element(url ? 'a' : 'span', className, name);
    if (url) { node.href = url; node.target = '_blank'; node.rel = 'noopener'; }
    return node;
  }

  function reviewRow(item) {
    const now = Date.now();
    const row = element('li', 'ca-review-row');
    row.dataset.collectionItemId = String(item.collectionItemId);
    const text = element('div', 'ca-review-text');
    text.append(profileLink(item.creator || 'Unknown creator', item.profileUrl, 'ca-creator-link'));
    const submitter = element('small', 'ca-review-submitter');
    if (!item.submitter) submitter.textContent = 'Submitter not reported by Civitai';
    else if (byCreator(item)) submitter.textContent = 'Submitted by the creator';
    else submitter.append('Submitted by ', profileLink(item.submitter, item.submitterProfileUrl));
    text.append(submitter);
    text.append(element('small', '', item.added ? `Added ${ago(item.added, now)} · ${formatStamp(item.added)}` : 'No added date'));
    const created = item.createdAt ? new Date(item.createdAt) : null;
    if (created && !Number.isNaN(created.getTime())) text.append(element('small', '', `Created ${formatDay(created, true)}`));
    if (Number(item.duration) > 0) text.append(element('small', '', `Length ${formatDuration(item.duration)}`));
    // Whether the creator is new to the collection is the usual first question.
    const key = item.creatorId != null ? `id:${item.creatorId}` : `name:${(item.creator || '').toLowerCase()}`;
    const known = state.analysis?.creators.get(key);
    text.append(element('small', known ? '' : 'ca-recent-note soon', known
      ? `${number(known.items.length)} already in the collection · newest added ${known.last ? ago(known.last, now) : 'on an unknown date'}`
      : 'New to this collection'));
    if (item.url) {
      const link = element('a', 'ca-review-item', 'Open on Civitai ↗');
      link.href = item.url; link.target = '_blank'; link.rel = 'noopener';
      text.append(link);
    }
    const actions = element('div', 'ca-review-actions');
    if (state.review.canAccept) {
      const accept = element('button', 'primary-button ca-accept', 'Review item');
      accept.type = 'button';
      accept.addEventListener('click', () => openAccept(item, row));
      actions.append(accept);
    }
    text.append(actions);
    row.append(thumb(item), text);
    return row;
  }

  // -- the accept dialog --------------------------------------------------------------

  // The exact comment for the item is shown before anything is posted, as Music Scout
  // does before adding to Music Focus. Editing it here changes this collection's comment.
  const acceptDialog = $('caAcceptDialog');
  bindDialog(acceptDialog, { labelledBy: 'caAcceptTitle', closeButtons: [$('caAcceptClose'), $('caAcceptCancel')] });
  let acceptTarget = null, previewToken = 0, previewTimer = 0;

  function openAccept(item, row) {
    acceptTarget = { item, row, review: state.review, posted: false, byCreator: byCreator(item) };
    const { review } = state;
    $('caAcceptEyebrow').textContent = `REVIEW QUEUE · ${review.collection.name.toUpperCase()}`;
    $('caCommentLabel').textContent = acceptTarget.byCreator
      ? 'Comment for a creator’s own submission' : 'Comment for this collection';
    $('caComment').value = commentTemplate(acceptTarget);
    $('caAcceptEditor').classList.add('hidden');
    $('caAcceptEdit').textContent = 'Edit';
    $('caAcceptCopy').textContent = 'Copy comment';
    $('caAcceptError').classList.add('hidden');
    refreshAccept();
    acceptDialog.showModal();
    $('caAcceptConfirm').focus();
  }

  // The summary, the buttons and the preview follow the comment as typed.
  function refreshAccept() {
    const target = acceptTarget;
    if (!target) return;
    const { item } = target;
    const template = $('caComment').value;
    const commenting = !!template.trim();
    const what = item.mediaType === 'video' ? 'video' : item.mediaType === 'audio' ? 'track' : item.kind === 'image' ? 'image' : item.kind;
    const thanked = /\{submitter\}/.test(template);
    $('caAcceptTitle').textContent = !commenting ? 'Accept without a comment?'
      : thanked ? 'Accept with thanks?' : 'Accept with a comment?';
    $('caAcceptSummary').textContent = commenting
      ? `Posts this comment on ${item.creator || 'the creator'}’s ${what}${thanked && item.submitter ? `, mentioning ${item.submitter} so Civitai notifies them` : ''}, then accepts it into ${state.review.collection.name}.`
      : `Accepts ${item.creator || 'the creator'}’s ${what} into ${state.review.collection.name}. Civitai tells the submitter.`;
    $('caAcceptConfirm').textContent = commenting ? 'Accept and comment' : 'Accept';
    $('caAcceptCopy').disabled = !commenting;
    const blocked = commenting && thanked && !item.submitter;
    if (blocked) acceptError('Civitai did not say who submitted this item, so the comment cannot mention them. Edit the comment or review it on Civitai.');
    else if (!target.posted) $('caAcceptError').classList.add('hidden');
    $('caAcceptConfirm').disabled = true;
    clearTimeout(previewTimer);
    const token = ++previewToken;
    previewTimer = setTimeout(async () => {
      try {
        const markup = commenting ? await commentPreview(template, item.collectionItemId) : '';
        if (token !== previewToken || acceptTarget !== target) return;
        showHTML($('caAcceptPreview'), markup || '<p class="ca-empty-comment">No comment is posted.</p>');
        $('caAcceptConfirm').disabled = blocked || target.posted;
      } catch (error) {
        if (token === previewToken) acceptError(error.message);
      }
    }, 150);
  }

  function acceptError(text) {
    $('caAcceptError').textContent = text;
    $('caAcceptError').classList.remove('hidden');
  }

  $('caAcceptEdit').addEventListener('click', () => {
    const editor = $('caAcceptEditor');
    editor.classList.toggle('hidden');
    $('caAcceptEdit').textContent = editor.classList.contains('hidden') ? 'Edit' : 'Done';
    if (!editor.classList.contains('hidden')) $('caComment').focus();
  });

  // Copies the comment formatted as well as plain, for doing it by hand on Civitai.
  $('caAcceptCopy').addEventListener('click', async () => {
    const preview = $('caAcceptPreview');
    let copied = false;
    try {
      if (!window.ClipboardItem || !navigator.clipboard?.write) throw new Error('unavailable');
      await navigator.clipboard.write([new ClipboardItem({
        'text/html': new Blob([preview.innerHTML], { type: 'text/html' }),
        'text/plain': new Blob([preview.innerText], { type: 'text/plain' }),
      })]);
      copied = true;
    } catch (_) {
      const selection = getSelection();
      const range = document.createRange();
      range.selectNodeContents(preview);
      selection.removeAllRanges();
      selection.addRange(range);
      copied = document.execCommand('copy');
      selection.removeAllRanges();
    }
    $('caAcceptCopy').textContent = copied ? 'Copied ✓' : 'Copy failed';
    setTimeout(() => { $('caAcceptCopy').textContent = 'Copy comment'; }, 2000);
  });

  $('caAcceptConfirm').addEventListener('click', async () => {
    const target = acceptTarget;
    if (!target || target.review !== state.review) return;
    const { item, row } = target;
    const template = $('caComment').value;
    $('caAcceptConfirm').disabled = true;
    $('caAcceptError').classList.add('hidden');
    try {
      const result = await api('/api/collectalytics/accept', { method: 'POST', timeoutMs: 120000,
        body: JSON.stringify({ collectionId: target.review.collection.id, collectionItemId: item.collectionItemId, template }) });
      if (state.review !== target.review) return;
      item.done = true;
      row.querySelector('.ca-review-actions').replaceChildren(element('strong', 'ca-review-done',
        result.commented ? 'Accepted · comment posted' : 'Accepted'));
      row.classList.add('done');
      noteCount();
      acceptDialog.close();
    } catch (error) {
      acceptError(error.message);
      // Once the comment is out, a second try would post it again.
      if (/comment was posted/i.test(error.message)) {
        target.posted = true;
        row.querySelector('.ca-accept')?.remove();
        row.querySelector('.ca-review-actions').append(element('small', 'ca-review-error', 'Comment posted; accept it on Civitai.'));
        return;
      }
      $('caAcceptConfirm').disabled = false;
    }
  });
  acceptDialog.addEventListener('close', () => { acceptTarget = null; clearTimeout(previewTimer); });

  // Civitai names both, so a self-submission is known; thanks are for someone else's pick.
  function byCreator(item) {
    return item.submitterId != null && item.submitterId === item.creatorId;
  }

  // Each kind of comment has its own default and its own stored edit.
  function commentKind(target) {
    const { review } = target;
    return target.byCreator
      ? { key: `${review.collection.id}:creator`, fallback: review.creatorComment ?? review.defaultComment }
      : { key: String(review.collection.id), fallback: review.defaultComment };
  }

  function commentTemplate(target) {
    const { key, fallback } = commentKind(target);
    const stored = readJSON(localStorage, COMMENT_KEY)[key];
    return typeof stored === 'string' ? stored : fallback;
  }

  function storeComment(target) {
    const { key, fallback } = commentKind(target);
    const all = readJSON(localStorage, COMMENT_KEY);
    const value = $('caComment').value;
    if (value === fallback) delete all[key];
    else all[key] = value;
    localStorage.setItem(COMMENT_KEY, JSON.stringify(all));
  }

  // The server renders the comment, so the preview is exactly what would be posted.
  function commentPreview(template, collectionItemId) {
    return api('/api/collectalytics/comment-preview', { method: 'POST', body: JSON.stringify({
      collectionId: state.review.collection.id, collectionItemId, template }) }).then(answer => answer.html);
  }

  // Markup from the app's own renderers, where everything typed is escaped.
  function showHTML(node, markup) {
    const template = document.createElement('template');
    template.innerHTML = markup;
    for (const link of template.content.querySelectorAll('a')) { link.target = '_blank'; link.rel = 'noopener'; }
    node.replaceChildren(template.content);
  }

  function setSnippetEnabled(enabled) {
    for (const id of ['caTitle', 'caLines', 'caHeading', 'caSnippetReset', 'caCopyRich', 'caCopySource']) $(id).disabled = !enabled;
  }

  function render() {
    $('caBody').classList.remove('hidden');
    setSnippetEnabled(true);
    renderStats();
    renderDays();
    renderRecent();
    renderCreators();
    renderCreatorOptions();
    // Opens on whoever was added last: the question is usually about the newest pick.
    const newest = state.analysis.dated[0];
    if (state.creatorTarget) {
      const target = state.creatorTarget.username;
      state.creatorTarget = null;
      $('caCreator').value = target;
      selectCreator(findCreator(target)?.key ?? null, true);
    } else if (newest) selectCreator(newest.creatorKey, false);
    else renderCreator();
    renderSnippet();
  }

  function renderStats() {
    const { report, analysis } = state;
    const tiles = [
      [number(report.items.length), `${itemNoun(report.items)} collected`],
      [number(analysis.creators.size), 'unique creators'],
      [report.followers == null ? '—' : number(report.followers), report.followers == null ? 'followers (not reported for private collections)' : 'followers'],
    ];
    const length = videoLength(report.items);
    if (length.videos && length.missing < length.videos) {
      tiles.push([formatDuration(length.seconds), length.missing
        ? `of video content · ${number(length.missing)} video${length.missing === 1 ? ' has' : 's have'} no length on Civitai`
        : 'of video content']);
    }
    if (analysis.first && analysis.last) {
      const days = Math.max(1, Math.round((startOfDay(analysis.last) - startOfDay(analysis.first)) / DAY_MS) + 1);
      tiles.push([(analysis.dated.length / days).toFixed(1), `per day over ${number(days)} day${days === 1 ? '' : 's'}`]);
      tiles.push([ago(analysis.last), `last added · ${formatStamp(analysis.last)}`]);
    }
    $('caStats').replaceChildren(...tiles.map(([value, label]) => {
      const tile = element('div', 'ca-stat');
      tile.append(element('strong', '', value), element('span', '', label));
      return tile;
    }));
    const collection = report.collection;
    const link = $('caOpen');
    link.href = collection.url;
    link.textContent = `Open ${collection.name} on Civitai ↗`;
    $('caOwner').textContent = collection.owned ? 'Your collection' : (collection.ownerName ? `By ${collection.ownerName}` : 'Followed');
  }

  // -- items per day ----------------------------------------------------------------

  // One blue bar per day; for an owned collection each bar is split by who added its items
  // as the lookup arrives, from the baseline up in the panel's order.
  function renderDays() {
    const categories = state.categories;
    const rows = buckets(state.analysis.dated, state.bucket, categories ? item => stackOf(categories.get(item.collectionItemId) || 'unchecked') : null);
    renderDaysLegend(rows);
    for (const button of $('caBucket').querySelectorAll('button')) {
      button.setAttribute('aria-checked', String(button.dataset.bucket === state.bucket));
    }
    const chart = $('caDays');
    chart.replaceChildren();
    // The same texture as the legends for items Civitai named nobody for.
    const hatch = svg('pattern', { id: 'caUnknownHatch', width: 6, height: 6, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)' });
    hatch.append(svg('rect', { width: 3, height: 6, class: 'ca-hatch-line' }));
    const defs = svg('defs');
    defs.append(hatch);
    chart.append(defs);
    const undated = state.analysis.items.length - state.analysis.dated.length;
    const unit = state.bucket === 'week' ? 'week' : 'day';
    const busiest = rows.reduce((best, row) => (row.count > (best?.count ?? 0) ? row : best), null);
    $('caDayNote').textContent = rows.length
      ? `${number(rows.length)} ${unit}s since ${formatDay(rows[0].date, true)}. Busiest: ${label(busiest)}, with ${number(busiest.count)}. Days are in your time zone.` +
        (undated ? ` ${number(undated)} item${undated === 1 ? ' has' : 's have'} no added date and ${undated === 1 ? 'is' : 'are'} left out.` : '')
      : 'No added dates to chart.';
    if (!rows.length) return;
    const step = state.bucket === 'week' ? 28 : 16;
    const left = 36, top = 18, bottom = 30, height = 220;
    const width = Math.max(chart.parentElement.clientWidth - 4, left + rows.length * step + 12);
    const plot = height - top - bottom;
    const max = Math.max(1, ...rows.map(row => row.count));
    const tick = Math.max(1, Math.ceil(max / 4));
    const ceiling = tick * Math.ceil(max / tick);
    const columnWidth = (width - left - 12) / rows.length;
    chart.setAttribute('viewBox', `0 0 ${width} ${height}`);
    chart.setAttribute('width', String(width));
    chart.setAttribute('height', String(height));
    chart.setAttribute('aria-label', `Items added per ${unit}, bar chart. Busiest ${unit}: ${busiest ? `${formatDay(busiest.date, true)}, ${busiest.count}` : 'none'}.`);
    for (let value = 0; value <= ceiling; value += tick) {
      const y = top + plot - value / ceiling * plot;
      chart.append(svg('line', { x1: left, x2: width - 8, y1: y, y2: y, class: value ? 'ca-grid-line' : 'ca-axis' }),
        svg('text', { x: left - 6, y: y + 4, 'text-anchor': 'end', class: 'ca-tick' }, String(value)));
    }
    // A date label roughly every 70px, always on the first column.
    const every = Math.max(1, Math.ceil(70 / columnWidth));
    rows.forEach((row, index) => {
      const x = left + index * columnWidth;
      const barWidth = Math.max(2, Math.min(columnWidth - 2, 22));
      const barX = x + (columnWidth - barWidth) / 2;
      const barHeight = row.count / ceiling * plot;
      if (row.count && !row.parts) chart.append(svg('path', { d: topRounded(barX, top + plot - barHeight, barWidth, barHeight, 3), class: `ca-bar${state.day === row.key ? ' selected' : ''}` }));
      if (row.count && row.parts) {
        // Each part sits on the one below, 2px apart; only the top part is rounded.
        if (state.day === row.key) chart.append(svg('rect', { x, y: top, width: columnWidth, height: plot, class: 'ca-column-selected' }));
        const present = STACK.filter(category => row.parts[category]);
        let base = top + plot;
        present.forEach((category, position) => {
          const full = row.parts[category] / ceiling * plot;
          const height = Math.max(1, full - (position ? 2 : 0));
          const y = base - full;
          chart.append(svg('path', { d: position === present.length - 1 ? topRounded(barX, y + (full - height), barWidth, height, 3)
            : `M${barX},${base}V${base - height}H${barX + barWidth}V${base}Z`, class: `ca-bar ca-cat-${category}`, 'data-category': category }));
          base = y;
        });
      }
      if (index % every === 0) chart.append(svg('text', { x: x + columnWidth / 2, y: height - 10, 'text-anchor': 'middle', class: 'ca-tick' }, formatDay(row.date)));
      const hit = svg('rect', { x, y: top, width: columnWidth, height: plot, class: 'ca-hit', tabindex: '0', role: 'button',
        'aria-label': `${label(row)}: ${row.count}` });
      hit.addEventListener('mouseenter', () => tooltip(row, hit));
      hit.addEventListener('focus', () => tooltip(row, hit));
      hit.addEventListener('mouseleave', () => tooltip(null));
      hit.addEventListener('blur', () => tooltip(null));
      const choose = () => { state.day = state.day === row.key ? null : row.key; renderDays(); };
      hit.addEventListener('click', choose);
      hit.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose(); } });
      chart.append(hit);
    });
    // Newest days are the interesting end, so a wide chart opens scrolled to them; a redraw
    // as the lookup fills in keeps where the reader scrolled to.
    if (!state.daysScrolled) { chart.parentElement.scrollLeft = chart.parentElement.scrollWidth; state.daysScrolled = true; }
    renderDayItems(rows);
  }

  function label(row) {
    if (state.bucket !== 'week') return row.date.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
    const end = new Date(row.date.getFullYear(), row.date.getMonth(), row.date.getDate() + 6);
    return `Week of ${formatDay(row.date)} – ${formatDay(end, true)}`;
  }

  function topRounded(x, y, width, height, radius) {
    const r = Math.min(radius, width / 2, height);
    return `M${x},${y + height}V${y + r}Q${x},${y} ${x + r},${y}H${x + width - r}Q${x + width},${y} ${x + width},${y + r}V${y + height}Z`;
  }

  function tooltip(row, target) {
    const tip = $('caTooltip');
    if (!row) { tip.classList.add('hidden'); return; }
    const head = element('div');
    head.append(element('strong', '', number(row.count)), ` ${row.count === 1 ? 'item' : 'items'} · ${label(row)}`);
    tip.replaceChildren(head, ...STACK.filter(category => row.parts?.[category]).map(category => {
      const line = element('div', 'ca-tooltip-part');
      line.append(element('span', `ca-swatch ca-cat-${category}`), `${number(row.parts[category])} ${dayLabel(category)}`);
      return line;
    }));
    placeTooltip(tip, target);
  }

  // In the day chart blue also holds what is not looked up yet, and says so.
  function dayLabel(category) {
    const text = categoryLabel(category);
    if (category !== 'owner') return text;
    const lowered = `added by${text.slice('Added by'.length)}`;
    return state.adders && !state.adders.complete ? `${lowered}, or not checked yet` : lowered;
  }

  function renderDaysLegend(rows) {
    const legend = $('caDaysLegend');
    const present = STACK.filter(category => rows.some(row => row.parts?.[category]));
    legend.classList.toggle('hidden', !rows.some(row => row.parts));
    legend.replaceChildren(...present.map(category => {
      const entry = element('li');
      entry.dataset.category = category;
      const text = dayLabel(category);
      entry.append(element('span', `ca-swatch ca-cat-${category}`), text[0].toUpperCase() + text.slice(1));
      return entry;
    }));
  }

  // Above the hovered column, kept inside the chart's frame.
  function placeTooltip(tip, target) {
    tip.classList.remove('hidden');
    const box = target.getBoundingClientRect();
    const frame = tip.offsetParent.getBoundingClientRect();
    tip.style.left = `${Math.min(Math.max(0, box.left - frame.left + box.width / 2 - tip.offsetWidth / 2), frame.width - tip.offsetWidth)}px`;
    tip.style.top = `${box.top - frame.top - tip.offsetHeight - 6}px`;
  }

  function renderDayItems(rows) {
    const list = $('caDayItems');
    const row = rows.find(item => item.key === state.day);
    list.classList.toggle('hidden', !row);
    if (!row) { list.replaceChildren(); return; }
    const end = new Date(row.date.getFullYear(), row.date.getMonth(), row.date.getDate() + (state.bucket === 'week' ? 7 : 1));
    const items = state.analysis.dated.filter(item => item.added >= row.date && item.added < end);
    const head = element('div', 'ca-day-head');
    const close = element('button', 'link-button', 'Close');
    close.type = 'button';
    close.addEventListener('click', () => { state.day = null; renderDays(); });
    head.append(element('strong', '', `${label(row)} · ${number(items.length)} added`), close);
    const grid = element('div', 'ca-thumbs');
    grid.append(...items.map(item => thumb(item, true)));
    list.replaceChildren(head, grid);
  }

  // -- recent additions and creators ------------------------------------------------

  function creatorButton(creator) {
    const button = element('button', 'ca-creator-link', creator.name);
    button.type = 'button';
    button.addEventListener('click', () => selectCreator(creator.key, true));
    return button;
  }

  function renderRecent() {
    const { analysis } = state;
    const now = Date.now();
    $('caRecent').replaceChildren(...analysis.dated.slice(0, RECENT).map(item => {
      const creator = analysis.creators.get(item.creatorKey);
      const previous = analysis.previous.get(item.collectionItemId);
      const row = element('li', 'ca-recent-row');
      const text = element('div', 'ca-recent-text');
      const name = element('div', 'ca-recent-name');
      name.append(creatorButton(creator), element('small', '', ago(item.added, now)));
      const note = previous
        ? `Previous from them ${span(item.added - previous.added)} earlier · ${number(creator.items.length)} in all`
        : creator.items.length === 1 ? 'First from this creator' : `First from them · ${number(creator.items.length)} in all`;
      text.append(name, element('small', previous && item.added - previous.added < 7 * DAY_MS ? 'ca-recent-note soon' : 'ca-recent-note', note));
      row.append(thumb(item), text);
      return row;
    }));
  }

  function renderCreators() {
    const { analysis } = state;
    const shown = state.allCreators ? analysis.ranked : analysis.ranked.slice(0, TOP_CREATORS);
    const max = Math.max(1, ...analysis.ranked.map(creator => creator.items.length));
    const total = analysis.items.length || 1;
    const top = analysis.ranked[0];
    $('caCreatorNote').textContent = top
      ? `${number(analysis.creators.size)} creators. The top creator has ${(top.items.length / total * 100).toFixed(1)}% of the collection; the top five have ${(analysis.ranked.slice(0, 5).reduce((sum, creator) => sum + creator.items.length, 0) / total * 100).toFixed(1)}%.`
      : 'No items yet.';
    $('caCreatorBars').replaceChildren(...shown.map(creator => {
      const row = element('button', `ca-bar-row${creator.key === state.creatorKey ? ' selected' : ''}`);
      row.type = 'button';
      row.title = `${creator.name}: ${creator.items.length}, last added ${creator.last ? formatStamp(creator.last) : 'unknown'}`;
      const track = element('span', 'ca-bar-track');
      const fill = element('span', 'ca-bar-fill');
      fill.style.width = `${creator.items.length / max * 100}%`;
      track.append(fill);
      row.append(element('span', 'ca-bar-name', creator.name), track, element('span', 'ca-bar-value', number(creator.items.length)),
        element('span', 'ca-bar-last', creator.last ? ago(creator.last) : ''));
      row.addEventListener('click', () => selectCreator(creator.key, true));
      return row;
    }));
    const button = $('caAllCreators');
    button.classList.toggle('hidden', analysis.ranked.length <= TOP_CREATORS);
    button.textContent = state.allCreators ? `Show top ${TOP_CREATORS}` : `Show all ${number(analysis.ranked.length)}`;
  }

  function renderCreatorOptions() {
    $('caCreators').replaceChildren(...[...state.analysis.creators.values()]
      .sort((a, b) => a.name.localeCompare(b.name)).map(creator => {
        const option = element('option');
        option.value = creator.name;
        return option;
      }));
    $('caCreator').value = '';
  }

  function selectCreator(key, scroll) {
    state.creatorKey = key;
    const creator = state.analysis.creators.get(key);
    if (creator) $('caCreator').value = creator.name;
    renderCreator();
    renderCreators();
    if (scroll) $('caCreatorPanel').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function findCreator(text) {
    const wanted = text.trim().toLowerCase();
    if (!wanted) return null;
    const creators = [...state.analysis.creators.values()];
    return creators.find(creator => creator.name.toLowerCase() === wanted) || null;
  }

  function renderCreator() {
    const box = $('caCreatorReport');
    const creator = state.analysis?.creators.get(state.creatorKey);
    if (!creator) {
      const typed = $('caCreator').value.trim();
      box.replaceChildren(element('p', 'ca-empty', typed ? `Nothing from “${typed}” in this collection.` : 'Type a name, or pick one from the lists here.'));
      return;
    }
    const { analysis } = state;
    const now = Date.now();
    const rank = analysis.ranked.indexOf(creator) + 1;
    const datedItems = creator.items.filter(item => item.added);
    const recent = days => datedItems.filter(item => now - item.added < days * DAY_MS).length;
    const head = element('div', 'ca-creator-head');
    const name = element('a', '', creator.name);
    name.href = creator.profileUrl || '#';
    name.target = '_blank';
    name.rel = 'noopener';
    head.append(name, element('span', '', `${number(creator.items.length)} item${creator.items.length === 1 ? '' : 's'} · #${rank} of ${number(analysis.creators.size)} · ${(creator.items.length / (analysis.items.length || 1) * 100).toFixed(1)}%`));
    const verdict = element('p', 'ca-verdict');
    if (creator.last) {
      verdict.append('Last added ', element('strong', '', ago(creator.last, now)), ` (${formatStamp(creator.last)}).`);
      verdict.append(` ${number(recent(7))} in the past 7 days, ${number(recent(30))} in the past 30.`);
      if (datedItems.length > 1) {
        const gaps = datedItems.slice(0, -1).map((item, index) => item.added - datedItems[index + 1].added);
        verdict.append(` Typically ${span(gaps.sort((a, b) => a - b)[Math.floor(gaps.length / 2)])} between additions.`);
      }
    } else {
      verdict.textContent = 'No added dates for this creator.';
    }
    const grid = element('div', 'ca-thumbs');
    grid.append(...creator.items.slice(0, CREATOR_THUMBS).map(item => thumb(item, true)));
    const parts = [head, verdict, timeline(creator), grid];
    if (creator.items.length > CREATOR_THUMBS) parts.push(element('p', 'ca-empty', `And ${number(creator.items.length - CREATOR_THUMBS)} older.`));
    box.replaceChildren(...parts);
  }

  // Every addition as a faint tick across the collection's life; this creator's in colour.
  function timeline(creator) {
    const { first, last, dated } = state.analysis;
    const chart = svg('svg', { class: 'ca-timeline', viewBox: '0 0 600 56', preserveAspectRatio: 'none', role: 'img' });
    if (!first || !last) return chart;
    const spanMs = Math.max(1, last - first);
    const x = date => 6 + (date - first) / spanMs * 588;
    chart.setAttribute('aria-label', `When ${creator.name}'s items were added, between ${formatDay(first, true)} and ${formatDay(last, true)}.`);
    chart.append(svg('line', { x1: 6, x2: 594, y1: 28, y2: 28, class: 'ca-axis' }));
    for (const item of dated) chart.append(svg('line', { x1: x(item.added), x2: x(item.added), y1: 22, y2: 34, class: 'ca-tick-mark' }));
    for (const item of creator.items) {
      if (!item.added) continue;
      const dot = svg('circle', { cx: x(item.added), cy: 28, r: 5, class: 'ca-dot' });
      dot.append(svg('title', {}, formatStamp(item.added)));
      chart.append(dot);
    }
    const wrap = element('div', 'ca-timeline-wrap');
    const scale = element('div', 'ca-timeline-scale');
    scale.append(element('span', '', formatDay(first, true)), element('span', '', formatDay(last, true)));
    wrap.append(chart, scale);
    return wrap;
  }

  function thumb(item, captioned = false, external = false) {
    const link = element('a', 'ca-thumb');
    if (item.url) { link.href = item.url; link.target = '_blank'; link.rel = 'noopener'; }
    const added = item.added ? formatStamp(item.added) : 'unknown date';
    link.title = `${item.creator || 'Unknown'} · added ${added}${item.name ? ` · ${item.name}` : ''}`;
    if (item.thumbUrl) {
      const image = element('img');
      image.loading = 'lazy';
      image.alt = '';
      image.src = item.thumbUrl;
      image.addEventListener('error', () => { image.remove(); link.classList.add('missing'); }, { once: true });
      link.append(image);
    } else {
      link.classList.add('missing');
      // An item still waiting for review may not be rated yet, and an unrated item shows no still.
      // A song without a cover, or whose cover could not be read, gets a note instead.
      const kind = item.mediaType === 'audio' ? '♪ Audio' : item.kind;
      link.append(element('span', 'ca-thumb-note', item.thumbHidden ? (item.nsfwLevel ? 'Hidden by your filters' : 'Not rated yet') : kind));
    }
    // Images open in the app's own detail dialog; Civitai stays a middle-click away.
    // A song's still is its cover, so the song opens on Civitai, where it plays.
    if (!external && item.kind === 'image' && item.mediaType !== 'audio' && item.thumbUrl && item.itemId) {
      link.addEventListener('click', event => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || !window.CivitaiShowDetails) return;
        event.preventDefault();
        const creator = state.analysis?.creators.get(item.creatorKey);
        window.CivitaiShowDetails(
          { id: item.itemId, type: item.mediaType === 'video' ? 'video' : 'image', thumbnailUrl: item.thumbUrl, url: item.thumbUrl,
            detailPath: `/api/collectalytics/image?id=${encodeURIComponent(item.itemId)}` },
          { username: item.creator || 'Unknown', imageCount: creator?.items.length ?? 1 });
      });
    }
    if (item.mediaType === 'video') link.append(element('span', 'ca-thumb-badge', '▶'));
    if (item.mediaType === 'audio' && item.thumbUrl) link.append(element('span', 'ca-thumb-badge', '♪'));
    if (captioned && item.added) link.append(element('span', 'ca-thumb-caption', formatDay(item.added, item.added.getFullYear() !== new Date().getFullYear())));
    return link;
  }

  // -- snippet ---------------------------------------------------------------------

  function snippetSettings() {
    const all = readJSON(localStorage, SNIPPET_KEY);
    return all[state.report.collection.id] || null;
  }

  function storeSnippet() {
    const all = readJSON(localStorage, SNIPPET_KEY);
    // Only what differs from the defaults is kept, so a better default still reaches
    // a collection whose other fields were edited.
    const defaults = snippetDefaults();
    const changed = Object.fromEntries(Object.entries({ title: $('caTitle').value, lines: $('caLines').value, heading: $('caHeading').value })
      .filter(([name, value]) => value !== defaults[name]));
    if (Object.keys(changed).length) all[state.report.collection.id] = changed;
    else delete all[state.report.collection.id];
    localStorage.setItem(SNIPPET_KEY, JSON.stringify(all));
  }

  function snippetDefaults() {
    return { title: collectionTitle(state.report.collection.name), lines: DEFAULT_LINES, heading: 'h2' };
  }

  function renderSnippet() {
    const stored = snippetSettings();
    const defaults = snippetDefaults();
    $('caTitle').value = stored?.title ?? defaults.title;
    $('caLines').value = stored?.lines ?? defaults.lines;
    $('caHeading').value = stored?.heading ?? defaults.heading;
    updatePreview();
  }

  function currentSnippet() {
    const { report, analysis } = state;
    const values = { creators: number(analysis.creators.size), items: number(report.items.length),
      followers: report.followers == null ? '?' : number(report.followers), noun: itemNoun(report.items),
      duration: formatDuration(videoLength(report.items).seconds) };
    return snippet({ title: $('caTitle').value, lines: $('caLines').value, heading: $('caHeading').value }, values, report.collection.url);
  }

  function updatePreview() {
    if (!state.report) return;
    const { html } = currentSnippet();
    // Everything typed is escaped by snippet(); the markup itself is a fixed set of tags.
    const template = document.createElement('template');
    template.innerHTML = html;
    for (const link of template.content.querySelectorAll('a')) { link.target = '_blank'; link.rel = 'noopener'; }
    $('caPreview').replaceChildren(template.content);
    $('caSource').textContent = html;
    $('caFollowersNote').classList.toggle('hidden', state.report.followers != null || !$('caLines').value.includes('{followers}'));
  }

  async function copy(rich) {
    const { html, text } = currentSnippet();
    try {
      if (rich && window.ClipboardItem && navigator.clipboard?.write) {
        await navigator.clipboard.write([new ClipboardItem({
          'text/html': new Blob([html], { type: 'text/html' }),
          'text/plain': new Blob([text], { type: 'text/plain' }),
        })]);
      } else if (!rich && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(html);
      } else {
        fallbackCopy(rich, html);
      }
      status(rich ? 'Copied. Paste it into the Civitai editor.' : 'HTML copied.');
    } catch (_) {
      try { fallbackCopy(rich, html); status(rich ? 'Copied. Paste it into the Civitai editor.' : 'HTML copied.'); }
      catch (_) { status('The browser refused the clipboard. Select the preview and copy it by hand.', true); }
    }
  }

  // Without the async clipboard (a LAN address is not a secure context), copying a
  // selection still carries the rendered HTML.
  function fallbackCopy(rich, html) {
    const selection = window.getSelection();
    const range = document.createRange();
    let scratch = null;
    if (rich) {
      range.selectNodeContents($('caPreview'));
    } else {
      scratch = element('textarea', 'ca-scratch');
      scratch.value = html;
      document.body.append(scratch);
      scratch.select();
    }
    if (rich) { selection.removeAllRanges(); selection.addRange(range); }
    const done = document.execCommand('copy');
    selection.removeAllRanges();
    scratch?.remove();
    if (!done) throw new Error('copy refused');
  }

  function status(text, error = false) {
    const node = $('caCopyStatus');
    node.textContent = text;
    node.classList.toggle('error', error);
  }

  // -- wiring ----------------------------------------------------------------------

  $('caCollection').addEventListener('change', event => open(Number(event.target.value), false));
  $('caRefresh').addEventListener('click', () => {
    if (!state.collections) { loadCollections(true); return; }
    open(state.selected, true);
  });
  // Both charts share the day/week choice; either toggle switches both.
  function chooseBucket(event) {
    const button = event.target.closest('button[data-bucket]');
    if (!button || button.dataset.bucket === state.bucket) return;
    state.bucket = button.dataset.bucket;
    state.day = null;
    state.daysScrolled = false;
    save();
    renderDays();
  }
  $('caBucket').addEventListener('click', chooseBucket);
  $('caAllCreators').addEventListener('click', () => { state.allCreators = !state.allCreators; renderCreators(); });
  $('caAllSubmitters').addEventListener('click', () => { state.allSubmitters = !state.allSubmitters; renderAdders(); });
  $('caAddersMore').addEventListener('click', () => {
    if (state.report) loadAdders(state.loading, state.report.collection, false, true);
  });
  $('caCreator').addEventListener('input', event => {
    if (!state.analysis) return;
    const creator = findCreator(event.target.value);
    state.creatorKey = creator?.key ?? null;
    renderCreator();
    renderCreators();
  });
  for (const id of ['caTitle', 'caLines', 'caHeading']) {
    $(id).addEventListener('input', () => { if (!state.report) return; storeSnippet(); updatePreview(); });
  }
  $('caSnippetReset').addEventListener('click', () => {
    if (!state.report) return;
    const all = readJSON(localStorage, SNIPPET_KEY);
    delete all[state.report.collection.id];
    localStorage.setItem(SNIPPET_KEY, JSON.stringify(all));
    renderSnippet();
  });
  // An edit is the collection's comment for that kind of submission from then on.
  function commentEdited() {
    if (!acceptTarget) return;
    storeComment(acceptTarget);
    refreshAccept();
  }
  $('caComment').addEventListener('input', commentEdited);
  $('caCommentReset').addEventListener('click', () => {
    if (!acceptTarget) return;
    $('caComment').value = commentKind(acceptTarget).fallback;
    commentEdited();
  });
  $('caCopyRich').addEventListener('click', () => copy(true));
  $('caCopySource').addEventListener('click', () => copy(false));
  // Signing in, out or as someone else changes which collections there are.
  window.addEventListener('discovery-auth-changed', ({ detail }) => {
    const account = detail?.connected ? String(detail.id ?? detail.username ?? '') : null;
    if (state.account === undefined) { state.account = account; return; }
    if (account === state.account) return;
    state.account = account;
    state.creatorTarget = null;
    state.reviewTarget = null;
    state.epoch++;
    state.collections = null;
    state.report = null;
    state.analysis = null;
    state.review = null;
    state.adders = null;
    state.rejections = null;
    state.categories = null;
    state.addersLoading = null;
    state.stale = false;
    state.loading++;
    $('caBody').classList.add('hidden');
    if (state.active) loadCollections();
  });
  // The chart is drawn to its frame's width, so a resized window redraws it.
  let frameWidth = 0;
  new ResizeObserver(([entry]) => {
    const width = Math.round(entry.contentRect.width);
    if (!width || width === frameWidth) return;
    frameWidth = width;
    state.daysScrolled = false;
    if (state.analysis) renderDays();
  }).observe($('caDays').parentElement);
  // Content levels and hidden lists decide which stills may show.
  // While the tab is hidden the report is only marked, and reread on return.
  window.addEventListener('community-controls-changed', () => {
    if (!state.report) return;
    if (state.active) { open(state.selected, false); return; }
    state.stale = true;
    $('caBody').classList.add('hidden');
  });

  return {
    openReview(collectionId) {
      state.creatorTarget = null;
      state.reviewTarget = collectionId;
      state.selected = collectionId;
      state.stale = false;
      $('caBody').classList.add('hidden');
      if (state.collections) open(collectionId, false);
    },
    openCreator(collectionId, username) {
      state.reviewTarget = null;
      state.selected = collectionId;
      state.creatorTarget = { collectionId, username };
      state.stale = false;
      if (state.collections) open(collectionId, false);
      // Otherwise setActive loads the collection list using this selection.
    },
    setActive(active) {
      state.active = active;
      if (!active) return;
      if (!state.collections) { loadCollections(); return; }
      if (state.stale) { state.stale = false; open(state.selected, false); }
    },
  };
}
