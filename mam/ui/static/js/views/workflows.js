// Workflows : automatismes construits avec des briques. Un déclencheur (média prêt dans un dossier, ou lancement
// manuel) puis une chaîne de briques d'action (métadonnées, déplacement, Send to, attente), exécutées dans l'ordre
// par le service workflow avec les droits du compte qui enregistre. Le catalogue des briques et leurs paramètres
// viennent de l'API (GET /workflows/bricks) : une brique ajoutée côté serveur apparaît ici sans autre changement.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, openDialog, pageHeader, replace,
  stateBox, statusBadge } from '../dom.js';
import { formatDate, formatRelative } from '../format.js';
import { icon } from '../icons.js';
import { folderPath, hasCap } from '../perm.js';

const REFRESH_MS = 5000;
const RUN_FILTERS = [['', 'Toutes'], ['running', 'En cours'], ['pending', 'En attente'], ['failed', 'En échec'],
  ['succeeded', 'Terminées'], ['cancelled', 'Annulées']];

/** Résumé lisible des paramètres d'une brique (carte du workflow). */
export function brickSummary(brick, params, { folderLabel = (id) => id, storages = [], fieldDefs = [] } = {}) {
  if (!brick) return '';
  const p = params || {};
  switch (brick.key) {
    case 'asset.ready': {
      const kind = (brick.params.find((x) => x.key === 'media_kind')?.choices || {})[p.media_kind || 'any'];
      return `${folderLabel(p.folder_id)}${p.include_subfolders === false ? '' : ' et sous-dossiers'} · ${kind || 'Tous les médias'}`;
    }
    case 'asset.move': return `vers ${folderLabel(p.folder_id)}`;
    case 'metadata.set': {
      const label = (k) => fieldDefs.find((f) => f.key === k)?.label || k;
      return Object.keys(p.fields || {}).map(label).join(', ');
    }
    case 'send.to': {
      const name = storages.find((s) => s.id === p.storage_id)?.name || 'stockage de playout';
      return `${name}${p.storage_subdir ? ` / ${p.storage_subdir}` : ''}${p.overwrite ? ' (remplace)' : ''}`;
    }
    case 'wait': return durationLabel(p.seconds);
    default: return '';
  }
}

export function durationLabel(seconds) {
  const s = Number(seconds) || 0;
  if (s % 3600 === 0 && s >= 3600) return `${s / 3600} h`;
  if (s % 60 === 0 && s >= 60) return `${s / 60} min`;
  return `${s} s`;
}

/** Erreurs 422 de l'API → { "trigger.folder_id": msg, "steps.1.fields": msg, "name": msg }. */
export function errorsByPlace(detail) {
  const out = {};
  for (const d of Array.isArray(detail) ? detail : []) {
    const loc = (d.loc || []).slice(1).filter((x) => x !== 'params');
    out[loc.join('.')] = d.msg;
  }
  return out;
}

export async function render({ api, state, main, signal }) {
  const me = state.me;
  const manage = hasCap(me, 'workflows.manage');
  replace(main, pageHeader('Workflows'), loadingState());
  let catalog;
  let fieldDefs = [];
  let storages = [];
  try {
    [catalog, fieldDefs, storages] = await Promise.all([
      api.workflowBricks(signal),
      api.metadataFields(signal).catch(() => []),
      manage ? api.workflowOptions(signal).then((o) => o.storages).catch(() => []) : Promise.resolve([]),
    ]);
  } catch (err) {
    if (err.name === 'AbortError') return null;
    replace(main, pageHeader('Workflows'), errorState(err, { what: 'les briques' }));
    return null;
  }
  const bricks = Object.fromEntries(catalog.bricks.map((b) => [b.key, b]));
  const triggers = catalog.bricks.filter((b) => b.kind === 'trigger');
  const actions = catalog.bricks.filter((b) => b.kind === 'action');
  const folderLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'Dossier inaccessible';
  const sortedFolders = () => [...state.folders].map((f) => ({ id: f.id, label: folderLabel(f.id) }))
    .sort((a, b) => a.label.localeCompare(b.label, 'fr'));
  const summaryCtx = { folderLabel, storages, fieldDefs };

  const msg = h('div', { 'aria-live': 'polite' });
  const editorHost = h('div');
  const listHost = h('div');
  const runsHost = h('div');
  let workflows = [];
  let runFilter = '';
  let openRun = null;
  let timer = null;
  let editing = false;

  // --- Bloc d'une brique (carte et éditeur) ---------------------------------------------------------------------
  const brickChip = (key, params, extra = null) => {
    const b = bricks[key];
    const detail = params ? brickSummary(b, params, summaryCtx) : '';   // éditeur : paramètres affichés en dessous
    return h('div', { class: `wf-brick wf-brick-${b ? b.kind : 'action'}` },
      h('span', { class: 'wf-brick-icon', 'aria-hidden': 'true' }, icon(b ? b.icon : 'info', { size: 16 })),
      h('span', { class: 'wf-brick-body' }, h('span', { class: 'wf-brick-label' }, b ? b.label : key),
        h('span', { class: 'wf-brick-detail' }, detail)), extra);
  };
  const chain = (wf) => h('ol', { class: 'wf-chain', 'aria-label': `Briques de ${wf.name}` },
    h('li', {}, brickChip(wf.trigger.brick, wf.trigger.params)),
    wf.steps.map((s) => h('li', {}, h('span', { class: 'wf-arrow', 'aria-hidden': 'true' }, '→'), brickChip(s.brick, s.params))));

  // --- Liste des workflows ----------------------------------------------------------------------------------------
  const drawList = () => {
    if (!workflows.length) {
      replace(listHost, stateBox({ kind: 'empty', title: 'Aucun workflow',
        message: manage ? 'Assemblez un premier workflow : un déclencheur, puis les briques à enchaîner.'
          : 'Aucun automatisme n’est encore configuré.' }));
      return;
    }
    replace(listHost, h('div', { class: 'wf-list' }, workflows.map((wf) => {
      const counts = wf.runs || {};
      const active = (counts.running || 0) + (counts.pending || 0);
      return h('article', { class: `card wf-card${wf.enabled ? '' : ' wf-disabled'}`, 'aria-labelledby': `wf-${wf.id}` },
        h('header', { class: 'wf-card-head' },
          h('h3', { id: `wf-${wf.id}` }, wf.name),
          h('span', { class: `badge ${wf.enabled ? 'badge-ok' : 'badge-plain'}` }, wf.enabled ? 'Actif' : 'Désactivé'),
          h('span', { class: 'spacer' }),
          manage ? h('div', { class: 'actions' },
            wf.trigger.brick === 'manual' || wf.enabled ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => launch(wf) }, icon('play'), 'Lancer') : null,
            h('button', { type: 'button', class: 'btn btn-small', onclick: () => openEditor(wf) }, icon('edit'), 'Modifier'),
            h('button', { type: 'button', class: 'btn btn-small', onclick: (e) => toggle(wf, e.currentTarget) }, wf.enabled ? 'Désactiver' : 'Activer'),
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Supprimer ${wf.name}`, onclick: () => remove(wf) }, icon('trash'))) : null),
        wf.description ? h('p', { class: 'muted' }, wf.description) : null,
        chain(wf),
        h('p', { class: 'wf-meta muted' },
          `Version ${wf.version} · droits de ${wf.owner || 'compte supprimé'} · `,
          active ? h('strong', {}, `${active} en cours · `) : null,
          `${counts.succeeded || 0} terminée(s), ${counts.failed || 0} en échec`,
          wf.last_run_at ? ` · dernière ${formatRelative(wf.last_run_at)}` : ''));
    })));
  };

  const loadList = async () => {
    workflows = await api.workflows(signal);
    if (!editing) drawList();
  };

  const toggle = async (wf, button) => {
    busy(button, true);
    try {
      await api.updateWorkflow(wf.id, { enabled: !wf.enabled });
      announce(wf.enabled ? `${wf.name} désactivé.` : `${wf.name} activé.`);
      await loadList();
    } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
  };

  const remove = async (wf) => {
    const ok = await confirmDialog({ title: `Supprimer « ${wf.name} » ?`, confirmLabel: 'Supprimer',
      consequences: ['Le workflow et l’historique de ses exécutions sont supprimés.', 'Les médias ne sont pas touchés.'] });
    if (!ok) return;
    try {
      await api.deleteWorkflow(wf.id);
      formMessage(msg, 'ok', `Workflow « ${wf.name} » supprimé.`);
      await Promise.all([loadList(), loadRuns()]);
    } catch (err) { formMessage(msg, 'error', err.message); }
  };

  const launch = (wf) => {
    const needsAsset = wf.steps.some((s) => bricks[s.brick]?.needs_asset !== false);
    const input = h('input', { type: 'text', id: 'wf-run-code', maxlength: '6', autocomplete: 'off', spellcheck: 'false',
      class: 'mono', placeholder: 'K5L5WP', 'aria-describedby': 'wf-run-code-help' });
    const out = h('div', { 'aria-live': 'polite' });
    let dialog;
    const go = async (e) => {
      const button = e?.currentTarget;
      const code = input.value.trim();
      if (needsAsset && !code) { markInvalid(input, 'Saisissez l’ID du média (6 caractères).'); input.focus(); return; }
      busy(button, true);
      try {
        const run = await api.startWorkflow(wf.id, code ? { asset_code: code } : {});
        dialog.close();
        formMessage(msg, 'ok', `Workflow « ${wf.name} » lancé${run.asset_title ? ` sur « ${run.asset_title} »` : ''}.`);
        openRun = run.id;
        await loadRuns();
      } catch (err) { formMessage(out, 'error', err.message); busy(button, false); }
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); go(); } });
    dialog = openDialog({ title: `Lancer « ${wf.name} »`,
      body: h('div', {}, h('div', { class: 'field' }, h('label', { for: input.id }, 'ID du média'), input,
        h('p', { class: 'help', id: 'wf-run-code-help' }, 'L’ID court affiché sur la fiche du média. Les briques s’exécutent avec les droits du propriétaire du workflow.')), out),
      actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'),
        h('button', { type: 'button', class: 'btn btn-primary', onclick: go }, icon('play'), 'Lancer')] });
    input.focus();
  };

  // --- Éditeur : déclencheur + chaîne de briques ----------------------------------------------------------------
  const paramControl = (param, value, id, onChange) => {
    switch (param.type) {
      case 'folder': {
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, '— Choisir un dossier —'),
          sortedFolders().map((f) => h('option', { value: f.id, selected: f.id === value }, f.label)));
        return sel;
      }
      case 'bool': {
        const box = h('input', { type: 'checkbox', id, checked: value ?? param.default ?? false, onchange: () => onChange(box.checked) });
        return box;
      }
      case 'choice': {
        const sel = h('select', { id, onchange: () => onChange(sel.value) },
          Object.entries(param.choices || {}).map(([k, label]) => h('option', { value: k, selected: k === (value ?? param.default) }, label)));
        return sel;
      }
      case 'storage': {
        const sel = h('select', { id, onchange: () => onChange(sel.value || null) },
          h('option', { value: '' }, storages.length ? '— Choisir une destination —' : 'Aucun stockage de playout autorisé'),
          storages.map((s) => h('option', { value: s.id, selected: s.id === value }, s.name)));
        return sel;
      }
      case 'number': {
        const inp = h('input', { type: 'number', id, min: param.min, max: param.max, value: value ?? param.default ?? '',
          oninput: () => onChange(inp.value === '' ? null : Number(inp.value)) });
        return inp;
      }
      case 'fields': return fieldsControl(value || {}, id, onChange);
      default: {
        const inp = h('input', { type: 'text', id, value: value ?? '', maxlength: '255', oninput: () => onChange(inp.value) });
        return inp;
      }
    }
  };

  const fieldsControl = (values, id, onChange) => {
    const current = { ...values };
    const set = (key, v) => {
      if (v === '' || v == null || (Array.isArray(v) && !v.length)) delete current[key]; else current[key] = v;
      onChange({ ...current });
    };
    const rows = fieldDefs.filter((f) => f.active !== false).map((f) => {
      const fid = `${id}-${f.key}`;
      let control;
      if (f.type === 'choice') {
        control = h('select', { id: fid, onchange: () => set(f.key, control.value) }, h('option', { value: '' }, '— inchangé —'),
          (f.choices || []).map((c) => h('option', { value: c, selected: c === current[f.key] }, c)));
      } else if (f.type === 'textarea') {
        control = h('textarea', { id: fid, rows: '2', placeholder: 'inchangé', oninput: () => set(f.key, control.value) }, current[f.key] || '');
      } else if (f.type === 'tags') {
        control = h('input', { type: 'text', id: fid, placeholder: 'mots-clés séparés par des virgules',
          value: (current[f.key] || []).join(', '),
          oninput: () => set(f.key, control.value.split(',').map((t) => t.trim()).filter(Boolean)) });
      } else {
        control = h('input', { type: f.type === 'date' ? 'date' : f.type === 'number' ? 'number' : 'text', id: fid,
          placeholder: f.type === 'date' ? null : 'inchangé', value: current[f.key] ?? '', oninput: () => set(f.key, control.value) });
      }
      return h('div', { class: 'field' }, h('label', { for: fid }, f.label), control);
    });
    return h('div', { id, class: 'wf-fields', tabindex: '-1' }, rows.length ? rows : h('p', { class: 'muted' }, 'Aucun champ de métadonnées actif.'));
  };

  const paramForm = (brick, params, prefix) => h('div', { class: 'wf-params' }, brick.params.map((p) => {
    const id = `${prefix}-${p.key}`;
    if (params[p.key] === undefined && p.default !== undefined) params[p.key] = p.default;
    const control = paramControl(p, params[p.key], id, (v) => { params[p.key] = v; });
    if (p.type === 'bool') {
      return h('div', { class: 'field field-check' }, h('label', { for: id }, control, ` ${p.label}`),
        p.help ? h('p', { class: 'help' }, p.help) : null);
    }
    return h('div', { class: 'field' }, h('label', { for: id }, p.label, p.required ? h('span', { class: 'req', 'aria-hidden': 'true' }, ' *') : null),
      control, p.help ? h('p', { class: 'help' }, p.help) : null);
  }));

  const openEditor = (wf = null) => {
    editing = true;
    const draft = {
      name: wf?.name || '', description: wf?.description || '', enabled: wf?.enabled ?? true,
      trigger: structuredClone(wf?.trigger || { brick: 'asset.ready', params: {} }),
      steps: structuredClone(wf?.steps || []),
    };
    const out = h('div', { 'aria-live': 'polite' });
    const triggerHost = h('div');
    const stepsHost = h('ol', { class: 'wf-steps', 'aria-label': 'Briques d’action, dans l’ordre' });
    const name = h('input', { type: 'text', id: 'wf-name', maxlength: '200', value: draft.name, autocomplete: 'off', 'aria-required': 'true',
      oninput: () => { draft.name = name.value; } });
    const desc = h('textarea', { id: 'wf-desc', rows: '2', maxlength: '2000', oninput: () => { draft.description = desc.value; } }, draft.description);
    const enabled = h('input', { type: 'checkbox', id: 'wf-enabled', checked: draft.enabled, onchange: () => { draft.enabled = enabled.checked; } });

    const drawTrigger = () => replace(triggerHost,
      h('fieldset', { class: 'choice-cards' }, h('legend', { class: 'visually-hidden' }, 'Déclencheur'),
        triggers.map((t) => h('label', { class: 'choice-card' },
          h('input', { type: 'radio', name: 'wf-trigger', value: t.key, checked: t.key === draft.trigger.brick,
            onchange: () => { draft.trigger = { brick: t.key, params: {} }; drawTrigger(); } }),
          h('span', { class: 'choice-title' }, icon(t.icon), ' ', t.label), h('span', { class: 'choice-hint' }, t.description)))),
      bricks[draft.trigger.brick] ? paramForm(bricks[draft.trigger.brick], draft.trigger.params, 'wf-trigger') : null);

    const move = (i, d) => { const [s] = draft.steps.splice(i, 1); draft.steps.splice(i + d, 0, s); drawSteps(); };
    const drawSteps = (focusId = null) => {
      replace(stepsHost, draft.steps.length ? draft.steps.map((s, i) => {
        const b = bricks[s.brick];
        const n = draft.steps.length;
        return h('li', { class: 'wf-step card', id: `wf-step-${i}` },
          h('div', { class: 'wf-step-head' },
            h('span', { class: 'wf-step-num', 'aria-hidden': 'true' }, String(i + 1)),
            brickChip(s.brick, null),
            h('span', { class: 'spacer' }),
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', id: `wf-up-${i}`, disabled: i === 0,
              'aria-label': `Monter la brique ${i + 1} (${b?.label})`, onclick: () => { move(i, -1); document.getElementById(`wf-up-${Math.max(0, i - 1)}`)?.focus(); } }, '↑'),
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', id: `wf-down-${i}`, disabled: i === n - 1,
              'aria-label': `Descendre la brique ${i + 1} (${b?.label})`, onclick: () => { move(i, 1); document.getElementById(`wf-down-${Math.min(n - 1, i + 1)}`)?.focus(); } }, '↓'),
            h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Retirer la brique ${i + 1} (${b?.label})`,
              onclick: () => { draft.steps.splice(i, 1); drawSteps(); announce('Brique retirée.'); document.getElementById('wf-palette')?.querySelector('button')?.focus(); } }, icon('close'))),
          b ? (b.params.length ? paramForm(b, s.params, `wf-s${i}`) : null) : h('p', { class: 'form-msg form-msg-error' }, 'Brique inconnue.'));
      }) : h('li', { class: 'wf-step-empty muted' }, 'Aucune brique : ajoutez-en depuis la palette ci-dessous.'));
      if (focusId) document.getElementById(focusId)?.scrollIntoView({ block: 'nearest' });
    };

    const palette = h('div', { class: 'wf-palette', id: 'wf-palette', role: 'group', 'aria-label': 'Ajouter une brique' },
      actions.map((b) => h('button', { type: 'button', class: 'btn wf-palette-brick', title: b.description,
        disabled: false, onclick: () => {
          if (draft.steps.length >= catalog.max_steps) { formMessage(out, 'error', `${catalog.max_steps} briques au plus.`); return; }
          draft.steps.push({ brick: b.key, params: {} });
          drawSteps(`wf-step-${draft.steps.length - 1}`);
          announce(`Brique « ${b.label} » ajoutée en position ${draft.steps.length}.`);
        } }, icon(b.icon), b.label)));

    const showErrors = (detail) => {
      const errs = errorsByPlace(detail);
      let first = null;
      for (const [place, text] of Object.entries(errs)) {
        const parts = place.split('.');
        let id = null;
        if (parts[0] === 'name') id = 'wf-name';
        else if (parts[0] === 'trigger') id = parts[1] === 'brick' ? null : `wf-trigger-${parts[1]}`;
        else if (parts[0] === 'steps' && parts.length >= 3) id = parts[2] === 'brick' ? `wf-step-${parts[1]}` : `wf-s${parts[1]}-${parts[2]}`;
        const el = id && document.getElementById(id);
        if (el && el.tagName !== 'LI') { markInvalid(el, text); first = first || el; }
      }
      formMessage(out, 'error', Object.entries(errs).map(([k, v]) => `${placeLabel(k)} : ${v}`).join(' · ') || 'Workflow refusé.');
      (first || out).focus?.();
    };
    const placeLabel = (place) => {
      const p = place.split('.');
      if (p[0] === 'trigger') return 'Déclencheur';
      if (p[0] === 'steps' && p.length > 1) return `Brique ${Number(p[1]) + 1} (${bricks[draft.steps[Number(p[1])]?.brick]?.label || '?'})`;
      if (p[0] === 'steps') return 'Briques';
      return p[0] === 'name' ? 'Nom' : place;
    };

    const save = async (e) => {
      const button = e.currentTarget;
      editorHost.querySelectorAll('[aria-invalid]').forEach((el) => el.removeAttribute('aria-invalid'));
      editorHost.querySelectorAll('.field-error').forEach((el) => el.remove());
      if (!draft.name.trim()) { markInvalid(name, 'Donnez un nom au workflow.'); name.focus(); return; }
      busy(button, true, 'Enregistrement…');
      const payload = { name: draft.name, description: draft.description || null, enabled: draft.enabled, trigger: draft.trigger, steps: draft.steps };
      try {
        const saved = wf ? await api.updateWorkflow(wf.id, payload) : await api.createWorkflow(payload);
        closeEditor();
        formMessage(msg, 'ok', `Workflow « ${saved.name} » enregistré.`);
        await loadList();
      } catch (err) {
        busy(button, false);
        if (err.status === 422 && Array.isArray(err.detail)) showErrors(err.detail);
        else formMessage(out, 'error', err.message);
      }
    };

    replace(editorHost, h('section', { class: 'card wf-editor', 'aria-labelledby': 'wf-editor-title' },
      h('h2', { id: 'wf-editor-title', tabindex: '-1' }, wf ? `Modifier « ${wf.name} »` : 'Nouveau workflow'),
      h('div', { class: 'wf-editor-grid' },
        h('div', { class: 'field' }, h('label', { for: name.id }, 'Nom', h('span', { class: 'req', 'aria-hidden': 'true' }, ' *')), name),
        h('div', { class: 'field' }, h('label', { for: desc.id }, 'Description'), desc),
        h('div', { class: 'field field-check' }, h('label', { for: enabled.id }, enabled, ' Actif (se déclenche tout seul)'))),
      h('h3', {}, '1. Quand'), triggerHost,
      h('h3', {}, '2. Puis, dans l’ordre'), stepsHost,
      h('h3', { class: 'visually-hidden' }, 'Palette'), h('p', { class: 'help' }, 'Ajouter une brique :'), palette,
      h('p', { class: 'help' }, 'Les briques s’exécutent avec vos droits, revérifiés à chaque exécution. Une étape en échec n’a aucun effet ; elle peut être relancée.'),
      out,
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn', onclick: closeEditor }, 'Annuler'),
        h('button', { type: 'button', class: 'btn btn-primary', onclick: save }, 'Enregistrer'))));
    drawTrigger();
    drawSteps();
    listHost.hidden = true;
    document.getElementById('wf-editor-title')?.focus();
  };

  const closeEditor = () => {
    editing = false;
    replace(editorHost);
    listHost.hidden = false;
    drawList();
    document.getElementById('wf-new')?.focus();
  };

  // --- Exécutions -----------------------------------------------------------------------------------------------
  const stepRows = (run) => h('ol', { class: 'steps wf-run-steps' }, (run.steps || []).map((s) => h('li', {},
    statusBadge(s.status === 'ready' ? 'pending' : s.status), ' ', h('strong', {}, s.label), ' ', h('span', { class: 'muted' }, brickSummary(bricks[s.brick], s.params, summaryCtx)),
    s.attempts > 1 ? h('span', { class: 'muted' }, ` · ${s.attempts} essais`) : null,
    s.next_attempt_at && s.status === 'ready' ? h('span', { class: 'muted' }, ` · reprise ${formatRelative(s.next_attempt_at)}`) : null,
    s.error ? h('p', { class: 'form-msg form-msg-error' }, s.error) : null)));

  const runAction = async (fn, run, button, done) => {
    busy(button, true);
    try { await fn(run.id); announce(done); await Promise.all([loadRuns(), loadList()]); } catch (err) { formMessage(msg, 'error', err.message); busy(button, false); }
  };

  const drawRuns = (data, details) => {
    const filters = h('div', { class: 'segmented', role: 'group', 'aria-label': 'Filtrer les exécutions' },
      RUN_FILTERS.map(([key, label]) => h('button', { type: 'button', class: `btn btn-small${runFilter === key ? ' btn-primary' : ''}`,
        'aria-pressed': String(runFilter === key), onclick: () => { runFilter = key; loadRuns(); } },
        label, key ? ` (${data.counts[key] || 0})` : '')));
    const rows = data.items.map((r) => {
      const isOpen = openRun === r.id;
      const progress = r.status === 'running' || r.status === 'pending'
        ? `étape ${Math.min(r.current_step + 1, r.step_count)}/${r.step_count}${r.current_label ? ` : ${r.current_label}` : ''}`
        : `${r.step_count} brique(s)`;
      return [h('tr', {},
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-expanded': String(isOpen),
          'aria-label': `Étapes de l’exécution du ${formatDate(r.created_at)}`, onclick: () => { openRun = isOpen ? null : r.id; loadRuns(); } }, icon('chevron')),
          formatDate(r.created_at)),
        h('td', {}, r.workflow_name, r.triggered_by === 'manual' ? h('div', { class: 'muted' }, 'lancement manuel') : null),
        h('td', {}, r.asset_id ? h('a', { href: `#/assets/${r.asset_id}` }, r.asset_title || r.asset_code) : h('span', { class: 'muted' }, 'Média supprimé'),
          r.asset_code ? h('div', { class: 'muted mono' }, r.asset_code) : null),
        h('td', {}, statusBadge(r.status === 'running' ? 'processing' : r.status), h('div', { class: 'muted' }, progress)),
        h('td', { class: 'wf-run-error' }, r.error || ''),
        h('td', {}, manage && r.status === 'failed' ? h('button', { type: 'button', class: 'btn btn-small',
          onclick: (e) => runAction(api.retryWorkflowRun, r, e.currentTarget, 'Exécution relancée.') }, icon('retry'), 'Relancer') : null,
        manage && (r.status === 'running' || r.status === 'pending') ? h('button', { type: 'button', class: 'btn btn-small',
          onclick: (e) => runAction(api.cancelWorkflowRun, r, e.currentTarget, 'Exécution annulée.') }, 'Annuler') : null)),
      isOpen ? h('tr', { class: 'wf-run-detail' }, h('td', { colspan: '6' }, details ? stepRows(details) : loadingState())) : null];
    });
    replace(runsHost, h('div', { class: 'filters' }, filters),
      data.items.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', { class: 'visually-hidden' }, 'Exécutions des workflows, les plus récentes d’abord'),
        h('thead', {}, h('tr', {}, ['Date', 'Workflow', 'Média', 'État', 'Erreur', ''].map((t) => h('th', { scope: 'col' }, t)))),
        h('tbody', {}, rows))) : stateBox({ kind: 'empty', title: 'Aucune exécution', message: runFilter ? 'Aucune exécution dans cet état.' : 'Les exécutions apparaîtront ici.' }),
      data.total > data.items.length ? h('p', { class: 'muted' }, `${data.items.length} affichées sur ${data.total}.`) : null);
  };

  const loadRuns = async () => {
    const data = await api.workflowRuns({ status: runFilter || undefined, limit: 50 }, signal);
    const details = openRun && data.items.some((r) => r.id === openRun) ? await api.workflowRun(openRun, signal).catch(() => null) : null;
    drawRuns(data, details);
  };

  const tick = async () => {
    if (signal.aborted) return;
    if (document.visibilityState === 'visible') {
      try { await Promise.all([loadRuns(), editing ? null : loadList()]); } catch { /* prochain essai */ }
    }
    if (!signal.aborted) timer = setTimeout(tick, REFRESH_MS);
  };

  replace(main,
    pageHeader('Workflows', manage ? h('button', { type: 'button', class: 'btn btn-primary', id: 'wf-new', onclick: () => openEditor() }, icon('flow'), 'Nouveau workflow') : null),
    h('p', { class: 'muted wf-intro' }, 'Un workflow assemble des briques : un déclencheur (un média prêt dans un dossier, ou un lancement à la main), puis des actions exécutées dans l’ordre.'),
    msg, editorHost, listHost,
    h('h2', {}, 'Exécutions'), runsHost);
  try {
    await Promise.all([loadList(), loadRuns()]);
  } catch (err) {
    if (err.name === 'AbortError') return null;
    replace(listHost, errorState(err, { what: 'les workflows' }));
  }
  timer = setTimeout(tick, REFRESH_MS);
  return () => clearTimeout(timer);
}
