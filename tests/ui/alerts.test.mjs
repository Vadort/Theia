// Paramètres → Notifications → Alertes (notify-admin.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { failureToast } from '../../mam/ui/static/js/toasts.js';
import { alertsPayload } from '../../mam/ui/static/js/notify-admin.js';

test('alertes : désactivées et limitées aux graves par défaut', () => {
  assert.deepEqual(alertsPayload({}), { enabled: false, channel: null, to: '', level: 'critical', failures: false });
  assert.deepEqual(alertsPayload({ enabled: true, channel: 'c', to: ' a@x.org ', level: 'warning', failures: false, admins: 2 }),
    { enabled: true, channel: 'c', to: 'a@x.org', level: 'warning', failures: false });
});

test('pop-up : un échec nommé, plusieurs échecs regroupés', () => {
  const wf = { kind: 'workflow', name: 'Livraison', title: 'JT 20h', code: 'A1B2C3', workflow_id: 'w 1' };
  const proxy = { kind: 'proxy', name: null, title: 'Météo', code: 'X9Y8Z7', workflow_id: null };
  assert.equal(failureToast([]), null);
  assert.deepEqual(failureToast([wf]), { title: 'Workflow en échec', text: 'Livraison — JT 20h · A1B2C3', href: '#/workflows?id=w%201' });
  assert.deepEqual(failureToast([proxy]), { title: 'Proxy en échec', text: 'Météo · X9Y8Z7', href: '#/jobs' });
  assert.deepEqual(failureToast([wf, proxy, proxy]), { title: '3 traitements en échec', text: 'JT 20h · A1B2C3, Météo · X9Y8Z7', href: '#/jobs' });
  assert.equal(failureToast([wf, wf]).href, '#/workflows');
});
