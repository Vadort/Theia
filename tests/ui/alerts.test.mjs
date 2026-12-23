// Paramètres → Notifications → Alertes (notify-admin.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { alertsPayload } from '../../mam/ui/static/js/notify-admin.js';

test('alertes : désactivées et limitées aux graves par défaut', () => {
  assert.deepEqual(alertsPayload({}), { enabled: false, channel: null, to: '', level: 'critical', failures: true });
  assert.deepEqual(alertsPayload({ enabled: true, channel: 'c', to: ' a@x.org ', level: 'warning', failures: false, admins: 2 }),
    { enabled: true, channel: 'c', to: 'a@x.org', level: 'warning', failures: false });
});
