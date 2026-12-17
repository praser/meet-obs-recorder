import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadDetect } from './load-detect.mjs';

const MeetDetect = loadDetect();
const rootWith = (selector) => ({ querySelector: (s) => (s === selector ? {} : null) });

test('in call when Portuguese leave button exists', () => {
  assert.equal(MeetDetect.isInCall(rootWith('button[aria-label="Sair da chamada"]')), true);
});

test('in call when English leave button exists', () => {
  assert.equal(MeetDetect.isInCall(rootWith('button[aria-label="Leave call"]')), true);
});

test('not in call without leave button', () => {
  assert.equal(MeetDetect.isInCall({ querySelector: () => null }), false);
});

test('room code from meeting URL', () => {
  assert.equal(MeetDetect.roomCodeFromUrl('https://meet.google.com/abc-defg-hij?authuser=0'), 'abc-defg-hij');
  assert.equal(MeetDetect.roomCodeFromUrl('https://meet.google.com/abc-defg-hij'), 'abc-defg-hij');
});

test('no room code for non-meeting URLs', () => {
  assert.equal(MeetDetect.roomCodeFromUrl('https://meet.google.com/'), null);
  assert.equal(MeetDetect.roomCodeFromUrl('https://meet.google.com/landing'), null);
  assert.equal(MeetDetect.roomCodeFromUrl('https://evil.com/meet.google.com/abc-defg-hij'), null);
});
