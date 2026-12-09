// Langue de l'interface (i18n.js) : traduction exacte, gabarits, valeurs insérées, français inchangé.
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { translate } = await import('../../mam/ui/static/js/i18n.js');
const { EN, EN_PATTERNS } = await import('../../mam/ui/static/js/locales/en.js');
const en = (s) => translate(s, 'en');

test('français (défaut) : texte inchangé', () => {
  assert.equal(translate('Tableau de bord', 'fr'), 'Tableau de bord');
  assert.equal(translate('Tableau de bord'), 'Tableau de bord');   // pas de localStorage sous node : français
});

test('correspondance exacte, espaces de bord conservés', () => {
  assert.equal(en('Tableau de bord'), 'Dashboard');
  assert.equal(en('  Médias '), '  Media ');
  assert.equal(en('Groupes : '), 'Groups: ');
});

test('textes inconnus et données saisies : inchangés', () => {
  assert.equal(en('Réunion d’équipe'), 'Réunion d’équipe');
  assert.equal(en('Plateau A'), 'Plateau A');          // exemple de nom : jamais traduit (vrais noms de sources)
  assert.equal(en('12:30'), '12:30');
  assert.equal(en(''), '');
});

test('gabarits : valeurs insérées conservées, pluriels', () => {
  assert.equal(en('Supprimer « Réunion d’équipe » ?'), 'Delete “Réunion d’équipe”?');
  assert.equal(en('3 médias sélectionnés.'), '3 media selected.');
  assert.equal(en('1 média sélectionné.'), '1 media selected.');
  assert.equal(en('Versions (actuelle : v2)'), 'Versions (current: v2)');
});

test('gabarit le plus précis d’abord (la dernière valeur n’absorbe pas la fin)', () => {
  assert.equal(en('5 médias'), '5 media');
  assert.equal(en('2 groupes sélectionnés.'), '2 group(s) selected.');
});

test('valeur insérée connue du catalogue : traduite (messages imbriqués)', () => {
  assert.equal(en('Relance demandée : Vignette de « Réunion ».'), 'Retry requested: Thumbnail of “Réunion”.');
  assert.equal(en('Token non créé : Limite de 10 tokens actifs atteinte ; en révoquer un.'), 'Token not created: Limit of 10 active tokens reached; revoke one.');
  assert.equal(en('Accueil — Theia'), 'Home — Theia');
});

test('messages de l’API : forme brute et forme affichée (majuscule, point final)', () => {
  assert.equal(en('dossier introuvable'), 'folder not found');
  assert.equal(en('Dossier introuvable.'), 'Folder not found.');
  assert.equal(en('Dossier non vide (3) : déplacez ou supprimez d’abord son contenu.'.replace('’', "'")), 'Folder not empty (3): first move or delete its content.');
});

test('catalogue : chaque valeur insérée de la traduction existe dans le texte source', () => {
  for (const [fr, text] of Object.entries(EN_PATTERNS)) {
    const source = new Set(fr.match(/\{\d+\}/g) || []);
    for (const p of text.match(/\{\d+\}/g) || []) assert.ok(source.has(p), `${p} absent de « ${fr} »`);
  }
  for (const [fr, text] of Object.entries(EN)) assert.ok(text.trim(), `traduction vide : « ${fr} »`);
});

test('texte composé « a · b » : segments traduits un à un, segments inconnus conservés', () => {
  assert.equal(translate('2BFTZO · Vidéo · 49.7 KB', 'en'), '2BFTZO · Video · 49.7 KB');
  assert.equal(translate('lecture seule · vérifiés le 09/12/2026, 18:52', 'en'), 'read only · checked on 09/12/2026, 18:52');
  assert.equal(translate('Réunion · Plateau', 'en'), 'Réunion · Plateau');
});
