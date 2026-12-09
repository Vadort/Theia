// Choix de la langue de l'interface (Paramètres et Mon compte) : préférence personnelle, mémorisée dans ce
// navigateur comme le thème ; l'application recharge la page pour l'appliquer partout (i18n.js).
import { h } from './dom.js';
import { LANG, LANGUAGES, setLang } from './i18n.js';

export function languageCard() {
  const select = h('select', { id: 'ui-language', 'aria-describedby': 'ui-language-help' },
    // Noms des langues dans leur propre langue : jamais traduits (translate="no").
    LANGUAGES.map(([value, label]) => h('option', { value, selected: value === LANG, translate: 'no' }, label)));
  select.addEventListener('change', () => setLang(select.value));
  return h('section', { class: 'card', 'aria-labelledby': 'h-language' },
    h('h2', { id: 'h-language' }, 'Langue de l’interface'),
    h('div', { class: 'field' }, h('label', { for: select.id }, 'Langue'), select),
    h('p', { class: 'help', id: 'ui-language-help' }, 'Préférence personnelle, mémorisée dans ce navigateur ; la page se recharge pour l’appliquer. '
      + 'Les contenus saisis (titres, métadonnées, noms de dossiers) ne sont pas traduits.'));
}
