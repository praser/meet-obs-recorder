import { test } from 'node:test';
import assert from 'node:assert/strict';
import { formatRecordingName } from '../src/filename.js';

test('formats name with local start time and room', () => {
  assert.equal(formatRecordingName(new Date(2026, 11, 17, 14, 3), 'abc-defg-hij'), '2026-12-17 14-03 Meet abc-defg-hij');
});

test('zero-pads month, day and hour', () => {
  assert.equal(formatRecordingName(new Date(2027, 0, 5, 9, 7), 'abc-defg-hij'), '2027-01-05 09-07 Meet abc-defg-hij');
});
