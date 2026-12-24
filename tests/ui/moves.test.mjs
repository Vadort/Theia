// Billes du canevas : une seule par job, même quand plusieurs briques rapides se sont enchaînées. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { planMoves } = await import('../../mam/ui/static/js/workflow-canvas.js');
const mv = (run, from, to) => ({ id: `${run}${from}${to}`, run, from, to });

test('briques enchaînées reçues ensemble : une bille après l’autre', () => {
  const plan = planMoves([mv('r', 'a', 'b'), mv('r', 'b', 'c'), mv('r', 'c', 'd')], new Map(), 1000);
  for (let i = 1; i < plan.length; i += 1) assert.equal(plan[i].start, plan[i - 1].start + plan[i - 1].duration);
});

test('lecture suivante pendant l’animation : la bille attend son arrivée, puis plus rien n’est retenu', () => {
  const arrivals = new Map();
  planMoves([mv('r', 'a', 'b')], arrivals, 0);
  assert.equal(planMoves([mv('r', 'b', 'c')], arrivals, 500)[0].start, 900);
  assert.equal(planMoves([mv('r', 'c', 'd')], arrivals, 9000)[0].start, 9000);
  assert.equal(arrivals.size, 1);
});

test('branches parallèles : ensemble ; autre job : décalé ; longue suite : accélérée', () => {
  const plan = planMoves([mv('r', 'a', 'b'), mv('r', 'b', 'c'), mv('r', 'b', 'd'), mv('s', 'a', 'b')], new Map(), 0);
  assert.equal(plan[1].start, plan[2].start);
  assert.equal(plan[3].start, 140);
  const long = planMoves(Array.from({ length: 12 }, (_, i) => mv('r', `n${i}`, `n${i + 1}`)), new Map(), 0);
  assert.equal(long.at(-1).start + long.at(-1).duration, 3600);
});
