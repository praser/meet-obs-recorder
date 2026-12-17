#!/usr/bin/env node
// Prints the Chrome extension ID derived from manifest.json's "key".
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export function extensionIdFromKey(base64Key) {
  const hex = createHash('sha256').update(Buffer.from(base64Key, 'base64')).digest('hex').slice(0, 32);
  return [...hex].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join('');
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const manifest = JSON.parse(readFileSync(process.argv[2] ?? 'extension/manifest.json', 'utf8'));
  console.log(extensionIdFromKey(manifest.key));
}
