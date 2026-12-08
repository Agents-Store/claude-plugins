// Reads {policy, urls} from stdin and prints what assets/policy.ts answers for each URL.
import { readFileSync } from 'node:fs';
import { allowed } from '../../../skills/web-qa/assets/policy.ts';

const { policy, urls } = JSON.parse(readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(urls.map((url) => allowed(policy, url))));
