// Paramètres → Outils : adresse des outils tiers (tools.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { toolHref } from '../../mam/ui/static/js/tools.js';

const loc = { protocol: 'http:', hostname: '10.0.0.7' };

test('outil publié sur un port : même hôte que l’interface', () => {
  const grafana = { url: null, port: 3000, path: '/' };
  assert.equal(toolHref(grafana, loc), 'http://10.0.0.7:3000/');
  assert.equal(toolHref(grafana, loc, '/d/mam-overview'), 'http://10.0.0.7:3000/d/mam-overview');
  assert.equal(toolHref(grafana, { protocol: 'https:', hostname: 'fe80::1' }), 'https://[fe80::1]:3000/');
});

test('adresse publique prioritaire (barre finale retirée)', () => {
  assert.equal(toolHref({ url: 'https://grafana.example.fr/', port: null, path: '/' }, loc, '/alerting/list'),
    'https://grafana.example.fr/alerting/list');
});

test('outil servi par l’API elle-même : chemin relatif', () => {
  assert.equal(toolHref({ url: null, port: null, path: '/docs' }, loc), '/docs');
});

test('interface consultée par adresse IP : outil sur son port de cette adresse (production)', () => {
  const traefik = { url: 'https://traefik.theia.av', port: null, ip_port: 8443, path: '/dashboard/' };
  assert.equal(toolHref(traefik, { protocol: 'https:', hostname: '10.0.0.7' }), 'https://10.0.0.7:8443/dashboard/');
  assert.equal(toolHref(traefik, { protocol: 'https:', hostname: 'theia.av' }), 'https://traefik.theia.av/dashboard/');
  assert.equal(toolHref(traefik, { protocol: 'https:', hostname: '10.0.0.7' }, '/dashboard/#/http/routers'),
    'https://10.0.0.7:8443/dashboard/#/http/routers');
});
