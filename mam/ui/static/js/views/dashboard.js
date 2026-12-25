// Accueil : les médias que la personne avait ouverts (« Reprendre »), les traitements en cours, les dépôts de la semaine,
// ce qui attend une action (validations, jobs en échec) et les derniers médias arrivés. Données réelles uniquement,
// limitées aux droits de la personne (l'API filtre). Actualisé toutes les 15 s tant que l'onglet est visible.
import { mediaUrl } from '../api.js';
import { announce, busy, errorState, h, loadingState, replace, stateBox } from '../dom.js';
import { KIND_LABELS, SERVICE_LABELS, formatBytes, formatClock, formatRelative } from '../format.js';
import { icon } from '../icons.js';
import { stateDots } from '../marks.js';
import { canUpload, hasCap } from '../perm.js';
import { startPolling } from '../polling.js';
import { projectLogo } from '../projectlogo.js';
import { mediaToken } from '../store.js';

const REFRESH_MS = 15000;
const LATEST = 5;
const TODO = 5;

/** Lien discret d'en-tête de section ; `context` complète le nom accessible (« Tout voir » seul serait ambigu). */
const sectionLink = (href, label, context) => h('a', { class: 'section-link', href },
  label, context ? h('span', { class: 'visually-hidden' }, ` ${context}`) : null, icon('chevron', { size: 14 }));

/** Section de l'accueil : en-tête (titre, précision, lien) et corps remplacé au chargement. */
function homeSection(id, title, link) {
  const body = h('div', { class: 'home-body' }, loadingState());
  const note = h('span', { class: 'home-note' });
  return { body, note, el: h('section', { class: 'home-section', 'aria-labelledby': id },
    h('div', { class: 'home-head' }, h('h2', { id }, title), note, link), body) };
}

/** Lien vers la fiche, à l'instant où la lecture s'était arrêtée. Fonction pure, testée. */
export const resumeHref = (a) => `#/assets/${a.id}${a.position_seconds ? `?t=${Math.floor(a.position_seconds)}` : ''}`;

/** Hauteurs (en %) des barres de dépôts : la plus grande journée à 100, une journée non vide jamais invisible. Fonction pure, testée. */
export function barHeights(days) {
  const max = Math.max(...days.map((d) => d.count), 0);
  return days.map((d) => (d.count ? Math.max(6, Math.round((d.count / max) * 100)) : 0));
}

/** Ligne d'état en haut de page : [{ n, text, href, kind }] sans les états vides, sauf « en cours ». Fonction pure, testée. */
export function statusLine(d) {
  return [
    d.failed ? { n: d.failed, text: d.failed > 1 ? 'échecs' : 'échec', href: '#/jobs?status=failed', kind: 'failed' } : null,
    { n: d.processing, text: 'en cours', href: '#/jobs?status=processing' },
    d.pending ? { n: d.pending, text: 'en attente', href: '#/jobs?status=pending' } : null,
    d.done_today ? { n: d.done_today, text: d.done_today > 1 ? 'terminés aujourd’hui' : 'terminé aujourd’hui', href: '#/jobs?status=ready' } : null,
  ].filter(Boolean);
}

/** Nom d'un traitement en cours. Fonction pure, testée. */
export function runningLabel(r) {
  if (r.kind === 'send') return `Envoi vers ${r.label}`;
  if (r.kind === 'workflow') return r.label ? `Workflow : ${r.label}` : 'Workflow';
  return KIND_LABELS[r.kind] || r.kind;
}

export async function render({ api, state, main, signal }) {
  const title = h('h1', { id: 'page-title', tabindex: '-1' }, 'En ce moment');
  const stats = h('div', { class: 'home-stats' });
  const head = h('div', { class: 'home-top' }, title, stats);
  if (!state.folders.length) {
    replace(main, h('div', { class: 'home' }, head, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore accès à aucun dossier. Demandez un accès (Lecture seule ou Modification) à un administrateur ou au responsable d’un dossier.' })));
    return undefined;
  }
  const resume = homeSection('h-resume', 'Reprendre', sectionLink('#/library', 'Tous les médias'));
  const running = homeSection('h-running', 'Traitements', sectionLink('#/jobs', 'Jobs'));
  const deposits = homeSection('h-deposits', 'Dépôts des 7 derniers jours');
  const todo = homeSection('h-todo', 'À traiter', sectionLink('#/jobs?status=failed', 'Jobs en échec'));
  const latest = homeSection('h-latest', 'Derniers arrivés', sectionLink('#/library?sort=newest', 'Médias', 'les plus récents'));
  replace(main, h('div', { class: 'home' }, head, resume.el,
    h('div', { class: 'home-cols' }, running.el, deposits.el),
    h('div', { class: 'home-cols' }, todo.el, latest.el)));

  let token = null;
  let ready = null;                       // état des services (promesse en échec : inconnu)
  let degraded = false;
  let homeData = null;
  let shown = {};                         // ce qui est affiché, par section : rien n'est redessiné sans changement

  /** Redessine une section seulement si ses données ont changé (le focus et les vignettes restent en place). */
  const update = (section, key, data, draw) => {
    const next = JSON.stringify(data);
    if (shown[key] === next) return;
    shown[key] = next;
    draw(section);
  };

  const thumbnail = (a, size = 28) => {
    const thumb = h('div', { class: 'thumb', 'aria-hidden': 'true' }, projectLogo(a.filename, size > 20 ? 72 : 34) || icon('media', { size }));
    if (token && a.thumbnail_ready) {
      const img = h('img', { src: mediaUrl(a.id, 'thumbnail', token), alt: '', loading: 'lazy' });
      img.addEventListener('error', () => { thumb.classList.remove('has-img'); replace(thumb, icon('media', { size })); });
      thumb.classList.add('has-img');
      replace(thumb, img);
    }
    return thumb;
  };

  function drawStats() {
    const down = ready ? Object.entries(ready.checks || {}).filter(([, v]) => v !== 'ok').map(([k]) => SERVICE_LABELS[k] || k) : [];
    if (degraded) down.push('Moteur de recherche');
    replace(stats, homeData ? statusLine(homeData).map((s) => h('a', { class: s.kind === 'failed' ? 'home-failed' : '', href: s.href },
      h('strong', {}, String(s.n)), ' ', h('span', {}, s.text))) : null,
    ready ? h('a', { class: down.length ? 'home-failed' : 'home-up', href: '#/activity' }, icon(down.length ? 'alert' : 'check', { size: 15 }),
      down.length ? h('span', {}, 'Indisponible : ', down.flatMap((x, i) => [i ? ', ' : '', h('span', {}, x)])) : h('span', {}, 'Services')) : null);
  }

  function drawResume(items) {
    if (!items.length) {
      replace(resume.body, h('p', { class: 'home-empty' }, 'Les médias que vous ouvrez apparaîtront ici, prêts à reprendre là où vous vous êtes arrêté.'));
      return;
    }
    replace(resume.body, h('ul', { class: 'home-strip' }, items.map((a) => {
      const thumb = thumbnail(a);
      if (a.duration_seconds) thumb.append(h('span', { class: 'duration' }, formatClock(a.duration_seconds)));
      const marks = stateDots(a, { status: false });
      if (marks) thumb.append(marks);
      if (a.position_seconds && a.duration_seconds) {
        const bar = h('span', { class: 'home-seen' });
        bar.style.width = `${Math.min(100, (a.position_seconds / a.duration_seconds) * 100)}%`;
        thumb.append(bar);
      }
      return h('li', {}, h('a', { class: 'home-tile', href: resumeHref(a) }, thumb,
        h('span', { class: 'home-title', title: a.title }, a.title),
        h('span', { class: 'home-sub' }, h('span', {}, formatRelative(a.viewed_at)),
          a.position_seconds ? [' · ', h('span', {}, `arrêté à ${formatClock(a.position_seconds)}`)] : null)));
    })));
  }

  function drawRunning(items, total) {
    if (!items.length) {
      replace(running.body, h('p', { class: 'home-empty' }, 'Aucun traitement en cours.'));
      return;
    }
    replace(running.body, h('ul', { class: 'home-list' }, items.map((r) => {
      const name = runningLabel(r);
      return h('li', { class: 'home-run' },
        h('div', { class: 'home-run-head' }, h('a', { class: 'home-title', href: `#/assets/${r.asset_id}` }, r.title),
          h('span', { class: 'home-sub' }, r.waiting ? 'en attente d’une place' : r.progress === null ? 'en cours' : `${r.progress} %`)),
        h('progress', { max: '100', value: r.waiting ? '0' : r.progress === null ? null : String(r.progress), 'aria-label': `${name} de « ${r.title} »` }),
        h('span', { class: 'home-sub' }, name));
    })), total > items.length ? h('p', { class: 'home-sub' }, `et ${total - items.length} de plus`) : null);
  }

  function drawDeposits(days) {
    const count = days.reduce((n, d) => n + d.count, 0);
    const size = days.reduce((n, d) => n + d.size_bytes, 0);
    replace(deposits.note, count ? [h('span', {}, count > 1 ? `${count} médias` : '1 média'), ` · ${formatBytes(size)}`] : '');
    if (!count) {
      replace(deposits.body, h('p', { class: 'home-empty' }, 'Aucun média déposé cette semaine.'));
      return;
    }
    const lang = document.documentElement.lang || 'fr';
    const short = new Intl.DateTimeFormat(lang, { weekday: 'short' });
    const long = new Intl.DateTimeFormat(lang, { weekday: 'long', day: 'numeric', month: 'long' });
    const heights = barHeights(days);
    replace(deposits.body, h('ul', { class: 'home-days' }, days.map((d, i) => {
      const day = new Date(d.day);
      const bar = h('i', { 'aria-hidden': 'true' });
      bar.style.height = `${heights[i]}%`;
      return h('li', { title: `${long.format(day)} : ${d.count} · ${formatBytes(d.size_bytes)}` },
        h('span', { class: 'home-bar' }, h('span', { 'aria-hidden': 'true' }, d.count ? String(d.count) : ''), bar),
        h('span', { class: 'home-sub', 'aria-hidden': 'true' }, short.format(day)),
        h('span', { class: 'visually-hidden' }, `${long.format(day)} : ${d.count}`));
    })));
  }

  /** Bouton d'une ligne « À traiter » : exécute `run`, annonce le résultat, puis recharge la page. */
  const action = (label, cls, name, run, done) => h('button', { type: 'button', class: `btn btn-small ${cls} requires-online`, onclick: async (e) => {
    const btn = e.currentTarget;
    busy(btn, true);
    try {
      await run();
      announce(done);
      await loadLists();
    } catch (err) { busy(btn, false); btn.title = err.message; announce(err.message, true); }
  } }, label, h('span', { class: 'visually-hidden' }, ` : ${name}`));

  function drawTodo(approvals, failed, total) {
    const mayDecide = hasCap(state.me, 'workflows.approve');
    const rows = [
      ...approvals.map((a) => {
        const name = a.asset_title || a.workflow_name;
        const decide = (decision, done) => () => api.decideWorkflowStep(a.run_id, a.step_id, { decision, comment: null }).then(() => done);
        return { href: a.asset_id ? `#/assets/${a.asset_id}` : '#/workflows', name, tag: ['home-tag-wait', 'À valider'],
          text: `${a.message ? `${a.message} · ` : ''}${a.workflow_name}`, at: a.since,
          actions: mayDecide ? [action('Refuser', '', name, decide('rejected'), 'Refusé.'), action('Valider', 'btn-primary', name, decide('approved'), 'Validé.')] : [] };
      }),
      ...failed.map((job) => ({ href: `#/assets/${job.asset.id}`, name: job.asset.title, tag: ['home-tag-failed', KIND_LABELS[job.kind]],
        text: job.error || 'Échec sans détail', at: job.updated_at,
        actions: job.can_retry ? [action('Relancer', '', job.asset.title, () => api.retryJob(job.id), `Relance demandée : ${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} ».`)] : [] })),
    ].slice(0, TODO);
    if (!rows.length) {
      replace(todo.body, h('p', { class: 'home-empty home-up' }, icon('check', { size: 16 }), h('span', {}, 'Rien à traiter.')));
      return;
    }
    const more = approvals.length + total - rows.length;
    replace(todo.body, h('ul', { class: 'home-list' }, rows.map((r) => h('li', { class: 'home-todo' },
      h('div', { class: 'home-main' }, h('a', { class: 'home-title', href: r.href }, r.name),
        h('div', { class: 'home-sub truncate', title: r.text }, h('span', { class: `home-tag ${r.tag[0]}` }, r.tag[1]), ' ',
          r.at ? [h('time', { datetime: r.at }, formatRelative(r.at)), ' · '] : null, h('span', {}, r.text))),
      r.actions.length ? h('div', { class: 'home-actions' }, r.actions) : null))),
    more > 0 ? h('p', { class: 'home-sub' }, `et ${more} de plus`) : null);
  }

  function drawLatest(items) {
    if (!items.length) {
      replace(latest.body, h('p', { class: 'home-empty' }, canUpload(state.folders) ? 'Utilisez « Déposer » en haut de la page pour importer un premier média.' : 'Aucun média pour l’instant.'));
      return;
    }
    replace(latest.body, h('ul', { class: 'home-list' }, items.map((a) => h('li', {}, h('a', { class: 'home-row', href: `#/assets/${a.id}` }, thumbnail(a, 18),
      h('span', { class: 'home-main' }, h('span', { class: 'home-title', title: a.title }, a.title),
        h('span', { class: 'home-sub' }, a.duration_seconds ? `${formatClock(a.duration_seconds)} · ` : '', h('span', {}, formatRelative(a.created_at)),
          a.status === 'failed' ? [' · ', h('span', { class: 'home-failed' }, 'en échec')] : null)))))));
  }

  const failure = (section, key, what, err) => {
    if (signal.aborted) return;
    shown[key] = null;
    replace(section.body, errorState(err, { onRetry: load, what }));
  };

  async function loadHome() {
    homeData = await api.home(signal);
    if (!token && homeData.resume.some((a) => a.thumbnail_ready)) token = await mediaToken(api).catch(() => null);
    if (signal.aborted) return;
    drawStats();
    update(resume, 'resume', homeData.resume, () => drawResume(homeData.resume));
    update(running, 'running', [homeData.running, homeData.processing], () => drawRunning(homeData.running, homeData.processing));
    update(deposits, 'deposits', homeData.deposits, () => drawDeposits(homeData.deposits));
  }

  async function loadLists() {
    const mayView = hasCap(state.me, 'workflows.approve') || hasCap(state.me, 'workflows.view');
    const [approvals, failed, recent] = await Promise.allSettled([
      mayView ? api.workflowApprovals(signal) : [],
      api.jobs({ status: 'failed', limit: TODO }, signal),
      api.searchAssets({ limit: LATEST, sort: 'newest' }, signal),
    ]);
    if (signal.aborted) return;
    if (failed.status === 'rejected') failure(todo, 'todo', 'les jobs en échec', failed.reason);
    else {
      const waiting = approvals.status === 'fulfilled' ? approvals.value : [];
      update(todo, 'todo', [waiting, failed.value.items, failed.value.total], () => drawTodo(waiting, failed.value.items, failed.value.total));
    }
    if (recent.status === 'rejected') { failure(latest, 'latest', 'les derniers médias', recent.reason); return; }
    if (!token && recent.value.items.some((a) => a.thumbnail_ready)) token = await mediaToken(api).catch(() => null);
    if (signal.aborted) return;
    degraded = Boolean(recent.value.degraded);
    drawStats();
    update(latest, 'latest', recent.value.items.map((a) => [a.id, a.title, a.status, a.thumbnail_ready, formatRelative(a.created_at)]), () => drawLatest(recent.value.items));
  }

  async function load() {
    const [home] = await Promise.allSettled([loadHome(), loadLists(), api.ready().then((r) => { ready = r; }, () => { ready = null; })]);
    if (signal.aborted) return;
    if (home.status === 'rejected') for (const [s, k] of [[resume, 'resume'], [running, 'running'], [deposits, 'deposits']]) failure(s, k, 'l’accueil', home.reason);
    drawStats();
  }

  await load();
  let before = homeData && [homeData.failed, homeData.processing, homeData.done_today].join();
  let turn = 0;
  startPolling(async () => {
    await loadHome();
    turn += 1;
    const now = [homeData.failed, homeData.processing, homeData.done_today].join();
    if (now !== before || turn % 4 === 0) { before = now; await loadLists(); }     // listes : quand un traitement a bougé, sinon chaque minute
  }, { every: REFRESH_MS, signal });
  return undefined;
}
