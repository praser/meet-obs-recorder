import { test } from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync, createHash } from 'node:crypto';
import { extensionIdFromKey } from '../../scripts/extension-id.mjs';

test('extension id is 32 chars in a-p derived from sha256 of the key', () => {
  const { publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
  const der = publicKey.export({ type: 'spki', format: 'der' });
  const id = extensionIdFromKey(der.toString('base64'));
  assert.match(id, /^[a-p]{32}$/);
  const hex = createHash('sha256').update(der).digest('hex').slice(0, 32);
  assert.equal(id, [...hex].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join(''));
});
